"""主仆模式：清单取舍、断点续传、以及交接之后的路径改写。

这里不碰真实生产库，全部用 tmp_path 造一份缩小版：一个被引用的 gguf、
一个不被引用的版本目录、一份带 WAL 的数据库，足以把每条规则逼出来。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import urllib.request

import pytest

from voice_workbench.handoff import client as handoff_client
from voice_workbench.handoff import manifest as handoff_manifest
from voice_workbench.handoff import server as handoff_server


def write(path: Path, data=b"x", text=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if text is not None:
        path.write_text(text, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


def write_wav(path: Path, seconds=1.5, rate=16000):
    """A real silent WAV: check_voice validates the header and the duration."""
    import wave

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(b"\0\0" * int(seconds * rate))
    return path


@pytest.fixture
def master(tmp_path):
    """A miniature production tree: program, models, voices, library, venv."""
    data = tmp_path / "master" / "data"
    install = tmp_path / "master" / "install"
    write(install / "声笺.exe", b"MZ" + b"\0" * 64)
    write(install / "声笺服务.exe", b"MZ" + b"\0" * 32)
    write(install / "_internal" / "python312.dll", b"\0" * 256)
    write(install / "program-files.json", text='{"schema":1,"version":"0.7.81"}')
    write(install / "data" / "tasks.sqlite3", b"legacy in-place layout")

    write_wav(data / "voices" / "ref.wav")
    write(data / "audio" / "out.wav", b"RIFF" + b"\0" * 400)
    write(data / "logs" / "noise.log", b"no")
    write(data / "runtime" / "qwen-batch" / "pip-cache" / "cache.whl", b"no")

    weight = write(data / "models" / "qwen-batch" / "1.7B" / "rev-a" / "model.safetensors", b"\0" * 500)
    write(data / "models" / "qwen-batch" / "1.7B" / "rev-a" / "config.json", text="{}")
    # 0.6B 是另一套完整权重，设置里指向 1.7B 时它不该被搬走。
    spare = write(data / "models" / "qwen-batch" / "0.6B" / "rev-b" / "model.safetensors", b"\0" * 500)
    used = write(data / "models" / "versions" / "aaaaaaaaaaaaaaaa" / "qwen3-tts.gguf", b"GGUF" + b"\0" * 90)
    unused = write(data / "models" / "versions" / "bbbbbbbbbbbbbbbb" / "other.gguf", b"GGUF" + b"\0" * 90)
    engine = write(data / "runtime" / "v0.7.4-cuda-1" / "audiocpp_server.exe", b"MZ" + b"\0" * 20)
    idle = write(data / "runtime" / "v0.9.1-cuda-2" / "audiocpp_server.exe", b"MZ" + b"\0" * 20)

    venv = data / "runtime" / "qwen-batch" / "env-cuda"
    write(venv / "pyvenv.cfg", text=(
        f"home = {data}\\runtime\\qwen-batch\\python\n"
        f"executable = {data}\\runtime\\qwen-batch\\python\\python.exe\n"
        "version = 3.12.14\n"))

    voice = {"id": "voice-1", "name": "御姐", "backend": "audio_cpp", "family": "qwen3_tts",
             "reference_audio": str(data / "voices" / "ref.wav"), "model_dir": str(used),
             "engine_executable": str(engine), "device": "cuda", "language": "zh"}
    write(data / "config.json", text=json.dumps({
        "voices": [voice], "references": [{"id": "r", "name": "参考", "reference_audio": str(data / "voices" / "ref.wav")}],
        "batch_inference": {"python": str(venv / "Scripts" / "python.exe"), "model_dir": str(weight.parent),
                            "source_model": str(used), "device": "cuda"},
    }, ensure_ascii=False, indent=2))

    with sqlite3.connect(data / "tasks.sqlite3") as db, db:
        db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, voice TEXT)")
        db.execute("CREATE TABLE segments (job_id TEXT, idx INTEGER, voice TEXT, provenance TEXT)")
        db.execute("CREATE TABLE cache (key TEXT PRIMARY KEY, path TEXT)")
        db.execute("INSERT INTO jobs VALUES (?,?)", ("j", json.dumps(voice, ensure_ascii=False)))
        db.execute("INSERT INTO cache VALUES (?,?)", ("k", str(data / "audio" / "out.wav")))
    return {"data": data, "install": install, "used": used, "unused": unused, "idle": idle,
            "weight": weight, "spare": spare}


def until_ready(state, limit=120):
    started = time.time()
    while time.time() - started < limit:
        status = state.status()
        if status["phase"] == "ready":
            return status
        if status["phase"] == "error":
            raise AssertionError(status["error"])
        time.sleep(0.05)
    raise AssertionError("交接准备超时")


@pytest.fixture
def running(master):
    # HandoffState snapshots the database itself while preparing.
    state = handoff_server.HandoffState(master["data"], master["install"], "0.7.81")
    state.start("batch")
    status = until_ready(state)
    yield state, status
    state.stop()


# -- 清单取舍 -------------------------------------------------------------

def test_manifest_keeps_program_and_skips_cache_and_legacy_layout(master):
    entries = handoff_manifest.build(master["data"], "batch", master["install"], snapshot=None,
                                     version="0.7.81", cache_only=True)["entries"]
    rels = {entry["rel"] for entry in entries}
    assert "声笺.exe" in rels and "_internal/python312.dll" in rels
    assert "voices/ref.wav" in rels and "audio/out.wav" in rels
    assert "logs/noise.log" not in rels
    assert "runtime/qwen-batch/pip-cache/cache.whl" not in rels
    assert "tasks.sqlite3" not in rels
    assert not any(rel.startswith("data/") for rel in rels), "安装目录里的旧 data 不该被交接"
    assert {entry["target"] for entry in entries} == {"install", "data"}


def test_batch_scope_leaves_native_engine_behind(master):
    """纯批量机：GGUF 与原生引擎都不跟过去，只带 HF 权重。"""
    rels = {entry["rel"] for entry in handoff_manifest.build(
        master["data"], "batch", master["install"], version="", cache_only=True)["entries"]}
    assert "models/qwen-batch/1.7B/rev-a/model.safetensors" in rels
    assert "models/versions/aaaaaaaaaaaaaaaa/qwen3-tts.gguf" not in rels
    assert "runtime/v0.7.4-cuda-1/audiocpp_server.exe" not in rels


def test_full_scope_still_brings_native_engine(master):
    rels = {entry["rel"] for entry in handoff_manifest.build(
        master["data"], "full", master["install"], version="", cache_only=True)["entries"]}
    assert "models/versions/aaaaaaaaaaaaaaaa/qwen3-tts.gguf" in rels
    assert "runtime/v0.7.4-cuda-1/audiocpp_server.exe" in rels


def test_batch_only_preset_passes_checks_without_gguf(master):
    """仆人机的预设指向 HF 目录、没有引擎，仍要能通过校验并进批量。"""
    from voice_workbench.model_info import model_ui
    from voice_workbench.runner import check_voice

    config = json.loads((master["data"] / "config.json").read_text(encoding="utf-8"))
    voice = dict(config["voices"][0], model_dir=str(master["weight"].parent),
                 engine_executable="",
                 # 原生引擎才有的参数：纯批量机读不到 spec，不该被它拦住。
                 request_options={"stream_chunk_policy": "grow"})
    voice["python"] = sys.executable
    check_voice(voice)
    info = model_ui(voice)
    assert info["modes"] == ["clone"] and info["family"] == "qwen3_tts"
    assert "zh" in info["languages"]


def test_diagnose_accepts_hf_directory_as_model_identity(tmp_path, monkeypatch):
    from voice_workbench.batch_inference.backend import BatchBackend
    from voice_workbench.batch_inference.schemas import BatchSettings

    model = tmp_path / "1.7B" / "rev"
    talker = {"hidden_size": 2048, "num_hidden_layers": 28, "num_attention_heads": 16}
    config = {"model_type": "qwen3_tts", "tts_model_type": "base", "talker_config": talker}
    write(model / "config.json", text=json.dumps(config))
    write(model / "model.safetensors", b"\0" * 16)
    write(model / "speech_tokenizer" / "model.safetensors", b"\0" * 16)

    backend = BatchBackend.__new__(BatchBackend)
    monkeypatch.setattr(BatchBackend, "diagnose_python", lambda self, python: ("", {}))
    settings = BatchSettings(enabled=True, python=sys.executable, model_dir=str(model),
                             source_model=str(model), device="cuda")
    assert backend.diagnose(settings)[0] == ""


def test_manifest_brings_one_weight_set_only(master):
    """设置指向 1.7B 时，0.6B 那套 2.4G 权重不该跟着走；全量镜像才照搬。"""
    batch = {entry["rel"] for entry in handoff_manifest.build(
        master["data"], "batch", master["install"], version="", cache_only=True)["entries"]}
    assert "models/qwen-batch/1.7B/rev-a/model.safetensors" in batch
    assert "models/qwen-batch/0.6B/rev-b/model.safetensors" not in batch

    full = {entry["rel"] for entry in handoff_manifest.build(
        master["data"], "full", master["install"], version="", cache_only=True)["entries"]}
    assert "models/qwen-batch/0.6B/rev-b/model.safetensors" in full


def test_full_scope_brings_everything_but_still_skips_cache(master):
    rels = {entry["rel"] for entry in handoff_manifest.build(
        master["data"], "full", master["install"], version="", cache_only=True)["entries"]}
    assert "models/versions/bbbbbbbbbbbbbbbb/other.gguf" in rels
    assert "runtime/v0.9.1-cuda-2/audiocpp_server.exe" in rels
    assert "runtime/qwen-batch/pip-cache/cache.whl" not in rels


def test_database_travels_only_in_the_full_mirror(master):
    snapshot = handoff_server.snapshot_database(master["data"])
    try:
        batch = handoff_manifest.build(master["data"], "batch", master["install"],
                                       snapshot=snapshot, version="", cache_only=True)["entries"]
        assert not any(entry["rel"] == "tasks.sqlite3" for entry in batch), \
            "batch 交接不能覆盖从机自己的作品库"
        entries = handoff_manifest.build(master["data"], "full", master["install"],
                                         snapshot=snapshot, version="", cache_only=True)["entries"]
        database = next(entry for entry in entries if entry["rel"] == "tasks.sqlite3")
        assert Path(database["source"]) == snapshot
        assert database["source"] != str(master["data"] / "tasks.sqlite3")
    finally:
        snapshot.unlink(missing_ok=True)


def test_digest_cache_is_reused_for_unchanged_files(tmp_path):
    target = write(tmp_path / "a.bin", b"0123456789")
    cache = {}
    first = handoff_manifest.digest(target, cache)
    assert list(cache.values())[0]["sha256"] == first
    # A second read must not hash again: break the file content but keep stat.
    stat = target.stat()
    target.write_bytes(b"9876543210")
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert handoff_manifest.digest(target, cache) == first


# -- 传输 -----------------------------------------------------------------

def test_range_request_returns_partial_content(running):
    state, status = running
    index = next(i for i, entry in enumerate(state.entries) if entry["rel"] == "audio/out.wav")
    url = f"http://127.0.0.1:{status['port']}/{status['code']}/file/{index}"
    request = urllib.request.Request(url, headers={"Range": "bytes=10-"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request) as response:
        assert response.status == 206
        body = response.read()
        assert response.headers["Content-Range"].endswith(f"/{state.entries[index]['size']}")
    assert body == (state.sources[index].read_bytes()[10:])


def test_wrong_code_is_refused(running):
    _state, status = running
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with pytest.raises(urllib.error.HTTPError) as caught:
        opener.open(f"http://127.0.0.1:{status['port']}/WRONGCODE/manifest.json")
    assert caught.value.code == 403


def test_repeated_wrong_dispatch_codes_get_rate_limited(running):
    _state, status = running
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(handoff_server.BAD_CODE_LIMIT):
        with pytest.raises(urllib.error.HTTPError) as caught:
            opener.open(f"http://127.0.0.1:{status['port']}/WRONGCODE/dispatch/enroll")
        assert caught.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as caught:
        opener.open(f"http://127.0.0.1:{status['port']}/WRONGCODE/dispatch/enroll")
    assert caught.value.code == 429


def test_bootstrap_zip_carries_launcher_and_readme(running):
    state, status = running
    payload = handoff_server.build_bootstrap_zip("192.168.1.5", status["port"], "ABCD2345",
                                                 "batch", state.manifest)
    import io, zipfile
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = set(archive.namelist())
        launcher = archive.read("开始接收.bat").decode("utf-8")
        config = json.loads(archive.read("handoff.json"))
    assert {"开始接收.bat", "handoff.json", "使用说明.txt"} <= names
    assert "handoff-receive" in launcher and "ABCD2345" in launcher
    assert config["host"] == "192.168.1.5" and config["code"] == "ABCD2345"


# -- 接收与修复 -----------------------------------------------------------

def test_receive_relocates_venv_config_and_database(master, tmp_path):
    # 作品库只在 full 镜像里旅行；batch 交接不能碰从机自己的库。
    state = handoff_server.HandoffState(master["data"], master["install"], "0.7.81")
    state.start("full")
    status = until_ready(state)
    try:
        target_data, target_install = tmp_path / "slave" / "data", tmp_path / "slave" / "install"
        base = f"http://127.0.0.1:{status['port']}/{status['code']}"
        result = handoff_client.receive(base, target_data, target_install)
    finally:
        state.stop()
    assert result["downloaded"] > 0
    assert (target_install / "声笺.exe").is_file()
    assert (target_data / "models" / "qwen-batch" / "1.7B" / "rev-a" / "model.safetensors").is_file()

    venv = (target_data / "runtime" / "qwen-batch" / "env-cuda" / "pyvenv.cfg").read_text(encoding="utf-8")
    assert "slave" in venv and "master" not in venv

    config = json.loads((target_data / "config.json").read_text(encoding="utf-8"))
    assert "slave" in config["voices"][0]["reference_audio"]
    assert "slave" in config["batch_inference"]["python"]
    assert "master" not in json.dumps(config, ensure_ascii=False)

    with sqlite3.connect(target_data / "tasks.sqlite3") as db:
        stored = json.loads(db.execute("SELECT voice FROM jobs").fetchone()[0])
        cached = db.execute("SELECT path FROM cache").fetchone()[0]
    assert "slave" in stored["reference_audio"] and "slave" in cached


def test_batch_receive_keeps_the_slaves_own_voice_presets(running, tmp_path):
    """batch 交接只补主端的音色，不把从机自己做的预设清空。"""
    _state, status = running
    target_data, target_install = tmp_path / "slave" / "data", tmp_path / "slave" / "install"
    target_data.mkdir(parents=True)
    (target_data / "config.json").write_text(json.dumps({
        "voices": [{"id": "local-only", "name": "本机音色"}],
        "model_templates": [{"id": "tpl-local", "name": "本机模板"}],
    }, ensure_ascii=False), encoding="utf-8")
    base = f"http://127.0.0.1:{status['port']}/{status['code']}"
    handoff_client.receive(base, target_data, target_install)

    config = json.loads((target_data / "config.json").read_text(encoding="utf-8"))
    ids = {voice.get("id") for voice in config["voices"]}
    assert {"voice-1", "local-only"} <= ids
    templates = {item.get("id") for item in config.get("model_templates") or []}
    assert "tpl-local" in templates


def test_receive_points_batch_only_presets_at_local_weights(running, tmp_path):
    """只带批量资产时，预设与批量后端在目标机上必须指向同一个 HF 目录。"""
    _state, status = running
    target_data, target_install = tmp_path / "slave" / "data", tmp_path / "slave" / "install"
    base = f"http://127.0.0.1:{status['port']}/{status['code']}"
    handoff_client.receive(base, target_data, target_install)

    config = json.loads((target_data / "config.json").read_text(encoding="utf-8"))
    weight = target_data / "models" / "qwen-batch" / "1.7B" / "rev-a"
    voice = config["voices"][0]
    assert Path(voice["model_dir"]) == weight
    assert voice["engine_executable"] == ""
    assert Path(config["batch_inference"]["source_model"]) == weight
    assert not (target_data / "models" / "versions").exists(), "纯批量交接不该带 GGUF"

    # 改指之后预设仍要能过校验，否则界面上生成按钮会一直是灰的。
    from voice_workbench.model_info import model_ui
    from voice_workbench.runner import check_voice

    voice["python"] = sys.executable
    check_voice(voice)
    assert model_ui(voice)["modes"] == ["clone"]


def test_second_receive_transfers_nothing(running, tmp_path):
    _state, status = running
    target_data, target_install = tmp_path / "slave" / "data", tmp_path / "slave" / "install"
    base = f"http://127.0.0.1:{status['port']}/{status['code']}"
    handoff_client.receive(base, target_data, target_install)
    again = handoff_client.receive(base, target_data, target_install)
    # Rebasing changes sizes and digests, so this also guards the "rewritten"
    # record: without it the database and config.json would come down again.
    assert again["downloaded"] == 0


def test_receive_resumes_from_partial_file(running, tmp_path):
    state, status = running
    index = next(i for i, entry in enumerate(state.entries) if entry["rel"] == "audio/out.wav")
    entry, source = state.entries[index], state.sources[index]
    target_data, target_install = tmp_path / "slave" / "data", tmp_path / "slave" / "install"
    target = target_data / entry["rel"]
    target.parent.mkdir(parents=True)
    partial = target.with_name(target.name + ".part")
    original = source.read_bytes()
    partial.write_bytes(original[:100])

    receiver = handoff_client.Receiver(f"http://127.0.0.1:{status['port']}/{status['code']}",
                                       target_data, target_install)
    receiver.download(entry, index)
    assert target.read_bytes() == original
    assert not partial.exists()


# -- 界面 -----------------------------------------------------------------

def test_handoff_controls_render_each_phase(monkeypatch):
    """控件只负责显示状态，所以各阶段的渲染可以直接断言。

    连接与资产是两套状态：只开连接（只派活）时地址就该能用，而清单还停在
    `idle`。以前两者共用一个 phase，这一格根本表达不出来。
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QWidget

    from voice_workbench.desktop.settings.common import SettingsComponents
    from voice_workbench.desktop.pairing.master import MasterPanel as HandoffControls

    app = QApplication.instance() or QApplication([])

    class Stub(QWidget, SettingsComponents):
        def __init__(self):
            super().__init__()
            self.owner = type("Owner", (), {"url": "http://127.0.0.1:1", "data_dir": tmp_root})()
            self.owner.call = lambda *args, **kwargs: None

    tmp_root = Path(".")
    stub = Stub()
    control = HandoffControls(stub)

    control.apply({"link": "off", "assets": "idle"})
    assert control.detail.isHidden()
    assert control.link_detail.isHidden()
    # 只开连接：地址行该出现，资产进度块仍然藏着。
    control.apply({"link": "on", "assets": "idle", "url": "http://192.168.1.5:9000/ABCD2345/",
                   "code": "ABCD2345", "port": 9000})
    assert not control.link_detail.isHidden()
    assert control.address.text() == "http://192.168.1.5:9000/ABCD2345/"
    assert control.detail.isHidden()
    control.apply({"link": "on", "assets": "preparing"})
    assert not control.stop_button.isHidden()
    control.apply({"link": "on", "assets": "ready", "url": "http://192.168.1.5:9000/ABCD2345/",
                   "code": "ABCD2345", "port": 9000, "bytes": 2048, "files": 3, "sent_bytes": 512,
                   "scope_label": "仅批量生成必需",
                   "pending_pairs": [{"token": "tok-1", "address": "192.168.1.9", "created": 0}]})
    assert "ABCD2345" in control.progress.format()
    assert control.progress.value() == 25
    # 同网段的另一台声笺广播过来时，批准权留在这台电脑上。
    assert not control.pending_row.isHidden()
    assert "192.168.1.9" in control.pending_label.text()
    control.apply({"link": "on", "assets": "ready", "url": "http://192.168.1.5:9000/ABCD2345/",
                   "code": "ABCD2345", "port": 9000, "bytes": 2048, "files": 3, "sent_bytes": 512,
                   "pending_pairs": []})
    assert control.pending_row.isHidden()
    control.apply({"link": "on", "assets": "error", "error": "清单里的文件已消失"})
    assert "已消失" in control.asset_status.text()
    control.timer.stop()
    app.processEvents()


