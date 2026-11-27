"""线协议契约：版本、消息、错误码、文件键。

这些断言看起来琐碎，但每一条都对应一次真实的翻车：magic 写错就两端互相听不见，
文件键跟着顺序变就断点归错文件，错误码缺失界面就只能把中文异常怼给用户。
"""
from __future__ import annotations

import json

from voice_workbench.handoff import discovery, identity, protocol


def test_magic_is_versioned_but_still_accepts_the_previous_one():
    assert protocol.MAGIC.endswith("/2")
    assert protocol.LEGACY_MAGIC.endswith("/1")
    assert discovery._parse(protocol.message("who", token="t"))["token"] == "t"
    legacy = json.dumps({"magic": "shengjian-handoff/1", "kind": "who", "token": "t"}).encode()
    assert discovery._parse(legacy)["token"] == "t", "升级期间对面可能是旧版本"
    assert discovery._parse(b'{"kind":"who"}') is None, "不带 magic 的包不该被当成询问"


def test_reply_never_carries_the_pairing_code():
    """发现层是公开的：同网段谁都能广播。码一旦混进应答，等于对全楼开放。"""
    payload = json.loads(discovery._payload("here", port=8765, files=1, bytes=2))
    assert "code" not in payload, "应答里绝不能出现配对码"
    assert payload["kind"] == "here"


def test_file_key_is_stable_and_does_not_leak_the_path():
    key = protocol.file_key("data/models/qwen-batch/1.7B/rev-a/model.safetensors")
    assert key == protocol.file_key("data/models/qwen-batch/1.7B/rev-a/model.safetensors")
    assert len(key) == 16 and key.isalnum()
    assert "models" not in key and "/" not in key
    assert key != protocol.file_key("data/voices/ref.wav")


def test_error_codes_cover_every_failure_the_ui_has_to_explain():
    for code in ("HANDOFF_NOT_READY", "HANDOFF_BAD_CODE", "HANDOFF_DENIED", "HANDOFF_EXPIRED",
                 "HANDOFF_GONE", "HANDOFF_RANGE", "HANDOFF_BUSY", "HANDOFF_VERSION"):
        status, text = protocol.ERRORS[code]
        assert 400 <= status < 600 and text


def test_machine_id_is_stable_within_a_process():
    assert identity.machine_id() == identity.machine_id()
    assert len(identity.machine_id()) == 12


def test_registry_refuses_to_grow_without_bound():
    """被刷屏时不能无限堆请求：同网段里任何一个脚本都能每秒发一条。"""
    registry = discovery.PairRegistry(limit=5)
    for index in range(20):
        registry.register(f"tok-{index}", f"192.168.31.{index}", f"192.168.31.{index}")
    assert len(registry.pending()) == 5
    newest = {item["token"] for item in registry.pending()}
    assert "tok-19" in newest, "最后来的那条要留下"
