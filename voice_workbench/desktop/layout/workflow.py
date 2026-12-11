"""WorkflowLayout responsibilities, composed by the owning Qt widget."""
from __future__ import annotations
import sys
from pathlib import Path
from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtWidgets import (QApplication, QButtonGroup, QFrame, QGridLayout, QMessageBox,
                             QScrollArea, QSizePolicy, QStackedWidget, QTextEdit, QVBoxLayout,
                             QHBoxLayout, QLineEdit, QWidget)
from PyQt6.QtGui import QDesktopServices
from ...ui import button, label
from ..api_client import checked
from .common import card


# 与 voice_workbench/mcp_server.py 的 TOOLS 对应，一行一类，避免把 20 个工具平铺成一堵墙。
MCP_CAPABILITIES = (
    ("配音生成", "list_voices · speak · speak_dialogue · get_job",
     "列音色、文字转语音、多角色对白、查询生成进度"),
    ("字幕识别", "transcribe · list_translation_sessions · get_subtitle · correct_subtitle",
     "音视频转写、列出识别记录、分块读字幕、修正字幕行"),
    ("翻译回流", "translate_subtitle · save_translation · list_translation_runs · get_translation_run",
     "触发整条翻译、回写外部译文、查看翻译运行记录"),
    ("术语库", "list_translation_terms · add_translation_term · update_translation_term · disable_translation_term",
     "查询、新增或更新固定译法、停用术语"),
    ("翻译记忆", "list_translation_memory · add_translation_memory · update_translation_memory · delete_translation_memory",
     "查询可直接复用的译文、写入或维护翻译记忆"),
)


def mcp_command():
    """一条命令就让 AI 客户端起 MCP 进程；打包版指向同目录的服务程序。"""
    from ...runtime import frozen, project_root
    if frozen():
        service = project_root() / "声笺服务.exe"
        return f'"{service}" mcp'
    return f'"{Path(sys.executable)}" -m voice_workbench mcp'


class ScrollBody(QWidget):
    """滚动内容按最小需求报高度：窗口够大时由内部 stretch 撑满，不够才出滚动条。"""

    def sizeHint(self):
        return self.minimumSizeHint()


