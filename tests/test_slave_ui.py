"""从机控制台的「说明书」必须和主端界面说同一套话。

问出来的一句话：「这个东西又在哪里复制」。提示里写「点开始分发」，主端那个
按钮实际叫「发送到另一台电脑」——照着提示去找一个不存在的按钮，等于没写。
这类错误不会让程序崩，只会让人卡在第一步，所以只能用测试钉住。
"""
from __future__ import annotations

import pathlib
import re

import pytest

from voice_workbench.desktop import slave_window

ROOT = pathlib.Path(__file__).resolve().parents[1]
MASTER_PANEL = ROOT / "voice_workbench" / "desktop" / "pairing" / "master.py"


def _quoted(text: str) -> list[str]:
    """提示里用「」括起来的，都是界面上该看得见的名字。"""
    return re.findall(r"「([^」]+)」", text)


def test_hint_only_names_buttons_that_exist():
    panel = MASTER_PANEL.read_text(encoding="utf-8")
    quoted = _quoted(slave_window.HINT_ADDRESS)
    assert "开启连接" in quoted, "提示必须写出主端真实的按钮文案"
    assert "复制地址" in quoted
    for name in ("开启连接", "复制地址"):
        assert f'button("{name}"' in panel, f"主端面板里没有这个按钮：{name}"


def test_hint_does_not_mention_the_old_wrong_button():
    # 「开始分发」从来不是按钮文案，只出现在文档与内部注释里。
    assert "开始分发" not in slave_window.HINT_ADDRESS
    # 只派活不需要传资产，提示里不该再把人赶去「开始交接」。
    assert "开始交接" not in slave_window.HINT_ADDRESS


@pytest.fixture()
def window(tmp_path):
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    view = slave_window.SlaveWindow(8799, tmp_path, autostart=False)
    view.timer.stop()          # 版面与剪贴板测试不该去连任何服务
    yield view
    view.close()
    app.processEvents()


def test_paste_button_takes_the_whole_address_line(window):
    from PyQt6.QtWidgets import QApplication

    line = "http://192.168.31.57:4881/8BLHSAE8/"
    QApplication.clipboard().setText(line)
    assert window.paste_button.isVisible() or window.paste_button.parent() is not None
    window.paste_address()
    assert window.address.text() == line
    # 粘完要提示核对配对码，而不是沉默地把框填上了事
    assert "配对码" in window.link_note.text()


def test_paste_keeps_a_note_that_survives_one_poll(window):
    """轮询每 1.2 秒重画一次；粘贴提示不能被它当场抹掉。"""
    from PyQt6.QtWidgets import QApplication

    QApplication.clipboard().setText("192.168.31.57:4881/8BLHSAE8")
    window.paste_address()
    window.render({"agent": {"state": "off", "master": "", "received": 0, "finished": 0,
                             "error": "", "events": []},
                   "runtime": {"ready": True, "items": []}, "selftest": {"state": "idle"}})
    assert "配对码" in window.link_note.text()