def test_handoff_panel_sits_above_the_update_card():
    """1080×720 的窗口里，设备间复制必须排在「程序更新」前面才进得了视野。

    真实窗口有 1080×720 的硬下限，常规页上面还有数据目录和更新两张卡；
    排在最后时整块面板（进度条、允许接入）都在折叠线以下 —— 用真实窗口
    渲染出来才看得见，单独摆一块面板是看不出来的。
    """
    source = (Path(__file__).resolve().parents[1]
              / "voice_workbench/desktop/settings/preferences.py").read_text(encoding="utf-8")
    body = source.split("def _general_page")[1]
    assert body.index("self.handoff = PairingEntry") < body.index("self.app_updates = AppUpdateControls")


def test_pull_progress_percent_is_in_the_row_itself():
    """百分比要写在「接收」这一行：进度条本身在更下面，笔记本上要滚才看得见。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QWidget

    from voice_workbench.desktop.settings.common import SettingsComponents
    from voice_workbench.desktop.pairing.receive import ReceivePanel

    app = QApplication.instance() or QApplication([])

    class Stub(QWidget, SettingsComponents):
        def __init__(self):
            super().__init__()
            self.owner = type("Owner", (), {"url": "http://127.0.0.1:1", "data_dir": Path(".")})()
            self.owner.call = lambda *args, **kwargs: None

    # 留住父控件：它是局部变量，被回收时 Qt 会连带删掉子控件。
    stub = Stub()
    control = ReceivePanel(stub)
    control.pull_apply({"phase": "transferring", "bytes": 1000, "done_bytes": 480,
                        "files_total": 10, "files_done": 4, "speed": 1024 * 1024,
                        "eta": 30, "current": "models/x/model.gguf"})
    text = control.pull_status.text()
    assert text.startswith("48%"), text
    assert "正在接收" in text and "model.gguf" in text
    assert control.pull_progress.value() == 48

    control.pull_apply({"phase": "done", "result": {"downloaded": 3, "skipped": 1}})
    assert control.pull_status.text().startswith("100%")

    control.pull_apply({"phase": "error", "error": "对方关机了"})
    assert "对方关机了" in control.pull_status.text()

    control.pull_timer.stop()
    app.processEvents()


def test_handoff_panel_scrolls_itself_into_view():
    """请求进来时面板自己滚过去，否则「允许接入」在折叠线以下，看着像没反应。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QFrame, QScrollArea, QVBoxLayout, QWidget

    from voice_workbench.desktop.settings.common import SettingsComponents
    from voice_workbench.desktop.pairing.master import MasterPanel as HandoffControls

    app = QApplication.instance() or QApplication([])

    class Stub(QWidget, SettingsComponents):
        def __init__(self):
            super().__init__()
            self.owner = type("Owner", (), {"url": "http://127.0.0.1:1", "data_dir": Path(".")})()
            self.owner.call = lambda *args, **kwargs: None

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    page = QWidget()
    layout = QVBoxLayout(page)
    filler = QFrame()
    filler.setFixedHeight(900)
    layout.addWidget(filler)
    control = HandoffControls(Stub())
    layout.addWidget(control)
    scroll.setWidget(page)
    scroll.resize(820, 300)
    scroll.show()
    app.processEvents()
    assert scroll.verticalScrollBar().value() == 0

    control.apply({"link": "on", "assets": "ready", "url": "http://192.168.1.5:9000/ABCD2345/",
                   "code": "ABCD2345", "port": 9000, "bytes": 2048, "files": 3, "sent_bytes": 0,
                   "requests": [{"token": "tok-7", "address": "192.168.1.9", "created": 0}]})
    for _ in range(3):
        app.processEvents()

    bar = scroll.verticalScrollBar()
    assert bar.value() > 0, "面板没有把自己滚进视野"
    viewport = scroll.viewport()
    top = control.pending_row.mapTo(viewport, control.pending_row.rect().topLeft()).y()
    bottom = control.pending_row.mapTo(viewport, control.pending_row.rect().bottomLeft()).y()
    assert 0 <= top and bottom <= viewport.height(), (top, bottom, viewport.height())

    control.timer.stop()
    app.processEvents()


