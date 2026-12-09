"""音色里记录的绝对路径搬家以后要能自己找回同名文件。

现场：库里那条失败原因写着 `model path does not exist:
C:\\Users\\wei\\AppData\\Local\\Temp\\shengjian-native-xxxx\\qwen3-tts-12hz-1.7b-base-orig.gguf`，
而实体一直好端端地在 `data/models/versions/8b7248c563cef53e/` 下面。
"""
import json
from pathlib import Path

from voice_workbench.voice_paths import locate, repair


def make_tree(root):
    """按真实数据目录的样子摆一套文件：实体在 versions/<哈希>/，runtime 在 downloads/。"""
    (root / "models" / "versions" / "aaaaaaaaaaaa").mkdir(parents=True)
    (root / "models" / "versions" / "aaaaaaaaaaaa" / "音色权重.gguf").write_bytes(b"GGUF weights")
    (root / "runtime" / "downloads" / "audio-v9.9.9-bin-windows-x64-cuda12.4").mkdir(parents=True)
    (root / "runtime" / "downloads" / "audio-v9.9.9-bin-windows-x64-cuda12.4" / "audiocpp_server_test.exe").write_bytes(b"MZ")
    (root / "voices").mkdir(parents=True)
    (root / "voices" / "参考音频-test.wav").write_bytes(b"RIFF")
    return root


def test_missing_model_file_is_found_in_versions_and_reported(tmp_path):
    root = make_tree(tmp_path)
    voice = {"name": "测试", "model_dir": str(tmp_path / "旧便携目录" / "音色权重.gguf")}
    fixed, notes = repair(voice, root)
    assert fixed["model_dir"] == str(root / "models" / "versions" / "aaaaaaaaaaaa" / "音色权重.gguf")
    assert len(notes) == 1 and "模型已纠正" in notes[0]
    assert voice["model_dir"] == str(tmp_path / "旧便携目录" / "音色权重.gguf"), "repair 不改原对象"


def test_engine_executable_is_found_under_runtime_downloads(tmp_path):
    root = make_tree(tmp_path)
    voice = {"name": "测试",
             "engine_executable": r"C:\DIY\声笺\data\runtime\downloads\audio-v0.9.2-bin-windows-x64-cuda12.4\audiocpp_server_test.exe"}
    fixed, notes = repair(voice, root)
    assert Path(fixed["engine_executable"]).is_file()
    assert "推理程序已纠正" in notes[0]


def test_a_record_that_is_fine_is_left_alone(tmp_path):
    root = make_tree(tmp_path)
    good = str(root / "models" / "versions" / "aaaaaaaaaaaa" / "音色权重.gguf")
    fixed, notes = repair({"model_dir": good, "reference_audio": str(root / "voices" / "参考音频-test.wav")}, root)
    assert fixed["model_dir"] == good and notes == []


def test_an_unfindable_path_is_reported_without_inventing_a_substitute(tmp_path):
    root = make_tree(tmp_path)
    voice = {"model_dir": str(tmp_path / "没有这里" / "彻底丢失权重.gguf")}
    fixed, notes = repair(voice, root)
    assert fixed["model_dir"] == voice["model_dir"], "不能因为名字像就换一个文件"
    assert len(notes) == 1 and "模型仍找不到" in notes[0]
    assert locate("model_dir", voice["model_dir"], root) is None


def test_a_directory_record_that_still_exists_is_not_touched(tmp_path):
    folder = tmp_path / "模型目录"
    folder.mkdir()
    fixed, notes = repair({"model_dir": str(folder)}, tmp_path)
    assert fixed["model_dir"] == str(folder) and notes == []


def test_a_moved_weight_directory_is_found_as_a_directory(tmp_path):
    """批量模型记录的是目录（`1.7B/<哈希>/`），搬家后要找回目录，不能塞个同名文件。"""
    target = tmp_path / "models" / "qwen-batch" / "1.7B" / "fd4b2543"
    target.mkdir(parents=True)
    (target / "model.safetensors").write_bytes(b"x")
    (tmp_path / "models" / "qwen-batch" / "1.7B" / "model.safetensors").parent.mkdir(parents=True, exist_ok=True)
    fixed, notes = repair({"model_dir": str(tmp_path / "旧位置" / "fd4b2543")}, tmp_path)
    assert Path(fixed["model_dir"]).is_dir() and Path(fixed["model_dir"]).name == "fd4b2543"
    assert "模型已纠正" in notes[0]


def test_repair_handles_a_missing_reference_audio_and_keeps_other_fields(tmp_path):
    root = make_tree(tmp_path)
    voice = {"name": "测试", "language": "zh",
             "model_dir": str(root / "models" / "versions" / "aaaaaaaaaaaa" / "音色权重.gguf"),
             "reference_audio": str(root / "旧位置" / "参考音频-test.wav")}
    fixed, notes = repair(voice, root)
    assert fixed["reference_audio"] == str(root / "voices" / "参考音频-test.wav")
    assert fixed["model_dir"] == voice["model_dir"] and fixed["language"] == "zh"
    assert "参考音频已纠正" in notes[0]


def test_config_survives_a_repaired_voice_round_trip(tmp_path):
    """纠正后的字典要能原样写回 config.json（字段都是纯字符串，没有 Path 对象）。"""
    root = make_tree(tmp_path)
    fixed, _ = repair({"model_dir": str(tmp_path / "gone" / "音色权重.gguf")}, root)
    assert all(isinstance(v, str) for v in fixed.values())
    assert json.loads(json.dumps(fixed, ensure_ascii=False))["model_dir"] == fixed["model_dir"]
