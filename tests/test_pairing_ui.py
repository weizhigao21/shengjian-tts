"""主仆模式的界面结构：一个入口、两个角色页、各页只放自己该管的事。

上一轮把「发送 / 接收 / 作为从机」三块并排塞进设置页，结果被问「这个东西
又在哪里复制」——功能都在，但看不出先后与归属。这些测试钉的就是归属。
"""
from __future__ import annotations

import os
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _labels(widget):
    from PyQt6.QtWidgets import QLabel
    return {item.text() for item in widget.findChildren(QLabel)}


def test_slave_page_has_no_nested_scroll(app, tmp_path):
    """角色页自己带滚动区，内嵌的控制台就不能再带一个。

    两层 QScrollArea 套在一起时，内层会被压到几十像素——「运行库」卡当时
    只剩第一行，看起来像数据没读到。
    """
    from voice_workbench.desktop.pairing.window import PairingWindow
    window = PairingWindow(8798, tmp_path, autostart=False)
    window.slave.timer.stop()
    try:
        from PyQt6.QtWidgets import QScrollArea
        assert window.slave.embedded is True
        assert window.slave.scroll is None
        # 这一页从头到尾只有一个滚动区：外层那一层，控制台自己不再带。
        page = window.pages.widget(1)
        assert isinstance(page, QScrollArea)
        assert page.findChildren(QScrollArea) == []
        assert window.slave.findChildren(QScrollArea) == []
    finally:
        window.close()


def test_master_page_holds_four_blocks_in_order(app, tmp_path):
    """顺序就是发生顺序：先连接（从机才有机会接上），再派活，再看设备；
    资产交接是可选的一步，排在最后。

    以前资产交接排在最前，于是「没传完 9 GB」被当成「连不上」——从机连
    领活的资格都没有。这条测试钉的就是那次解耦。
    """
    from voice_workbench.desktop.pairing.window import PairingWindow
    window = PairingWindow(8798, tmp_path, autostart=False)
    window.master.timer.stop()
    try:
        titles = _labels(window.master)
        assert {"连接", "任务池", "已连的设备", "资产交接"} <= titles
        body = window.master.layout()
        order = [_labels(body.itemAt(index).widget())
                 for index in range(body.count()) if body.itemAt(index).widget()]
        assert "连接" in order[0]
        assert "任务池" in order[1]
        assert "已连的设备" in order[2]
        assert "资产交接" in order[3]
    finally:
        window.close()


def test_role_is_remembered_between_openings(app, tmp_path):
    from voice_workbench.desktop.pairing.window import PairingWindow, MASTER, SLAVE
    first = PairingWindow(8798, tmp_path, autostart=False)
    first.slave.timer.stop()
    first.master.timer.stop()
    assert first.role == MASTER
    first.select_role(SLAVE)
    first.close()

    second = PairingWindow(8798, tmp_path, autostart=False)
    second.slave.timer.stop()
    second.master.timer.stop()
    try:
        assert second.role == SLAVE
        assert second.pages.currentIndex() == 1
    finally:
        second.close()


def test_role_follows_who_sent_the_invitation(app, tmp_path):
    """谁发起邀请，谁就是主；谁接受邀请，谁就是从。

    角色不是「上次点过哪个页签」，而是这次关系里的方向：`mark_role` 由两个动作
    触发——开了连接（发出地址与配对码）、连上别人的地址（接受了邀请）。
    """
    from voice_workbench.desktop.pairing.window import PairingWindow, MASTER, SLAVE
    window = PairingWindow(8798, tmp_path, autostart=False)
    window.master.timer.stop()
    window.slave.timer.stop()
    try:
        window.select_role(SLAVE)
        assert window.pages.currentIndex() == 1
        # 这台发出邀请：翻回主电脑页，并记住。
        window.mark_role(MASTER)
        assert window.role == MASTER and window.pages.currentIndex() == 0
        # 这台接受邀请：翻到从电脑页。
        window.mark_role(SLAVE)
        assert window.role == SLAVE and window.pages.currentIndex() == 1
    finally:
        window.close()


def test_marking_a_role_does_not_fire_a_request(app, tmp_path):
    """mark_role 只切页：它是在「刚才那个请求的回包里」被调的。

    再发一次会让 apply → mark_role → poll 转成圈，还会把刚拿到的状态覆盖成上一拍。
    """
    from voice_workbench.desktop.pairing.window import PairingWindow, MASTER, SLAVE
    window = PairingWindow(8798, tmp_path, autostart=False)
    window.master.timer.stop()
    window.slave.timer.stop()
    try:
        window.select_role(SLAVE)
        window.mark_role(SLAVE)          # 同角色：连页面都不该动
        calls = []
        window.master.poll = lambda: calls.append("master")
        window.slave.poll = lambda: calls.append("slave")
        window.mark_role(MASTER)
        assert calls == []
    finally:
        window.close()


