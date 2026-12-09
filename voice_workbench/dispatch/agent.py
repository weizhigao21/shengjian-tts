"""从机代理：连主电脑、领任务、在本机跑、把 wav 传回去。

它只做四件事，顺序固定：领活 → `submit`（本机队列）→ 轮询 → 回传。
之所以不让它碰推理，是因为「谁在算」与「谁在调度」必须分开：代理线程跑在
服务进程里，模型加载在批量 worker 子进程里，两者用 `Manager` 现有的队列衔接，
这样从机的 GPU 调度、显存保护、缓存命中全部沿用已经调好的那一套。

## 两套协议

开机先 `enroll` 谈版本：

- 主端认 v3 → `poll` / `start` / `item` / `commit`。每条消息带 epoch，
  单条失败不会拖垮整批，断网后重连只补没传的那几条。
- 主端只认 v2（或根本没有 `/enroll` 这条路由）→ 退回 `claim` / `report` / `result`。
  这一支原样保留，升级窗口里两台机器用不同版本也能继续干活。

网络层只用标准库。这个包会被从机的引导脚本以外的方式复用（比如以后放进
无界面服务器），不能因为多一个 `httpx` 就在那边起不来。
"""
from __future__ import annotations

import hashlib
import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

from . import protocol as p

TERMINAL = ("done", "failed", "cancelled")
# 单条上传的重试次数。1.5 MB 的东西在局域网上传三遍仍然失败，通常是主端
# 那边真出问题了（磁盘满、进程重启），继续重试只会拖住整个批次。
UPLOAD_RETRIES = 3


def configured_runs(runtime) -> int:
    """从本机 `dispatch.max_runs_per_peer` 读并行批数；读不到就按 1。"""
    try:
        value = runtime.manager.config.dispatch_settings()
        count = int(value.get("max_runs_per_peer") or 1)
    except Exception:                    # noqa: BLE001 - 配置缺失不该让代理起不来
        count = 1
    return max(1, min(p.MAX_RUNS_PER_PEER, count))


class AgentError(RuntimeError):
    def __init__(self, message, code=""):
        super().__init__(message)
        self.code = code


