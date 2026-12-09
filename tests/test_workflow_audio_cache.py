"""Repeated workflow deliveries must not rescan every voice in the library."""
from pathlib import Path
import json
import threading
import time

from voice_workbench.workflow_audio import WorkflowAudio


class _Config:
    def __init__(self, path, data):
        self.path = path
        self.data = data

    def read(self):
        return self.data


class _Store:
    def __init__(self, reference):
        self.reference = reference
        self.calls = 0
        self.stamp = 1
        self.released = []

    def reference_stamp(self):
        return self.stamp

    def reference_audio_paths(self):
        self.calls += 1
        return {self.reference}

    def audio_references(self, filename, storage):
        return {"job:1"}

    def release_workflow_audio(self, records, reason, caches):
        self.released.extend(records)


class _Manager:
    def __init__(self, root, reference):
        self.root = root
        self.lock = threading.RLock()
        self.config_path = root / "config.json"
        self.config = _Config(self.config_path, {"voice": {"reference_audio": str(reference)}})
        self.store = _Store(reference)


def test_reference_scan_is_reused_until_config_or_segments_change(tmp_path):
    reference = tmp_path / "reference.wav"
    reference.write_bytes(b"RIFF")
    manager = _Manager(tmp_path, reference)
    manager.config_path.write_text(json.dumps(manager.config.data), encoding="utf-8")
    audio = WorkflowAudio(manager)

    first = audio._reference_paths()
    second = audio._reference_paths()
    assert first == second == {reference.resolve()}
    assert manager.store.calls == 1

    # A new segment changes the cheap stamp; the next release must refresh.
    manager.store.stamp = 2
    audio._reference_paths()
    assert manager.store.calls == 2

    # A config rewrite alone also invalidates the cached set.
    time.sleep(0.002)
    manager.config_path.write_text("{}", encoding="utf-8")
    audio._reference_paths()
    assert manager.store.calls == 3


def test_release_does_not_hold_manager_lock_while_unlinking(tmp_path, monkeypatch):
    """A slow Windows unlink must not make /health wait behind the manager lock."""
    reference = tmp_path / "reference.wav"
    reference.write_bytes(b"RIFF")
    manager = _Manager(tmp_path, reference)
    manager.config_path.write_text(json.dumps(manager.config.data), encoding="utf-8")
    audio = WorkflowAudio(manager)
    filename = "a" * 64 + ".wav"
    clip = audio.root / filename
    clip.write_bytes(b"RIFF")
    record = {
        "audio": filename,
        "audio_storage": "temporary",
        "job_id": "job",
        "idx": 1,
    }

    started = threading.Event()
    finish = threading.Event()
    original_unlink = Path.unlink

    def slow_unlink(self, missing_ok=False):
        started.set()
        finish.wait(2)
        return original_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", slow_unlink)
    worker = threading.Thread(target=lambda: audio.release([record], "delivered"))
    worker.start()
    assert started.wait(2), "release never reached unlink"

    # If release still held manager.lock, this acquisition would block until
    # finish is set and the test would fail here instead of exercising health.
    acquired = manager.lock.acquire(timeout=1)
    if acquired:
        manager.lock.release()
    finish.set()
    worker.join(3)
    assert acquired, "manager.lock was held during unlink"
    assert not worker.is_alive()
    assert manager.store.released == [record]
    assert not clip.exists()