def test_status_reports_discovery_and_pending_pairs(running):
    """界面靠这两个字段决定要不要显示「允许接入」。"""
    state, status = running
    assert isinstance(status["discovery"], bool)
    assert status["pending_pairs"] == []
    state.pairs.register("tok-1", "192.168.1.9")
    assert state.status()["pending_pairs"][0]["address"] == "192.168.1.9"


# -- 接入通道（HTTP） -----------------------------------------------------

def _http(port, path, body=None, method="GET"):
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=10) as response:
        return json.loads(response.read().decode() or "{}")


def test_request_channel_turns_an_announcement_into_an_approvable_object(running):
    """从端点「接收」之后，主端立刻能看到这条请求；批准之后码只给一次。

    以前授权是一问一答的 UDP：丢了就没有第二次，主端拒绝也只能等超时。
    现在请求在主端是个有状态的对象，两端看到的是同一件事。
    """
    state, status = running
    port = status["port"]
    answer = _http(port, "/request", {"token": "tok-http", "label": "192.168.31.48（STUDIO）"}, "POST")
    assert answer["state"] == "pending"

    pending = state.status()["requests"]
    assert [item["token"] for item in pending] == ["tok-http"]
    assert "STUDIO" in pending[0]["label"]

    assert _http(port, "/request/tok-http")["state"] == "pending"
    assert state.pairs.approve("tok-http")
    approved = _http(port, "/request/tok-http")
    assert approved["state"] == "approved" and approved["code"] == status["code"]
    assert _http(port, "/request/tok-http")["code"] == "", "配对码只能交出去一次"


