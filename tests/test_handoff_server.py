"""handoff HTTP 服务本体：只静音对端断开，不吞真实异常。"""
from __future__ import annotations

from voice_workbench.handoff.server import _Handler, _HandoffServer


def _server():
    return _HandoffServer(("127.0.0.1", 0), _Handler)


def test_client_reset_is_not_printed(capsys):
    server = _server()
    try:
        try:
            raise ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。")
        except ConnectionResetError:
            server.handle_error(None, ("127.0.0.1", 50000))
    finally:
        server.server_close()
    assert capsys.readouterr().err == ""


def test_real_error_still_gets_a_traceback(capsys):
    server = _server()
    try:
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            server.handle_error(None, ("127.0.0.1", 50000))
    finally:
        server.server_close()
    assert "RuntimeError: boom" in capsys.readouterr().err
