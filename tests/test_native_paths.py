import errno
import json
import mmap
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from voice_workbench.audio_cpp import AudioCppRunner
from voice_workbench.native_paths import STALE_AFTER_DAYS, NativePaths, stable_alias_root
from voice_workbench.manager import Manager
from test_model_capabilities import kokoro
from voice_workbench.schemas import VoiceConfig

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows path compatibility")


def test_unicode_model_and_sidecars_use_hard_links_cleanup_preserves_original(tmp_path):
    folder = tmp_path / "中文模型"
    folder.mkdir()
    model = folder / "权重.gguf"
    model.write_bytes(b"GGUF original weights")
    (folder / "config.json").write_text('{"source":"original"}')
    (folder / "speech_tokenizer").mkdir()
    sidecar = folder / "speech_tokenizer/config.json"
    sidecar.write_text('{"speech":true}')
    paths = NativePaths()
    alias = Path(paths.model(model))
    assert str(alias).isascii() and os.path.samefile(alias, model)
    assert os.path.samefile(alias.parent / "speech_tokenizer/config.json", sidecar)
    config = paths.config({"models": [{"path": str(alias)}]})
    assert str(config).isascii() and json.loads(config.read_text())["models"][0]["path"] == str(alias)
    root = paths.root
    paths.close()
    assert not root.exists()
    assert model.read_bytes() == b"GGUF original weights" and sidecar.is_file()
    paths.close()  # A repeated shutdown is harmless.


def test_cross_volume_alias_uses_ascii_model_ancestor_then_removes_its_own_directory(tmp_path, monkeypatch):
    folder = tmp_path / "中文模型"
    folder.mkdir()
    model = folder / "weights.gguf"
    model.write_bytes(b"GGUF original")
    original_link, attempts = os.link, []
    def cross_drive_once(source, target):
        attempts.append(target)
        if len(attempts) == 1:
            raise OSError(errno.EXDEV, "cross volume")
        original_link(source, target)
    monkeypatch.setattr(os, "link", cross_drive_once)
    paths = NativePaths()
    alias = Path(paths.model(model))
    assert alias.parent.parent == tmp_path and str(alias).isascii()
    assert os.path.samefile(alias, model) and len(paths.roots) == 2
    paths.close()
    assert not alias.parent.exists() and model.is_file()
    assert list(tmp_path.iterdir()) == [folder]


def test_ascii_model_does_not_create_a_link(tmp_path, monkeypatch):
    model = tmp_path / "model.gguf"
    model.write_bytes(b"GGUF")
    monkeypatch.setattr(os, "link", lambda *args: pytest.fail("ASCII paths should remain unchanged"))
    paths = NativePaths()
    assert paths.model(model) == str(model)
    paths.close()


def test_runner_reuses_native_model_path_and_removes_it_after_stopping_process(tmp_path, monkeypatch):
    folder = tmp_path / "中文配置"
    folder.mkdir()
    voice = VoiceConfig(**{**kokoro(folder), "id": "kokoro", "name": "test", "python": sys.executable,
                          "engine_executable": sys.executable, "device": "cpu"}).model_dump()
    launches = []
    class Process:
        returncode = None
        def poll(self):return self.returncode
        def kill(self):self.returncode = 0
        def wait(self, timeout=None):return 0
    def launch(command, **kwargs):
        config = Path(command[2])
        launches.append((config, json.loads(config.read_text())))
        return Process()
    class Client:
        def __init__(self, **kwargs):pass
        def __enter__(self):return self
        def __exit__(self, *args):pass
        def get(self, url):
            class Response:status_code = 200
            return Response()
    monkeypatch.setattr("voice_workbench.audio_cpp.subprocess.Popen", launch)
    monkeypatch.setattr("voice_workbench.audio_cpp.httpx.Client", Client)
    runner = AudioCppRunner(tmp_path / "data")
    runner.start(voice, threading.Event())
    native_config, config = launches[0]
    alias = Path(config["models"][0]["path"])
    assert str(native_config).isascii() and os.path.samefile(alias, voice["model_dir"])
    runner.start({**voice, "native_voice": "af_heart"}, threading.Event())
    assert len(launches) == 1
    runner.interrupt()
    assert not alias.exists() and not native_config.exists()
    assert Path(voice["model_dir"]).is_file()


def test_process_launch_failure_releases_aliases_and_log_handle(tmp_path, monkeypatch):
    folder = tmp_path / "中文配置"
    folder.mkdir()
    voice = VoiceConfig(**{**kokoro(folder), "id": "kokoro", "name": "test", "python": sys.executable,
                          "engine_executable": sys.executable, "device": "cpu"}).model_dump()
    roots = []
    caller = threading.get_ident()
    real_popen = subprocess.Popen
    def fail(command, **kwargs):
        # Another background worker (engine reader, metrics, updater) may hit
        # the globally patched Popen while this test runs. Only intercept the
        # launch this test triggers, and let unrelated threads use the real one.
        if threading.get_ident() != caller:
            return real_popen(command, **kwargs)
        roots.append(Path(command[2]).parent)
        raise OSError("missing executable dependency")
    monkeypatch.setattr("voice_workbench.audio_cpp.subprocess.Popen", fail)
    runner = AudioCppRunner(tmp_path / "data")
    with pytest.raises(OSError, match="missing executable"):
        runner.start(voice, threading.Event())
    assert runner.native_paths is None and runner.log_handle is None
    assert roots and not roots[0].exists(), roots
    assert Path(voice["model_dir"]).is_file()