def test_denied_request_is_reported_instead_of_waiting_for_a_timeout(running):
    state, status = running
    _http(status["port"], "/request", {"token": "tok-denied", "label": "192.168.31.9"}, "POST")
    assert state.pairs.deny("tok-denied")
    assert _http(status["port"], "/request/tok-denied")["state"] == "denied"


def test_announcement_and_http_request_are_the_same_entry(running):
    """发现层登记的令牌与 HTTP 申请带的令牌必须是同一条。

    两端各记一份就会出现「界面上批准了，从端还在等」——这正是 0.10 的老问题。
    """
    state, status = running
    state.pairs.register("tok-shared", "192.168.31.48", "192.168.31.48（STUDIO）")
    _http(status["port"], "/request",
          {"token": "tok-shared", "label": "192.168.31.48（STUDIO）"}, "POST")
    pending = state.status()["requests"]
    assert [item["token"] for item in pending] == ["tok-shared"]


def test_health_and_manifest_are_reachable_where_they_should_be(running):
    """健康检查不需要配对码；清单必须带码。这条边界写死在这里。"""
    import urllib.error

    _state, status = running
    health = _http(status["port"], "/health")
    assert health["ok"] is True and health["protocol"] >= 2

    with pytest.raises(urllib.error.HTTPError) as caught:
        _http(status["port"], "/manifest.json")
    assert caught.value.code == 403, "没有码就不该拿到清单"


