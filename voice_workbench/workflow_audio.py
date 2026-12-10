"""Temporary workflow delivery, isolated from the desktop's persistent cache."""
from collections import defaultdict
from pathlib import Path
import re
import threading
import time

from .errors import VoiceError


class WorkflowAudio:
    # The reference scan walks every distinct voice in the library. It used to
    # run once per delivered clip, so an 8-clip workflow batch paid it 8 times;
    # on a 57k-row library that held the store lock long enough to leave the
    # scheduler's next batch waiting while the GPU was idle. The answer only
    # changes when the config or the segment table changes, so keep it briefly.
    REFERENCE_TTL = 60.0
    # 一轮过期清理最多处理多少个音频组。见 `expired()`。
    MAX_PER_PASS = 500

    def __init__(self, manager):
        self.manager = manager
        self.root = manager.root / "workflow-audio"
        self.root.mkdir(exist_ok=True)
        self._reference_lock = threading.Lock()
        self._reference_key = None
        self._reference_at = 0.0
        self._reference_cache = set()

    def path(self, record):
        filename = record["audio"]
        if not re.fullmatch(r"[0-9a-f]{64}\.wav", filename or ""):
            raise VoiceError("WORKFLOW_AUDIO_NOT_FOUND", "临时音频不存在", stage="工作流音频")
        folder = self.root if record["audio_storage"] == "temporary" else self.manager.root / "audio"
        path = folder / filename
        if path.resolve().parent != folder.resolve() or path.is_symlink():
            raise VoiceError("WORKFLOW_AUDIO_NOT_FOUND", "音频路径超出管理目录", stage="工作流音频")
        return path

    def lookup(self, filename):
        with self.manager.lock:
            records = self.manager.store.workflow_audio_records(filename=filename)
            if not records:
                raise VoiceError("WORKFLOW_AUDIO_NOT_FOUND", "临时音频已清理或不存在", stage="工作流音频")
            record = records[0]
            path = self.path(record)
            if not path.is_file():
                raise VoiceError("WORKFLOW_AUDIO_NOT_FOUND", "临时音频已清理或不存在", stage="工作流音频")
            return path, bool(record["delivery_ack"])

    def release(self, records, reason):
        """Keep all snapshots; unlink a file only after its last owning record."""
        if not records:
            return {"released": [], "errors": []}
        groups = defaultdict(list)
        for record in records:
            groups[(record["audio"], record["audio_storage"])].append(record)
        # Read before taking the lock: this walks every distinct voice in the
        # library (368 ms over 57k rows on this machine) while the scheduler is
        # waiting to place the next batch. The answer is conservative by design
        # -- a stale superset only postpones one delete to the next sweep, it can
        # never unlink a clip that is still referenced.
        references = self._reference_paths()
        released, errors, completed, caches = [], [], [], []
        pending_unlinks = []
        with self.manager.lock:
            # 引用关系一次批量问完，仍在锁内：逐条问 = 每组一次全表扫描（本机积压
            # 3540 组，实测 0.7 秒/组，一轮要把调度锁按住四十分钟，批量停在
            # checking、界面报「连接服务失败: timed out」）；有了索引，批量 IN 一次
            # 几十毫秒，问完再决定，也就不会有「问完到删除之间新段认领了这个文件」
            # 的窗口。
            try:
                holders = self.manager.store.audio_reference_groups(groups)
            except (OSError, ValueError):
                holders = None
            for (filename, storage), selected in groups.items():
                ids = {f"{r['job_id']}:{r['idx']}" for r in selected}
                if holders is None:
                    # 批量查询失败就退回逐条问：宁可慢，不能把还有人用的文件删掉。
                    remaining = self.manager.store.audio_references(filename, storage) - ids
                else:
                    remaining = holders.get((filename, storage), set()) - ids
                try:
                    path = self.path(selected[0])
                except (OSError, VoiceError) as exc:
                    errors.append(f"{filename}：{exc}")
                    continue
                if not remaining and path.resolve() not in references:
                    # Do not unlink while holding manager.lock: Windows
                    # Defender or an open player can make unlink slow, and then
                    # every /health and workflow request queues behind it.
                    pending_unlinks.append((path, filename, storage, selected, ids))
                else:
                    completed.extend(selected)
                    released.extend(sorted(ids))

        for path, filename, storage, selected, ids in pending_unlinks:
            try:
                path.unlink(missing_ok=True)
                if storage == "permanent":
                    caches.append(filename)
                completed.extend(selected)
                released.extend(sorted(ids))
            except OSError as exc:
                errors.append(f"{filename}：{exc}")

        if completed:
            with self.manager.lock:
                self.manager.store.release_workflow_audio(completed, reason, caches)
        return {"released": released, "errors": errors}

    def _reference_paths(self):
        # Legacy configurations sometimes used a generated clip directly as a
        # cloning reference. Preserve that asset even after its workflow record.
        #
        # `reference_audio_paths()` is the expensive half: it scans every
        # distinct voice JSON in the segment table. Cache the combined answer
        # against the config mtime and the newest segment row, so each delivery
        # in one workflow batch does not repeat the scan.
        config = self.manager.config.read()
        try:
            config_stamp = Path(self.manager.config.path).stat().st_mtime_ns
        except (OSError, TypeError, AttributeError):
            config_stamp = 0
        try:
            segment_stamp = self.manager.store.reference_stamp()
        except (AttributeError, TypeError):
            segment_stamp = None
        key = (config_stamp, segment_stamp)
        now = time.monotonic()
        with self._reference_lock:
            if key == self._reference_key and now - self._reference_at < self.REFERENCE_TTL:
                return set(self._reference_cache)
            pending = [config]
            raw = set()
            while pending:
                value = pending.pop()
                if isinstance(value, dict):
                    for field in ("reference_audio", "emotion_reference_audio"):
                        reference = value.get(field)
                        if isinstance(reference, str) and reference:
                            raw.add(reference)
                    pending.extend(v for v in value.values() if isinstance(v, (dict, list)))
                elif isinstance(value, list):
                    pending.extend(value)
            answer = {Path(value).resolve() for value in raw} | self.manager.store.reference_audio_paths()
            self._reference_key, self._reference_at = key, now
            self._reference_cache = set(answer)
            return answer

    def delivered(self, filename):
        # Idempotent so a lost acknowledgement can be retried without regeneration.
        return self.release(self.manager.store.workflow_audio_records(filename=filename), "delivered")

    def expired(self):
        """一轮只清一口，并告诉调用方还剩多少。

        积压几千条时（本机实测 3540 条过期临时音频），一次性全清会把调度锁占住
        好几秒——正好卡在批与批之间。分批跑、剩余多的时候让队列线程隔几秒再来一
        轮，既不饿着生成，积压也能在一分钟内排干。
        """
        records = self.manager.store.workflow_audio_records(expired=True)
        records.sort(key=lambda record: record["audio_expires"] or 0)
        batch, more = records[:self.MAX_PER_PASS], len(records) > self.MAX_PER_PASS
        answer = self.release(batch, "expired")
        answer["pending"] = len(records) - len(batch) if more else 0
        answer["more"] = more
        return answer

    def cancelled(self, job_id, generation=None):
        records = self.manager.store.workflow_audio_records(job_id=job_id, generation=generation)
        return self.release(records, "cancelled")

    def cleanup_all(self):
        with self.manager.lock:
            busy = any(j["record_only"] and j["status"] in ("queued", "running")
                       for j in self.manager.store.list(100000, include_workflow=True))
        if busy:
            raise VoiceError("ENGINE_BUSY", "工作流仍在生成，请完成或停止后清理", stage="工作流音频清理")
        return self.release(self.manager.store.workflow_audio_records(), "history_cleanup")
