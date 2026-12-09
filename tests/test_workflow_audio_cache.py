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

    def reference_stamp(self):
        return self.stamp

    def reference_audio_paths(self):
        self.calls += 1
        return {self.reference}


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