def test_file_key_and_index_reach_the_same_bytes(running):
    """v2 用稳定键寻址，v1 用下标；两者必须指向同一个文件。"""
    state, status = running
    index = next(i for i, entry in enumerate(state.entries) if entry["rel"] == "config.json")
    key = handoff_server.file_key(state.entries[index]["id"])
    base = f"http://127.0.0.1:{status['port']}/{status['code']}"

    def fetch(path):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(base + path, timeout=10) as response:
            return response.read()

    assert fetch(f"/file/{key}") == fetch(f"/file/{index}")


def test_diagnostics_answers_the_questions_users_actually_ask(running):
    """「地址为什么是这个」「发现起来没有」——自检要能直接回答。"""
    state, status = running
    state.note("测试事件")
    snapshot = state.diagnostics()
    assert snapshot["protocol"] >= 2
    assert snapshot["machine_id"] and snapshot["hostname"]
    assert snapshot["addresses"], "至少给一个可用地址"
    assert isinstance(snapshot["excluded"], list)
    assert "198.18.0.1" not in snapshot["addresses"], "TUN 地址永远不该被当成可用地址"
    assert snapshot["udp"]["port"] > 0
    assert snapshot["session"]["phase"] == "ready"
    assert any("测试事件" in item["text"] for item in snapshot["events"])


