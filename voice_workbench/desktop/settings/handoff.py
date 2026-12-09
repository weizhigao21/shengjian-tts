"""设置页这一块现在只剩一个入口。

原来这里塞着「发送 / 接收 / 作为从机」三张卡片，加起来七百多行，而且把
两件不同性质的事画成了并排：资产交接是一次性的，任务派发是每天都做的。
它们现在搬进了「主仆模式」窗口（`desktop/pairing/`），按角色分页。

保留这个模块是因为设置页需要一个「入口 + 一句话状态」的位置——不打开窗口
也要能看出「现在有没有在传」「有没有从机连着」。
"""
from __future__ import annotations

import time

from PyQt6.QtWidgets import QVBoxLayout, QWidget

from ...ui import button, label
from ..api_client import checked
from .common import settings_group, settings_row


class PairingEntry(QWidget):
    """一行摘要 + 一个按钮。真正的操作全在窗口里。"""

    def __init__(self, settings):
        super().__init__(settings)
        self.settings = settings
        self.owner = getattr(settings, "owner", None)
        self.window = None
        self._busy = False
        self._at = 0.0

        self.status = label("把程序、模型与声音交给另一台电脑，或者接它的活。", "hint")
        self.status.setWordWrap(True)
        self.open_button = button("打开主仆模式", self.open_window, "link")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(settings_group([settings_row(
            "主仆模式", self.status, (self.open_button,))]))

    def open_window(self, *_):
        from PyQt6 import sip
        from ..pairing.window import PairingWindow
        if self.window is None or sip.isdeleted(self.window):
            self.window = PairingWindow(self.owner.port, self.owner.data_dir,
                                        main_window=self.owner)
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    def refresh(self):
        """跟着设置页 1.8 秒的 tick 走，7 秒问一次——不另开定时器。"""
        now = time.time()
        if self._busy or now - self._at < 7.0:
            return
        self._at, self._busy = now, True
        self.owner.call(lambda client: checked(client.get("/handoff")), self.render,
                        lambda _message: self._done())

    def _done(self):
        self._busy = False

    def render(self, state):
        self._busy = False
        link = state.get("link") or ("on" if state.get("phase") in ("preparing", "ready") else "off")
        phase = state.get("phase") or "idle"
        dispatch = state.get("dispatch") or {}
        total = dispatch.get("total") or 0
        done = (dispatch.get("counts") or {}).get("done", 0)
        adopted = int((dispatch.get("returned") or {}).get("adopted") or 0)
        peers = len(dispatch.get("peers") or [])
        # 「交回」是收到文件，「装回」是进了作品。设置页这一行是唯一恒定可见的位置，
        # 只报交回会让用户去作品里找不到那一段。
        # `total` / `done` 是**任务数**，`adopted` 是**段数**：两者不能写同一个单位。
        pool = f"任务 {done} / {total} 个已完成" + (f" · 装回作品 {adopted} 段" if adopted else "")
        if phase == "preparing":
            prepared = state.get("prepared") or {}
            text = f"正在整理清单 · {prepared.get('done', 0)} / {prepared.get('files', 0)} 个文件"
            if total:
                text += " · " + pool
        elif phase == "ready":
            sent = state.get("sent_bytes") or 0
            total_bytes = state.get("bytes") or 0
            percent = min(100, int(sent * 100 / total_bytes)) if total_bytes else 0
            devices = len(state.get("devices") or [])
            text = (f"正在分发 · {percent}%" + (f" · {devices} 台在收" if devices else ""))
            if total:
                text += " · " + pool
        elif link == "on":
            # 只开了连接：这件事本身就是一个完整的状态，不该退回到「没在传」。
            text = f"连接已开启 · {peers} 台从机连着" if peers else "连接已开启 · 等从机来连"
            if total:
                text += " · " + pool
        elif link == "error":
            text = "连接没开起来：" + (state.get("link_error") or "端口可能被占着")
        elif total:
            text = f"任务池 {pool} · 等从机来领"
        else:
            text = "把程序、模型与声音交给另一台电脑，或者接它的活。"
        self.status.setText(text)
