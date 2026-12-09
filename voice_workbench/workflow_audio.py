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
        # Read before taking the lock: this walks every distinct voice in the
        # library (368 ms over 57k rows on this machine) while the scheduler is
        # waiting to place the next batch. The answer is conservative by design
        # -- a stale superset only postpones one delete to the next sweep, it can
        # never unlink a clip that is still referenced.
        references = self._reference_paths()
        released, errors, completed, caches = [], [], [], []
        pending_unlinks = []
        with self.manager.lock:
            groups = defaultdict(list)
            for record in records:
                groups[(record["audio"], record["audio_storage"])].append(record)
            for (filename, storage), selected in groups.items():
                ids = {f"{r['job_id']}:{r['idx']}" for r in selected}
                remaining = self.manager.store.audio_references(filename, storage) - ids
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
        return self.release(self.manager.store.workflow_audio_records(expired=True), "expired")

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