def test_credential_must_match_the_manifest_entry(tmp_path):
    """断点凭证绑清单：清单换了、文件在主端更新了，这段 .part 就不能再用。"""
    receiver = handoff_client.Receiver("http://127.0.0.1:1/x", tmp_path, tmp_path)
    entry = {"id": "data/a.bin", "rel": "a.bin", "target": "data", "size": 4,
             "sha256": "a" * 64}
    partial = tmp_path / "a.bin.part"
    partial.write_bytes(b"abcd")
    receiver._save_credential(partial, entry)
    assert receiver._load_credential(partial, entry) == "a" * 64
    assert receiver._load_credential(partial, {**entry, "sha256": "b" * 64}) == ""
    assert receiver._load_credential(partial, {**entry, "size": 5}) == ""


def test_allow_posts_the_token_of_the_request_on_screen(monkeypatch):
    """「允许」必须带界面上那一台的令牌，否则批准的是别人。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QWidget

    from voice_workbench.desktop.pairing import master as handoff_ui
    from voice_workbench.desktop.settings.common import SettingsComponents

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(handoff_ui, "checked", lambda response: response)
    called = []

    class FakeClient:
        def post(self, path, json=None):
            return path

        def get(self, path):
            # 控件有个 1.2 秒的轮询定时器；测试结束时它可能还没停，缺这个方法
            # 会在后来的某个测试里从 Qt 事件循环里炸出来，看起来像别人的错。
            return {"phase": "idle"}

    class Stub(QWidget, SettingsComponents):
        def __init__(self):
            super().__init__()
            self.owner = type("Owner", (), {"url": "http://127.0.0.1:1", "data_dir": Path(".")})()
            self.owner.call = lambda action, success=None, failure=None: called.append(action(FakeClient()))

    control = handoff_ui.MasterPanel(Stub())
    control.apply({"phase": "ready", "url": "", "code": "ABCD2345", "port": 1, "bytes": 1, "files": 1,
                   "sent_bytes": 0,
                   "pending_pairs": [{"token": "tok-9", "address": "10.0.0.2", "created": 0}]})
    control.allow()
    assert called == ["/handoff/requests/tok-9/approve"]
    control.deny()
    assert called[-1] == "/handoff/requests/tok-9/deny"
    control.timer.stop()
    app.processEvents()


def test_complete_part_is_settled_without_asking_for_more(running, tmp_path, monkeypatch):
    """上次收完只差改名（目标被占用）时，不能再用 Range 去问 —— 那只会得到 416。"""
    import hashlib

    state, status = running
    index = next(i for i, entry in enumerate(state.entries) if entry["rel"] == "audio/out.wav")
    entry, source = state.entries[index], state.sources[index]
    target_data = tmp_path / "slave" / "data"
    target = target_data / entry["rel"]
    target.parent.mkdir(parents=True)
    payload = source.read_bytes()
    target.with_name(target.name + ".part").write_bytes(payload)

    def refuse(*args, **kwargs):
        raise AssertionError("完整的分片不该再发请求")

    monkeypatch.setattr(handoff_client, "_get", refuse)
    receiver = handoff_client.Receiver(f"http://127.0.0.1:{status['port']}/{status['code']}",
                                       target_data, tmp_path / "slave" / "install")
    assert receiver.download(entry, index) is True
    assert target.read_bytes() == payload
    assert hashlib.sha256(target.read_bytes()).hexdigest() == entry["sha256"]


def test_busy_target_is_parked_and_swapped_in_on_next_start(tmp_path, monkeypatch):
    """目标文件被本机声笺占着（tasks.sqlite3）时收成 .incoming，下次启动换上。"""
    from voice_workbench.data_paths import apply_incoming

    payload = b"sqlite-bytes"
    target = tmp_path / "data" / "tasks.sqlite3"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    entry = {"id": "data/tasks.sqlite3", "rel": "tasks.sqlite3", "target": "data",
             "size": len(payload), "sha256": __import__("hashlib").sha256(payload).hexdigest()}
    receiver = handoff_client.Receiver("http://127.0.0.1:1/x", tmp_path / "data", tmp_path / "install")
    partial = target.with_name(target.name + ".part")
    partial.write_bytes(payload)

    real_replace = os.replace

    def busy(src, dst):
        if Path(dst).name == "tasks.sqlite3":
            raise PermissionError(5, "拒绝访问。")
        return real_replace(src, dst)

    monkeypatch.setattr(handoff_client.os, "replace", busy)
    assert receiver._settle(partial, target, entry) is True
    assert receiver.parked == ["tasks.sqlite3"]
    assert (tmp_path / "data" / "tasks.sqlite3.incoming").read_bytes() == payload
    assert target.read_bytes() == b"old", "正在用的库不能被就地覆盖"

    monkeypatch.undo()
    assert apply_incoming(tmp_path / "data")
    assert target.read_bytes() == payload
    assert not (tmp_path / "data" / "tasks.sqlite3.incoming").exists()


def test_pull_runs_end_to_end_through_the_local_api(running, tmp_path):
    """被控端在界面里点一下就能拉：不走浏览器，也不需要 bat。"""
    from voice_workbench.handoff import pull as handoff_pull

    _state, status = running
    state = handoff_pull.PullState(tmp_path / "slave" / "data", tmp_path / "slave" / "install")
    state.start(host="127.0.0.1", port=status["port"], code=status["code"])
    deadline = time.time() + 60
    while time.time() < deadline and state.status()["phase"] in (
            "discovering", "waiting", "checking", "transferring", "verifying", "applying"):
        time.sleep(0.05)
    final = state.status()
    assert final["phase"] == "done", final.get("error")
    assert final["result"]["downloaded"] > 0
    assert (tmp_path / "slave" / "data" / "config.json").is_file()
    assert final["done_bytes"] == final["bytes"]


def test_pending_request_raises_a_banner_once_per_peer(monkeypatch):
    """主电脑不靠用户去翻设置页：有申请就在页头挂一条提示，同一个对方只问一次。

    以前这里是 QMessageBox：它会挡住整个界面，自动化测试也会挂在一个没人点的
    对话框上。现在换成非模态提示条，行为不变但不再阻塞。
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QLabel, QMessageBox, QWidget

    from voice_workbench.desktop.layout.workspace import UiLayout

    app = QApplication.instance() or QApplication([])
    posted = []

    class Banner(QWidget):
        def __init__(self):
            super().__init__()
            self.shown = False

        def show(self):
            self.shown = True

        def hide(self):
            self.shown = False

    class Stub(QWidget):
        def __init__(self):
            super().__init__()
            self.handoff_asked = {}
            self.handoff_token = ""
            self.handoff_banner = Banner()
            self.handoff_banner_text = QLabel("")

        def call(self, action, success=None, failure=None):
            posted.append(action)

    stub = Stub()

    def refuse_modal(self):
        raise AssertionError("不该再用模态框：它会卡住界面和测试")

    monkeypatch.setattr(QMessageBox, "exec", refuse_modal)
    state = {"requests": [{"token": "tok-7", "address": "192.168.31.9", "created": 0}]}
    UiLayout.handoff_prompt(stub, state)
    assert stub.handoff_banner.shown, "有申请就该挂出提示条"
    assert "192.168.31.9" in stub.handoff_banner_text.text()
    assert stub.handoff_token == "tok-7"

    UiLayout.handoff_prompt(stub, state)
    assert stub.handoff_banner.shown

    # 对端每秒重问一次、每次换新令牌：换令牌不等于换了人，不该再弹
    rotated = {"requests": [{"token": "tok-8", "address": "192.168.31.9", "created": 0}]}
    UiLayout.handoff_prompt(stub, rotated)
    assert stub.handoff_token == "tok-7", "令牌轮换不该覆盖正在等的那条"

    other = {"requests": [{"token": "tok-9", "address": "192.168.31.47", "created": 0}]}
    UiLayout.handoff_prompt(stub, other)
    assert stub.handoff_token == "tok-9", "换了另一台电脑还是要问"

    UiLayout.handoff_decide(stub, "tok-9", "approve")
    assert len(posted) == 1, "点完才发请求"
    assert not stub.handoff_banner.shown, "决定之后提示条要收起来"
    # 老界面传进来的是 QMessageBox 的返回值，这条路径也要继续认。
    UiLayout.handoff_decide(stub, "tok-7", QMessageBox.StandardButton.Yes.value)
    assert len(posted) == 2
    app.processEvents()