class Agent:
    """一台从机的全部调度状态。线程只有一个，UI 通过 `snapshot()` 只读。"""

    def __init__(self, runtime, clock=time.time, interval: float = 2.0, timeout: float = 10.0,
                 max_runs=None, slot: int = 0, advertise_runs=None, metric_owner=True):
        self.runtime = runtime
        self.clock = clock
        self.interval = float(interval)
        self.timeout = float(timeout)
        self.max_runs = (configured_runs(runtime) if max_runs is None
                         else max(1, min(p.MAX_RUNS_PER_PEER, int(max_runs))))
        self.slot = max(0, int(slot))
        # 槽 0 的子代理把「这台机器总共能跑几批」报给主端；每个子代理自己仍只
        # 跑一批。这样主端按总并行数放行，而每个槽又不会重复领活。
        self.advertise_runs = max(1, int(advertise_runs or self.max_runs))
        self.metric_owner = bool(metric_owner)
        self.lock = threading.RLock()
        self.state = p.OFF
        self.master = ""
        self.task: dict | None = None
        self.done = 0
        self.received = 0
        self.finished = 0
        # 交回了、但主电脑没有装回作品的段数。和 error 分开：这不是本机失败，
        # 界面上要说清「主电脑没采用」，否则用户会去作品里找一段根本不存在的音频。
        self.skipped = 0
        self.error = ""
        # 主端说「池子里有活，但你缺那个音色」时的那句话。它和 error 分开：
        # 这不是故障，是缺少前置条件——界面该显示「去交接」，而不是红字报错。
        self.hint = ""
        self.declared: list[str] | None = None
        self.events: deque = deque(maxlen=32)
        # v3：谈成的协议版本、长期身份、当前批次与凭据。
        self.protocol = 0
        self.token = ""
        self.run = ""
        # 资源采样：每次 poll 把 CPU/GPU/内存捎给主端——主端的设备卡要显示
        # 每台从机的实时状态，而 poll 本来就 2 秒一次，不用单独的通道。
        from .metrics import MetricsSampler
        self.metrics = MetricsSampler(clock=clock, autostart=False)
        self.epoch = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._children: list[Agent] = []
        self._base = ""
        self._code = ""
        self._name = ""
        self._ssl = None
        self._resume_checked = False

    # -- 生命周期 ----------------------------------------------------------
    def start(self, host: str, port: int, code: str, name: str = "", token: str | None = None):
        host, code = str(host or "").strip(), str(code or "").strip()
        if not host or not port:
            raise AgentError("要填主电脑的地址和端口，例如 192.168.1.5:9000", "DISPATCH_BAD_REQUEST")
        if self.max_runs > 1 and self.slot == 0:
            return self._start_pool(host, port, code, name, token)
        self.stop()
        scheme = "http"
        if "://" in host:
            scheme, host = host.split("://", 1)
            scheme = "https" if scheme.lower() == "https" else "http"
        with self.lock:
            self._base = f"{scheme}://{host}:{int(port)}"
            self._code = code
            self._name = str(name or "")
            self.master = f"{host}:{int(port)}"
            self._ssl = self._tls_context() if scheme == "https" else None
            self.state = p.CONNECTING
            self.error = ""
            self.hint = ""
            self.task = None
            self.done = 0
            self.protocol = 0
            self.run = ""
            self.epoch = 0
            self.token = str(token) if token is not None else self._load_identity()
            self._resume_checked = False
            self._stop = threading.Event()
        self.metrics.start()
        self._thread = threading.Thread(target=self._run, name=f"dispatch-agent-{self.slot}",
                                        daemon=True)
        self._thread.start()
        return self.snapshot()

    def _start_pool(self, host, port, code, name, token=None):
        """一 peer 多单：本机开 N 个子代理，各占一个 slot。

        每个子代理仍是原来的单批循环——领活、执行、上传、commit 都不变；主端
        按 `(slave, slot)` 只给每个槽一批，并按 `max_runs` 限制总数。这样不必把
        一个 Agent 的状态机改成并发版，也保留了每个槽各自的断点文件。
        """
        self.stop()
        scheme = "http"
        raw_host = str(host or "").strip()
        if "://" in raw_host:
            scheme, raw_host = raw_host.split("://", 1)
            scheme = "https" if scheme.lower() == "https" else "http"
        with self.lock:
            self._base = f"{scheme}://{raw_host}:{int(port)}"
            self._code = str(code or "")
            self._name = str(name or "")
            self.master = f"{raw_host}:{int(port)}"
            self._ssl = self._tls_context() if scheme == "https" else None
            self.state = p.CONNECTING
            self.error = ""
            self.hint = ""
            self.token = str(token) if token is not None else self._load_identity()
            self._stop = threading.Event()
        children = []
        shared = self.token
        for index in range(self.max_runs):
            child = Agent(self.runtime, clock=self.clock, interval=self.interval,
                          timeout=self.timeout, max_runs=1, slot=index,
                          advertise_runs=self.max_runs, metric_owner=index == 0)
            child.start(raw_host, int(port), str(code or ""), str(name or ""),
                        token=shared or None)
            children.append(child)
            if index == 0:
                deadline = time.time() + 5.0
                while time.time() < deadline and not child.token:
                    if child.state in (p.AGENT_ERROR, p.OFF):
                        break
                    time.sleep(0.05)
                if child.token:
                    shared = child.token
                    with self.lock:
                        self.token = child.token
        with self.lock:
            self._children = children
            self.state = self._pool_state([item.snapshot() for item in children])
        return self.snapshot()

    def stop(self, wait: float = 3.0):
        children = list(self._children)
        if children:
            for child in children:
                try:
                    child.stop(wait)
                except Exception:              # noqa: BLE001 - 停一个槽不能留下别的
                    pass
            with self.lock:
                self._children = []
        thread = self._thread
        self._stop.set()
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=wait)
        self._thread = None
        # 停轮询不等于停推理：已经提交到本机 Manager 的 job 还在 GPU 上。
        # 先读断点里的 job（线程退出时不会清它），再走 Manager.cancel，
        # 让「停止从机」和主端收回任务一样真的把当前批 interrupt 掉。
        state = self._load_state()
        job = str(state.get("job") or "")
        if job:
            self._cancel_local(job)
            self._clear_state()
        try:
            self.metrics.stop()
        except Exception:                  # noqa: BLE001
            pass
        with self.lock:
            if self._children:
                pass
            if self.state != p.OFF and not children:
                self._note("已停止等待主电脑")
            self.state = p.OFF
            self.task = None
            self.done = 0
            self.hint = ""
            self.run = ""
            self.epoch = 0

    def _note(self, text: str, level: str = "info"):
        self.events.append({"at": int(self.clock()), "level": level, "text": str(text)})

    def snapshot(self) -> dict:
        children = list(self._children)
        if children:
            return self._pool_snapshot(children)
        with self.lock:
            task = self.task
            return {"enabled": self.state != p.OFF, "state": self.state, "master": self.master,
                    "protocol": self.protocol,
                    "slot": self.slot, "max_runs": self.advertise_runs,
                    "run": ({"id": self.run, "epoch": self.epoch} if self.run else None),
                    "runs": ([{"id": self.run, "epoch": self.epoch}] if self.run else []),
                    "task": ({"id": task["id"], "title": task["title"], "total": task["total"],
                              "done": self.done} if task else None),
                    "tasks": ([{"id": task["id"], "title": task["title"], "total": task["total"],
                                "done": self.done}] if task else []),
                    "received": self.received, "finished": self.finished,
                    "skipped": self.skipped,
                    "voices": list(self.declared or []),
                    "hint": self.hint,
                    "error": self.error, "events": list(self.events)[-6:]}

    @staticmethod
    def _pool_state(states) -> str:
        if any(item.get("state") == p.AGENT_RUNNING for item in states):
            return p.AGENT_RUNNING
        if any(item.get("state") == p.AGENT_ERROR for item in states):
            return p.AGENT_ERROR
        if any(item.get("state") == p.CONNECTING for item in states):
            return p.CONNECTING
        if any(item.get("state") == p.WAITING for item in states):
            return p.WAITING
        return p.OFF

    def _pool_snapshot(self, children) -> dict:
        states = [child.snapshot() for child in children]
        active = [item for item in states if item.get("run")]
        events = []
        for item in states:
            events.extend(item.get("events") or [])
        events.sort(key=lambda entry: int(entry.get("at") or 0))
        return {
            "enabled": any(item.get("enabled") for item in states),
            "state": self._pool_state(states),
            "master": next((item.get("master") for item in states if item.get("master")), ""),
            "protocol": max((int(item.get("protocol") or 0) for item in states), default=0),
            "slot": 0, "max_runs": self.max_runs, "slots": len(children),
            "run": active[0]["run"] if active else None,
            "runs": [item["run"] for item in active],
            "task": active[0]["task"] if active else None,
            "tasks": [item["task"] for item in active if item.get("task")],
            "received": sum(int(item.get("received") or 0) for item in states),
            "finished": sum(int(item.get("finished") or 0) for item in states),
            "skipped": sum(int(item.get("skipped") or 0) for item in states),
            "voices": next((item.get("voices") for item in states if item.get("voices")), []),
            "hint": next((item.get("hint") for item in states if item.get("hint")), ""),
            "error": next((item.get("error") for item in states if item.get("error")), ""),
            "events": events[-12:],
        }

    # -- 主循环 ------------------------------------------------------------
    def _run(self):
        """先谈版本，再按版本进各自的循环。

        握手失败分两种：网络没起来（值得重试）与码/版本不对（重试没用）。
        把这两种混在一起，就会出现「主电脑还没开连接，从机却在疯狂重连」。
        """
        backoff = 1.0
        while not self._stop.is_set():
            try:
                protocol = self._handshake()
                backoff = 1.0
                break
            except AgentError as exc:
                self._fail(str(exc), exc.code)
                return
            except urllib.error.HTTPError as exc:
                code, message = self._problem(exc)
                if code in ("DISPATCH_BAD_CODE", "DISPATCH_NOT_READY", "DISPATCH_REVOKED"):
                    self._fail(message or "主电脑没有接受这台电脑", code)
                    self._sleep(5.0)
                else:
                    self._fail(message or f"HTTP {exc.code}", code)
                    self._sleep(backoff)
                    backoff = min(30.0, backoff * 2)
            except (urllib.error.URLError, OSError) as exc:
                self._fail(f"连不上主电脑（{self.master}）。两台要连同一个路由器；"
                           "那台电脑要打开「主仆模式 → 主电脑」并点「开启连接」。")
                self._note(f"连接失败：{exc}", "warn")
                self._sleep(backoff)
                backoff = min(30.0, backoff * 2)
            except Exception as exc:      # noqa: BLE001 - 代理线程死掉比报错更糟
                self._fail(str(exc))
                self._sleep(backoff)
                backoff = min(30.0, backoff * 2)
        else:
            return
        with self.lock:
            self.protocol = protocol
            self.state = p.WAITING
        # 外层再包一圈：如果 v3 循环因为「主端把协议降回 2」而返回，
        # 这里重新走一次分支，而不是让一台已经连上的从机停在原地。
        while not self._stop.is_set():
            if self.protocol >= p.PROTOCOL:
                self._loop_v3()
            else:
                self._loop_v2()
            if self._stop.is_set():
                break
            self._sleep(0.5)

    def _sleep(self, seconds: float):
        self._stop.wait(max(0.05, float(seconds)))

    def _fail(self, message: str, code: str = ""):
        with self.lock:
            self.state = p.AGENT_ERROR
            self.error = str(message)
        self._note(str(message), "error")

    # -- 握手 --------------------------------------------------------------
    def _handshake(self) -> int:
        """登记并谈版本。返回 3 或 2。

        老主端没有 `/dispatch/enroll`，会回 404；它也可能回 409
        `DISPATCH_VERSION`（只认到 2）。这两种都算「谈成 2」，让这条链路在
        升级窗口里继续跑，而不是整台从机停摆。
        """
        payload = {"slave": self._slave_id(), "name": self._name,
                   "protocol_min": p.PROTOCOL_MIN, "protocol_max": p.PROTOCOL,
                   "token": self.token, "program_version": self._version()}
        try:
            answer = self._post("/dispatch/enroll", payload)
        except urllib.error.HTTPError as exc:
            code, message = self._problem(exc)
            if exc.code == 404:
                return p.LEGACY_PROTOCOL
            if code == "DISPATCH_VERSION":
                # 主端只认到 2（或把 dispatch.protocol 调回去了）。退回旧通道，
                # 而不是停摆——升级窗口里两台机器的版本本来就可以不同。
                self._note("主电脑只认旧版协议，按 v2 继续", "warn")
                return p.LEGACY_PROTOCOL
            raise
        token = str((answer or {}).get("token") or "")
        version = int((answer or {}).get("protocol") or p.LEGACY_PROTOCOL)
        with self.lock:
            if token:
                self.token = token
        self._save_identity()
        if version >= p.PROTOCOL:
            self._note(f"已登记，协议 {version}")
        else:
            self._note(f"主电脑按协议 {version} 接待，继续用旧通道", "warn")
        return version

    # -- v2 ----------------------------------------------------------------
    def _loop_v2(self):
        backoff = 1.0
        while not self._stop.is_set():
            try:
                task = self._claim()
                backoff = 1.0
                if task is None:
                    with self.lock:
                        self.state = p.WAITING
                    self._sleep(self.interval)
                    continue
                self._run_task(task)
            except urllib.error.HTTPError as exc:
                code, message = self._problem(exc)
                if code in ("DISPATCH_BAD_CODE", "DISPATCH_NOT_READY"):
                    # 这两条靠重试解决不了：码错了要人改，没开始分发要人点。
                    self._fail(message or "主电脑没有接受这台电脑", code)
                    self._sleep(5.0)
                else:
                    self._fail(message or f"HTTP {exc.code}", code)
                    self._sleep(backoff)
                    backoff = min(30.0, backoff * 2)
            except (urllib.error.URLError, OSError) as exc:
                # 界面上只写「人能动手的那件事」，原始异常留在事件里给排查用。
                self._fail(f"连不上主电脑（{self.master}）。两台要连同一个路由器；"
                           "那台电脑要打开「主仆模式 → 主电脑」并点「开启连接」。")
                self._note(f"连接失败：{exc}", "warn")
                self._sleep(backoff)
                backoff = min(30.0, backoff * 2)
            except Exception as exc:      # noqa: BLE001 - 代理线程死掉比报错更糟
                self._fail(str(exc))
                self._sleep(backoff)
                backoff = min(30.0, backoff * 2)

    def _claim(self) -> dict | None:
        """认领一次。带上本机能做的音色清单——主端据此挑活。

        `voices=None` 表示「不知道」（读不到配置，或运行时没有这个方法）。
        主端把 None 当成旧版从机，照老规矩随便派；宁可让它撞一次
        `VOICE_NOT_FOUND`，也不要因为一次配置读取失败就一台活都派不出去。
        """
        voices = self._voices()
        payload = {"slave": self._slave_id(), "name": self._name,
                   "protocol": p.LEGACY_PROTOCOL}
        if voices is not None:
            payload["voices"] = list(voices)
        answer = self._post("/dispatch/claim", payload)
        task = answer.get("task")
        if not task:
            hint = str(answer.get("hint") or "")
            with self.lock:
                self.declared = voices
                self.hint = hint
                if hint:
                    # 缺音色不是故障：别让上一轮的红色错误盖住这条该做的事。
                    self.error = ""
            if hint and hint not in [item.get("text") for item in self.events]:
                self._note(hint, "warn")
            return None
        with self.lock:
            self.task = task
            self.done = 0
            self.received += 1
            self.declared = voices
            self.hint = ""
            self.state = p.AGENT_RUNNING
        self._note(f"领到任务 {task['id']}：{task['total']} 段")
        return task

    def _report(self, task: dict, state: str, done: int = 0, total: int = 0, error: str = ""):
        try:
            self._post("/dispatch/report", {"slave": self._slave_id(), "task": task["id"],
                                            "state": state, "done": int(done),
                                            "total": int(total or task["total"]),
                                            "error": str(error or "")})
        except (urllib.error.URLError, OSError, ValueError):
            # 上报丢了不影响正确性：主端的租约会到期，任务会回到池子。
            pass

    def _run_task(self, task: dict):
        texts = [item["text"] for item in task["items"]]
        try:
            job = self.runtime.submit(task["title"], task["voice"], task.get("overrides"), texts)
        except Exception as exc:      # noqa: BLE001 - 任何提交失败都要回报，不能静默
            message = self._submit_error(exc, task.get("voice"))
            self._report(task, p.FAILED, error=message)
            self._finish(message)
            return
        last = 0.0
        progress: dict = {}
        while not self._stop.is_set():
            progress = self.runtime.progress(job) or {}
            with self.lock:
                self.done = int(progress.get("completed") or 0)
            if self.clock() - last >= 2.0:
                last = self.clock()
                self._report(task, p.RUNNING, done=self.done,
                             total=progress.get("total") or task["total"])
            if progress.get("status") in TERMINAL:
                break
            self._sleep(0.5)
        if self._stop.is_set():
            return
        segments = progress.get("segments") or []
        failed = [item for item in segments if item.get("status") in ("failed", "cancelled")]
        if not segments or failed:
            message = self._segment_error(failed)
            self._report(task, p.FAILED, error=message)
            self._finish(message)
            return
        wanted = task.get("items") or []
        if len(segments) != len(wanted):
            # 主端靠 idx 找回片段，段数对不上就没法一一对应。猜着写回比不交更糟：
            # 宁可让主端判失败重派，也不要让某一段的音频落到别的行上。
            message = f"这台电脑生成了 {len(segments)} 段，任务要的是 {len(wanted)} 段"
            self._report(task, p.FAILED, error=message)
            self._finish(message)
            return
        for position, item in enumerate(segments):
            path = Path(str(item.get("audio") or ""))
            if not path.is_file():
                self._report(task, p.FAILED, error="生成完成的音频不在这台电脑上")
                self._finish("生成完成的音频不在这台电脑上")
                return
            index = int(wanted[position]["idx"])
            data = path.read_bytes()
            try:
                answer = self._post(f"/dispatch/result/{task['id']}/{index}", data,
                                    headers={p.DIGEST_HEADER: hashlib.sha256(data).hexdigest(),
                                             p.SLAVE_HEADER: self._slave_id()})
            except (urllib.error.URLError, OSError) as exc:
                self._finish(f"回传失败：{exc}")
                return
            if isinstance(answer, dict) and answer.get("adopted") is False:
                # 交回了但没进作品：原因（本地正在生成 / 已有音频）要当场说出来，
                # 否则用户只看得到「已交回」，却在作品里找不到这一段。
                with self.lock:
                    self.skipped += 1
                self._note(f"第 {index} 段交回了，主电脑没有采用："
                           f"{answer.get('reason') or '未知原因'}", "warn")
        self._report(task, p.DONE, done=len(segments), total=len(segments))
        with self.lock:
            self.finished += 1
            self.task = None
            self.done = 0
            # 只有真的交回一单才清掉上一条错误：否则一次偶发失败会被后一次
            # 认领悄悄覆盖，界面上就只剩「在等活」，而用户永远看不到失败原因。
            self.error = ""
        self._note(f"任务 {task['id']} 已交回主电脑")

    # -- v3 ----------------------------------------------------------------
    def _loop_v3(self):
        backoff = 1.0
        while not self._stop.is_set():
            try:
                if not self._resume_checked:
                    self._resume_checked = self._resume_once()
                answer = self._poll()
                backoff = 1.0
                run = answer.get("run")
                hint = str(answer.get("hint") or "")
                with self.lock:
                    self.hint = hint
                    if not run:
                        self.state = p.WAITING
                if hint and hint not in [item.get("text") for item in self.events]:
                    self._note(hint, "warn")
                if not run:
                    self._sleep(self.interval)
                    continue
                self._run_task_v3(run)
            except urllib.error.HTTPError as exc:
                code, message = self._problem(exc)
                if code == "DISPATCH_BAD_TOKEN":
                    # 主端重启过：token 存在内存里，重启就没了。用配对码重新登记
                    # 一次即可，别在这里每 5 秒撞一次 401 直到有人发现。
                    self._renew_identity()
                    if self.protocol < p.PROTOCOL:
                        return          # 主端把协议降回 2：交给外层改走 v2
                    continue
                if code in ("DISPATCH_BAD_CODE", "DISPATCH_REVOKED"):
                    self._fail(message or "主电脑没有接受这台电脑", code)
                    self._sleep(5.0)
                elif code == "DISPATCH_VERSION":
                    # 主电脑把 dispatch.protocol 调回 2 了。不要在 v3 上反复
                    # 撞 409，退回外层重新走 v2。
                    with self.lock:
                        self.protocol = p.LEGACY_PROTOCOL
                    self._note("主电脑已切回旧版协议，下一轮按 v2 继续", "warn")
                    return
                else:
                    self._fail(message or f"HTTP {exc.code}", code)
                    self._sleep(backoff)
                    backoff = min(30.0, backoff * 2)
            except (urllib.error.URLError, OSError) as exc:
                self._fail(f"连不上主电脑（{self.master}）。两台要连同一个路由器；"
                           "那台电脑要打开「主仆模式 → 主电脑」并点「开启连接」。")
                self._note(f"连接失败：{exc}", "warn")
                self._sleep(backoff)
                backoff = min(30.0, backoff * 2)
            except Exception as exc:      # noqa: BLE001
                self._fail(str(exc))
                self._sleep(backoff)
                backoff = min(30.0, backoff * 2)

    def _poll(self, run: str = "", epoch=0, progress=None, phase: str = "") -> dict:
        """一次请求干三件事：报存活、领新活、给当前这一批续租。"""
        voices = self._voices()
        payload = {"slave": self._slave_id(), "name": self._name,
                   "protocol": p.PROTOCOL, "slot": self.slot,
                   "max_runs": self.advertise_runs}
        if voices is not None:
            payload["voices"] = list(voices)
        if run:
            payload.update({"run": run, "epoch": int(epoch)})
        if progress is not None:
            payload["progress"] = int(progress)
        if phase:
            payload["phase"] = str(phase)
        try:
            payload["loaded"] = bool(self.runtime.warm())
        except Exception:                  # noqa: BLE001 - 冷热标记丢了不影响认领
            pass
        if self.metric_owner:
            try:
                payload["metrics"] = self.metrics.snapshot()
            except Exception:              # noqa: BLE001 - 指标丢了不该影响认领
                pass
        answer = self._post("/dispatch/poll", payload) or {}
        self.declared = voices
        # 主端在设备卡上设的「每批 N 条」：随 poll 下发，落到本机批量后端。
        # 失败不打断认领——这是调优，不是前提。
        limit = answer.get("limit")
        if isinstance(limit, dict) and limit.get("batch"):
            try:
                self.runtime.set_batch_limit(int(limit["batch"]))
            except Exception as exc:       # noqa: BLE001
                self._note(f"批量条数下发未能应用：{exc}", "warn")
        return answer

    def _start(self, run: dict):
        self._post(f"/dispatch/run/{run['id']}/start", {"epoch": int(run["epoch"])})

    def _upload(self, run: dict, item: dict, data: bytes):
        headers = {p.EPOCH_HEADER: str(int(run["epoch"])),
                   p.DIGEST_HEADER: hashlib.sha256(data).hexdigest()}
        spec = str(item.get("spec") or "")
        if spec:
            headers[p.SPEC_HEADER] = spec
        return self._post(
            f"/dispatch/run/{run['id']}/item/{urllib.parse.quote(str(item['id']), safe='')}",
            data, headers=headers)

    def _commit(self, run: dict, items, outcome: str = "ok", error: str = ""):
        """`items` 可以是 id 字符串，也可以是带 `seconds`/`backend` 的字典。

        带上它们，主端的账本才能回答「这批到底用了哪个后端、一条几秒」——
        这两个数字不随回执上传的话，性能问题只能去从机日志里翻。
        """
        entries = [item if isinstance(item, dict) else {"id": str(item)} for item in items]
        return self._post(f"/dispatch/run/{run['id']}/commit",
                          {"epoch": int(run["epoch"]),
                           "items": entries,
                           "outcome": outcome, "error": str(error or "")})

    def _abort(self, run: dict, reason: str):
        try:
            self._post(f"/dispatch/run/{run['id']}/abort",
                       {"epoch": int(run["epoch"]), "reason": str(reason or "")})
        except (urllib.error.URLError, OSError, ValueError):
            # 放弃这件事本身不该再抛错：租约到期后主端自己会收回去。
            pass

    def _run_task_v3(self, run: dict, resume_job: str = ""):
        items = run.get("items") or []
        texts = [item["text"] for item in items]
        run_id, epoch = str(run["id"]), int(run["epoch"])
        with self.lock:
            self.run, self.epoch = run_id, epoch
            self.task = {"id": run_id, "title": run.get("title") or "",
                         "total": len(items), "done": 0}
            self.done = 0
            self.received += 1
            self.hint = ""
            self.state = p.AGENT_RUNNING
        self._note(f"领到任务 {run_id}：{len(items)} 段（第 {epoch} 批）")
        job = ""
        progress: dict = {}
        if resume_job:
            try:
                progress = self.runtime.progress(resume_job) or {}
            except Exception:              # noqa: BLE001 - 本地任务没了就重算
                progress = {}
            if progress and (progress.get("status") not in TERMINAL
                             or progress.get("segments")):
                job = resume_job
                self._note(f"从上次中断处继续任务 {run_id}（本地任务 {resume_job}）", "warn")
        if not job:
            try:
                self._start(run)
                job = self.runtime.submit(run.get("title") or "", run.get("voice"),
                                          run.get("overrides"), texts)
            except Exception as exc:      # noqa: BLE001 - 任何提交失败都要回报，不能静默
                message = self._submit_error(exc, run.get("voice"))
                self._abort(run, message)
                self._finish(message)
                return
        self._write_state(run, job, items)
        last = 0.0
        lost = False
        stop_reason = ""
        while not self._stop.is_set():
            progress = self.runtime.progress(job) or {}
            with self.lock:
                self.done = int(progress.get("completed") or 0)
            if self.clock() - last >= 2.0:
                last = self.clock()
                answer = self._poll(run=run_id, epoch=epoch, progress=self.done,
                                    phase=str(progress.get("phase") or ""))
                stopped = next((item for item in (answer.get("commands") or [])
                                if str(item.get("action") or "") in ("cancel", "pause")), None)
                if stopped is not None:
                    # 命令通道先于 lost 到达：主端已经暂停/取消了，但本地批
                    # 还在 GPU 上。不能只等下一轮租约，直接停。
                    lost = True
                    stop_reason = str(stopped.get("reason") or
                                      ("主电脑暂停了任务池" if stopped.get("action") == "pause"
                                       else "主电脑取消了这一批"))
                    break
                fresh = answer.get("run") or {}
                # 不只看「有没有 run」：主端可能顺手把下一批塞回来。旧批还在
                # 算，拿新批只会两边都以为自己在干活。
                if (answer.get("lost") or not fresh
                        or str(fresh.get("id") or "") != run_id
                        or int(fresh.get("epoch") or 0) != epoch):
                    lost = True
                    break
            if progress.get("status") in TERMINAL:
                break
            self._sleep(0.5)
        if self._stop.is_set():
            return
        if lost:
            self._cancel_local(job)
            self._finish(stop_reason or "主电脑已经收回了这一批，本地已停止生成")
            return
        segments = progress.get("segments") or []
        if len(segments) != len(items):
            # 主端靠位置找回那一条；段数对不上就没法一一对应。猜着写回比不交更糟。
            message = ("这台电脑没能生成这一段" if not segments else
                       f"这台电脑生成了 {len(segments)} 段，任务要的是 {len(items)} 段")
            self._commit(run, [], "failed", message)
            self._finish(message)
            return
        failed = [position for position, segment in enumerate(segments)
                  if segment.get("status") in ("failed", "cancelled")]
        uploaded, missing = [], []
        sending = []
        for position, segment in enumerate(segments):
            item = items[position]
            if position in failed:
                missing.append(item["id"])
                continue
            path = Path(str(segment.get("audio") or ""))
            if not path.is_file():
                missing.append(item["id"])
                continue
            entry = {"id": item["id"]}
            seconds = segment.get("seconds")
            if seconds is not None:
                entry["seconds"] = round(float(seconds), 3)
            backend = str((segment.get("inference") or {}).get("backend") or "")
            if backend:
                entry["backend"] = backend
            sending.append((position, item, path, entry))
        if sending:
            # 上传并发：以前 8 条串行上传要 1–3 秒，这段时间引擎空转、主端也
            # 收不到任何东西。4 路并发把它压到一拍以内；重传本身是幂等的
            # （主端按 (run, item, sha256) 去重），并发安全。
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="dispatch-upload") as pool:
                results = list(pool.map(lambda job: self._send_item(run, job[1], job[2]), sending))
            for (position, item, path, entry), ok in zip(sending, results):
                if ok:
                    uploaded.append(entry)
                else:
                    missing.append(item["id"])
        if failed and not uploaded:
            # 一条都没成：按失败报，带上第一条失败的原因。
            message = self._segment_error([segments[position] for position in failed])
            self._commit(run, [], "failed", message)
            self._finish(message)
            return
        outcome = "ok" if not missing else "partial"
        # 一批多条、其中一条没生成：好的那几条照常交回，只让失败的那条回去重排。
        # 以前这里是整批按失败报——批只有 1 条时看不出问题，一批 4 条就是白白重算 3 条。
        note = ""
        if failed:
            note = self._segment_error([segments[position] for position in failed])
        elif missing:
            note = f"{len(missing)} 条没有交回"
        try:
            answer = self._commit(run, uploaded, outcome, note)
        except urllib.error.HTTPError as exc:
            code, message = self._problem(exc)
            if code == "DISPATCH_STALE_EPOCH":
                self._finish("这一批已经被主电脑重新派过，本地结果作废")
                return
            self._finish(message or f"收尾失败：HTTP {exc.code}")
            return
        with self.lock:
            self.task = None
            self.run = ""
            self.epoch = 0
            self.done = 0
            self.state = p.WAITING
            if outcome == "ok":
                self.finished += 1
                self.error = ""
        self._clear_state()
        if outcome == "ok":
            self._note(f"任务 {run_id} 已交回主电脑")
        else:
            partial = (answer or {}).get("partial")
            self._note(f"任务 {run_id} 只交回 {len(uploaded)} / {len(items)} 段"
                       + ("，其余已放回队列" if partial else ""), "warn")
            # 失败原因要留在界面上：只写「已交回 3 / 4 段」，用户会以为那一段丢了。
            if note:
                with self.lock:
                    self.error = note

    def _send_item(self, run: dict, item: dict, path: Path) -> bool:
        """传一条，失败按 1/2/4 秒退避重试。

        重传是安全的：主端按 `(run, item, sha256)` 幂等，同一个摘要再来一次
        只会回 `duplicate`，不会写第二份、也不会重复回填。
        """
        data = path.read_bytes()
        delay = 1.0
        for attempt in range(UPLOAD_RETRIES):
            try:
                answer = self._upload(run, item, data)
            except urllib.error.HTTPError as exc:
                code, message = self._problem(exc)
                if code in ("DISPATCH_STALE_EPOCH", "DISPATCH_NOT_OWNER", "DISPATCH_UNKNOWN_RUN",
                            "DISPATCH_STALE_SPEC"):
                    self._note(f"第 {item['idx']} 段已经不属于这一批：{message or code}", "warn")
                    return False
                if code in ("DISPATCH_TOO_LARGE", "DISPATCH_BAD_AUDIO"):
                    self._note(f"第 {item['idx']} 段被拒收：{message or code}", "warn")
                    return False
            except (urllib.error.URLError, OSError) as exc:
                self._note(f"第 {item['idx']} 段上传失败（第 {attempt + 1} 次）：{exc}", "warn")
            else:
                # `duplicate` 表示这条之前已经交过并装回去了，不是「没被采用」；
                # 把它写成警告会让人以为作品里少了这一段。
                if (isinstance(answer, dict) and answer.get("adopted") is False
                        and not answer.get("duplicate")):
                    with self.lock:
                        self.skipped += 1
                    self._note(f"第 {item['idx']} 段交回了，主电脑没有采用："
                               f"{answer.get('reason') or '未知原因'}", "warn")
                return True
            if attempt + 1 < UPLOAD_RETRIES:
                self._sleep(delay)
                delay *= 2
        return False

    def _cancel_local(self, job: str):
        cancel = getattr(self.runtime, "cancel", None)
        if callable(cancel):
            try:
                cancel(job)
            except Exception:      # noqa: BLE001 - 停不下来也不能让代理挂掉
                pass

    def _finish(self, message: str):
        with self.lock:
            self.task = None
            self.run = ""
            self.epoch = 0
            self.done = 0
            self.state = p.WAITING
            self.error = str(message)
        self._clear_state()
        self._note(str(message), "warn")

    # -- 共用 --------------------------------------------------------------
    def _voices(self):
        try:
            return self.runtime.voices()
        except Exception:                     # noqa: BLE001 - 代理线程不能因此退出
            return None

    def _submit_error(self, exc: Exception, voice) -> str:
        message = str(exc) or exc.__class__.__name__
        if getattr(exc, "code", "") == "VOICE_NOT_FOUND":
            # 这是最常见的失败：从机还没有那个音色。换音色念出来是最坏的处理方式。
            return (f"这台电脑没有主电脑用的那个音色（{voice}）。"
                    "请在「主仆模式 → 主电脑」里做一次「交接资产」，把音色传过来。")
        return message

    @staticmethod
    def _segment_error(failed) -> str:
        if failed and isinstance(failed[0].get("error"), dict):
            return failed[0]["error"].get("message") or "这台电脑没能生成这一段"
        return "这台电脑没能生成这一段"

    def _version(self) -> str:
        try:
            from .. import __version__
            return str(__version__)
        except Exception:      # noqa: BLE001 - 只是给主端看的标签
            return ""

    def _renew_identity(self):
        """token 失效时重新登记一次（主端重启后内存里的登记就没了）。

        失败也不退出循环：下一轮 poll 会再撞一次 401，再试一次总比卡在
        「已连接 · 401」上等人来动手好——那是网络问题里最没有信息量的一种。
        """
        self._note("主电脑不认识这个身份（可能重启过），正在重新登记", "warn")
        with self.lock:
            self.token = ""
        try:
            protocol = self._handshake()
        except Exception as exc:                  # noqa: BLE001
            self._note(f"重新登记失败：{exc}", "warn")
            self._sleep(2.0)
            return
        with self.lock:
            self.protocol = protocol
        if protocol < p.PROTOCOL:
            self._note("主电脑只认旧版协议，下一轮按 v2 继续", "warn")

    # -- 身份 --------------------------------------------------------------
    def _identity_path(self) -> Path | None:
        root = getattr(getattr(self.runtime, "manager", None), "root", None)
        if not root:
            return None
        return Path(root) / "dispatch" / "agent.json"

    def _load_identity(self) -> str:
        path = self._identity_path()
        if path is None:
            return ""
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        token = str(value.get("token") or "")
        master = str(value.get("master") or "")
        # 换了主电脑就不该带着上一台的 token 去登记：那只会换来一次 401。
        if master and master != self.master:
            return ""
        return token

    def _save_identity(self):
        path = self._identity_path()
        if path is None or not self.token:
            return
        # 多槽子代理共享同一个 agent.json；直接 write_text 可能互相截断。
        # 各写各的临时文件再原子替换，读者永远只会看到完整 JSON。
        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps({"master": self.master, "token": self.token,
                                             "saved": time.time()}, ensure_ascii=False),
                                 encoding="utf-8")
            os.replace(temporary, path)
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    # -- 断点 --------------------------------------------------------------
    def _state_path(self) -> Path | None:
        root = getattr(getattr(self.runtime, "manager", None), "root", None)
        if not root:
            return None
        suffix = "" if self.slot == 0 else f"-{self.slot}"
        return Path(root) / "dispatch" / f"agent-state{suffix}.json"

    def _write_state(self, run: dict, job: str, items):
        path = self._state_path()
        if path is None or not job:
            return
        payload = {"master": self.master, "run": str(run.get("id") or ""),
                   "epoch": int(run.get("epoch") or 0), "job": str(job),
                   "slot": self.slot,
                   "title": run.get("title") or "", "voice": run.get("voice") or "",
                   "overrides": run.get("overrides"), "items": list(items or []),
                   "done": int(self.done or 0), "at": time.time()}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _load_state(self) -> dict:
        path = self._state_path()
        if path is None:
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if str(value.get("master") or "") != self.master:
            return {}
        return value if value.get("run") and value.get("job") else {}

    def _clear_state(self):
        path = self._state_path()
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _resume_once(self) -> bool:
        """启动后先问主端「上一批还算不算我的」，再决定续算还是停掉本地任务。"""
        state = self._load_state()
        if not state:
            return True
        answer = self._poll(run=str(state["run"]), epoch=int(state["epoch"]),
                            progress=int(state.get("done") or 0))
        fresh = answer.get("run") or {}
        if (answer.get("lost") or not fresh
                or str(fresh.get("id") or "") != str(state["run"])
                or int(fresh.get("epoch") or 0) != int(state["epoch"])):
            self._cancel_local(str(state.get("job") or ""))
            self._clear_state()
            self._note("上次没交完的任务已经被主电脑收回了，本地已停止生成", "warn")
            return True
        self._note(f"接着上次的批次 {state['run']} 继续交回", "warn")
        full = dict(fresh)
        local = {}
        try:
            local = self.runtime.progress(str(state.get("job") or "")) or {}
        except Exception:                  # noqa: BLE001 - 本地任务没了就只交缺的
            local = {}
        # 本地结果还在时用开始时的完整条目表对位置；本地任务已经没了，就只
        # 提交主端还没收到的条目，别把已经交过的段再算一遍。
        if local and state.get("items"):
            full["items"] = state["items"]
        self._run_task_v3(full, resume_job=str(state.get("job") or ""))
        return True

    # -- HTTP --------------------------------------------------------------
    def _slave_id(self) -> str:
        from ..handoff.identity import machine_id
        return machine_id()

    def _url(self, path: str) -> str:
        return f"{self._base}/{self._code}{path}" if self._code else f"{self._base}{path}"

    def _tls_context(self):
        """HTTPS 客户端上下文。默认用系统信任；自签证书可在从机配置里
        `handoff.tls_ca` 指定 CA，或 `handoff.tls_insecure` 显式关闭校验（只
        建议在可信局域网调试时用）。"""
        root = getattr(getattr(self.runtime, "manager", None), "root", None)
        section = {}
        if root:
            try:
                raw = json.loads((Path(root) / "config.json").read_text(encoding="utf-8"))
                value = raw.get("handoff") if isinstance(raw, dict) else None
                section = value if isinstance(value, dict) else {}
            except (OSError, ValueError):
                section = {}
        if section.get("tls_insecure") is True:
            return ssl._create_unverified_context()       # noqa: SLF001 - 用户显式选择
        cafile = str(section.get("tls_ca") or "").strip()
        try:
            return ssl.create_default_context(cafile=cafile or None)
        except (OSError, ssl.SSLError):
            return ssl.create_default_context()

    def _post(self, path: str, payload, headers: dict | None = None) -> dict:
        binary = isinstance(payload, (bytes, bytearray))
        body = bytes(payload) if binary else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        extra = {p.SLAVE_HEADER: self._slave_id()}
        if self.token:
            extra[p.TOKEN_HEADER] = "Bearer " + self.token
        request = urllib.request.Request(
            self._url(path), data=body, method="POST",
            headers={"Content-Type": "application/octet-stream" if binary else "application/json; charset=utf-8",
                     **extra, **(headers or {})})
        # 走系统代理会把 192.168.x.x 的请求送到 Clash 那边去，本机直连。
        handlers = [urllib.request.ProxyHandler({})]
        if self._ssl is not None:
            handlers.append(urllib.request.HTTPSHandler(context=self._ssl))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(request, timeout=self.timeout) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _problem(self, exc: urllib.error.HTTPError) -> tuple[str, str]:
        """一次读完错误体：同一个流读两遍，第二次拿到的是空字符串。"""
        try:
            value = json.loads(exc.read().decode("utf-8"))
            return str(value.get("error") or ""), str(value.get("message") or "")
        except (ValueError, OSError, AttributeError):
            return "", ""


__all__ = ["Agent", "AgentError"]
