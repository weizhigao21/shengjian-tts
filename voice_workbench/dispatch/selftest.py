"""一条命令把「联合批量推理」与「任务池」一起跑通：50 条文本，真出声。

为什么需要它：分发链路只有「主电脑派、从机算、回传」三件事，但任何一环退化
都不会报错，只会变慢或者悄悄退回原生引擎——界面上照样显示「已完成」。
想确认那边真的在跑批量、真的走了图加速，唯一的办法是**跑一批出来看数字**。

所以这里的 50 条全部是**不重复**的文本。重复文本会命中批量缓存，第二轮几乎
瞬完，量出来的「每条多少秒」就是个假数。编号写进文本而不是数组下标，是因为
听起来能对上：第 17 条念错了，翻语料库第 17 行就能找到。

自测走的是真路径，不是仿真：

    hub.plan → hub.claim → ManagerRuntime.submit → 本机队列/批量后端
             → 读 wav → hub.accept_result（验 sha256）→ hub.report

也就是说它同时压到了任务池的四条规则（入池幂等、认领幂等、租约、回传校验）
和批量后端的合批、图加速、缓存。唯一被替换掉的是网络：这一步用真 socket 跑
会在本机多起一个服务，收益远小于复杂度，而 HTTP 层已经有测试钉住。
"""
from __future__ import annotations

import hashlib
import shutil
import threading
import time
from pathlib import Path

from . import protocol as p
from .hub import MasterHub
from .manager_runtime import ManagerRuntime

ST_IDLE = "idle"
ST_PREPARING = "preparing"
ST_PLANNING = "planning"
ST_RUNNING = "running"
ST_DONE = "done"
ST_FAILED = "failed"
ST_BLOCKED = "blocked"
ST_STOPPED = "stopped"

# 50 条互不相同的短句，长度从 3 字到 40 字。长短混着排是故意的：批量后端按
# 「一条文本一个 token 预算」合批，全是等长句子测不出真实的分批代价。
CORPUS = (
    "夜色像一层薄薄的墨，慢慢浸进窗棂的缝隙里。",
    "他把最后一个箱子搬上车，回头看了一眼那栋老房子。",
    "海风带着咸味，从很远的地方一直吹到这座小城的街口，路灯一盏一盏亮起来。",
    "你听见了吗？",
    "有时候，沉默比任何解释都更接近真相。",
    "广播里在放一首老歌，旋律很慢，像是专门留给深夜的。",
    "她数到第三遍的时候，终于确认门锁是好的。",
    "雨停之后，柏油路面上浮着一层薄薄的反光。",
    "这台机器运转了十七年，从来没有出过差错。",
    "请把窗关上。",
    "远处的钟楼敲了十二下，声音穿过雾气，变得又软又钝。",
    "他想起小时候，夏天总是很长，长得可以浪费一整个下午。",
    "别急，我们还有时间。",
    "桌上的茶已经凉了，杯壁上凝着一圈浅浅的水痕。",
    "如果明天放晴，我们就去河边走走。",
    "数据在一行一行地往下滚，屏幕的光照在他的脸上。",
    "这条街的尽头有一家很小的书店，只在下午开门。",
    "安静。",
    "所有声音都退到很远的地方去了，只剩下呼吸。",
    "风从窗缝里挤进来，带来一点湿土的味道。",
    "第二天的报纸上，那件事只占了半个版面。",
    "他说这话的时候，手一直在抖，杯子碰在碟子边上叮当作响。",
    "楼道里的感应灯坏了一个月，没有人报修。",
    "先吃饭吧，凉了就不好吃了。",
    "院子里的那棵树今年开得特别早，花瓣落了一地。",
    "她还是没明白，为什么所有人都看着他。",
    "最后一班车在十一点二十，赶不上的话就只能走回去。",
    "屏幕突然黑了，房间里只剩下电流的嗡嗡声。",
    "这一页我读了三遍，还是没记住写了什么。",
    "走慢一点，地上滑。",
    "他习惯在写完一行字之后，把笔帽盖回去，再打开。",
    "窗台上摆着三个空瓶子，标签都撕掉了。",
    "那天的雾很大，能见度不到二十米，车一辆接一辆地往前挪。",
    "你可以先回去，我再待一会儿。",
    "录音笔的指示灯一直在闪，红色的小点，在黑暗里格外显眼。",
    "她把手伸进冰水里，数到十才拿出来。",
    "这份稿子还需要再改一版，尤其是中间那段。",
    "猫蹲在门口，一动不动，像是在等什么人。",
    "整个下午都在下雨，屋檐上的水连成了一条线。",
    "别抬头，慢慢往后退。",
    "他把信折成三折，塞进外套内侧的口袋。",
    "街角那家面馆换了老板，味道还是老样子。",
    "时间不多了，我们得抓紧。",
    "她终于笑了一下，很轻，像是怕被人听见。",
    "仓库的门开着，里面堆满了没有拆封的纸箱。",
    "这段旋律我听过，但想不起是在哪里。",
    "窗外有人在喊，声音被风吹得断断续续。",
    "灯灭之前，他看见桌上的杯子还在冒热气。",
    "就这样吧，明天再说。",
    "整栋楼都安静下来，只剩下一台机器在低低地响。",
)