# -- 分阶段、直连、过期与手填地址 -----------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("http://192.168.1.5:9000/ABCD2345/", ("192.168.1.5", 9000, "ABCD2345")),
    ("192.168.1.5:9000/ABCD2345", ("192.168.1.5", 9000, "ABCD2345")),
    ("192.168.1.5:9000", ("192.168.1.5", 9000, "")),
    ("192.168.1.5", ("192.168.1.5", 0, "")),
    ("  http://10.0.0.2:8123/ZZZ/  ", ("10.0.0.2", 8123, "ZZZ")),
    ("", ("", 0, "")),
])
def test_parse_address_accepts_what_the_other_pc_shows(text, expected):
    """主端地址行显示的就是整条 URL，用户会整行复制过来。"""
    assert handoff_client.parse_address(text) == expected


def test_receive_reports_checking_before_transferring(running, tmp_path):
    """核对本机已有文件要读一遍全部字节，不能算作「正在接收」。

    混在 transferring 里，界面会显示一个不动的 0% —— 两台电脑看起来都卡住了。
    """
    _state, status = running
    phases = []
    handoff_client.receive(
        f"http://127.0.0.1:{status['port']}/{status['code']}",
        tmp_path / "slave-phases" / "data", tmp_path / "slave-phases" / "install",
        rewrite=False, on_phase=phases.append)
    assert "checking" in phases and "transferring" in phases
    assert phases.index("checking") < phases.index("transferring"), phases
    assert phases[-1] == "verifying", phases


