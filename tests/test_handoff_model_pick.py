"""从机上会用哪一份权重——这里静默换过，声音就变了。

用户看到的现象是「传过去的是 0.6B，不是 1.7B」。根因不在清单（清单只带被引用的
那一份），而在改指时的兜底顺序：配置指向 1.7B 但目录名对不上时，原来会按字典序
掉到 0.6B，界面还写着「已就位」。这组测试把这条守住。
"""
import json

from voice_workbench.dispatch.runtime import _weight_label
from voice_workbench.handoff.client import _batch_model_dir, rewrite_batch_only


def _weights(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.json").write_text("{}", encoding="utf-8")
    (folder / "model.safetensors").write_bytes(b"w")


def test_weight_label_names_both_size_and_revision(tmp_path):
    """只写尺寸看不出半路换了修订号，只写哈希又看不出 0.6B 还是 1.7B。"""
    folder = tmp_path / "qwen-batch" / "1.7B" / "fd4b254389122332181a7c3db7f27e918eec64e3"
    assert _weight_label(folder) == "1.7B/fd4b25"


def test_weight_label_falls_back_to_the_size_folder(tmp_path):
    assert _weight_label(tmp_path / "qwen-batch" / "1.7B") == "1.7B"


def test_batch_model_dir_prefers_the_configured_one(tmp_path):
    good = tmp_path / "models" / "qwen-batch" / "1.7B" / "aaa"
    _weights(good)
    _weights(tmp_path / "models" / "qwen-batch" / "0.6B" / "bbb")
    (tmp_path / "config.json").write_text(
        json.dumps({"batch_inference": {"model_dir": str(good)}}), encoding="utf-8")
    assert _batch_model_dir(tmp_path) == good


def test_batch_model_dir_never_crosses_sizes(tmp_path):
    """配置说 1.7B，那份没了——宁可不改指，也不许按字典序掉到 0.6B。"""
    _weights(tmp_path / "models" / "qwen-batch" / "0.6B" / "bbb")
    missing = tmp_path / "models" / "qwen-batch" / "1.7B" / "gone"
    (tmp_path / "config.json").write_text(
        json.dumps({"batch_inference": {"model_dir": str(missing)}}), encoding="utf-8")
    assert _batch_model_dir(tmp_path) is None


def test_batch_model_dir_accepts_a_changed_revision_within_the_same_size(tmp_path):
    """修订号变了但仍属同一尺寸：可以接上，这不算换模型。"""
    _weights(tmp_path / "models" / "qwen-batch" / "0.6B" / "bbb")
    fresh = tmp_path / "models" / "qwen-batch" / "1.7B" / "fresh"
    _weights(fresh)
    stale = tmp_path / "models" / "qwen-batch" / "1.7B" / "stale"
    (tmp_path / "config.json").write_text(
        json.dumps({"batch_inference": {"model_dir": str(stale)}}), encoding="utf-8")
    assert _batch_model_dir(tmp_path) == fresh


def test_batch_only_retargets_presets_to_the_same_size(tmp_path):
    """GGUF 没跟过来时预设改指 HF 目录，也必须落在 1.7B 上。"""
    hf = tmp_path / "models" / "qwen-batch" / "1.7B" / "fd4b"
    _weights(hf)
    _weights(tmp_path / "models" / "qwen-batch" / "0.6B" / "aaa")
    gguf = tmp_path / "models" / "versions" / "x" / "qwen3-tts-12hz-1.7b-base-orig.gguf"
    (tmp_path / "config.json").write_text(json.dumps({
        "batch_inference": {"model_dir": str(tmp_path / "models" / "qwen-batch" / "1.7B" / "missing"),
                            "source_model": str(gguf)},
        "voices": [{"id": "v1", "model_dir": str(gguf)}],
        "model_templates": [],
    }), encoding="utf-8")
    assert rewrite_batch_only(tmp_path) is True
    value = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert value["voices"][0]["model_dir"] == str(hf)
    assert value["batch_inference"]["source_model"] == str(hf)
