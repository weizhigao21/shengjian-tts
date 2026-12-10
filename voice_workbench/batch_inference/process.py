"""A single persistent external Python worker, with cancellable JSON-line IPC."""
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

from ..errors import VoiceError
from ..runtime import external_environment, resource_root


FIRST_FRAME = 45
COLD_ALLOWANCE = 90
STALL_SECONDS = 90
# How long a worker keeps its interpreter after its weights are gone. Rebuilding
# the process costs 8-50 s of interpreter and library import; loading the weights
# costs 5-8 s. Throwing both away at the first idle minute threw away the
# expensive half, so the process outlives the model by this much.
#
# 这里从一小时收到三分钟：显存是用户能直接看到的东西。字幕/配音连续跑时批与批
# 之间只隔几秒，三分钟足够保住「换个作品接着干」的导入开销；而一台已经收工的电
# 脑不该被一个空转的解释器按住 4~5 GB 卡片内存一小时。现场：卸载后卡上仍留着
# 4.4 GB（worker 的 CUDA 缓存池），一小时后才随进程消失。
PROCESS_GRACE = 180


def batch_budget(timeout, loaded=True):
    """How long a batch may go before its first frame arrives.

    A total-time budget cannot tell a slow batch from a wedged one. Measured on
    the same eight lines, the worker moves between 0.15 s and 1.15 s per frame
    depending on GPU clocks (825 vs 1900 MHz) and whether anything else holds
    VRAM on an 11 GiB card that the batch already fills to 10.4 GiB. So a budget
    guessed from the text declared a working batch stalled, and the retry went to
    the native engine, which renders those lines one at a time -- slower than the
    wait it was meant to avoid.

    The worker now reports every frame, so only the two stretches that produce no
    frames need a bound: starting the worker, and starting to speak.
    """
    return min(timeout, FIRST_FRAME if loaded else FIRST_FRAME + COLD_ALLOWANCE)


def batch_stall(timeout):
    """How long a batch may go without a frame once it has started producing them."""
    return min(timeout, STALL_SECONDS)