class _Blocked(RuntimeError):
    """自测还没开始就不该开始：缺音色、服务正在停。"""


def _corpus(count: int) -> list[str]:
    if count <= len(CORPUS):
        return list(CORPUS[:count])
    # 超过 50 条时循环，并给重复的那几条加一句尾巴——同一段文本重复入池会命中
    # 批量缓存，量出来的耗时就不是推理的了。
    texts = list(CORPUS)
    round_no = 2
    while len(texts) < count:
        for text in CORPUS:
            if len(texts) >= count:
                break
            texts.append(f"{text}（第 {round_no} 轮）")
        round_no += 1
    return texts[:count]


class SelfTest:
    """自测的全部状态。线程只有一个，界面通过 `snapshot()` 只读。"""

    def __init__(self, manager, runtime=None, root=None, clock=time.time):
        self.manager = manager
        self.clock = clock
        self.runtime = runtime or ManagerRuntime(manager, prefix="")
        self.root = Path(root) if root else Path(manager.root) / "dispatch" / "selftest"
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._reset()

    # -- 状态 --------------------------------------------------------------
    def _reset(self):
        with self.lock:
            self.state = ST_IDLE
            self.count = 0
            self.chunk = 0
            self.tasks = 0
            self.finished = 0
            self.done = 0
            self.voice = ""
            self.voice_name = ""
            self.job = ""
            self.error = ""
            self.started_at = 0.0
            self.wall = 0.0
            self.last_task = 0.0
            self.summary = None
            self.batch_note = ""
            self.hub: MasterHub | None = None

    def busy(self) -> bool:
        with self.lock:
            return self.state in (ST_PREPARING, ST_PLANNING, ST_RUNNING)

    def snapshot(self) -> dict:
        with self.lock:
            count = self.count
            percent = min(100, int(self.done * 100 / count)) if count else 0
            elapsed = (self.clock() - self.started_at) if self.started_at and self.busy() else self.wall
            return {"state": self.state, "count": self.count, "chunk": self.chunk,
                    "tasks": self.tasks, "finished": self.finished, "done": self.done,
                    "percent": percent, "elapsed": round(elapsed, 1),
                    "voice": self.voice, "voice_name": self.voice_name, "job": self.job,
                    "error": self.error, "summary": self.summary, "last_task": self.last_task,
                    "batch": self.batch_note,
                    "counts": (self.hub.snapshot()["counts"] if self.hub else
                               {p.QUEUED: 0, p.RUNNING: 0, p.DONE: 0, p.FAILED: 0})}

    # -- 生命周期 ----------------------------------------------------------
    def start(self, count: int = 50, chunk=None, voice: str = "") -> dict:
        if self.busy():
            raise _Blocked("自测已经在跑了")
        self.stop(wait=5.0)
        count = max(1, min(int(count or 50), 500))
        self._reset()
        with self.lock:
            self.state = ST_PREPARING
            self.count = count
            self.voice = str(voice or "")
            self.started_at = self.clock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(count, chunk, str(voice or "")),
                                        name="dispatch-selftest", daemon=True)
        self._thread.start()
        return self.snapshot()

    def stop(self, wait: float = 3.0):
        thread = self._thread
        self._stop.set()
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=wait)
        self._thread = None
        with self.lock:
            if self.state in (ST_PREPARING, ST_PLANNING, ST_RUNNING):
                self.state = ST_STOPPED
                self.wall = max(0.0, self.clock() - self.started_at) if self.started_at else 0.0
            if self.hub is not None:
                self.hub.clear()

    # -- 主流程 ------------------------------------------------------------
    def _run(self, count: int, chunk, voice: str):
        try:
            picked = self._pick_voice(voice)
            size = self._chunk_size(chunk, count)
            with self.lock:
                self.voice = picked["id"]
                self.voice_name = picked.get("name") or picked["id"]
                self.chunk = size
                self.batch_note = self._batch_note()
                self.state = ST_PLANNING
            self._reset_root()
            # 自测不写账本：它每次都是一次性的几十条，落盘只会让下次启动
            # 多读一批永远用不上的记录，还得跟生产池子抢同一个文件。
            hub = MasterHub(self.root, settings={"database": {"enabled": False}})
            with self.lock:
                self.hub = hub
            # 标题带时间戳：同样的文本 + 同样的标题会推出同一个 task_id，
            # 第二次自测就会全部命中「已入池」，池子看起来一张单都没有。
            title = f"[自测] {count} 条 · {time.strftime('%m-%d %H:%M:%S')}"
            hub.plan(title, picked["id"], None, _corpus(count), chunk=size)
            with self.lock:
                self.tasks = len(hub.tasks)
                self.started_at = self.clock()
                self.state = ST_RUNNING
            batches: dict[tuple, dict] = {}
            ok = failed = 0
            while not self._stop.is_set():
                task = hub.claim("selftest", "自测")
                if task is None:
                    break
                outcome = self._one(hub, task, batches)
                if outcome is None:
                    break
                if outcome:
                    ok += len(task["items"])
                else:
                    failed += len(task["items"])
                    break          # 第一单就失败时继续跑只是白白占用显卡
                with self.lock:
                    self.finished += 1
            if self._stop.is_set():
                return
            self._finish(hub, ok, failed, batches)
        except _Blocked as exc:
            with self.lock:
                self.state = ST_BLOCKED
                self.error = str(exc)
                self.wall = 0.0
        except Exception as exc:      # noqa: BLE001 - 自测自己崩掉比报错更难查
            with self.lock:
                self.state = ST_FAILED
                self.error = f"{exc.__class__.__name__}: {exc}"
                self.wall = max(0.0, self.clock() - self.started_at) if self.started_at else 0.0

    def _pick_voice(self, wanted: str) -> dict:
        voices = self.manager.config.voices() or []
        # Windows 系统声音不进批量后端：拿它跑自测等于测了一条自测根本不关心的
        # 路径，而且它的产出不落在这套目录里，界面上只会看到「音频文件不在磁盘上」。
        usable = [item for item in voices
                  if not item.get("is_template") and item.get("backend") != "windows_sapi"]
        if wanted:
            for item in voices:
                if item.get("id") == wanted:
                    return item
            raise _Blocked(f"找不到音色 {wanted}")
        if not usable:
            raise _Blocked("这台电脑还没有可用的模型音色（只有系统声音）。自测要验的是批量推理，"
                           "请先在主电脑上做一次「设备间复制」，或在本机新建一个模型音色。")
        return usable[0]

    def _batch_note(self) -> str:
        """批量后端不可用时先说清楚：自测仍然会跑，但会退回原生引擎，慢一个量级。"""
        try:
            status = self.manager.batch.status(compact=True)
        except Exception:              # noqa: BLE001 - 自述读不到不影响自测
            return ""
        return "" if status.get("ready") else (status.get("reason") or "批量后端不可用")

    def _chunk_size(self, chunk, count: int) -> int:
        if chunk:
            return max(1, min(int(chunk), 64))
        settings = getattr(self.manager.batch, "settings", None)
        maximum = int(getattr(settings, "max_batch_size", 8) or 8)
        return max(1, min(maximum, count))

    # -- 一单 --------------------------------------------------------------
    def _one(self, hub: MasterHub, task: dict, batches: dict) -> bool | None:
        """跑完一单并交回。True 成功、False 失败、None 是中途被叫停。"""
        started = self.clock()
        try:
            job = self.runtime.submit(task["title"], task["voice"], task.get("overrides"),
                                      [item["text"] for item in task["items"]])
        except Exception as exc:      # noqa: BLE001 - 提交失败要落到界面上
            message = str(exc) or exc.__class__.__name__
            with self.lock:
                self.state = ST_FAILED
                self.error = f"提交失败：{message}"
                self.wall = max(0.0, self.clock() - self.started_at) if self.started_at else 0.0
            hub.report("selftest", task["id"], p.FAILED, error=message)
            return False
        with self.lock:
            self.job = job
        progress: dict = {}
        while not self._stop.is_set():
            progress = self.runtime.progress(job) or {}
            with self.lock:
                self.done = int(progress.get("completed") or 0)
            if progress.get("status") in ("done", "failed", "cancelled"):
                break
            self._stop.wait(0.3)
        if self._stop.is_set():
            self.runtime.cancel(job)
            return None
        segments = progress.get("segments") or []
        broken = [item for item in segments if item.get("status") != "done"]
        if not segments or broken:
            reason = ""
            if broken and isinstance(broken[0].get("error"), dict):
                reason = broken[0]["error"].get("message") or ""
            message = reason or "这一单没有生成出音频"
            with self.lock:
                self.state = ST_FAILED
                self.error = message
                self.wall = max(0.0, self.clock() - self.started_at) if self.started_at else 0.0
            hub.report("selftest", task["id"], p.FAILED, error=message)
            return False
        self._collect(job, batches)
        # 交回用任务里的 idx，不是本机生成的 idx：主端按它找原片段，两者不是一回事
        # （本机这一单的 idx 从 1 起，任务里可能是 0 起的组内序号或作品里的真实序号）。
        wanted = task.get("items") or []
        if len(segments) != len(wanted):
            message = f"生成了 {len(segments)} 段，任务要的是 {len(wanted)} 段"
            hub.report("selftest", task["id"], p.FAILED, error=message)
            with self.lock:
                self.state = ST_FAILED
                self.error = message
            return False
        for position, item in enumerate(segments):
            path = Path(str(item.get("audio") or ""))
            if not path.is_file():
                hub.report("selftest", task["id"], p.FAILED, error="音频文件不在磁盘上")
                with self.lock:
                    self.state = ST_FAILED
                    self.error = "音频文件不在磁盘上"
                return False
            data = path.read_bytes()
            try:
                hub.accept_result("selftest", task["id"], int(wanted[position]["idx"]), data,
                                  hashlib.sha256(data).hexdigest())
            except (ValueError, LookupError, PermissionError) as exc:
                # 校验不过说明池子那条链路有问题，不该继续往下跑。
                hub.report("selftest", task["id"], p.FAILED, error=str(exc))
                with self.lock:
                    self.state = ST_FAILED
                    self.error = f"回传被拒：{exc}"
                return False
        hub.report("selftest", task["id"], p.DONE, done=len(segments), total=len(segments))
        with self.lock:
            self.last_task = round(self.clock() - started, 2)
        return True

    def _collect(self, job: str, batches: dict):
        """把这一单每段的推理记账抽出来，按批去重。

        同一批的 8 段共享同一个 `batch_seconds`，所以按 (batch_seconds, batch_size)
        归并就是「这一批」。结论要看的是批数、平均批大小和 talker 模式——
        只报总耗时会掩盖「批量其实没接上、全走原生引擎」。
        """
        try:
            detail = self.manager.store.get(job)
        except Exception:              # noqa: BLE001 - 记账读不到不该让自测失败
            return
        for item in (detail or {}).get("segments") or []:
            info = item.get("inference") or {}
            seconds = info.get("batch_seconds")
            if not isinstance(seconds, (int, float)):
                continue
            key = (round(float(seconds), 3), int(info.get("batch_size") or 0))
            entry = batches.setdefault(key, {"seconds": float(seconds),
                                             "size": int(info.get("batch_size") or 0),
                                             "items": 0,
                                             "talker": info.get("talker_mode") or "",
                                             "predictor": info.get("predictor_mode") or "",
                                             "backend": info.get("backend") or ""})
            entry["items"] += 1

    def _finish(self, hub: MasterHub, ok: int, failed: int, batches: dict):
        snap = hub.snapshot()
        files = list((hub.inbox).rglob("*.wav")) if hub.inbox.is_dir() else []
        rows = sorted(batches.values(), key=lambda row: -row["seconds"])
        wall = max(0.0, self.clock() - self.started_at)
        talkers = sorted({row["talker"] for row in rows if row["talker"]})
        predictors = sorted({row["predictor"] for row in rows if row["predictor"]})
        backends = sorted({row["backend"] for row in rows if row["backend"]})
        self.summary = {
            "ok": ok, "failed": failed, "count": self.count,
            "wall": round(wall, 1),
            "per_item": round(wall / ok, 2) if ok else 0.0,
            "tasks": self.tasks, "finished": self.finished,
            "batches": len(rows),
            "batch_items": sum(row["items"] for row in rows),
            "batch_avg": round(sum(row["size"] for row in rows) / len(rows), 1) if rows else 0.0,
            "batch_slowest": round(rows[0]["seconds"], 2) if rows else 0.0,
            "batch_fastest": round(rows[-1]["seconds"], 2) if rows else 0.0,
            "talker": talkers[0] if len(talkers) == 1 else ("mixed" if talkers else ""),
            "predictor": predictors[0] if len(predictors) == 1 else ("mixed" if predictors else ""),
            "backend": backends[0] if len(backends) == 1 else ("mixed" if backends else ""),
            "files": len(files),
            "inbox": str(hub.inbox),
            "counts": snap["counts"],
        }
        with self.lock:
            self.state = ST_DONE if ok else ST_FAILED
            self.wall = wall
            self.done = ok
            # 失败原因要留具体的那一句（「提交失败：这台电脑还没有这个音色」），
            # 概括性的「N 条没有生成成功」只在没写过原因时补上。
            if not self.error and (failed or not ok):
                self.error = f"{failed} 条没有生成成功" if failed else "一条都没有生成成功"

    # -- 目录 --------------------------------------------------------------
    def _reset_root(self):
        """只清自己建的那个 inbox。

        任务 id 由内容推出来，不清的话上一次的成品会留在同名任务目录里，
        看起来像「这次也全生成了」。范围限定在 selftest 自己的目录下。
        """
        inbox = self.root / "inbox"
        if inbox.is_dir():
            shutil.rmtree(inbox, ignore_errors=True)
        self.root.mkdir(parents=True, exist_ok=True)


__all__ = ["SelfTest", "CORPUS", "ST_IDLE", "ST_PREPARING", "ST_PLANNING", "ST_RUNNING",
           "ST_DONE", "ST_FAILED", "ST_BLOCKED", "ST_STOPPED"]
