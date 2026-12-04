"""WorkflowLayout responsibilities, composed by the owning Qt widget."""
from __future__ import annotations
from PyQt6.QtCore import QUrl
from PyQt6.QtWidgets import QApplication, QMessageBox, QTextEdit, QVBoxLayout, QHBoxLayout, QLineEdit, QWidget
from PyQt6.QtGui import QDesktopServices
from ...ui import button, label
from ..api_client import checked
from .common import card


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

    def _service_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 20, 28, 22)
        layout.setSpacing(0)
        layout.addWidget(label("连接你的双语工作流", "title"))
        layout.addSpacing(6)
        layout.addWidget(label("字幕 → 配音片段 → 混音。仅保留生成记录，音频接收后自动清理。", "muted"))
        layout.addSpacing(20)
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
        layout.addWidget(config_card)
        layout.addSpacing(16)
        log_card, log_layout = card()
        tools = QHBoxLayout()
        tools.addWidget(label("服务日志", "section"), 1)
        from ..api_client import checked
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
        log_layout.addWidget(self.service_log, 1)
        layout.addWidget(log_card, 1)
        layout.addSpacing(12)
        layout.addWidget(label("双语工作流：模式选择「API 服务器」→ 粘贴链接 → 读取音色 → 选择音色。", "hint"))
        self.tabs.addWidget(page)
