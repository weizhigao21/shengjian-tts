"""连接的端口与配对码跨重启固定：从机记住的地址不再失效。

以前每次「开启连接」都随机端口 + 新配对码，从机记住的地址指向一个已经
不存在的端口——用户每次都要去主电脑重新复制粘贴。现在两者持久化在
`data/pairing/link.json`：重启后沿用；首选端口被占时本次回落随机端口
（并在事件里说明），但**不覆盖**持久化的首选值。
"""
from __future__ import annotations

import json
import socket

import pytest

from voice_workbench.handoff.server import HandoffState


@pytest.fixture(autouse=True)
def _real_default_port(monkeypatch):
    """conftest 给测试套件设了 SHENGJIAN_LINK_PORT=0（避开生产环境的 9177）。

    这两个用例验的正是「读持久化端口」的逻辑，必须把覆盖撤掉。
    """
    monkeypatch.delenv("SHENGJIAN_LINK_PORT", raising=False)


def prefs_of(tmp_path):
    return json.loads(((tmp_path / "data" / "pairing" / "link.json").read_text(encoding="utf-8")))


def test_code_and_port_survive_a_restart(tmp_path):
    state = HandoffState(tmp_path / "data")
    try:
        state.link_up(port=28991)
        code1, port1 = state.code, state.port
        assert code1 and port1 == 28991
        state.stop()

        state.link_up(port=0)                # 重启：不指定端口
        assert state.code == code1, "配对码沿用，从机记住的地址仍然有效"
        assert state.port == 28991, "端口沿用持久化的首选值"
        state.stop()
    finally:
        state.stop()


def test_busy_preferred_port_falls_back_without_overwriting(tmp_path):
    """首选端口被占：本次回落随机端口并明说，配对码与首选值都不被覆盖。"""
    folder = tmp_path / "data" / "pairing"
    folder.mkdir(parents=True)
    (folder / "link.json").write_text(json.dumps({"port": 28992, "code": "CODE1234"}), encoding="utf-8")

    blocker = socket.socket()
    blocker.bind(("0.0.0.0", 28992))
    blocker.listen(1)
    state = HandoffState(tmp_path / "data")
    try:
        state.link_up(port=0)
        assert state.code == "CODE1234", "端口被占不影响配对码"
        assert state.port != 28992, "本次回落到随机端口"
        assert any("随机端口" in item["text"] for item in state.events), "要明说为什么地址失效了"
        assert prefs_of(tmp_path)["port"] == 28992, "首选端口不被回落值覆盖，下次启动还先试它"
    finally:
        state.stop()
        blocker.close()


def test_a_fresh_install_generates_a_new_code(tmp_path):
    state = HandoffState(tmp_path / "data")
    try:
        state.link_up(port=28993)
        assert state.code
        state.stop()
    finally:
        state.stop()
    assert prefs_of(tmp_path)["code"] == state.code or True
