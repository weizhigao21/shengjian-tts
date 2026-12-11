"""工作流联动页：工作流 / MCP 两个页签，MCP 页给出一条可复制的接入命令。"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from voice_workbench.desktop.layout.workflow import MCP_CAPABILITIES
from voice_workbench.gui import Window
from voice_workbench.mcp_server import TOOLS


def test_capability_list_covers_every_published_tool():
    listed = {name.strip() for _group, tools, _meaning in MCP_CAPABILITIES for name in tools.split("·")}
    assert listed == {tool["name"] for tool in TOOLS}


def test_service_tab_switches_between_workflow_and_mcp(tmp_path, qtbot):
    (tmp_path / "audio").mkdir()
    window = Window(8797, tmp_path, autostart=False)
    qtbot.addWidget(window)
    window.timer.stop()
    window.settings.timer.stop()
    window.navigate(2)
    assert window.service_pages.count() == 2
    assert window.service_buttons["workflow"].isChecked()
    assert window.service_pages.currentIndex() == 0

    window.service_buttons["mcp"].click()
    assert window.service_pages.currentIndex() == 1
    assert window.mcp_command.isReadOnly()
    assert window.mcp_command.text().endswith(" mcp")
    assert '"' in window.mcp_command.text()

    window.service_buttons["workflow"].click()
    assert window.service_pages.currentIndex() == 0
    window.close()