def test_automatic_reconnect_does_not_claim_the_slave_role(app, tmp_path):
    """开窗自动连回去不是「接受邀请」的那一刻，不该把角色翻成从机。"""
    from voice_workbench.desktop.slave_window import SlaveConsole
    hits = []
    console = SlaveConsole(8798, tmp_path, autostart=False,
                           on_connected=lambda: hits.append("slave"))
    try:
        console._assume_slave({"agent": {"enabled": True}}, assume=False)
        assert hits == []
        console._assume_slave({"agent": {"enabled": True}}, assume=True)
        assert hits == ["slave"]
        # 没连上（enable=False）不算接受邀请。
        console._assume_slave({"agent": {"enabled": False}}, assume=True)
        assert hits == ["slave"]
    finally:
        console.closing = True
        console.timer.stop()


def test_both_role_actions_are_wired_to_the_rule():
    """静态守卫：两个动作各自把角色定下来，且自动重连那条路绕开它。"""
    master = (ROOT / "voice_workbench/desktop/pairing/master.py").read_text(encoding="utf-8")
    receive = (ROOT / "voice_workbench/desktop/pairing/receive.py").read_text(encoding="utf-8")
    window = (ROOT / "voice_workbench/desktop/pairing/window.py").read_text(encoding="utf-8")
    slave = (ROOT / "voice_workbench/desktop/slave_window.py").read_text(encoding="utf-8")
    assert "send_invitation()" in master, "开了连接却没把这台记成主电脑"
    assert "accept_invitation()" in receive, "接收资产却没把这台记成从电脑"
    assert "on_connected=self.accept_invitation" in window, "连上别人没接回角色判定"
    assert "assume=False" in slave, "自动重连也在改角色，开一次窗就翻一次"


def test_settings_page_keeps_only_one_entry_row():
    """设置页不该再自己画发送/接收/作为从机：那是窗口里的活。"""
    source = (ROOT / "voice_workbench/desktop/settings/handoff.py").read_text(encoding="utf-8")
    for gone in ('button("开始交接"', 'button("从另一台电脑接收"', 'button("派发当前作品"',
                 'settings_row("作为从机"', 'settings_row("发送"', 'settings_row("接收"'):
        assert gone not in source, f"设置页里还留着 {gone}，功能又串回去了"
    assert 'button("打开主仆模式"' in source


def test_sidebar_entry_is_not_a_tab(app, tmp_path):
    """侧栏这一项点开的是窗口，不是第 5 个页签。

    混进 nav_buttons 会连带把 `index == i` 的对齐逻辑弄错，「设置」会指到别处。
    """
    from voice_workbench.desktop.window import Window
    window = Window(8792, tmp_path, autostart=False)
    window.timer.stop()
    window.settings.timer.stop()
    try:
        assert window.pairing_button.text() == "主仆模式"
        assert window.pairing_button not in window.nav_buttons
        assert len(window.nav_buttons) == 4
    finally:
        window.close()


def test_master_panel_reflects_and_toggles_auto_dispatch(app):
    """自动派发的勾：状态跟着 /handoff 轮询走，点击时写一次配置。

    勾选状态**不发单独的请求**——假客户端返回裸 dict，`checked()` 收到就炸；
    这一条静态守卫钉住 apply() 路径上不许出现 GET /settings/dispatch。
    """
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QWidget
    from voice_workbench.desktop.pairing.master import MasterPanel
    from voice_workbench.desktop.settings.common import SettingsComponents

    puts = []

    class FakeResponse:
        is_error = False

        def json(self):
            return {"auto": True}

    class FakeClient:
        def put(self, path, json=None):
            puts.append((path, json))
            return FakeResponse()

        def get(self, path):
            return {}

    class Stub(QWidget, SettingsComponents):
        def __init__(self):
            super().__init__()
            self.owner = type("Owner", (), {"url": "http://127.0.0.1:1", "data_dir": pathlib.Path(".")})()

            def call(action, success=None, failure=None):
                result = action(FakeClient())
                if success is not None:
                    success(result)

            self.owner.call = call

    control = MasterPanel(Stub())
    try:
        # 轮询带回来的状态直接落到勾上。
        control.apply({"dispatch": {"auto": True, "total": 0}})
        assert control.auto_check.isChecked()
        control.apply({"dispatch": {"auto": False, "total": 0}})
        assert not control.auto_check.isChecked()
        assert puts == [], "打开面板不许发请求：勾选状态只来自轮询"

        # 用户点击：写一次配置，并进入宽限期。
        control.auto_check.setChecked(True)
        assert puts == [("/settings/dispatch", {"auto": True})]
        assert control.auto_until > 0
    finally:
        control.timer.stop()


def test_master_panel_apply_makes_no_settings_request():
    """静态守卫：apply / _render_dispatch 路径上不许出现 GET /settings/dispatch。"""
    source = (ROOT / "voice_workbench/desktop/pairing/master.py").read_text(encoding="utf-8")
    assert 'client.get("/settings/dispatch")' not in source, \
        "假客户端返回裸 dict，checked() 收到就炸；勾选状态只能来自 /handoff 轮询"
