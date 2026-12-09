"""本机工人：主电脑也作为池子的一个认领者参与推理。

自动派发开启后，音色匹配的片段全部进池子给从机，主电脑（往往性能更强）
反而闲置——这是浪费。本模块让主电脑以固定身份 `master-local` 从**同一个池子**
认领任务，用本机批量后端算完回填：池子变成主从共享的工作队列，谁空谁领。

为什么复用 SelfTest 的回环结构而不是新造调度：`hub.claim → 本机队列 →
读 wav → hub.accept_result → hub.report` 这条链路已经在自测和真机从机上
端到端验证过；认领是账本原子操作，主从两个工人结构上不可能领到同一条；
结果回填先到先得（adopter 不覆盖已有音频）。

三道闸门，任何一道不过就空转等待，绝不抢活：

1. `dispatch.master_worker` 开启（默认开）且连接开着——池子里没活时它自然闲置；
2. 本机生成队列空闲——用户自己在主电脑生成时，工人让路，不与交互任务抢引擎；
3. 认领按本机音色过滤——从机缺音色的段本来就走本地队列，本机工人也不碰
   自己没有的音色（`hub._can_do` 按认领时报的音色挑活）。

租约：生成期间每 `RENEW_EVERY` 秒 `report(RUNNING)` 续租一次。不续租的话，
冷加载 20–50 秒加批次 30 秒很容易越过 90 秒租约——任务被误回池子，从机
重复计算（自测代码里就有这个潜在 race，这里从一开始就做对）。进程被杀时
续租停止，租约到期任务自动回池子给从机，不需要任何额外容错。
"""
from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

from . import protocol as p
from .manager_runtime import ManagerRuntime