class WorkflowLayout:
    def copy_workflow_link(self):
        QApplication.clipboard().setText(self.workflow_link.text())
        self.statusBar().showMessage("接入链接已复制", 3500)

    def copy_api_config(self):
        text = self.link_config.toPlainText().strip()
        if not text:
            self.statusBar().showMessage("保存声音预设后，这里才会生成可复制的 API 配置。", 6000)
            return
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage("API 配置已复制", 3500)

    def copy_mcp_command(self):
        QApplication.clipboard().setText(self.mcp_command.text())
        self.statusBar().showMessage("MCP 接入命令已复制，粘贴到 AI 客户端的 MCP 配置即可。", 5000)

    def show_service_page(self, key):
        pages = getattr(self, "service_pages", None)
        if pages is None:
            return
        pages.setCurrentIndex(1 if key == "mcp" else 0)
        scroll = pages.currentWidget()
        if hasattr(scroll, "verticalScrollBar"):
            scroll.verticalScrollBar().setValue(0)

    def release_engine(self):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("释放引擎 / 显存")
        box.setText("释放后，正在排队的生成会暂停；下次生成需要重新加载模型。")
        release = box.addButton("释放引擎", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() is not release:
            return
        self.call(lambda c: checked(c.post("/engine/release")),
                  lambda r: self.statusBar().showMessage(r["msg"], 8000))

    # ------------------------------------------------------------ MCP 面板

    def _mcp_card(self):
        frame, layout = card(
            "AI 助手接入 · MCP",
            "让 Claude Desktop、Cursor、Cline、豆包工作等 AI 客户端直接调用声笺的 20 个工具：配音、字幕、翻译都走本机服务。")
        caps = QGridLayout()
        caps.setContentsMargins(0, 0, 0, 0)
        caps.setHorizontalSpacing(16)
        caps.setVerticalSpacing(8)
        for row, (name, tools, meaning) in enumerate(MCP_CAPABILITIES):
            title = label(name, "section")
            title.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            title.setFixedWidth(72)
            caps.addWidget(title, row, 0)
            names = label(tools, "tool")
            names.setWordWrap(True)
            names.setToolTip(meaning)
            names.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            caps.addWidget(names, row, 1)
        caps.setColumnStretch(1, 1)
        layout.addLayout(caps)
        note = label("在 AI 客户端的 MCP 配置（STDIO）里填这一条命令；它只把请求转给正在运行的服务，"
                     "不新开端口，也不占第二个推理实例。", "hint")
        note.setWordWrap(True)
        layout.addWidget(note)
        command_row = QHBoxLayout()
        command_row.setSpacing(8)
        badge = label("● stdio · 无需端口")
        badge.setObjectName("badge")
        command_row.addWidget(badge)
        self.mcp_command = QLineEdit(mcp_command())
        self.mcp_command.setObjectName("code")
        self.mcp_command.setReadOnly(True)
        self.mcp_command.setCursorPosition(0)
        self.mcp_command.setToolTip("AI 客户端启动 MCP 时执行的命令，可直接粘贴到客户端的 mcpServers 配置。")
        command_row.addWidget(self.mcp_command, 1)
        command_row.addWidget(button("复制命令", self.copy_mcp_command, "copy", "primary"))
        layout.addLayout(command_row)
        return frame

    def _mcp_panel(self):
        body = ScrollBody()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 16, 12, 0)
        layout.setSpacing(0)
        layout.addWidget(self._mcp_card())
        layout.addStretch()
        return body

    # ------------------------------------------------------------ 工作流面板

    def _workflow_panel(self):
        body = ScrollBody()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 16, 12, 0)
        layout.setSpacing(0)
        config_card, config_layout = card("音色自动发现", "复制接入链接到双语工作流，读取声音预设后选择音色并批量生成。")
        row = QHBoxLayout()
        row.setSpacing(8)
        badge = label("●  仅本机访问")
        badge.setObjectName("badge")
        row.addWidget(badge)
        self.workflow_link = QLineEdit(self.url + "/workflow")
        self.workflow_link.setReadOnly(True)
        self.workflow_link.setToolTip("在双语工作流的 API 参数中粘贴此链接，点击「读取音色」。")
        row.addWidget(self.workflow_link, 1)
        row.addWidget(button("复制接入链接", self.copy_workflow_link, "copy", "primary"))
        row.addWidget(button("复制 API 配置", self.copy_api_config, "copy", "ghost"))
        config_layout.addLayout(row)
        config_layout.addWidget(label("音色来自声音库中的已保存预设。新增或修改预设后，在工作流点击「刷新音色」；批量开始前自动核对版本。", "hint"))
        self.link_config = QTextEdit()
        self.link_config.setObjectName("code")
        self.link_config.setReadOnly(True)
        self.link_config.setPlaceholderText("保存声音预设后，这里会显示一份可直接粘贴的 API 配置。")
        self.link_config.setFixedHeight(150)
        config_layout.addWidget(self.link_config)
        config_layout.addWidget(label("双语工作流：模式选择「API 服务器」→ 粘贴链接 → 读取音色 → 选择音色。", "hint"))
        layout.addWidget(config_card)
        layout.addSpacing(16)
        log_card, log_layout = card()
        tools = QHBoxLayout()
        tools.addWidget(label("服务日志", "section"), 1)
        self.reconnect_button = button("重新连接", self.reconnect_service, "retry", "ghost")
        self.reconnect_button.setToolTip("连接已有服务；服务已退出时在同一端口重新启动，不中断正在运行的服务。")
        tools.addWidget(self.reconnect_button)
        tools.addWidget(button("释放引擎 / 显存", self.release_engine, "cpu"))
        tools.addWidget(button("打开日志目录", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.data_dir / "logs"))), "folder"))
        log_layout.addLayout(tools)
        self.service_log = QTextEdit()
        self.service_log.setObjectName("code")
        self.service_log.setReadOnly(True)
        self.service_log.document().setMaximumBlockCount(2000)
        self.service_log.setPlaceholderText("启动日志会显示在这里。片段错误可在生成结果中双击查看。")
        self.service_log.setMinimumHeight(150)
        # 日志占满卡片剩余高度：高度由布局给，不拿 QTextEdit 自带的 192 尺寸提示去撑页面。
        self.service_log.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        log_layout.addWidget(self.service_log, 1)
        layout.addWidget(log_card, 1)
        return body

    # ------------------------------------------------------------ 页面

    def _panel_scroll(self, body):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(body)
        return scroll

    def _service_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 20, 24, 18)
        layout.setSpacing(0)
        layout.addWidget(label("连接你的工作流", "title"))
        layout.addSpacing(6)
        layout.addWidget(label("双语工作流走 HTTP 接入链接，AI 客户端走 MCP；两者都复用本机服务，音频接收后自动清理。", "muted"))
        layout.addSpacing(14)
        tabs = QHBoxLayout()
        tabs.setSpacing(20)
        self.service_buttons = {}
        group = QButtonGroup(page)
        for key, text in (("workflow", "工作流"), ("mcp", "MCP")):
            tab = button(text, lambda _, k=key: self.show_service_page(k), kind="libraryTab")
            tab.setCheckable(True)
            group.addButton(tab)
            self.service_buttons[key] = tab
            tabs.addWidget(tab)
        tabs.addStretch()
        layout.addLayout(tabs)
        hairline = QFrame()
        hairline.setObjectName("settingsDivider")
        hairline.setFixedHeight(1)
        layout.addWidget(hairline)
        self.service_pages = QStackedWidget()
        for body in (self._workflow_panel(), self._mcp_panel()):
            self.service_pages.addWidget(self._panel_scroll(body))
        layout.addWidget(self.service_pages, 1)
        self.service_buttons["workflow"].setChecked(True)
        self.tabs.addWidget(page)
