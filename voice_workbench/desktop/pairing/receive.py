"""资产接收：坐在从电脑前面的人，把主电脑的模型和声音拉过来。

这是资产交接的另一个方向，只做一次；之后的日常是「接活」，在连接那一块。
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QHBoxLayout, QLineEdit, QProgressBar, QScrollArea, QVBoxLayout, QWidget,
)

from ...ui import button, label
from ..api_client import checked
from ..settings.common import settings_group, settings_row


def _size(value):
    value = float(value or 0)
    if value >= 1024 ** 3:
        return f"{value / 1024 ** 3:.1f} GB"
    if value >= 1024 ** 2:
        return f"{value / 1024 ** 2:.0f} MB"
    if value >= 1024:
        return f"{value / 1024:.0f} KB"
    return f"{int(value)} B"


def _duration(seconds):
    if seconds <= 0:
        return ""
    minutes, rest = divmod(int(seconds), 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分 {rest} 秒" if minutes else f"{rest} 秒"


def _short(path, limit=56):
    """把长路径收成「…/目录/文件名」：文件名比前面的目录更有信息量。"""
    text = str(path or "").replace("\\", "/")
    if len(text) <= limit:
        return text
    parts = [part for part in text.split("/") if part]
    tail = "/".join(parts[-2:]) if len(parts) >= 2 else text[-limit:]
    return "…/" + tail


class ReceivePanel(QWidget):
    """把「接收」这一块单独成面板：它属于从电脑，不属于要发资产的那台。"""

    def __init__(self, settings, owner=None):
        super().__init__(settings)
        self.owner = owner or getattr(settings, "owner", None)
        self.pull_state = None
        self.pulling = False
        self._pull_busy = False
        self._transfer_revealed = False
        self._build()

        self.pull_timer = QTimer(self)
        self.pull_timer.setInterval(500)
        self.pull_timer.timeout.connect(self.pull_poll)

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        self.pull_status = label("换到新电脑时，从这里把另一台的模型和声音拉过来。", "hint")
        self.pull_status.setWordWrap(True)
        self.pull_button = button("从另一台电脑接收", self.pull_start, "import")
        self.pull_stop = button("停止", self.pull_stop_clicked, "close", "ghost")
        self.pull_stop.hide()

        self.pull_block = QWidget()
        block = QVBoxLayout(self.pull_block)
        block.setContentsMargins(18, 0, 18, 14)
        block.setSpacing(6)
        self.pull_caption = label("", "muted")
        self.pull_caption.setWordWrap(True)
        self.pull_progress = QProgressBar()
        # 全局样式把所有进度条压到 4 px，条里的字根本没地方放；百分比放到说明行。
        self.pull_progress.setObjectName("handoffProgress")
        self.pull_progress.setRange(0, 100)
        self.pull_progress.setTextVisible(False)
        self.pull_progress.setValue(0)
        block.addWidget(self.pull_caption)
        block.addWidget(self.pull_progress)
        self.pull_block.hide()

        card = settings_group([settings_row(
            "资产接收", self.pull_status, (self.pull_button, self.pull_stop))])
        card.layout().addWidget(self.pull_block)

        # 自动发现靠 UDP 广播，公共网络、公司网络或防火墙一挡就彻底失效。
        # 这条手填框是那种时候唯一的出路：主端「复制地址」给的整行粘进来就走 HTTP。
        manual = QWidget()
        manual_layout = QHBoxLayout(manual)
        manual_layout.setContentsMargins(18, 0, 18, 14)
        manual_layout.setSpacing(8)
        self.manual_input = QLineEdit()
        self.manual_input.setPlaceholderText("自动发现失败时填这里：192.168.1.5:9000/ABCD2345")
        self.manual_input.setClearButtonEnabled(True)
        self.manual_input.returnPressed.connect(self.pull_manual)
        manual_layout.addWidget(self.manual_input, 1)
        manual_layout.addWidget(button("用这个地址接收", self.pull_manual, "import", "ghost"))
        card.layout().addWidget(manual)

        layout.addWidget(card)
        layout.addStretch()

    def reveal(self, widget):
        self._reveal_once(widget)
        QTimer.singleShot(0, lambda: self._reveal_once(widget))

    def _reveal_once(self, widget):
        from PyQt6 import sip
        if sip.isdeleted(widget):
            return
        parent = widget.parentWidget()
        chain = []
        while parent is not None and not isinstance(parent, QScrollArea):
            chain.append(parent)
            parent = parent.parentWidget()
        if parent is None:
            return
        for item in reversed(chain):
            layout = item.layout()
            if layout is not None:
                layout.activate()
        parent.ensureWidgetVisible(widget, 0, 16)

    # -- 动作 --------------------------------------------------------------
    def pull_start(self, *_):
        """「从另一台电脑接收」：不给地址，靠同网段广播找人。"""
        self._pull()

    def pull_manual(self, *_):
        """用粘进来的地址直连，跳过 UDP 发现。"""
        from ...handoff.client import parse_address

        host, port, code = parse_address(self.manual_input.text())
        if not host or not port:
            self.pull_status.setText("地址要写成 192.168.1.5:9000 这样：主机和端口都得有，"
                                     "端口在另一台电脑地址行的末尾。")
            self.pull_block.hide()
            return
        self._pull(host, port, code)

    def _pull(self, host="", port=0, code=""):
        self.pulling = True
        # 填了别人的地址去接 = 接受了邀请 = 这台是从。资产接收也是同一个方向，
        # 所以放在这里而不是每个按钮各写一遍。
        owner = getattr(self, "owner", None)
        if callable(getattr(owner, "accept_invitation", None)):
            owner.accept_invitation()
        self._transfer_revealed = False
        self.pull_button.setEnabled(False)
        self.pull_stop.show()
        self.pull_block.show()
        self.pull_progress.setRange(0, 0)
        if host:
            self.pull_caption.setText(f"正在连接 {host}:{port}…")
            self.pull_status.setText(f"已用你填的地址连 {host}:{port}，等那台电脑点「允许」…")
        else:
            self.pull_caption.setText("正在同网段寻找正在分发的主电脑…")
            self.pull_status.setText("正在同网段寻找…（那台电脑如果还在整理清单，这里会等它一会儿）")
        self.pull_status.setToolTip("")
        QTimer.singleShot(0, lambda: self.reveal(self.pull_block))
        self.pull_timer.start()
        self.owner.call(lambda client: checked(client.post(
            "/handoff/pull", json={"host": host, "port": port, "code": code})),
            self.pull_apply, self.pull_failed)

    def pull_stop_clicked(self):
        self.owner.call(lambda client: checked(client.post("/handoff/pull/stop")),
                        self.pull_apply, self.pull_failed)

    def pull_poll(self):
        # 上一次还没回来就跳过这一拍：本机接口偶尔被别的请求占着时，
        # 排队会在界面上表现成「越点越慢」。
        if self._pull_busy:
            return
        self._pull_busy = True
        self.owner.call(lambda client: checked(client.get("/handoff/pull")),
                        self._pull_arrived, self._pull_missed)

    def _pull_arrived(self, state):
        self._pull_busy = False
        self.pull_apply(state)

    def _pull_missed(self, error):
        self._pull_busy = False

    def pull_failed(self, message):
        self.pulling = False
        self._pull_busy = False
        self.pull_button.setEnabled(True)
        self.pull_stop.hide()
        self.pull_timer.stop()
        self.pull_progress.setRange(0, 100)
        self.pull_progress.setValue(0)
        self.pull_caption.setText("没有开始")
        self.pull_status.setText(str(message))

    def pull_apply(self, state):
        self.pull_state = state
        phase = state.get("phase", "idle")
        if phase in ("discovering", "waiting"):
            self.pull_block.show()
            self.pull_progress.setRange(0, 0)
            self.pull_stop.show()
            if phase == "discovering":
                seconds = int(state.get("elapsed") or 0)
                self.pull_caption.setText(f"正在寻找… 已等 {seconds} 秒" if seconds else "正在寻找…")
                self.pull_status.setText("正在同网段寻找正在分发的主电脑…"
                                         "（那台电脑如果还在整理清单，这里会等它一会儿）")
            else:
                who = state.get("name") or state.get("host") or "主电脑"
                waited = int(state.get("waited") or 0)
                self.pull_caption.setText(f"已向 {who} 申请接入，等待允许"
                                          + (f" · {waited} 秒" if waited else ""))
                self.pull_status.setText(f"已向 {who} 申请接入，请在那台电脑的提示里点「允许」；"
                                         "点完这里会立刻开始接。")
        elif phase == "transferring":
            self.pull_block.show()
            self.pull_stop.show()
            total = state.get("bytes") or 0
            done = state.get("done_bytes") or 0
            percent = min(100, int(done * 100 / total)) if total else 0
            self.pull_progress.setRange(0, 100)
            self.pull_progress.setValue(percent)
            # 百分比写在「资产接收」这一行里：进度块本身在更下面，要滚才看得见，
            # 而这行是这批信息里唯一恒定在视野中的位置。
            self.pull_status.setText(f"{percent}% · 正在接收 " + _short(state.get("current") or "", 44))
            self.pull_status.setToolTip(state.get("current") or "")
            speed = state.get("speed") or 0
            caption = f"{_size(done)} / {_size(total)}"
            if state.get("files_total"):
                caption += f" · {state.get('files_done', 0)} / {state['files_total']} 个文件"
            if speed > 0:
                caption += f" · {_size(speed)}/s"
            eta = _duration(state.get("eta") or 0)
            if eta:
                caption += f" · 还需 {eta}"
            self.pull_caption.setText(caption)
            if not self._transfer_revealed:
                self._transfer_revealed = True
                QTimer.singleShot(0, lambda: self.reveal(self.pull_block))
        elif phase == "checking":
            # 这一段一分字节都不落盘，只是把本机已有文件读一遍算校验值。
            self.pull_block.show()
            self.pull_stop.show()
            self.pull_progress.setRange(0, 0)
            self.pull_caption.setText("正在核对这台电脑已有的文件（首次要几十秒，已收过的不必重传）…")
            self.pull_status.setText("正在核对已有文件…")
        elif phase in ("verifying", "applying"):
            self.pull_block.show()
            self.pull_progress.setRange(0, 0)
            self.pull_caption.setText("文件都收完了，正在校验并把路径改成本机的…")
            self.pull_status.setText("校验并修正路径…")
        elif phase == "done":
            self.pulling = False
            self.pull_button.setEnabled(True)
            self.pull_stop.hide()
            self.pull_timer.stop()
            self.pull_block.show()
            self.pull_progress.setRange(0, 100)
            self.pull_progress.setValue(100)
            result = state.get("result") or {}
            message = f"100% · 接收完成：新收 {result.get('downloaded', 0)} 个文件，跳过 {result.get('skipped', 0)} 个。"
            if result.get("parked"):
                message += " 有文件正被这台电脑的声笺占用，已存为 .incoming，重启后自动换上。"
            # 行内那格只放得下一句短的：长解释放进 caption（独占整行、自己换行），
            # 否则第三行会被行内布局裁掉。
            self.pull_status.setText(message)
            self.pull_caption.setText(
                "请重启声笺让新的模型与声音生效；重启后在上面「连接主电脑」那一块粘贴地址、"
                "点「连接」，就能接主电脑派来的活。")
        elif phase == "error":
            self.pulling = False
            self.pull_button.setEnabled(True)
            self.pull_stop.hide()
            self.pull_timer.stop()
            self.pull_block.show()
            self.pull_progress.setRange(0, 100)
            self.pull_progress.setValue(0)
            self.pull_caption.setText("没有完成")
            self.pull_status.setText("没有完成：" + (state.get("error") or "接收失败"))
        else:
            self.pulling = False
            self._transfer_revealed = False
            self.pull_button.setEnabled(True)
            self.pull_stop.hide()
            self.pull_timer.stop()
            self.pull_block.hide()

    def refresh(self):
        if getattr(self, "pulling", False):
            self.pull_poll()
