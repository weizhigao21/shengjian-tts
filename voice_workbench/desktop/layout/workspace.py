"""UiLayout responsibilities, composed by the owning Qt widget."""
from __future__ import annotations
import time
from PyQt6.QtCore import Qt, QSize, QTimer, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QFrame, QMessageBox, QVBoxLayout, QAbstractItemView, QGraphicsDropShadowEffect, QHBoxLayout, QHeaderView, QLabel,
    QStackedWidget, QWidget,
)
from ... import __version__
from ...ui import application_icon, STYLE, ElidedLabel, RecentTasks, button, label
from ..api_client import checked
from .generation import GenerationLayout
from .player import PlayerLayout
from .workflow import WorkflowLayout
from ..components.inference_status import InferenceStatus


class ServiceBanner(ElidedLabel):
    """The footer service line is also the always-available recovery entry."""
    clicked = pyqtSignal()

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("本地服务状态，点击查看连接选项")

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class UiLayout(GenerationLayout, PlayerLayout, WorkflowLayout):
    def _build(self):
        self.setStyleSheet(STYLE)
        self.setMinimumSize(1080, 720)
        self.resize(1380, 900)
        shell = QWidget()
        shell.setObjectName("shell")
        outer = QHBoxLayout(shell)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(208)
        nav = QVBoxLayout(sidebar)
        nav.setContentsMargins(14, 18, 14, 12)
        nav.setSpacing(4)
        brand = QHBoxLayout()
        brand.setContentsMargins(2, 0, 0, 0)
        brand.setSpacing(10)
        mark = QLabel()
        mark.setPixmap(application_icon().pixmap(QSize(32, 32)))
        brand.addWidget(mark)
        wordmark = QVBoxLayout()
        wordmark.setSpacing(1)
        wordmark.addWidget(label("声笺", "brand"))
        wordmark.addWidget(label("本地配音工作台", "tagline"))
        brand.addLayout(wordmark)
        brand.addStretch()
        nav.addLayout(brand)
        nav.addSpacing(16)
        self.new_document_button = button("新建配音", self.new_document, "plus", "newWork")
        self.new_document_button.setMinimumHeight(36)
        nav.addWidget(self.new_document_button)
        nav.addSpacing(14)
        self.nav_buttons = []
        for index, (text, symbol) in enumerate((("语音创作", "pen"), ("声音库", "voices"), ("工作流联动", "link"), ("设置", "settings"))):
            control = button(text, lambda _, i=index: self.navigate(i), symbol, "nav")
            control.setCheckable(True)
            control.setFixedHeight(34)
            self.nav_buttons.append(control)
            nav.addWidget(control)
        # 单独一钮：它不是第 5 个页签，点开的是另一个窗口，所以不进 nav_buttons
        # ——那个列表的下标就是页签下标，混进去会让「设置」指到别处。
        nav.addSpacing(4)
        self.pairing_button = button("主仆模式", self.open_pairing, "link", "nav")
        self.pairing_button.setFixedHeight(34)
        nav.addWidget(self.pairing_button)
        nav.addSpacing(18)
        nav.addWidget(label("最近作品", "groupTitle"))
        nav.addSpacing(6)
        self.jobs_table = RecentTasks()
        self.jobs_table.setObjectName("recentJobs")
        self.jobs_table.resolve_audio = self.job_audio_files
        self.jobs_table.describe_audio = self.job_audio_title
        self.jobs_table.audio_row_texts = self.job_audio_texts
        self.configure_table(self.jobs_table)
        self.jobs_table.horizontalHeader().hide()
        self.jobs_table.setColumnHidden(1, True)
        self.jobs_table.setColumnHidden(2, True)
        self.jobs_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.jobs_table.verticalHeader().setDefaultSectionSize(34)
        self.jobs_table.itemSelectionChanged.connect(self.select_job)
        self.jobs_table.delete_requested.connect(self.delete_job)
        self.jobs_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.jobs_table.customContextMenuRequested.connect(self.job_context_menu)
        nav.addWidget(self.jobs_table, 1)
        self.jobs_empty = label("新建作品后，生成记录保存在作品里", "muted")
        self.jobs_empty.setObjectName("jobsEmpty")
        self.jobs_empty.setWordWrap(True)
        nav.addWidget(self.jobs_empty)
        nav.addSpacing(6)
        footer = QWidget()
        footer.setObjectName("sidebarFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(2, 0, 2, 0)
        footer_layout.setSpacing(8)
        self.version_label = label(f"v{__version__}", "muted")
        self.version_label.setObjectName("appVersion")
        self.version_label.setToolTip("声笺 · 本地配音工作台")
        footer_layout.addWidget(self.version_label)
        self.banner = ServiceBanner("连接本地服务…")
        self.banner.setObjectName("banner")
        self.banner.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.banner.setToolTip(self.url)
        self.banner.clicked.connect(self.service_banner_clicked)
        footer_layout.addWidget(self.banner, 1)
        nav.addWidget(footer)
        outer.addWidget(sidebar)

        sheet = QWidget()
        sheet.setObjectName("sheet")
        main = QVBoxLayout(sheet)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        self.workspace_header = QWidget()
        self.workspace_header.setObjectName("workspaceHeader")
        self.workspace_header.setFixedHeight(44)
        header = QHBoxLayout(self.workspace_header)
        header.setContentsMargins(24, 0, 20, 0)
        header.setSpacing(12)
        self.page_title = label("工作台  /  语音创作", "crumb")
        header.addWidget(self.page_title)
        header.addStretch()
        self.inference_status = InferenceStatus()
        header.addWidget(self.inference_status, 1)
        main.addWidget(self.workspace_header)
        # 另一台电脑申请接入时的提示条：贴在页头下面，不挡操作，也不阻塞
        # 无人值守的界面（模态框曾经让整套测试挂在一个没人点的对话框上）。
        self.handoff_token = ""
        self.handoff_banner = QFrame()
        self.handoff_banner.setObjectName("handoffBanner")
        banner = QHBoxLayout(self.handoff_banner)
        banner.setContentsMargins(24, 10, 24, 10)
        banner.setSpacing(12)
        self.handoff_banner_text = label("", "hint")
        self.handoff_banner_text.setWordWrap(True)
        banner.addWidget(self.handoff_banner_text, 1)
        banner.addWidget(button("允许接收",
                                lambda: self.handoff_decide(self.handoff_token, "approve"),
                                "check", "primary"))
        banner.addWidget(button("拒绝",
                                lambda: self.handoff_decide(self.handoff_token, "deny"),
                                "close", "ghost"))
        self.handoff_banner.hide()
        main.insertWidget(1, self.handoff_banner)
        self.tabs = QStackedWidget()
        # Connect after all pages exist.
        main.addWidget(self.tabs, 1)
        self._generation_tab()
        self._voices_tab()
        self._service_tab()
        from ..settings import SettingsPanel
        self.settings = SettingsPanel(self)
        self.tabs.addWidget(self.settings)
        self.tabs.currentChanged.connect(self.sync_navigation)
        main.addWidget(self._transport())
        outer.addWidget(sheet, 1)
        self.setCentralWidget(shell)
        self.statusBar().setSizeGripEnabled(False)
        self.statusBar().hide()
        self.toast = QFrame(self)
        self.toast.setObjectName("toast")
        toast_shadow = QGraphicsDropShadowEffect(self.toast)
        toast_shadow.setBlurRadius(22)
        toast_shadow.setOffset(0, 5)
        toast_shadow.setColor(QColor(28, 27, 25, 34))
        self.toast.setGraphicsEffect(toast_shadow)
        self.toast_layout = QHBoxLayout(self.toast)
        self.toast_layout.setContentsMargins(12, 7, 12, 7)
        self.toast_text = label("", "hint")
        self.toast_text.setWordWrap(True)
        self.toast_layout.addWidget(self.toast_text)
        self.toast.hide()
        self.statusBar().messageChanged.connect(self.show_toast)
        self.sync_navigation(0)
        self.text_edit.setFocus()
        # 另一台电脑广播找过来时主动问一句。只靠设置页那一行不够：
        # 用户多半停在工作台，不会正好翻到「局域网分发」。
        self.handoff_asked = {}
        self.handoff_timer = QTimer(self)
        self.handoff_timer.setInterval(3000)
        self.handoff_timer.timeout.connect(self.watch_handoff)
        self.handoff_timer.start()

    def open_pairing(self, *_):
        """一个入口：窗口里再选「主电脑 / 从电脑」，不在这里预先判断角色。"""
        from PyQt6 import sip
        from ..pairing.window import PairingWindow
        window = getattr(self, "pairing_window", None)
        if window is None or sip.isdeleted(window):
            self.pairing_window = PairingWindow(self.port, self.data_dir, main_window=self)
        self.pairing_window.show()
        self.pairing_window.raise_()
        self.pairing_window.activateWindow()

    def watch_handoff(self):
        if not getattr(self, "ready", False) or not getattr(self, "url", ""):
            return
        self.call(lambda client: checked(client.get("/handoff")),
                  self.handoff_prompt, lambda error: None)

    def handoff_prompt(self, state):
        pending = state.get("requests") or state.get("pending_pairs") or []
        if not pending:
            self.handoff_banner.hide()
            return
        item = pending[0]
        token = item.get("token") or ""
        if not token:
            return
        other = item.get("label") or item.get("address") or "同网段的另一台电脑"
        # 按「人」去重而不是按令牌：对端找不到主电脑时每秒重问一次、每次都换新令牌，
        # 按令牌去重会一秒弹一个窗。
        now = time.time()
        last = self.handoff_asked.get(other)
        if last is not None and now - last < 45:
            return
        self.handoff_asked[other] = now
        # 非模态的页内提示条：模态框会挡住整个界面（自动化测试也会挂在一个
        # 没人点的对话框上），而且用户多半正在别的页签里干活。
        self.handoff_token = token
        self.handoff_banner_text.setText(f"{other} 想接收这台电脑的模型与声音")
        self.handoff_banner.show()

    def handoff_decide(self, token, choice):
        if choice in ("approve", "deny"):
            pass
        elif choice == QMessageBox.StandardButton.Yes.value:
            choice = "approve"
        else:
            choice = "deny"
        # 提示条一收就走，不解释一句的话，用户看到的就是「点完什么都没发生」。
        who = self.handoff_banner_text.text().split(" 想接收")[0] or "对方"
        self.handoff_banner.hide()
        self.handoff_token = ""
        def done(_):
            if choice == "approve":
                self.statusBar().showMessage(
                    f"已允许 {who} 接入，进度在「设置 → 常规 → 设备间复制」", 6000)
            else:
                self.statusBar().showMessage(f"已拒绝 {who} 的接入请求", 4000)
        self.call(lambda client: checked(client.post(f"/handoff/requests/{token}/{choice}")),
                  done, lambda error: self.statusBar().showMessage("授权没有送到：" + str(error), 6000))

    @staticmethod
    def configure_table(table):
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(36)
        table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def _voices_tab(self):
        from ...library import LibraryPanel
        self.library = LibraryPanel(self)
        self.library.bind()
        self.tabs.addWidget(self.library)