def test_shared_mapping_defers_only_owned_aliases_and_retries_after_all_runners_stop(tmp_path, monkeypatch):
    folder = tmp_path / "中文模型"
    folder.mkdir()
    model = folder / "权重.gguf"
    original = b"GGUF original weights"
    model.write_bytes(original)
    first, second = AudioCppRunner(tmp_path / "one"), AudioCppRunner(tmp_path / "two")
    first.native_paths, second.native_paths = NativePaths(), NativePaths()
    first_root, second_root = first.native_paths.root, second.native_paths.root
    alias = Path(first.native_paths.model(model))
    other = Path(second.native_paths.model(model))
    stream = other.open("rb")
    mapping = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)
    # Windows only refuses to unlink the LAST hard link of a mapped inode. Here the
    # weights keep three links (original plus both aliases), so the kernel happily
    # drops an alias. Refuse it explicitly while the other lane still maps the file
    # so the retry path is what the test actually exercises, not NTFS luck.
    real_unlink = Path.unlink
    def unlink(self, *args, **kwargs):
        if self == alias and not process.stopped:
            raise PermissionError(32, "The process cannot access the file because it is being used by another process")
        return real_unlink(self, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", unlink)
    class MappedProcess:
        stopped = False
        def poll(self): return 0 if self.stopped else None
        def kill(self):
            mapping.close()
            stream.close()
            self.stopped = True
        def wait(self, timeout=None): return 0
    process = second.process = MappedProcess()
    try:
        first.interrupt()
        assert not process.stopped  # Cancelling one lane must not stop another.
        assert alias.exists() and first.pending_paths
        assert model.read_bytes() == original
        manager = Manager.__new__(Manager)
        manager.runners = {0: first, 1: second}
        manager.release_runners()
        assert process.stopped and second.process is None
        assert not first.pending_paths and not second.pending_paths
        assert not first_root.exists() and not second_root.exists()
        assert model.read_bytes() == original
    finally:
        if not process.stopped:
            process.kill()
        first.interrupt()
        second.interrupt()


def unicode_model(tmp_path):
    folder = tmp_path / "中文模型"
    folder.mkdir(exist_ok=True)
    model = folder / "权重.gguf"
    model.write_bytes(b"GGUF stable alias")
    return model


def test_stable_alias_root_keeps_aliases_out_of_temp(tmp_path):
    """别名建在数据目录的英文祖先下，`%TEMP%` 被清理不会再带走正在用的模型。"""
    data = tmp_path / "data"
    data.mkdir()
    stable = stable_alias_root(data)
    assert stable is not None and str(stable).isascii() and stable.name == "shengjian-native"
    model = unicode_model(tmp_path)
    paths = NativePaths(stable)
    alias = Path(paths.model(model))
    assert alias.parent == paths.root and paths.root.parent.name == "aliases"
    assert os.path.samefile(alias, model)
    assert paths.close() and not paths.root.exists() and stable.is_dir()


def test_alias_purged_outside_is_rebuilt_instead_of_staying_dead(tmp_path):
    """别名被外部清掉（存储感知、手工清目录）后，下一次准备路径要能重新链上。"""
    stable = stable_alias_root(tmp_path)
    model = unicode_model(tmp_path)
    paths = NativePaths(stable)
    alias = Path(paths.model(model))
    alias.unlink()
    again = Path(paths.model(model))
    assert again == alias and os.path.samefile(again, model)
    # 名字被别的内容占了也要换回真身，否则引擎读到的是垃圾。
    alias.write_bytes(b"stale")
    assert os.path.samefile(Path(paths.model(model)), model)
    paths.close()


def test_two_engines_on_one_data_dir_get_their_own_alias_folder(tmp_path):
    stable = stable_alias_root(tmp_path)
    model = unicode_model(tmp_path)
    first, second = NativePaths(stable), NativePaths(stable)
    try:
        assert first.root != second.root
        assert os.path.samefile(Path(first.model(model)), Path(second.model(model)))
        assert len(first.roots) == len(second.roots) == 1
    finally:
        first.close()
        second.close()
    assert not first.root.exists() and not second.root.exists()


def test_sweep_clears_only_crash_leftovers_past_the_grace_period(tmp_path):
    stable = stable_alias_root(tmp_path)
    (stable / "aliases").mkdir(parents=True, exist_ok=True)
    old, fresh = stable / "aliases" / "deadbeef", stable / "aliases" / "cafebabe"
    for folder in (old, fresh):
        folder.mkdir()
    stamp = time.time() - (STALE_AFTER_DAYS + 1) * 86400
    os.utime(old, (stamp, stamp))
    try:
        paths = NativePaths(stable)
        assert not old.exists() and fresh.exists() and paths.root.exists()
        paths.close()
        assert fresh.exists()
    finally:
        import shutil
        shutil.rmtree(fresh, ignore_errors=True)


def test_fallback_to_temp_when_no_stable_root_is_given(tmp_path):
    """没传稳定根时行为不变：一次实例一个临时目录，close 即删。"""
    paths = NativePaths()
    try:
        assert str(paths.root).startswith(str(Path(tempfile.gettempdir())))
    finally:
        paths.close()
    assert not paths.root.exists()