class BatchProcess:
    def __init__(self, root):
        self.root = Path(root)
        self.process = None
        self.key = None
        self.log = None
        self.loaded = False
        self.unloaded = False
        self.busy = False
        self.spawned_at = None
        # Set when a process is spawned, cleared by its first answer. `loaded`
        # cannot serve here: releasing VRAM between jobs also clears it, yet the
        # interpreter that paid the import is still the same one.
        self.first_request = True
        self.lock = threading.RLock()
        self.last_used = time.monotonic()
        # 最近一次卸载后 worker 自己报回的占用（allocated/reserved）。空值表示
        # 还没卸载过，或者这个 worker 版本不回这两个数。
        self.memory = {}

    @staticmethod
    def read(process, answers):
        try:
            while True:
                line = process.stdout.readline(1048577)
                if not line:
                    break
                if len(line) > 1048576:
                    raise ValueError("批量后端响应过大")
                answers.put(json.loads(line))
        except Exception as exc:
            answers.put({"ok": False, "message": str(exc)})
        finally:
            answers.put({"ok": False, "message": "批量后端进程已退出"})

    def ready(self, settings, signature) -> bool:
        """进程活着且权重签名一致 = 暖机。否则这一批要付 spawn/import/load。"""
        with self.lock:
            return bool(self.process and self.process.poll() is None and self.key == signature)

    def start(self, settings, signature):
        with self.lock:
            if self.process and self.process.poll() is None and self.key == signature:
                return self.process, self.answers
            self.interrupt()
            (self.root / "logs").mkdir(parents=True, exist_ok=True)
            self.log = (self.root / "logs/qwen-batch.log").open("a", encoding="utf-8")
            worker = resource_root() / "voice_workbench/batch_inference/qwen_worker.py"
            env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", HF_HUB_OFFLINE="1",
                       TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
            with external_environment(env) as environment:
                self.process = subprocess.Popen([settings.python, "-u", str(worker)], cwd=worker.parent,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, text=True,
                    encoding="utf-8", env=environment,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            # Stamped here so the worker's own boot stamp can be measured against
            # it: what lies between is the interpreter, and nothing else can see it.
            self.spawned_at = time.time()
            self.key = signature
            self.unloaded = False
            self.first_request = True
            self.memory = {}
            self.answers = queue.Queue()
            threading.Thread(target=self.read, args=(self.process, self.answers), daemon=True).start()
            return self.process, self.answers

    def submit(self, settings, signature, payload, force=False):
        """把一条批量请求写进管道，不等结果。

        流水线深度固定为 1：调用方必须在写入下一条之前收走这一条的答案，否则
        worker 按顺序吐出的结果会和请求错配。管道上已经挂着一条未回请求时返回
        None，让调用方退回「写了就等」的串行路径，而不是抢同一根管道。
        """
        if self.busy and not force:
            return None
        # Two different clocks bound this call: `batch_seconds` in the caller is
        # measured with perf_counter from before start(), `roundtrip_seconds` with
        # monotonic from after it. The difference kept showing up as a second or
        # two nobody could name, so both ends of that window are stamped here.
        entered = time.monotonic()
        process, answers = self.start(settings, signature)
        after_start = time.monotonic()
        # Read before the request goes out: the interpreter cost belongs to the
        # first batch this process ever runs, and to nothing after that.
        first = self.first_request
        with self.lock:
            # Held only for the flag: an idle release must never write to the
            # same pipe a batch is about to use.
            queued = self.busy
            self.busy = True
        if queued and not force:
            # 另一条道刚抢先写了请求，这条不能进管道，否则两条未回请求会错配。
            with self.lock:
                self.busy = False
            return None
        try:
            # `root` rides along so the worker can keep its voice-prompt cache
            # beside the rest of the data instead of guessing at a location.
            process.stdin.write(json.dumps({"settings": settings.model_dump(), "root": str(self.root),
                                            **payload}, ensure_ascii=False) + "\n")
            process.stdin.flush()
        except BaseException:
            self.interrupt()
            with self.lock:
                self.busy = False
            raise
        return {"process": process, "answers": answers, "first": first, "entered": entered,
                "after_start": after_start, "started": time.monotonic(),
                "items": payload.get("items") or []}

    def collect(self, handle, cancelled, timeout):
        """收走 `submit` 写进去的那一批结果；判定口径与串行路径逐字相同。"""
        answers, entered, after_start = handle["answers"], handle["entered"], handle["after_start"]
        first, items = handle["first"], handle["items"]
        started, frames = handle["started"], 0
        ceiling = started + timeout
        deadline = started + batch_budget(timeout, self.loaded)
        stall = batch_stall(timeout)
        try:
            while time.monotonic() < deadline:
                if cancelled.is_set():
                    raise VoiceError("CANCELLED", "任务已取消")
                try:
                    answer = answers.get(timeout=.1)
                except queue.Empty:
                    continue
                if answer.get("progress"):
                    # A frame landed: judge the worker by its pace, not by the clock.
                    frames = answer["progress"]
                    deadline = min(ceiling, time.monotonic() + stall)
                    continue
                if answer.get("unloaded") is not None:
                    # The rest request shares this pipe; its reply is never a batch.
                    # It is the only place the worker states what it still holds.
                    self.memory = answer.get("memory") or self.memory
                    continue
                if not answer.get("ok"):
                    error = VoiceError("BATCH_BACKEND_FAILED", answer.get("message", "批量推理失败"), stage="批量推理")
                    error.engine_traceback = answer.get("traceback", "")
                    raise error
                self.last_used = time.monotonic()
                self.loaded = True
                self.unloaded = False
                # 权重又装回来了，上一轮卸载量到的 0/0 不再代表现状。
                self.memory = {}
                self.first_request = False
                # Account for the whole round trip, not just the part the worker
                # can see: a batch that "took 5.5 s" while the model reported 4.5
                # has a second hiding somewhere, and it has to show up.
                answer["roundtrip_seconds"] = self.last_used - started
                # `call_seconds` spans start() and the pipe, `start_seconds` isolates
                # the part spent holding the worker lock before the request is even
                # written. A batch whose round trip is 3 s but whose call is 4.5 s is
                # waiting here, not in the model.
                answer["call_seconds"] = self.last_used - entered
                answer["start_seconds"] = max(0.0, after_start - entered)
                server = float(answer.get("server_seconds") or 0.0)
                entered = answer.get("entered_at")
                if entered is not None:
                    if first and self.spawned_at:
                        # Interpreter start plus module import: the worker's own
                        # stamp minus the moment Popen returned.
                        answer["spawn_seconds"] = max(0.0, entered - self.spawned_at)
                    else:
                        # A warm worker already paid it. Charging it again per
                        # batch is what used to flatten the leftover to zero and
                        # hide the seconds this field exists to find.
                        answer["spawn_seconds"] = 0.0
                    answer["ipc_seconds"] = max(0.0, answer["roundtrip_seconds"]
                                                - answer["spawn_seconds"] - server)
                return answer
            waited = time.monotonic() - started
            raise VoiceError("INFERENCE_TIMEOUT", (
                f"批量推理超时：{len(items)} 条已渲染 {frames} 帧后 {waited:.0f} 秒没有任何进展，已缩小批量重试"
                if frames else
                f"批量推理超时：{len(items)} 条等待超过 {waited:.0f} 秒仍未开始出帧，已缩小批量重试"),
                stage="批量推理")
        except BaseException:
            self.interrupt()
            raise
        finally:
            with self.lock:
                self.busy = False

    def generate(self, settings, signature, payload, cancelled, timeout):
        """写了就等：`submit` + `collect` 的串行包装。

        拆分段之前只有这一条路，测试替身也只实现它；流水线拿不到写入权时
        同样退回到这里，所以最坏情况就是上一版的行为。
        """
        if cancelled.is_set():
            raise VoiceError("CANCELLED", "任务已取消")
        return self.collect(self.submit(settings, signature, payload, force=True), cancelled, timeout)

    def drain(self):
        """把队列里已经到达的非批次回执收掉。

        `collect` 只在一批的等待期内读管道，卸载回执落在两批之间，就一直躺在
        队列里，于是 `status()` 永远报 `memory={}`——明明 worker 已经量好了
        「交回多少」，界面却看不见。这里只在空闲时读，忙的时候一律留给
        `collect`，管道深度为 1 的约束不变。
        """
        answers = getattr(self, "answers", None)
        kept = []
        while answers is not None:
            try:
                answer = answers.get_nowait()
            except queue.Empty:
                break
            if answer.get("unloaded") is not None:
                self.memory = answer.get("memory") or self.memory
            else:
                kept.append(answer)
        # 别的回执（包括「进程已退出」的哨兵）原样放回去，顺序不变。
        for answer in kept:
            answers.put(answer)

    def release(self, idle, unload_after):
        """Rest in two steps: drop the weights, then the process.

        Measured on this machine: a cold worker spends 8-50 s importing torch and
        the SDK before it reads a request, then 5-8 s loading weights. Killing it
        at the first idle minute paid the expensive half again for nothing, so the
        weights go back to the card first and the interpreter stays resident.
        """
        with self.lock:
            process = self.process
            if process is None or process.poll() is not None:
                return False
            if self.busy:
                return False
            # 上一轮的卸载回执（含它量到的占用）在这里落地，界面才有真数。
            self.drain()
            if idle >= unload_after + PROCESS_GRACE:
                self.interrupt()
                return True
            if self.unloaded:
                return False
            try:
                process.stdin.write(json.dumps({"unload": True}) + "\n")
                process.stdin.flush()
            except (OSError, ValueError):
                self.interrupt()
                return False
            self.unloaded = True
            # The next batch has no warm weights to rely on until it loads them.
            self.loaded = False
            return True

    def interrupt(self):
        with self.lock:
            process, self.process = self.process, None
            self.key = None
            self.loaded = False
            self.unloaded = False
            self.spawned_at = None
            if process:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
                for stream in (process.stdin, process.stdout):
                    if stream:
                        try:
                            stream.close()
                        except OSError:
                            pass
            if self.log:
                self.log.close()
                self.log = None
