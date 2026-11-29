"""P1-8：绑定地址、来源白名单与网络边界状态。"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
import zipfile

from voice_workbench.handoff.server import (HandoffState, build_bootstrap_zip,
                                            network_settings)


def _get(state, path="/health"):
    url = f"http://127.0.0.1:{state.port}{path}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_network_settings_default_keeps_lan_compatibility(tmp_path):
    value = network_settings(tmp_path)
    assert value["bind"] == "0.0.0.0"
    assert value["allow_ips"] == []
    assert value["tls_cert"] == "" and value["tls_key"] == ""


def test_network_settings_accepts_comma_and_space_lists(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({
        "handoff": {"bind": "192.168.1.5", "allow_ips": "192.168.1.0/24, 10.0.0.7"},
    }), encoding="utf-8")
    value = network_settings(tmp_path)
    assert value["bind"] == "192.168.1.5"
    assert value["allow_ips"] == ["192.168.1.0/24", "10.0.0.7"]


def test_allow_ips_is_enforced_and_invalid_entries_fail_closed(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({
        "handoff": {"allow_ips": ["192.168.1.0/24", "not-an-ip"]},
    }), encoding="utf-8")
    state = HandoffState(tmp_path)
    try:
        assert state.allows("192.168.1.42") is True
        assert state.allows("10.0.0.7") is False
        assert state.allows("not-an-ip") is False
        security = state.security()
        assert security["bind"] == "0.0.0.0"
        assert security["plaintext"] is True
        assert security["warning"]
        assert security["invalid_allow_ips"] == ["not-an-ip"]
    finally:
        state.stop()


def test_no_allow_list_keeps_the_old_open_behavior(tmp_path):
    state = HandoffState(tmp_path)
    try:
        assert state.allows("192.168.1.42") is True
        assert state.allows("") is True
        assert state.security()["plaintext"] is True
    finally:
        state.stop()


def test_bind_and_allow_ips_are_applied_to_the_live_server(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({
        "handoff": {"bind": "127.0.0.1", "allow_ips": ["127.0.0.1/32"]},
    }), encoding="utf-8")
    state = HandoffState(tmp_path)
    try:
        state.link_up()
        status = state.status()
        assert status["link"] == "on"
        assert status["security"]["bind"] == "127.0.0.1"
        assert status["address"] == "127.0.0.1"
        assert status["url"].startswith("http://127.0.0.1:")
        assert _get(state, "/health")[0] == 200
    finally:
        state.stop()


def test_a_request_from_outside_the_allow_list_is_rejected(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({
        "handoff": {"bind": "127.0.0.1", "allow_ips": ["10.0.0.0/8"]},
    }), encoding="utf-8")
    state = HandoffState(tmp_path)
    try:
        state.link_up()
        assert _get(state, "/health")[0] == 403
    finally:
        state.stop()


def test_missing_tls_files_stop_the_link_instead_of_falling_back_to_plaintext(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({
        "handoff": {"tls_cert": str(tmp_path / "missing.crt"),
                    "tls_key": str(tmp_path / "missing.key")},
    }), encoding="utf-8")
    state = HandoffState(tmp_path)
    try:
        status = state.link_up()
        assert status["link"] == "error"
        assert "TLS" in status["link_error"]
    finally:
        state.stop()


def test_only_one_tls_file_is_a_config_error_not_plaintext(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({
        "handoff": {"bind": "127.0.0.1", "tls_cert": str(tmp_path / "only.crt")},
    }), encoding="utf-8")
    state = HandoffState(tmp_path)
    try:
        assert state.security()["tls_error"]
        status = state.link_up()
        assert status["link"] == "error"
        assert "必须同时配置" in status["link_error"]
    finally:
        state.stop()


def test_https_bootstrap_keeps_the_scheme_in_marker_and_launcher():
    import io

    payload = build_bootstrap_zip("127.0.0.1", 9000, "ABCD", "batch",
                                  {"version": "v", "files": 1, "bytes": 1}, scheme="https")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        marker = json.loads(archive.read("handoff.json").decode("utf-8"))
        batch = archive.read("开始接收.bat").decode("utf-8")
        readme = archive.read("使用说明.txt").decode("utf-8")
    assert marker["scheme"] == "https"
    assert "set \"SCHEME=https\"" in batch
    assert "%SCHEME%://%HOST%:%PORT%/%CODE%/program.zip" in batch
    assert "--scheme %SCHEME%" in batch
    assert "https://127.0.0.1:9000" in readme