class LocalWorker:
    """常驻线程；`_tick` 是可以同步调用的一轮（测试直接调它，不碰线程）。"""

    IDLE_POLL = 3.0        # 空闲时的检查间隔
    RENEW_EVERY = 8.0      # 生成期间的续租间隔
    TASK_CAP = 1800.0      # 单任务硬上限：本机引擎挂死时按失败报，回池子重排

    def __init__(self, manager, clock=time.time, autostart=True):
        self.manager = manager
        self.clock = clock
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self.runtime = ManagerRuntime(manager, prefix="[本机]")
        self.finished = 0
        self.failed = 0
        self.current = ""      # 正在算的任务 id，空串表示空闲
        self.error = ""
        # 主电脑自己的资源采样：设备卡里「本机」那一行也显示 CPU/GPU/内存。
        from .metrics import MetricsSampler
        self.metrics = MetricsSampler(clock=clock)
        self._thread = threading.Thread(target=self._loop, name="dispatch-local-worker", daemon=True)
        if autostart:
            self._thread.start()

    # -- 生命周期 ----------------------------------------------------------
    def stop(self, wait: float = 3.0):
        self._stop.set()
        thread = self._thread
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=wait)

    def snapshot(self) -> dict:
        with self.lock:
            return {"finished": self.finished, "failed": self.failed,
                    "current": self.current, "error": self.error}

    # -- 闸门 --------------------------------------------------------------
    def enabled(self) -> bool:
        """`dispatch.master_worker` 默认开（显式 false 才关）；连接关着时自然闲置。"""
        try:
            if self.manager.config.dispatch_settings().get("master_worker") is False:
                return False
        except Exception:                      # noqa: BLE001 - 配置读不出按关处理
            return False
        handoff = getattr(self.manager, "handoff", None)
        return bool(handoff is not None and getattr(handoff, "link", "") == "on"
                    and getattr(handoff, "hub", None) is not None)

    def _queue_idle(self) -> bool:
        """本机生成队列空闲才认领：不与用户自己的交互任务抢同一个引擎。"""
        manager = self.manager
        stopping = getattr(manager, "stopping", None)
        if stopping is not None and stopping.is_set():
            return False
        if getattr(manager, "editing_busy", False):
            return False
        return not manager.active

    def _voices(self):
        """本机自己的音色 id；认领时按它过滤，本机没有的音色不碰。"""
        try:
            return sorted({str(item["id"]) for item in self.manager.config.voices()
                           if item.get("id") and not item.get("is_template")})
        except Exception:                      # noqa: BLE001 - 配置读不出交白卷
            return None

    # -- 主循环 ------------------------------------------------------------
    def _loop(self):
        while not self._stop.is_set():
            try:
                self._report_metrics()
                if not self._tick():
                    self._stop.wait(self.IDLE_POLL)
            except Exception as exc:           # noqa: BLE001 - 工人线程不能死
                with self.lock:
                    self.error = str(exc)
                self._stop.wait(5.0)

    def _report_metrics(self):
        """把本机指标挂到设备卡的「本机」行；闸门不过时也要更新，否则永远旧数据。"""
        if not self.enabled():
            return
        hub = self.manager.handoff.hub
        hub.set_peer_metrics("master-local", self.metrics.snapshot())
        # 本机那行的「每批 N 条」：与从机同一套下发，落到主电脑自己的批量后端。
        limit = hub.peer_limit("master-local")
        if limit.get("batch"):
            self.runtime.set_batch_limit(int(limit["batch"]))

    def _tick(self) -> bool:
        """一轮：过闸门、认领、算完交回。返回是否真的干了活（False=空转）。"""
        if self._stop.is_set() or not self.enabled() or not self._queue_idle():
            return False
        hub = self.manager.handoff.hub
        task = hub.claim("master-local", "本机", self._voices())
        if not task:
            return False
        self._run_task(hub, task)
        return True

    # -- 一单 --------------------------------------------------------------
    def _run_task(self, hub, task) -> None:
        ident = str(task["id"])
        items = task.get("items") or []
        with self.lock:
            self.current = ident
        hub.report("master-local", ident, p.RUNNING, 0, len(items))
        try:
            job = self.runtime.submit(task.get("title") or "本机任务", task.get("voice"),
                                      task.get("overrides"), [item["text"] for item in items])
        except Exception as exc:               # noqa: BLE001 - 提交失败按失败报，回池子重排
            self._fail(hub, ident, str(exc) or exc.__class__.__name__)
            return

        started = self.clock()
        progress: dict = {}
        last_renew = 0.0
        while not self._stop.is_set():
            progress = self.runtime.progress(job) or {}
            now = self.clock()
            if now - last_renew >= self.RENEW_EVERY:
                last_renew = now
                hub.report("master-local", ident, p.RUNNING,
                           int(progress.get("completed") or 0), len(items))
            if progress.get("status") in ("done", "failed", "cancelled"):
                break
            if now - started > self.TASK_CAP:
                self.runtime.cancel(job)
                self._fail(hub, ident, "本机生成超时，已中止")
                return
            self._stop.wait(0.5)
        if self._stop.is_set():
            # 关停不等这单算完：不再续租，租约到期任务自己回池子。
            return

        segments = progress.get("segments") or []
        if not segments:
            self._fail(hub, ident, "本机这一单没有生成出音频")
            return
        wanted = task.get("items") or []
        if len(segments) != len(wanted):
            self._fail(hub, ident, f"生成了 {len(segments)} 段，任务要的是 {len(wanted)} 段")
            return
        delivered, broken = 0, []
        for position, item in enumerate(segments):
            if item.get("status") != "done":
                broken.append(item)
                continue
            path = Path(str(item.get("audio") or ""))
            if not path.is_file():
                broken.append(item)
                continue
            data = path.read_bytes()
            # 交回用任务里的 idx，不是本机生成的 idx：主端按它找原片段。
            try:
                hub.accept_result("master-local", ident, int(wanted[position]["idx"]),
                                  data, hashlib.sha256(data).hexdigest(),
                                  wait_adoption=False)
            except (ValueError, LookupError, PermissionError) as exc:
                self._fail(hub, ident, f"回传被拒：{exc}")
                return
            delivered += 1
        if broken:
            reason = ""
            if isinstance(broken[0].get("error"), dict):
                reason = broken[0]["error"].get("message") or ""
            # 好的段已经交回主端账本，再按失败报：缺的段回池子重排，已收的
            # 条目不重算（v3 commit 与 adopter 都按回执认）。
            hub.report("master-local", ident, p.FAILED, delivered, len(wanted),
                       reason or f"{len(broken)} 段没有生成出音频")
            return
        hub.report("master-local", ident, p.DONE, delivered, len(wanted))
        with self.lock:
            self.finished += 1
            self.current = ""

    def _fail(self, hub, ident: str, message: str):
        hub.report("master-local", ident, p.FAILED, error=message)
        with self.lock:
            self.failed += 1
            self.current = ""
            self.error = message


__all__ = ["LocalWorker"]
