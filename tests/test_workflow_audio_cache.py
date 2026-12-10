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

    def audio_reference_groups(self, pairs):
        # 批量口径：一次问完，答案与逐条问一致。
        self.group_calls = getattr(self, "group_calls", 0) + 1
        return {(str(audio), str(storage)): {"job:1"} for audio, storage in pairs}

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


class _SweepStore(_Store):
    """过期清理的替身：只许批量问引用，逐条问就报错。"""

    def __init__(self, reference, records):
        super().__init__(reference)
        self.records = records
        self.group_calls = 0
        self.per_file_calls = 0

    def workflow_audio_records(self, *, expired=False, **kwargs):
        return list(self.records) if expired else []

    def audio_reference_groups(self, pairs):
        self.group_calls += 1
        return {(str(audio), str(storage)): set() for audio, storage in pairs}

    def audio_references(self, filename, storage):
        self.per_file_calls += 1
        raise AssertionError("过期清理不许再逐条扫全表")


def test_expired_sweep_asks_for_references_once_and_caps_one_pass(tmp_path):
    """一轮清理一次批量查询、最多处理 MAX_PER_PASS 组，剩下的下一轮再来。"""
    reference = tmp_path / "reference.wav"
    reference.write_bytes(b"RIFF")
    records = [{"audio": f"{index:064x}.wav", "audio_storage": "temporary",
                "job_id": f"job{index}", "idx": 1, "audio_expires": 1000 + index}
               for index in range(WorkflowAudio.MAX_PER_PASS + 7)]
    manager = _Manager(tmp_path, reference)
    manager.config_path.write_text(json.dumps(manager.config.data), encoding="utf-8")
    manager.store = _SweepStore(reference, records)
    audio = WorkflowAudio(manager)

    answer = audio.expired()
    assert len(answer["released"]) == WorkflowAudio.MAX_PER_PASS, len(answer["released"])
    assert answer["more"] is True and answer["pending"] == 7
    assert manager.store.group_calls == 1, "一轮清理只许问一次引用"
    assert manager.store.per_file_calls == 0


def test_audio_reference_groups_matches_per_file_lookup(tmp_path):
    from voice_workbench.store import Store
    store = Store(tmp_path / "data")
    first = store.create("甲", {"id": "v"}, "fp", [{"text": "一"}, {"text": "二"}])
    second = store.create("乙", {"id": "v"}, "fp", [{"text": "三"}])
    with store.lock, store.db:
        store.db.execute("UPDATE segments SET audio='aa.wav', audio_storage='permanent' WHERE job_id=?", (first,))
        store.db.execute("UPDATE segments SET audio='aa.wav', audio_storage='temporary' WHERE job_id=?", (second,))
    pairs = [("aa.wav", "permanent"), ("aa.wav", "temporary"), ("none.wav", "permanent")]
    groups = store.audio_reference_groups(pairs)
    assert set(groups) == set(pairs)
    for name, storage in pairs:
        assert groups[(name, storage)] == store.audio_references(name, storage)
    assert groups[("aa.wav", "permanent")] == {f"{first}:1", f"{first}:2"}
    assert groups[("aa.wav", "temporary")] == {f"{second}:1"}
    assert store.audio_reference_groups([]) == {}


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
