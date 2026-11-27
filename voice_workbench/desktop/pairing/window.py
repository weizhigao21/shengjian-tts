"""主仆模式窗口：一个入口，先选角色，再只看这一角色要做的事。

为什么单独开窗口而不是继续塞进设置页：

- 资产交接（一次性）和任务派发（每天）被并排画在同一张卡里，用户看不出先后；
- 「作为从机」只是设置页里的一行按钮，而它其实是一整套界面；
- 从电脑那台机器上，操作的人根本不需要音色库与编辑器。

所以这里按角色分页：选「主电脑」只看见发资产与派活，选「从电脑」只看见
连接、接活、运行库，以及「第一次没有资产时怎么收」。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QFrame, QHBoxLayout, QMainWindow, QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)

from ...ui import STYLE, application_icon, button, label
from ..api_client import ApiWorker

MASTER, SLAVE = "master", "slave"

ROLE_TEXT = {MASTER: "主电脑", SLAVE: "从电脑"}
# 角色不是偏好，是**这次邀请关系的方向**：给出地址与配对码的那台是主，
# 拿着地址连过来的那台是从。文案照着这句话写，用户不用先理解主仆。
ROLE_HINT = {
    MASTER: "这台发起了邀请（给出地址与配对码），所以是主电脑：活由它派，音频回到它这里。",
    SLAVE: "这台接受了邀请（填了另一台的地址），所以是从电脑：算完把音频交回主电脑。",
}


class PairingWindow(QMainWindow):
    def __init__(self, port, data_dir, main_window=None, autostart=True):
        super().__init__()
        self.port = port
        self.data_dir = Path(data_dir)
        self.url = f"http://127.0.0.1:{port}"
        self.main_window = main_window
        self.workers = set()
        self.role = self._load_role()
        self._autostart = autostart
        self.setWindowTitle("声笺 · 主仆模式")
        self.setWindowIcon(application_icon())
        self.setStyleSheet(STYLE)
        self.setMinimumSize(780, 620)
        self._build()
        self.select_role(self.role, save=False)

    # -- 角色 --------------------------------------------------------------
    def _role_path(self) -> Path:
        return self.data_dir / "pairing" / "ui.json"

    def _load_role(self) -> str:
        try:
            value = json.loads(self._role_path().read_text(encoding="utf-8"))
            role = str(value.get("role") or "")
            return role if role in (MASTER, SLAVE) else MASTER
        except (OSError, ValueError):
            return MASTER

    def _save_role(self):
        try:
            path = self._role_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"role": self.role}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _show_role(self):
        """只切页面与按钮，不发任何请求。"""
        self.pages.setCurrentIndex(0 if self.role == MASTER else 1)
        for key, control in self.role_buttons.items():
            control.setChecked(key == self.role)
        self.role_note.setText(ROLE_HINT[self.role])

    def select_role(self, role, save=True):
        """手动切页（点顶部那两个按钮）。切过去立刻问一次状态。"""
        self.role = role if role in (MASTER, SLAVE) else MASTER
        self._show_role()
        if save:
            self._save_role()
        if self.role == MASTER:
            self.master.poll()
        else:
            self.slave.poll()

    def mark_role(self, role):
        """由这次动作决定角色：发起邀请的是主，接受邀请的是从。

        和 `select_role` 只差一件事——**不发请求**。调用方自己就在等那个请求的
        回包，这里再 poll 一次会让「回包 → 改角色 → 再请求」转成圈，而且新回的
        结果会把刚拿到的状态覆盖成上一拍。角色写进 `ui.json`，下次打开就落在
        对的那一页。
        """
        role = role if role in (MASTER, SLAVE) else MASTER
        if role == self.role:
            return
        self.role = role
        self._show_role()
        self._save_role()

    def send_invitation(self):
        """本机给出了地址与配对码——从这一刻起它是主电脑。"""
        self.mark_role(MASTER)

    def accept_invitation(self):
        """本机拿着别人的地址连上去了——从这一刻起它是从电脑。"""
        self.mark_role(SLAVE)

    # -- 布局 --------------------------------------------------------------
    def _build(self):
        shell = QWidget()
        shell.setObjectName("shell")
        self.setCentralWidget(shell)
        outer = QVBoxLayout(shell)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        head = QWidget()
        head.setObjectName("workspaceHeader")
        head.setFixedHeight(56)
        head_layout = QHBoxLayout(head)
        head_layout.setContentsMargins(24, 0, 20, 0)
        head_layout.setSpacing(10)
        head_layout.addWidget(label("主仆模式", "title"))
        head_layout.addSpacing(8)
        self.role_buttons = {}
        for key in (MASTER, SLAVE):
            control = button(ROLE_TEXT[key], lambda _=False, k=key: self.select_role(k), None, "nav")
            control.setCheckable(True)
            control.setFixedHeight(30)
            self.role_buttons[key] = control
            head_layout.addWidget(control)
        head_layout.addStretch()
        self.self_label = label(
            f"本机 · {os.environ.get('COMPUTERNAME') or '这台电脑'}", "crumb")
        head_layout.addWidget(self.self_label)
        outer.addWidget(head)

        strip = QFrame()
        strip.setObjectName("handoffBanner")
        strip_layout = QHBoxLayout(strip)
        strip_layout.setContentsMargins(24, 8, 24, 8)
        self.role_note = label("", "hint")
        self.role_note.setWordWrap(True)
        strip_layout.addWidget(self.role_note, 1)
        outer.addWidget(strip)

        self.pages = QStackedWidget()
        outer.addWidget(self.pages, 1)

        # 主电脑：资产交接 + 任务池
        from .master import MasterPanel
        self.master = MasterPanel(self, owner=self)
        self.pages.addWidget(self._page(self.master))

        # 从电脑：连接 / 指令 / 运行库 / 自测 + 资产接收
        from ..slave_window import SlaveConsole
        from .receive import ReceivePanel
        slave_page = QWidget()
        slave_layout = QVBoxLayout(slave_page)
        slave_layout.setContentsMargins(24, 16, 24, 20)
        slave_layout.setSpacing(16)
        self.slave = SlaveConsole(self.port, self.data_dir, autostart=self._autostart,
                                  embedded=True,
                                  # 连上别人 = 接受了邀请 = 这台是从。自动重连不算动作，
                                  # 所以那条路不回调（否则每次开窗都会被翻成从机）。
                                  on_connected=self.accept_invitation)
        slave_layout.addWidget(self.slave)
        # 资产接收插在「运行库」与「自测」之间：它是这台电脑缺模型时要做的一步，
        # 排在「跑 50 条」后面会让人先看见一个开发用的工具。
        self.receive = ReceivePanel(self, owner=self)
        self.slave.add_before_selftest(self.receive)
        slave_layout.addStretch()
        self.pages.addWidget(self._page(slave_page, margins=False))

    def _page(self, body, margins=True):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # 横向永不滚动：这一页的行本来就要按宽度折行，横向滚动等于没排版。
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder = QWidget()
        layout = QVBoxLayout(holder)
        if margins:
            layout.setContentsMargins(24, 16, 24, 20)
            layout.setSpacing(16)
        else:
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
        layout.addWidget(body)
        scroll.setWidget(holder)
        return scroll

    # -- 与主窗口共用的调用口 ----------------------------------------------
    def call(self, action, success, failure=None):
        worker = ApiWorker(self.url, action)
        self.workers.add(worker)
        worker.result.connect(success)
        worker.error.connect(failure or (lambda message: None))
        worker.finished.connect(lambda: self.workers.discard(worker))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    @property
    def selected_job(self):
        # 「派发当前作品」派的是主界面正打开的那个作品，不是这个窗口自己记住的。
        return getattr(self.main_window, "selected_job", None)

    # -- 生命周期 ----------------------------------------------------------
    def showEvent(self, event):
        super().showEvent(event)
        # 窗口重新打开时状态可能已经变了（另一台在传、从机断了），先问一次。
        QTimer.singleShot(0, lambda: self.select_role(self.role, save=False))

    def closeEvent(self, event):
        for worker in list(self.workers):
            worker.blockSignals(True)
            # 请求模板是 5 秒；等不到就断掉，别让一个连不上的地址拖住关窗。
            if not worker.wait(3000):
                worker.terminate()
                worker.wait(500)
            worker.deleteLater()
        self.workers.clear()
        self.master.timer.stop()
        self.slave.closing = True
        self.slave.timer.stop()
        self.receive.pull_timer.stop()
        event.accept()
