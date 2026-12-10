from __future__ import annotations
import hashlib
import os
import re
import threading
import time
import traceback
from pathlib import Path
from time import perf_counter
from concurrent.futures import ThreadPoolExecutor
from .config import ConfigStore, atomic_json, file_digest, voice_fingerprint
from . import __version__
from .errors import VoiceError, describe_error
from .runner import check_voice, validate_wave
from .audio_trim import trim_leading_silence
from .audio_cpp import UnifiedRunner
from .audio_files import present_audio
from .store import Store, WORKFLOW_TITLES
from .model_info import MODES
from .services.service_lock import ServiceLock
from .services.generation import prepare_segments
from .services.inference_status import InferenceTelemetry
from .batch_inference.backend import BatchBackend
from .batch_inference.execution import BatchExecution


class Manager(BatchExecution, InferenceTelemetry):
    def __init__(self, data_dir: Path, runner=None, runner_factory=None):
        self.root = Path(data_dir).resolve()
        self.service_lock = ServiceLock(self.root)
        self.config = ConfigStore(self.root)
        self.store = Store(self.root)
        self.runner = runner or UnifiedRunner(self.root)
        self.runners = {0: self.runner}
        self.runner_factory = runner_factory or (lambda root: UnifiedRunner(root))
        self.parallel_supported = runner is None or runner_factory is not None
        self.active = {}
        self.serial_jobs = set()
        self.oom_retried = set()
        self.performance_notice = ""
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.batches_draining = False
        self.batches_paused = False
        self.current = None
        self.last_execution = None
        for folder in ("audio", "logs", "temporary"):
            (self.root / folder).mkdir(exist_ok=True)
        from .workflow_audio import WorkflowAudio
        self.workflow_audio = WorkflowAudio(self)
        self.workflow_audio.expired()
        from .model_management import ModelManager
        self.models = ModelManager(self)
        from .audio_editing.service import AudioEditor
        self.audio_editor = AudioEditor(self)
        from .speech_recognition.service import SpeechRecognizer
        self.recognition = SpeechRecognizer(self)
        from .translation.service import TranslationService
        self.translation = TranslationService(self)
        self.batch = BatchBackend(self)
        from .batch_inference.benchmark import InferenceBenchmark
        self.benchmark = InferenceBenchmark(self)
        # 主仆模式：把程序与资产交给另一台电脑，默认不启动，按需监听。
        from .handoff.server import HandoffState
        from .handoff.pull import PullState
        from .runtime import frozen, project_root
        self.handoff = HandoffState(self.root, project_root() if frozen() else None, __version__)
        # 主仆模式的第二段：资产交接完之后，主电脑把文本派给从机去算。
        # 代理只排队与回传，推理仍然走本机已有的队列，所以从机的显存调度、
        # 缓存与降级策略都不必写第二遍。
        from .dispatch.agent import Agent as DispatchAgent
        from .dispatch.manager_runtime import ManagerRuntime
        from .dispatch.runtime import RuntimeReport
        from .dispatch.selftest import SelfTest as DispatchSelfTest
        self.dispatch_agent = DispatchAgent(ManagerRuntime(self))
        # 从机交回的音频要装回作品：hub 只有 data/dispatch，够不到作品库，
        # 所以回填能力由这里注入。两边都构造完之后再挂，避免初始化顺序上的环。
        from .dispatch.adopter import ResultAdopter
        self.result_adopter = ResultAdopter(self)
        self.handoff.hub.on_result = self.result_adopter.adopt
        # 上次进程被杀时「正在算」的段先回到排队状态，再谈归属：不先做这一步，
        # 下面几轮清理看不到它们，它们会绕过遗留判定被本地队列直接捡走。
        self.store.recover()
        # 上一次进程留下的排队任务不再自动派：调用方已经走了，结果没人接。
        # 对外批量任务直接清掉；用户作品只撤派活，不动作品数据，片段仍可在
        # 界面里重新派发/继续生成。
        self.handoff.hub.on_discard = self._discard_old_jobs
        # 回执作废（任务换了 epoch / 被取消）时，把那一小段还给本地队列。
        # 不还的话，它停在「派活暂停」上：本地队列不取、池子也不再派。
        self.handoff.hub.on_release = self.resume_items
        # 任务池那一行要报「还有多少段在等你决定」，数量在作品库里，hub 够不到。
        self.handoff.hub.stale_provider = self.stale_segments
        self._discard_old_jobs(self.handoff.hub.discard_restored())
        # 没进过派活池、但还挂在本地队列里的隐藏批量任务也属于上一次会话：
        # 没有调用方等结果了，启动时一并清掉，避免本地工人/批量后端又捡起来。
        for job_id in self.store.hidden_job_ids(active_only=True):
            self._discard_old_jobs([job_id])
        # 全库兜底：以前几轮丢弃留下的「派活暂停」片段（池子里早已没有任务）。
        # 默认只把它们标成待处理（`dispatch.release_on_start=hold`），不替用户
        # 决定「这批在本机算」——0.19.14 就是在这里一次性放开 5475 段，开机自己
        # 烧了一下午显卡。
        self.reconcile_paused()
        # 旧会话清理完再启动回填队列：否则启动瞬间会把上一次已经丢弃的
        # 隐藏任务音频又装回作品。
        self.handoff.hub.start_returner()
        self.runtime_report = RuntimeReport(self)
        # 自测：在同一台机器上把「入池 → 领活 → 批量推理 → 回传」跑一遍真活。
        # 它是唯一能在交付前回答「这台机器到底能不能扛 50 条」的东西。
        self.dispatch_selftest = DispatchSelfTest(self)
        # 本机工人：主电脑也以 master-local 身份从池子认领任务，与从机并行消化。
        # 闸门在 worker 内部（配置开关 + 连接开着 + 本机队列空闲），空闲时零开销。
        from .dispatch.local_worker import LocalWorker
        self.local_worker = LocalWorker(self)
        # 反过来那条路：这台电脑从别处拉。两端都在界面里点，不必再走浏览器。
        self.pull = PullState(self.root, project_root() if frozen() else None)
        # `store.recover()` 已经提前到清理旧会话之前，这里不能再调一次：
        # 遗留判定会把 recover 出来的段认成待处理，跑两遍等于来回改标记。
        self.thread = threading.Thread(target=self._work, name="voice-queue", daemon=True)
        self.thread.start()
        # 预取线程跟着队列线程一起起：只有队列在跑，预取才有意义。
        pipeline = self._pipeline()
        if pipeline is not None:
            pipeline.start()
        self.batch.setup.ensure_scan()

    def submit(self, title, model_name, segments, overrides=None, job_id=None, script=None, workflow_key=None,
               use_preset=True, record_only=False, delivery_ack=False, script_mentions=None, editor_state=None,
               inference_mode="auto", dispatch_hidden=False, request_id=None, request_digest=None):
        # Validation and enqueue must be atomic with model deletion/reconfiguration.
        with self.lock:
            if self.stopping.is_set():
                raise VoiceError("SERVICE_STOPPING", "服务正在停止，请重启后生成", stage="提交")
            if workflow_key and not job_id:
                try:
                    job_id = self.store.workflow_job(workflow_key)
                except ValueError as exc:
                    raise VoiceError("JOB_NOT_FOUND", str(exc), stage="工作流提交") from exc
            record_only = record_only or bool(workflow_key) or title in WORKFLOW_TITLES
            return self._submit(title, model_name, segments, overrides, job_id, script, workflow_key,
                                use_preset, record_only, delivery_ack, script_mentions, editor_state,
                                inference_mode, dispatch_hidden, request_id, request_digest)

    def _submit(self, title, model_name, segments, overrides=None, job_id=None, script=None, workflow_key=None,
                use_preset=True, record_only=False, delivery_ack=False, script_mentions=None, editor_state=None,
                inference_mode="auto", dispatch_hidden=False, request_id=None, request_digest=None):
        if not segments or any(not s["text"].strip() for s in segments):
            raise VoiceError("EMPTY_TEXT", "文本不能为空", "检查字幕中的空白片段。", "提交")
        if job_id:
            editor_state = self.store.fixed_editor_state(job_id, editor_state)
        prepared, segments = prepare_segments(self.config, model_name, segments, overrides=overrides,
                                              use_preset=use_preset, validator=check_voice)
        segments = [dict(s, inference_mode=inference_mode) for s in segments]
        voice, fingerprint, provenance = prepared.voice, prepared.fingerprint, prepared.provenance
        with self.lock:
            if job_id:
                existing = self.store.get(job_id)
                if existing is None:
                    raise VoiceError("JOB_NOT_FOUND", "当前作品不存在", stage="提交")
                if script is None:
                    script = existing.get("script")
                    if script_mentions is None:
                        script_mentions = existing.get("script_mentions")
                    if editor_state is None:
                        editor_state = existing.get("editor_state")
                if record_only and not existing["record_only"]:
                    raise VoiceError("WORKFLOW_TARGET_MISMATCH", "工作流记录不能追加到创作作品", stage="工作流提交")
                self.store.append(job_id, title, voice, fingerprint, segments, script, provenance,
                                  workflow=bool(workflow_key) or record_only, delivery_ack=delivery_ack,
                                  script_mentions=script_mentions, editor_state=editor_state)
            else:
                job_id = self.store.create(title, voice, fingerprint, segments, script, provenance, workflow_key,
                                           record_only, delivery_ack, script_mentions, editor_state,
                                           dispatch_hidden=dispatch_hidden, request_id=request_id,
                                           request_digest=request_digest)
            self._auto_dispatch(job_id)
            self.wake.set()
        return job_id

    def _auto_dispatch(self, job_id):
        """连接开着时把从机能做的片段自动推进池子（`dispatch.auto`）。

        在 `with self.lock` 里调用不是随手的：本地队列取活也走这把锁，暂停
        （`queue_paused=1`）必须发生在队列有机会看到这些片段之前。分流失败
        不打断提交——自动派发是加法，不是前提。
        """
        try:
            from .dispatch.auto import dispatch_submission
            job = self.store.get(job_id)
            if job is None or job.get("dispatch_hidden"):
                # 派活/本机工人的临时计算任务**不再分流**：它是执行端为了让
                # 本机引擎算这一段而建的工作，再派一次会把它的分段暂停、推进
                # 池子——工人于是等在池子里等自己的活，自我递归，谁也动不了
                # （0.18.8 真机复现：本机工人卡死、两台机器都空转）。
                return
            dispatch_submission(self, job)
        except Exception as exc:          # noqa: BLE001 - 分流坏了不能连累本地生成
            print(f"[dispatch] auto 分流失败，本单回本地生成: {exc}", flush=True)

    def cancel_pool_for(self, job_id):
        """作品取消了：池子里它还没开算的任务一并撤下，别让工人给废活打工。"""
        hub = getattr(getattr(self, "handoff", None), "hub", None)
        if hub is None:
            return 0
        try:
            return hub.cancel_job(job_id)
        except Exception as exc:               # noqa: BLE001 - 撤任务失败不该连累取消
            print(f"[dispatch] 撤下已取消作品的任务失败: {exc}", flush=True)
            return 0

    def resume_dispatched(self, mapping):
        """池子清空了：被派走的片段取消暂停，本地队列把它们捡起来。

        `mapping` 来自 `hub.dispatched_items()`（清空前抓的快照）。只解除
        `queued` 段的暂停——已经算完的、被用户单独标记的都不动。
        """
        from .dispatch.auto import resume_dispatched
        return resume_dispatched(self, mapping)

    def _interrupt_active(self, job_id, generation=None):
        """停掉本机正在跑的匹配批次；调用方持有 self.lock。"""
        for slot, active in (getattr(self, "active", None) or {}).items():
            jobs = active.get("jobs") or {active["job_id"]}
            if job_id in jobs and (generation is None or active["generation"] == generation):
                active["cancelled"].set()
                if active.get("batch"):
                    self.batch.process.interrupt()
                elif slot in self.runners:
                    self.runners[slot].interrupt()

    def pause(self, job_id, generation, paused, hard=False):
        """暂停/恢复一个生成批次，并把状态传导到派活池。

        外部程序调 `/jobs/{id}/generations/{g}/pause` 时，片段可能已经进了
        任务池；只改本地 `queue_paused` 等于什么也没停——从机还在算。
        先停池子（hard 时撤回在跑的批），再改本地队列；恢复时把仍被池子
        占着的 idx 继续按住，避免本地和远端同时算同一段。
        """
        hub = getattr(getattr(self, "handoff", None), "hub", None)
        if hub is not None:
            if paused:
                hub.pause_job(job_id, hard=hard)
            else:
                hub.resume_job(job_id)
        with self.lock:
            if paused and hard:
                # 本机没走派活时，hub 里没有这条任务；hard 暂停必须直接停
                # 当前批，否则调用方看到的就是「已暂停但 GPU 还在算」。
                self._interrupt_active(job_id, generation)
            keep = []
            if not paused and hub is not None:
                # 只按住「现在真有人在算」的段：历史任务占过的 idx 早就没人管了，
                # 拿它们当 keep 会把恢复变成永久暂停。
                keep = hub.active_items().get(str(job_id), [])
            self.store.pause_generation(job_id, generation, paused, keep_paused=keep)
            self.wake.set()

    def release_mode(self):
        """遗留段怎么处理：`hold`=标成待处理（默认），`local`=直接回本地队列开算。

        单独拿出来是因为有两个入口要用同一把尺：启动核对与丢弃旧会话任务。
        配置读不出来时按 `hold`——不确定用户想要什么的时候，不要自己烧显卡。
        """
        config = getattr(self, "config", None)
        if config is None:
            return "hold"
        try:
            return config.dispatch_release_on_start()
        except Exception:               # noqa: BLE001 - 配置坏了也不能开算
            return "hold"

    def _hub_coverage(self, hub):
        """池子里现在真的还占着哪些段。老 FakeHub 没这个方法时当作「没人占」。"""
        getter = getattr(hub, "active_items", None)
        return getter() if callable(getter) else None

    def _hub_stranded(self, hub):
        """账本里「派出去过、结果没回来」的证据，`{job: {idx: 撤销时间}}`。"""
        getter = getattr(hub, "stranded_times", None)
        return getter() if callable(getter) else None

    def _discard_old_jobs(self, job_ids, hold=None):
        """任务池丢弃旧会话后，清理对应 job。

        隐藏批量任务（外部程序提交）已经没有调用方等结果，直接删掉记录，
        避免以后 resume 时又被本地队列捡起来；用户作品不动数据，但**必须把
        因派活而暂停的片段从死状态里救出来**——任务已经丢了，片段如果继续
        `queue_paused=1`，本地不取、池子也不再派，谁都不会再算它。真实账本
        里这样卡住过 5000 多段，只能等用户手动清空任务池。

        救出来的默认做法是标成待处理（`pause_reason='stale'`），不是立刻在本机
        生成：这些段本来就是派给从机的，替用户决定「那这台机器算吧」会在他没
        碰过界面的情况下烧掉几小时 GPU。
        """
        hub = getattr(getattr(self, "handoff", None), "hub", None)
        hold_mode = (self.release_mode() == "hold") if hold is None else bool(hold)
        stranded = self._hub_stranded(hub) if hold_mode else None
        released = 0
        for job_id in job_ids or []:
            if hub is not None and any(
                    str(task.get("job") or "") == str(job_id)
                    and task.get("state") in ("queued", "running")
                    for task in hub.tasks.values()):
                # 同一个 job 还有当前会话的任务在跑/排队：不能把整个 job 删掉。
                continue
            job = self.store.get(job_id)
            if job is None:
                continue
            if job.get("dispatch_hidden"):
                self.store.purge_hidden(job_id)
                continue
            released += self.store.release_orphan_pauses(
                self._hub_coverage(hub), jobs=[job_id], hold=hold_mode, stranded=stranded)
        if released:
            print(f"[dispatch] {released} 段因派活任务丢弃被"
                  + ("标成待处理：在本机生成还是取消，等你在任务池里点" if hold_mode
                     else "还给本地队列"), flush=True)
            if not hold_mode:
                self.wake.set()
        return released

    def reconcile_paused(self, hold=None):
        """全库兜底：因派活暂停、但池子里没有任务占着的片段，不能再是死状态。

        不变式：池子里没有活跃任务 ⇔ 片段不得既「派活暂停」又没人管。启动时与
        清空任务池后各跑一次。`hold` 缺省时按配置 `dispatch.release_on_start`
        决定：默认标成待处理（等用户点），`local` 才直接回本地队列开算。
        「清空池子」是用户显式动作，那边传 `hold=False`。
        """
        hub = getattr(getattr(self, "handoff", None), "hub", None)
        hold_mode = (self.release_mode() == "hold") if hold is None else bool(hold)
        try:
            handled = self.store.release_orphan_pauses(
                self._hub_coverage(hub), hold=hold_mode,
                stranded=self._hub_stranded(hub) if hold_mode else None)
        except Exception as exc:               # noqa: BLE001 - 兜底失败不能拦住启动
            print(f"[dispatch] 核对派活暂停失败：{exc}", flush=True)
            return 0
        if handled:
            print(f"[dispatch] {handled} 段派活遗留，"
                  + ("已标成待处理（任务池里可一键在本机生成 / 取消）" if hold_mode
                     else "已重新交给本地队列"), flush=True)
            if not hold_mode:
                self.wake.set()
        return handled

    def stale_segments(self):
        """任务池那一行与接口要读的「还有多少段在等你决定」，按作品给出分布。"""
        try:
            return self.store.stale_summary()
        except Exception as exc:               # noqa: BLE001 - 一个读数不该带倒服务
            return {"count": 0, "works": 0, "jobs": [], "error": str(exc)}

    def release_stale(self, jobs=None):
        """用户点了「在本机生成」：放开这些遗留段，本地队列立刻能捡到活。"""
        released = self.store.release_stale(jobs)
        if released:
            self.wake.set()
        return released

    def cancel_stale(self, jobs=None):
        """用户点了「取消这些段」：既不派从机也不在本机算，作品状态跟着刷新。"""
        return self.store.cancel_stale(jobs)

    def resume_items(self, job_id, idxs):
        """把指定片段还给本地队列（回执作废 / 清空池子时用）。"""
        resumed = self.store.pause_segments(job_id, idxs, paused=False)
        if resumed:
            self.wake.set()
        return resumed

    def dispatch_job(self, job_id, priority=0):
        """把一个已存在的作品/批次推进任务池。

        普通提交走 `_auto_dispatch`；外部批量推理接口建的是 `dispatch_hidden`
        临时任务，提交路径会主动跳过自动分流（避免工人自我递归），所以这里
        显式分流一次。是否真的派出去仍由 `dispatch.auto` 与连接状态决定。
        """
        from .dispatch.auto import dispatch_submission
        job = self.store.get(job_id)
        if job is None:
            return 0
        if job.get("dispatch_hidden") and getattr(self, "batches_paused", False):
            # 全局暂停期间新来的 batch 不能插队跑：先在本机队列按住，等
            # /inference/control resume 再放开。只在 dispatch 入口拦一次，
            # 避免 pause_batches 的快照和提交并发时漏掉新 job。
            generations = [int(item.get("generation") or 1)
                           for item in job.get("segments") or []]
            with self.lock:
                self.store.pause_generation(job_id, max(generations or [1]), True)
            return 0
        try:
            return dispatch_submission(self, job, priority=priority)
        except Exception as exc:              # noqa: BLE001 - 分流是加法，不能拖垮提交
            print(f"[dispatch] 批量推理分流失败，留在本地生成: {exc}", flush=True)
            return 0

    def pause_batches(self, paused, hard=False):
        """全局暂停/恢复对外批量推理；用户作品不在这个范围内。

        不能调 `hub.pause()`：那会把用户作品也冻住/硬撤回。这里逐个 hidden
        job 走作品级暂停，池子里只动这些临时任务。
        """
        hub = getattr(getattr(self, "handoff", None), "hub", None)
        hidden = set(self.store.hidden_job_ids())
        self.batches_paused = bool(paused)
        if hub is not None:
            for job_id in hidden:
                if paused:
                    hub.pause_job(job_id, hard=hard)
                else:
                    hub.resume_job(job_id)
        with self.lock:
            if paused and hard:
                for job_id in hidden:
                    self._interrupt_active(job_id)
            keep = {} if paused or hub is None else hub.active_items()
            still = set() if paused or hub is None else {
                job for job in getattr(hub, "paused_jobs", set()) if job in hidden}
            self.store.pause_hidden(paused, keep_paused=keep, keep_jobs=still)
            self.wake.set()

    def abort_batches(self):
        """取消所有还在排队/运行的对外批量任务。"""
        ids = self.store.hidden_job_ids()
        for job_id in ids:
            self.cancel(job_id)
        return len(ids)

    def set_batch_draining(self, draining):
        self.batches_draining = bool(draining)

    def batch_pause_state(self, job_id):
        """对外批量任务的暂停视图；HTTP 层不再自己拆 hub 状态。"""
        job = self.store.get(job_id)
        if job is None:
            return {"dispatched": False, "paused": bool(self.batches_paused)}
        hub = getattr(getattr(self, "handoff", None), "hub", None)
        dispatched = bool(hub and hub.active_items().get(job_id))
        paused = bool(self.batches_paused) or (
            hub is not None and job_id in getattr(hub, "paused_jobs", set()))
        if not dispatched:
            queued = [item for item in job.get("segments") or []
                      if item.get("status") == "queued"]
            paused = paused or (bool(queued) and all(item.get("queue_paused") for item in queued))
        return {"dispatched": dispatched, "paused": paused}

    def cancel(self, job_id, generation=None):
        with self.lock:
            self.store.cancel(job_id, generation)
            self._interrupt_active(job_id, generation)
            self.workflow_audio.cancelled(job_id, generation)
        # 锁外再撤池子任务：hub.cancel_job 会做账本写入，别占着推理锁。
        self.cancel_pool_for(job_id)

    def retry(self, job_id):
        with self.lock:
            job = self.store.get(job_id)
            for item in job["segments"]:
                if item["status"] in ("failed", "cancelled") and voice_fingerprint(item["voice"]) != item["fingerprint"]:
                    raise VoiceError("VOICE_VERSION_CHANGED", f"第 {item['idx']} 段的模型或参考音频已改变", "恢复原文件后重试，或按新配置重新生成。", "重试")
            self.store.retry(job_id)
            self.wake.set()

    def delete(self, job_id):
        with self.lock:
            if self.store.get(job_id) is None:
                raise VoiceError("JOB_NOT_FOUND", "任务不存在", stage="任务删除")
            self.cancel(job_id)
            self.store.delete(job_id)

    def restore(self, job_id):
        with self.lock:
            if self.store.get(job_id, include_deleted=True) is None:
                raise VoiceError("JOB_NOT_FOUND", "任务不存在", stage="任务恢复")
            self.store.restore(job_id)

    def status(self):
        """界面每一两秒拉一次；这里绝不能长时间持有 self.lock。

        `self.lock` 同时是「取活、暂停、取消」的串行点，生成线程会在锁里做几毫秒的事。
        以前把 `batch.status()`（引擎 IPC）、`config.performance()`（读文件）和
        `store.queued_job_count()`（查库）都写在锁里，实测 `/health`、`/jobs` 会被拖到
        45 秒以上，界面就只剩「连接服务失败: timed out」。所以锁内只搬内存字段，
        慢的几项在锁外取，最坏情况是多显示半秒前的状态。
        """
        with self.lock:
            batch = getattr(self.recognition, "batch_active", None)
            state = {"current": {"job_id": self.current[0], "index": self.current[1]} if self.current else None,
                     "audio_editing": self.audio_editor.active,
                     "recognition": self.recognition.active or ({"batch": batch} if batch else None),
                     "performance_notice": self.performance_notice,
                     **self.execution_snapshot()}
        state["inference"] = self.batch.status(compact=True)
        # 预取线程备好下一批没有、为什么没备成，出问题时只能从这儿看。
        # 替身对象（测试里的假 batch）没有这一项，缺了就算了，别把健康检查带崩。
        pipeline = getattr(self.batch, "pipeline", None)
        if pipeline is not None:
            state["inference"]["pipeline"] = pipeline.snapshot()
        if hasattr(self, "benchmark"):
            state["inference_benchmark"] = self.benchmark.status(compact=True)
        state["performance"] = self.config.performance()
        state["queue"] = self.store.queued_job_count()
        return state

    def batch_idle(self):
        """Worth unloading the batch worker: nothing running and nothing waiting.

        A long job arrives in several batches. Releasing the worker on the short
        idle window between them made every later batch start cold, and the load
        time is what the stall guard used to read as a stuck inference.
        """
        return not self.active and not self.store.pending()

    def release_runners(self):
        if hasattr(self, "batch"):
            self.batch.process.interrupt()
        for runner in self.runners.values():
            runner.interrupt()
        # Retry shared Windows aliases only after all replicas have released their mappings.
        for runner in self.runners.values():
            cleanup = getattr(runner, "cleanup_paths", None)
            if cleanup:
                cleanup()

    def set_performance(self, settings):
        with self.lock:
            if self.active or self.editing_busy:
                raise VoiceError("ENGINE_BUSY", "正在生成音频，请完成或取消后调整并发设置", stage="性能设置")
            self.release_runners()
            self.config.save_performance(settings)
            self.serial_jobs.clear()
            self.performance_notice = ""
            return self.config.performance()

    @property
    def editing_busy(self):
        return (self.audio_editor.gpu_busy or self.recognition.gpu_busy
                or bool(getattr(self.recognition, "batch_active", None))
                or bool(getattr(self, 'benchmark', None) and self.benchmark.gpu_busy))

    def require_idle_engine(self, stage, recognition_owner=False):
        """Call under lock before reserving the engine for editing or recognition."""
        if self.stopping.is_set():
            raise VoiceError("SERVICE_STOPPING", "服务正在停止，请重启后重试", stage=stage)
        recognition_batch = bool(getattr(self.recognition, "batch_active", None))
        busy = (self.active or self.audio_editor.gpu_busy
                or (self.recognition.gpu_busy and not recognition_owner)
                or (recognition_batch and not recognition_owner)
                or bool(getattr(self, 'benchmark', None) and self.benchmark.gpu_busy))
        if busy:
            raise VoiceError("ENGINE_BUSY", "推理引擎正在使用，请完成或取消当前配音、识别或 AI 编辑任务", stage=stage)

    def _capacity(self, job, item):
        if (job["id"], item["generation"]) in self.batch.failures:
            return 1
        if not self.parallel_supported or not item.get("workflow") or item["voice"]["backend"] != "audio_cpp" or job["id"] in self.serial_jobs:
            return 1
        return self.config.performance()["workflow_workers"]

    def _runner(self, slot, capacity):
        if slot not in self.runners:
            root = self.root / "workers" / str(slot)
            for folder in ("logs", "temporary"):
                (root / folder).mkdir(parents=True, exist_ok=True)
            self.runners[slot] = self.runner_factory(root)
        runner = self.runners[slot]
        if isinstance(runner, UnifiedRunner):
            runner.native.cpu_threads = self.config.performance()["cpu_threads"] or min(8, max(1, (os.cpu_count() or 4) // capacity))
        return runner

    def generated_audio(self):
        from .services.dialogue import audio_name, dialogue_id
        result = self.store.generated_audio()
        # One directory read answers "is this clip still on disk" for every row.
        # Asking per row cost 0.3-0.55 ms each through the Windows filter chain,
        # which is seconds of blocking for a library of a few thousand clips.
        present = present_audio(self.root)
        durations = {}
        for item in result:
            voice = item["voice"]
            item["model"] = Path(voice.get("model_dir") or "").name or ("Windows 系统声音" if voice.get("backend") == "windows_sapi" else voice.get("family", "未知模型"))
            mode = (item["provenance"] or {}).get("mode") or voice.get("voice_mode")
            if mode in (None, "auto"):
                mode = "builtin" if voice.get("backend") == "windows_sapi" or voice.get("family") == "kokoro_tts" else "clone" if voice.get("backend") == "index_tts" or voice.get("family") in ("index_tts2", "voxcpm2") else "auto"
            item["mode"] = MODES.get(mode, "自动模式（旧记录）")
            path = self.root / "audio" / item["audio"]
            item["audio_url"] = f"/audio/{item['audio']}"
            item["available"] = item["audio"] in present
            item["source_label"] = dialogue_id(item["source_id"]) if item.get("source_id") else None
            item["audio_label"] = audio_name(item) if item.get("source_id") else item["display_title"]
            if item["duration"] is None and item["available"]:
                # A shared take appears once per record; read its header once.
                if item["audio"] not in durations:
                    try:
                        durations[item["audio"]] = validate_wave(path)["duration"]
                    except VoiceError:
                        durations[item["audio"]] = None
                if durations[item["audio"]] is not None:
                    item["duration"] = durations[item["audio"]]
        return result

    def generated_audio_revision(self):
        """Cheap token for the audio library: it moves when the list changes.

        Aggregates over indexed columns plus one directory stamp, so an unchanged
        poll costs a few milliseconds instead of rebuilding and re-sending every
        record (measured 550 ms and 6 MB for a 4,900-clip library).
        """
        with self.store.lock:
            segments = self.store.db.execute("""SELECT COUNT(*),COALESCE(SUM(s.audio_deleted),0),
                COALESCE(SUM(CASE WHEN s.status='done' AND s.audio IS NOT NULL AND s.audio<>'' THEN 1 ELSE 0 END),0),
                COALESCE(MAX(s.duration),0),COALESCE(MAX(s.created),0)
                FROM segments s JOIN jobs j ON j.id=s.job_id WHERE j.record_only=0 AND j.dispatch_hidden=0""").fetchone()
            jobs = self.store.db.execute("""SELECT COUNT(*),COALESCE(SUM(deleted),0),
                COALESCE(MAX(updated),0) FROM jobs WHERE record_only=0 AND dispatch_hidden=0""").fetchone()
        try:
            stamp = (self.root / "audio").stat().st_mtime_ns
        except OSError:
            stamp = 0
        return hashlib.sha256(repr((tuple(segments), tuple(jobs), stamp)).encode()).hexdigest()[:32]

    def delete_generated_audio(self, ids=None, delete_all=False):
        with self.lock:
            records = self.store.generated_audio()
            wanted = {r["id"] for r in records} if delete_all else set(ids or [])
            unknown = wanted - {r["id"] for r in records}
            if unknown:
                raise VoiceError("AUDIO_NOT_FOUND", "部分音频已删除，请刷新列表后重试", stage="音频删除")
            groups = {}
            for record in records:
                groups.setdefault(record["audio"], []).append(record["id"])
            deleted, errors = [], []
            for filename, references in groups.items():
                selected = wanted.intersection(references)
                if not selected:
                    continue
                # The cache can serve several takes. Delete the file only after its last record.
                if selected == set(references):
                    if not re.fullmatch(r"[0-9a-f]{64}\.wav", filename):
                        errors.append("非法音频文件名，已跳过：" + filename)
                        continue
                    try:
                        path = self.root / "audio" / filename
                        if path.resolve().parent != (self.root / "audio").resolve():
                            raise OSError("音频路径超出管理目录")
                        path.unlink(missing_ok=True)
                    except OSError as exc:
                        errors.append(f"{filename}：{exc}")
                        continue
                    self.store.forget_cache(filename)
                self.store.erase_audio_records(selected)
                deleted.extend(sorted(selected))
            return {"deleted": deleted, "errors": errors}

    def _work(self):
        # Each lane owns its engine process. audio.cpp v0.7.4 serializes one model's
        # requests internally, so concurrent HTTP calls to one engine cannot speed it up.
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="voice-inference") as pool:
            next_cleanup = time.monotonic()
            while not self.stopping.is_set():
                submitted = False
                if time.monotonic() >= next_cleanup:
                    # 过期音频清理搬到调度锁外面做：`release` 要在锁外 unlink，
                    # 而这里如果还压着 `self.lock`，那把锁就是递归的、根本放不掉。
                    # 本机积压 3540 条过期临时音频时，一轮清理能把 /health、批量
                    # 交接一起卡住几十分钟（界面表现就是「连接服务失败: timed out」）。
                    # 剩余很多时 5 秒后再来一轮，平时一分钟一次。
                    answer = self.workflow_audio.expired()
                    next_cleanup = time.monotonic() + (5 if answer.get("more") else 60)
                with self.lock:
                    if not self.stopping.is_set() and not self.editing_busy:
                        cohort = next(iter(self.active.values()), None)
                        if self.batch_idle():
                            self.batch.expire()
                        capacity = cohort["capacity"] if cohort else 4
                        if cohort and cohort["job_id"] in self.serial_jobs:
                            capacity = 1
                        if len(self.active) < capacity:
                            # 空闲时先接手预取批：它已经标成 running，不接就没人
                            # 执行，段会一直挂在「生成中」。接手前照例复查一遍，
                            # 取消/暂停/换代的批直接归还队列，跟批道同一套判据。
                            pipeline = self._pipeline()
                            pending = pipeline.peek() if pipeline is not None and cohort is None else None
                            if pending is not None:
                                if self._prefetch_still_valid(pending):
                                    pipeline.take()
                                    row = pending["items"][0]
                                    self.active[0] = {"job_id": pending["job"]["id"], "index": row["idx"],
                                        "jobs": sorted({str(i.get("job_id") or pending["job"]["id"])
                                                         for i in pending["items"]}),
                                        "generation": row["generation"], "capacity": 1,
                                        "cancelled": pending["cancelled"], "batch": True,
                                        "indices": [i["idx"] for i in pending["items"]]}
                                    self.current = (pending["job"]["id"], row["idx"])
                                    pool.submit(self._execute_batch, 0, pending["job"],
                                                pending["items"], pending["cancelled"], pending)
                                    continue
                                pipeline.discard(pending, 'idle-adopt')
                            task = self.store.next(cohort["job_id"] if cohort else None,
                                                   admitted=lambda j, s: len(self.active) < self._capacity(j, s))
                            if task:
                                job, item = task
                                batch = self.batch.select(self.store, job, item) if not cohort else []
                                if batch:
                                    cancelled = threading.Event()
                                    self.active[0] = {"job_id": job["id"], "index": item["idx"],
                                        "jobs": sorted({str(i.get("job_id") or job["id"]) for i in batch}),
                                        "generation": item["generation"], "capacity": 1, "cancelled": cancelled,
                                        "batch": True, "indices": [i["idx"] for i in batch]}
                                    self.current = (job["id"], item["idx"])
                                    pool.submit(self._execute_batch, 0, job, batch, cancelled)
                                    continue
                                capacity = min(capacity, self._capacity(job, item))
                                # A fallback must release idle replicas before its retry.
                                if capacity == 1:
                                    for lane, runner in self.runners.items():
                                        if lane not in self.active and lane != 0:
                                            runner.interrupt()
                                slot = next(i for i in range(4) if i not in self.active)
                                cancelled = threading.Event()
                                self.active[slot] = {"job_id": job["id"], "index": item["idx"],
                                                     "generation": item["generation"], "capacity": capacity,
                                                     "cancelled": cancelled,
                                                     "inference": self.batch.native_metadata(job['id'], item)}
                                self.current = next((a["job_id"], a["index"]) for a in self.active.values())
                                pool.submit(self._execute, slot, job, item, cancelled, capacity)
                                submitted = True
                if not submitted:
                    self.wake.wait(.1)
                    self.wake.clear()

    def prefetch_batch(self):
        """预取线程的领活：显卡正在算这批时，把下一批先领好、载荷先备齐。

        认领口径和 `_work` 里的合批完全一样（同一个 `store.next` + `batch.select`），
        区别只有两点：不看槽位容量（槽位此时必然被在跑的那批占着），以及备完不开算，
        等批线程收完上一批的瞬间亲手写进管道。任何一环对不上就把行放回队列，让
        `_work` 按老路重新领——预取是加速器，不是第二条真相。
        """
        if self.stopping.is_set() or self.editing_busy or self.batches_draining:
            return None
        # 进程只认「写了就等」的接口时，预取没有任何收益：领了活也交不进管道。
        process = self.batch.process
        if not all(callable(getattr(process, name, None)) for name in ("submit", "collect")):
            return None
        with self.lock:
            if not any(a.get("batch") for a in self.active.values()):
                return None
        batch_backend = self.batch

        def admissible(job, item):
            # 认领之前先排除明显不能合批的头一行：store.next 一旦放行就把行标成
            # running，预取线程没有执行权，标错了只能靠自己收尾，不如不标。
            if item.get("inference_mode") == "native":
                return False
            if (job["id"], item["generation"]) in batch_backend.failures:
                return False
            return not batch_backend.reason and not batch_backend.setup.busy

        task = self.store.next(None, admitted=admissible)
        if not task:
            return None
        job, item = task
        if job["id"] in self.serial_jobs:
            self.store.requeue(job["id"], item["idx"])
            return None
        rows = batch_backend.select(self.store, job, item)
        if not rows:
            self.store.requeue(job["id"], item["idx"])
            return None
        prepared = None
        try:
            prepared = self._prepare_batch(job, rows, threading.Event())
        except Exception:
            prepared = None
        # 纯缓存命中的批没有 GPU 时间可重叠，占着流水线只会挡后面的真活。
        if prepared is None or prepared["cached_all"]:
            self.requeue_batch({"job": job, "items": rows})
            return None
        return prepared

    def requeue_batch(self, prepared):
        """把一批预取段放回队列。`requeue` 只认 running，取消掉的不会复活。"""
        job = prepared.get("job") or {}
        for item in prepared.get("items") or []:
            try:
                self.store.requeue(str(item.get("job_id") or job.get("id") or ""), item["idx"])
            except (OSError, ValueError):
                pass

    def _execute(self, slot, job, item, cancelled, capacity):
        job_id, index = job["id"], item["idx"]
        voice, fingerprint = item["voice"], item["fingerprint"]
        temporary = self.root / "temporary" / f"{job_id}-{index}.wav"
        inference_started = None
        generation_seconds = None
        try:
            with self.lock:
                if cancelled.is_set() or self.stopping.is_set():
                    return
                runner = self._runner(slot, capacity)
                # 纯批量从机没有原生引擎：**真实**统一引擎缺可执行文件时立刻
                # 失败并说清，绝不进入引擎启动的 120 秒等待与随后的重试循环——
                # 那会把槽位和推理锁一起挂死（真机表现：一条 generating 的僵尸
                # 槽位，队列全不动，连取消都拿不到锁）。测试里的假 runner 没有
                # native 引擎，不该被这条守卫误伤。
                text_voice = item["voice"]
                if (getattr(runner, "native", None) is not None
                        and text_voice.get("backend") == "audio_cpp"
                        and not Path(str(text_voice.get("engine_executable") or "")).is_file()):
                    raise VoiceError("ENGINE_MISSING",
                                     "这台电脑没有安装原生推理引擎，这条只能走批量后端",
                                     "把任务整批派给有批量环境的机器，或在本机「设置 → 引擎」里安装推理程序。",
                                     "推理")
            if voice_fingerprint(voice) != fingerprint:
                raise VoiceError("VOICE_VERSION_CHANGED", "排队期间模型或参考音频发生变化", "恢复原文件或按新配置提交任务。", "配置检查")

            key = hashlib.sha256((fingerprint + "\n" + item["text"]).encode("utf-8")).hexdigest()
            transient = item["audio_storage"] == "temporary"
            if transient:
                key = hashlib.sha256(f"{job_id}:{index}:{key}".encode("ascii")).hexdigest()
            elif item.get("force_generate"):
                key = hashlib.sha256(f"take:{job_id}:{index}:{key}".encode("ascii")).hexdigest()
            output = (self.workflow_audio.root if transient else self.root / "audio") / f"{key}.wav"
            cached = False
            with self.lock:
                cache = None if transient or item.get("force_generate") else self.store.cache_get(key)
                if cache:
                    try:
                        details = validate_wave(output)
                        cached = cache["checksum"] == file_digest(str(output))
                    except Exception:
                        cached = False
                if cached and not self.stopping.is_set() and not cancelled.is_set():
                    self.store.finish(job_id, index, audio=output.name, cached=True, duration=details["duration"], generation_seconds=0.0,
                                      inference=self.batch.native_metadata(job_id, item))
                    self.execution_finished(slot, 'done', cached=True)
                    return
            if not cached:
                # Include engine/model loading in generate(), but exclude queueing
                # and persistence. A monotonic clock tolerates system clock changes.
                inference_started = perf_counter()
                self.batch.process.interrupt()
                self.execution_phase(slot, 'generating')
                runner.generate({"voice": voice, "fingerprint": fingerprint,
                                      "text": item["text"], "output": str(temporary),
                                      "job_id": job_id, "index": index}, cancelled)
                details = validate_wave(temporary)
                # Engines differ in how much silence they put in front of the
                # voice (voxcpm2 0-0.4 s, index_tts2 ~0.3 s, kokoro ~0.42 s), so
                # the cut happens here, once, for every backend.
                if self.config.trim_silence() and trim_leading_silence(temporary):
                    details = validate_wave(temporary)
                generation_seconds = max(0.0, perf_counter() - inference_started)
                with self.lock:
                    if self.stopping.is_set() or cancelled.is_set():
                        return
                    os.replace(temporary, output)
                    if not transient:
                        self.store.cache_put(key, output, file_digest(str(output)))
                    self.store.finish(job_id, index, audio=output.name, cached=False, duration=details["duration"], generation_seconds=generation_seconds,
                                      inference=self.batch.native_metadata(job_id, item))
                    self.execution_finished(slot, 'done')
        except Exception as exc:
            if inference_started is not None and generation_seconds is None:
                generation_seconds = max(0.0, perf_counter() - inference_started)
            error = describe_error(exc, "推理")
            error["log"] = f"/logs/{job_id}/{index}"
            log = {"job_id": job_id, "index": index, "text": item["text"], "timestamp": item["timestamp"],
                   "voice": voice, "error": error,
                   "traceback": getattr(exc, "engine_traceback", "") or traceback.format_exc()}
            atomic_json(self.root / "logs" / f"{job_id}-{index}.json", log)
            with self.lock:
                if not self.stopping.is_set() and not cancelled.is_set():
                    # 显存不足和「引擎进程没了」是同一种现场：GPU 被复位时 CUDA 上下文先死，
                    # 服务侧只拿到一个管道/连接错误。两者都值得再试一次（先降成单实例），
                    # 否则整批里那些只差一步的段会被一次环境抖动判死。
                    recoverable = error["code"] in ("GPU_OUT_OF_MEMORY", "ENGINE_EXITED", "ENGINE_PATH_STALE")
                    if recoverable and item.get("workflow") and self.active[slot]["capacity"] > 1 and (job_id, index) not in self.oom_retried:
                        self.serial_jobs.add(job_id)
                        self.oom_retried.add((job_id, index))
                        self.performance_notice = ("批量并发遇到显存不足，当前任务已降为单实例，失败片段自动重试一次。"
                                                   if error["code"] == "GPU_OUT_OF_MEMORY" else
                                                   "推理引擎中断，当前任务已降为单实例，失败片段自动重试一次。")
                        self.store.requeue(job_id, index)
                    else:
                        self.store.finish(job_id, index, error=error, generation_seconds=generation_seconds,
                                          inference=self.batch.native_metadata(job_id, item))
                        self.execution_finished(slot, 'failed')
        finally:
            temporary.unlink(missing_ok=True)
            with self.lock:
                if cancelled.is_set():
                    # hard 暂停与取消共用 cancelled；取消已把行改成 cancelled，
                    # requeue 只认 running，所以这里只把暂停中的行放回队列。
                    self.store.requeue(job_id, index)
                    self.execution_finished(slot, 'cancelled')
                self.active.pop(slot, None)
                self.current = next(((a["job_id"], a["index"]) for a in self.active.values()), None)
                self.wake.set()

    def close(self):
        with self.lock:
            self.stopping.set()
            for active in self.active.values():
                active["cancelled"].set()
            pipeline = getattr(self.batch, "pipeline", None) if hasattr(self, "batch") else None
            if pipeline is not None:
                pipeline.stop()
                pipeline.drain()
            self.release_runners()
            self.wake.set()
        self.batch.setup.close()
        self.benchmark.close()
        self.models.close()
        self.dispatch_agent.stop()
        self.dispatch_selftest.stop()
        self.local_worker.stop()
        self.handoff.stop()
        self.pull.close()
        self.audio_editor.close()
        self.translation.close()
        self.recognition.close()
        self.thread.join(timeout=20)
        if self.thread.is_alive():
            raise RuntimeError("推理队列仍在退出中，不能关闭任务数据库")
        self.store.close()
        self.service_lock.close()