def test_status_uses_the_precomputed_size_map(running):
    """status() 被每秒调用，不该每次都按 4.8 万个条目重建尺寸字典。"""
    state, _status = running
    with state.lock:
        state.sizes = {"a": 100, "b": 5}
        state.sent = {"a": 900, "b": 2, "c": 7}
    # a 被钳到尺寸 100；b 用真实值；c 没有尺寸记录就按原值。
    assert state.status()["sent_bytes"] == 100 + 2 + 7


def test_stale_device_stops_counting_as_present(running, monkeypatch):
    """关掉的那台电脑不该永远挂在「N 台设备正在收」里。"""
    state, _status = running
    state.touch("192.168.1.9", "旧电脑")
    assert state.status()["devices"], "刚连上的设备要能看见"
    monkeypatch.setattr(handoff_server, "DEVICE_TTL", 0.01)
    time.sleep(0.05)
    assert state.status()["devices"] == []
    assert state.status()["clients"] == 0


def test_manual_address_reaches_pull_without_udp():
    """手填地址必须绕开广播：UDP 被防火墙挡掉时，这是唯一还通的路。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QWidget

    from voice_workbench.desktop.settings.common import SettingsComponents
    from voice_workbench.desktop.pairing.receive import ReceivePanel

    app = QApplication.instance() or QApplication([])

    class Stub(QWidget, SettingsComponents):
        def __init__(self):
            super().__init__()
            self.owner = type("Owner", (), {"url": "http://127.0.0.1:1", "data_dir": Path(".")})()
            self.owner.call = lambda *args, **kwargs: None

    # 留住父控件：它是局部变量，被回收时 Qt 会连带删掉子控件。
    stub = Stub()
    control = ReceivePanel(stub)
    calls = []
    control._pull = lambda *args, **kwargs: calls.append(args)

    control.manual_input.setText("192.168.1.5:9000/ABCD2345")
    control.pull_manual()
    assert calls == [("192.168.1.5", 9000, "ABCD2345")], calls

    # 少了端口就说不清怎么改，而不是拿 0 去连一个不存在的服务。
    control.manual_input.setText("192.168.1.5")
    control.pull_manual()
    assert len(calls) == 1, "没有端口不该发起连接"
    assert "端口" in control.pull_status.text()

    # PyQt 的 clicked(bool) 会把这个 False 送进槽里；它不能顶到 host 上，
    # 否则「从另一台电脑接收」会拿 False 当地址去连。
    control.pull_start(False)
    assert calls[-1] == (), calls[-1]
    control.pull_timer.stop()
    app.processEvents()


def test_pull_with_host_and_port_skips_discovery(running, tmp_path, monkeypatch):
    """给了地址就不发广播；没有配对码时改走 HTTP 申请，仍不碰 UDP。"""
    from voice_workbench.handoff import pull as handoff_pull

    _state, status = running
    monkeypatch.setattr(handoff_pull, "find_target",
                        lambda *a, **k: pytest.fail("手填地址时不该走广播发现"))
    monkeypatch.setattr(handoff_pull, "request_access",
                        lambda *a, **k: {"state": "approved"})
    monkeypatch.setattr(handoff_pull, "access_state", lambda *a, **k: {"code": status["code"]})

    state = handoff_pull.PullState(tmp_path / "manual" / "data", tmp_path / "manual" / "install")
    state.start(host="127.0.0.1", port=status["port"], code="")
    deadline = time.time() + 60
    while time.time() < deadline and state.status()["phase"] in (
            "discovering", "waiting", "checking", "transferring", "verifying", "applying"):
        time.sleep(0.05)
    final = state.status()
    assert final["phase"] == "done", final.get("error")
    assert final["result"]["downloaded"] > 0


def test_source_run_offers_no_program_package(tmp_path):
    """源码运行没有 声笺.exe，就不该给出一个里面全是 404 的引导包。"""
    data = tmp_path / "src-run" / "data"
    data.mkdir(parents=True)
    state = handoff_server.HandoffState(data, None, "0.7.81")
    state.start("batch")
    try:
        status = until_ready(state)
        assert status["package"] == "", status["package"]
    finally:
        state.stop()
