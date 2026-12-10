"""主电脑这一页：先开连接，再派活；资产交接是一个可选步骤。

顺序来自实际用法，而不是功能清单：

1. **连接**——绑端口、发配对码，几百毫秒。从机能来领活只需要它。
2. **任务池**——把作品里还没生成的片段派出去。每天真正在用的是这一块。
3. **已连的设备**——谁连着、在跑什么、缺什么。没有它只能从「2 台在跑」猜。
4. **资产交接**——把程序与模型传给一台新机器。一次性、几 GB，
   而且**只在从机缺模型或音色时才需要**：以前它排在最前面，于是「没传完
   9 GB」被当成「连不上」，从机连领活的资格都没有。

这一页只读 `/handoff` 与 `/handoff/dispatch`，不自己判断状态。
"""
from __future__ import annotations

import time

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QProgressBar, QScrollArea, QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)

from ...dispatch.metrics import MetricsSampler
from ...handoff.manifest import SCOPES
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


def _span(seconds) -> str:
    """秒数 → 「42 秒 / 3 分 05 秒 / 1 时 02 分」。不足一秒不显示。"""
    try:
        seconds = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        return ""
    if seconds < 1:
        return ""
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分 {seconds % 60:02d} 秒"
    return f"{seconds // 3600} 时 {seconds % 3600 // 60:02d} 分"


def _link_of(state):
    """把状态收敛成连接三态。

    `link` 是 0.15 起才有的字段；旧服务只给 phase，这里退回旧语义——
    否则拿旧包当主电脑时，界面会一直显示「连接没开」而地址其实就在手边。
    """
    link = state.get("link")
    if link:
        return str(link)
    return "on" if state.get("phase") in ("preparing", "ready") else "error" \
        if state.get("phase") == "error" else "off"


class MasterPanel(QWidget):
    """连接 + 任务池 + 已连的设备 + 资产交接。构造参数沿用旧面板的 `(settings)` 形状。"""

    def __init__(self, settings, owner=None):
        super().__init__(settings)
        self.settings = settings
        self.owner = owner or getattr(settings, "owner", None)
        self.state = None
        self.pending_token = ""
        self.hint_until = 0.0
        self.address_shown = ""
        self._request_revealed = ""
        self._build()

        self.timer = QTimer(self)
        self.timer.setInterval(1200)
        self.timer.timeout.connect(self.poll)

    # -- 布局 --------------------------------------------------------------
    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        # -- ① 连接 --------------------------------------------------------
        self.link_status = label("连接没开。开启后另一台电脑才能连上来接活；"
                                 "程序与模型可以之后单独传。", "hint")
        self.link_status.setWordWrap(True)
        # 说明文字会被 QVBoxLayout 当成可拉伸控件，右侧控件一高就把它推到
        # 几十像素之外，看起来像和标题隔了一层。钉住垂直策略贴顶排列。
        self.link_status.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.link_button = button("开启连接", self.start_link, "link")
        self.unlink_button = button("关闭", self.stop_all, "close", "ghost")
        self.unlink_button.hide()

        self.link_detail = QWidget()
        link_box = QVBoxLayout(self.link_detail)
        link_box.setContentsMargins(18, 0, 18, 14)
        link_box.setSpacing(10)

        self.address_row = QWidget()
        address_layout = QHBoxLayout(self.address_row)
        address_layout.setContentsMargins(0, 0, 0, 0)
        address_layout.setSpacing(8)
        self.address = label("", "muted")
        self.address.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        address_layout.addWidget(self.address, 1)
        self.copy_button = button("复制地址", self.copy, "folder", "ghost")
        address_layout.addWidget(self.copy_button)
        self.bootstrap_button = button("下载引导包", self.download_bootstrap, "import", "ghost")
        address_layout.addWidget(self.bootstrap_button)
        self.diagnose_button = button("自检", self.diagnose, "check", "ghost")
        address_layout.addWidget(self.diagnose_button)
        link_box.addWidget(self.address_row)

        self.hint = label("", "hint")
        self.hint.setWordWrap(True)
        link_box.addWidget(self.hint)
        self.link_detail.hide()

        self.link_card = settings_group([settings_row(
            "连接", self.link_status, (self.link_button, self.unlink_button))])
        self.link_card.layout().addWidget(self.link_detail)
        layout.addWidget(self.link_card)

        # -- ② 任务池 ------------------------------------------------------
        self.dispatch_label = label("还没有派过活。先开启连接，再从主界面打开一个作品派发。",
                                    "hint")
        self.dispatch_label.setWordWrap(True)
        self.dispatch_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.dispatch_button = button("派发当前作品", self.dispatch_plan, "import")
        self.pause_button = button("暂停任务池", self.toggle_pause)
        self.pause_button.setToolTip("暂停后不再发新活，并撤回正在跑的这一批；恢复后重新派发。")
        self.paused = False
        self.pool_card = settings_group([settings_row(
            "任务池", self.dispatch_label, (self.dispatch_button, self.pause_button))])
        # 自动派发：双语工作流提交即分流，不用手动打开作品点派发。勾选状态
        # 跟着一秒一次的 /handoff 轮询走，**不发单独的请求**——测试与离线
        # 场景里的假客户端只会返回裸 dict，`checked()` 收到就炸；轮询也不该
        # 多一次往返。用户刚点过的 2.5 秒内不回写，否则轮询把勾抹掉。
        self.auto_check = QCheckBox("新作品自动派发给在线从机")
        self.auto_check.setToolTip(
            "开启后，连接开着时新提交的作品会按从机音色自动分流：从机算得来的片段"
            "进任务池，其余留在本机照常生成。清空任务池会把已派出的片段还给本机。")
        self.auto_check.toggled.connect(lambda on: self.set_toggle("auto", on))
        self.auto_until = 0.0
        self.pool_card.layout().addWidget(self.auto_check)
        # 本机工人：主电脑自己也从池子认领任务，与从机并行消化（性能更强的
        # 机器不该闲着）。默认开；用户在本机生成时工人自动让路。
        self.local_check = QCheckBox("本机也参与推理（与从机并行）")
        self.local_check.setToolTip(
            "开启后，主电脑也作为池子的一个认领者：本机空闲时领任务、用本机批量"
            "引擎计算后回填，与从机并行消化任务池。谁空谁领，不会重复计算。")
        self.local_check.toggled.connect(lambda on: self.set_toggle("master_worker", on))
        self.local_until = 0.0
        self.pool_card.layout().addWidget(self.local_check)

        # 本机工人这一行的实际状态：正在算哪一单、完成/失败几单、上次为什么停。
        # 只给一个勾选框时，勾着但工人在报错（比如本机没有那个音色、引擎起不来）
        # 是完全看不出来的。
        self.local_note = label("", "hint")
        self.local_note.setWordWrap(True)
        self.local_note.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.local_note.hide()
        self.pool_card.layout().addWidget(self.local_note)

        # 池子的两个「收尾」动作。没有它们时，池子一旦出错（旧会话残留、
        # 片段卡在派活暂停）用户唯一的办法是关掉连接再开，或者等重启。
        self.failed_ids = []
        pool_actions = QWidget()
        pool_actions_layout = QHBoxLayout(pool_actions)
        pool_actions_layout.setContentsMargins(18, 0, 18, 12)
        pool_actions_layout.setSpacing(8)
        pool_actions_layout.addStretch()
        self.retry_button = button("重派失败", self.retry_failed, "retry", "ghost")
        self.retry_button.setToolTip("把失败的批次放回池子重派；已交回的条目不重算。")
        self.retry_button.setEnabled(False)
        pool_actions_layout.addWidget(self.retry_button)
        self.clear_button = button("清空池子", self.clear_pool, "export", "ghost")
        self.clear_button.setToolTip(
            "撤下池子里没算完的活，被占住的片段还给本机继续生成。"
            "任务池清空后不会再有「暂停中但没人算」的片段。")
        pool_actions_layout.addWidget(self.clear_button)
        self.pool_card.layout().addWidget(pool_actions)

        # 派活遗留段：派给过从机、结果没回来、池子里已经没有任务认领它们。
        # 以前这批段会在下次开机时被自动解除暂停——于是「没点生成却自己算了几千
        # 段」。现在它们停在这儿等一次明确的选择，数量必须让人看见，不然就只是
        # 换了个地方卡住。没有遗留段时整块隐藏，不占位、不加方框。
        self.stale_count = 0
        self.stale_note = label("", "hint")
        self.stale_note.setWordWrap(True)
        self.stale_note.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.stale_note.hide()
        self.pool_card.layout().addWidget(self.stale_note)
        self.stale_row = QWidget()
        stale_layout = QHBoxLayout(self.stale_row)
        stale_layout.setContentsMargins(18, 0, 18, 12)
        stale_layout.setSpacing(8)
        stale_layout.addStretch()
        self.stale_release_button = button("在本机生成", lambda: self.resolve_stale("release"),
                                           "play", "ghost")
        self.stale_release_button.setToolTip(
            "这些片段改由本机批量引擎计算：会排进本机队列，按当前并发一档一档算。")
        stale_layout.addWidget(self.stale_release_button)
        self.stale_cancel_button = button("取消这些段", lambda: self.resolve_stale("cancel"),
                                          "close", "ghost")
        self.stale_cancel_button.setToolTip(
            "既不派从机、也不在本机算。作品里已经生成的部分不受影响，之后仍可单独重试。")
        stale_layout.addWidget(self.stale_cancel_button)
        self.stale_row.hide()
        self.pool_card.layout().addWidget(self.stale_row)

        layout.addWidget(self.pool_card)

        # -- ③ 已连的设备 --------------------------------------------------
        # 没有这一块时，用户只能从「2 台在跑」猜是哪两台、跑到哪里、谁失败了。
        self.devices_note = label("", "hint")
        self.devices_note.setWordWrap(True)
        self.devices_note.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        # 每台从机独立一行：状态一行、CPU/GPU/内存 一行。行按 peer id 建一次，
        # 之后只更新文字——1.2 秒一次的重建会让整个卡片闪。
        self.device_rows = QWidget()
        self.device_rows_layout = QVBoxLayout(self.device_rows)
        self.device_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.device_rows_layout.setSpacing(10)
        self._device_rows = {}
        self.batch_until = {}          # 刚点过的设备批量宽限期（轮询不回写）
        self.state_chunk = 0           # 当前分组条数，作为「每批」的缺省值
        self.slaves_card = settings_group([settings_row(
            "已连的设备", self.devices_note, ())])
        self.slaves_card.layout().addWidget(self.device_rows)
        layout.addWidget(self.slaves_card)

        # -- ④ 资产交接（可选） --------------------------------------------
        self.asset_status = label("可选：从机缺模型或音色时，从这里把程序和模型传过去。"
                                  "只派活不需要这一步。", "hint")
        self.asset_status.setWordWrap(True)
        self.asset_status.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.scope = QComboBox()
        for key, value in SCOPES.items():
            self.scope.addItem(value["label"], key)
        self.scope.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        widest = max(self.scope.fontMetrics().horizontalAdvance(self.scope.itemText(index))
                     for index in range(self.scope.count()))
        self.scope.setMinimumWidth(widest + 96)
        self.start_button = button("交接资产", self.start_assets, "link")
        self.stop_button = button("中断", self.stop_all, "close", "ghost")
        self.stop_button.hide()

        self.detail = QWidget()
        detail = QVBoxLayout(self.detail)
        detail.setContentsMargins(18, 0, 18, 14)
        detail.setSpacing(10)

        self.progress_caption = label("", "muted")
        self.progress_caption.setWordWrap(True)
        detail.addWidget(self.progress_caption)
        self.progress = QProgressBar()
        self.progress.setObjectName("handoffProgress")
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFormat("等待另一台电脑连接")
        detail.addWidget(self.progress)

        # 每台在收的设备一行：只报一个总数，看不出是「一台慢慢收」还是「三台都卡住」。
        self.devices_label = label("", "muted")
        self.devices_label.setWordWrap(True)
        self.devices_label.hide()
        detail.addWidget(self.devices_label)

        # 另一台声笺申请接入：发现是公开的，但交不交出模型得在这台电脑点一下。
        self.pending_row = QWidget()
        pending = QHBoxLayout(self.pending_row)
        pending.setContentsMargins(0, 0, 0, 0)
        pending.setSpacing(8)
        self.pending_label = label("", "muted")
        self.pending_label.setWordWrap(True)
        pending.addWidget(self.pending_label, 1)
        self.allow_button = button("允许接入", self.allow, "check", "primary")
        pending.addWidget(self.allow_button)
        pending.addWidget(button("拒绝", self.deny, "close", "ghost"))
        self.pending_row.hide()
        detail.addWidget(self.pending_row)
        self.detail.hide()

        self.asset_card = settings_group([settings_row(
            "资产交接", self.asset_status,
            (self.scope, self.start_button, self.stop_button))])
        self.asset_card.layout().addWidget(self.detail)
        layout.addWidget(self.asset_card)
        layout.addStretch()

    # -- 滚动到可见处 ------------------------------------------------------
    def reveal(self, widget):
        """把某一块滚进视野。外面只有一个滚动区，找不到就什么也不做。

        滚两遍：刚 show() 的行高度还是 0，第一遍按零高度算，行尾仍会被切。
        """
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

    # -- 动触 --------------------------------------------------------------
    def start_link(self):
        """只开连接。这一下不读任何文件，所以不该让人等。

        开了连接就是**发起了邀请**（地址与配对码从这里出去），所以这一台是主电脑。
        角色跟着这个动作走，而不是跟着上次点过哪个页签走。
        """
        self.link_button.setEnabled(False)
        self.link_status.setText("正在开启连接：绑端口、生成配对码…")
        self.owner.call(lambda client: checked(client.post("/handoff/link", json={})),
                        self._linked, self.failed)

    def _linked(self, state):
        self.apply(state)
        self.owner.send_invitation()

    def start_assets(self):
        self.start_button.setEnabled(False)
        self.asset_status.setText("正在整理清单：统计文件并计算校验值，首次需要一两分钟…")
        self.progress.setRange(0, 0)
        self.progress.setFormat("正在统计文件…")
        self.progress_caption.setText("正在统计文件…")
        QTimer.singleShot(0, lambda: self.reveal(self.progress_caption))
        action = lambda client: checked(client.post("/handoff/assets",
                                                    json={"scope": self.scope.currentData()}))
        self.owner.call(action, self.apply, self.asset_failed)

    def stop_all(self):
        self.owner.call(lambda client: checked(client.post("/handoff/stop")), self.apply, self.failed)

    def poll(self):
        self.owner.call(lambda client: checked(client.get("/handoff")), self.apply, lambda error: None)

    # -- 自动派发与本机工人 ------------------------------------------------
    def set_toggle(self, field: str, enabled: bool):
        # 勾先落地、请求后发：宽限期内轮询不回写，界面不会闪回旧值。
        # 参数不能叫 `checked`——那会遮住上面导入的 checked() 响应解包函数。
        setattr(self, field + "_until", time.time() + 2.5)
        action = lambda client: checked(client.put("/settings/dispatch", json={field: bool(enabled)}))
        self.owner.call(action, lambda value: None, lambda message: None)

    def copy(self):
        QGuiApplication.clipboard().setText(self.address.text())
        self.hint.setText("地址已复制。坐到那台电脑前，打开「主仆模式 → 从电脑」，"
                          "点「粘贴」再点「连接」；它就会来领活。"
                          "还没装过声笺的：在那边浏览器打开这个地址下载引导包。")

    def allow(self):
        self.decide("approve")

    def deny(self):
        self.decide("deny")

    def decide(self, action):
        token = self.pending_token
        if not token:
            return
        self.allow_button.setEnabled(False)
        if action == "approve":
            who = self.pending_label.text().split(" 想接收")[0] or "对方"
            self.hint.setText(f"已允许 {who} 接入，正在等它开始下载。进度会显示在上面这条。")
            self.hint_until = time.time() + 12
            self._request_revealed = ""
            QTimer.singleShot(0, lambda: self.reveal(self.progress_caption))
        self.owner.call(lambda client: checked(client.post(f"/handoff/requests/{token}/{action}")),
                        lambda result: (self.pending_row.hide(), self.poll()),
                        self.failed)

    def download_bootstrap(self):
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl(self.owner.url + "/handoff/bootstrap"))

    def diagnose(self):
        self.owner.call(lambda client: checked(client.get("/handoff/diagnostics")),
                        self.show_diagnostics,
                        lambda error: self.hint.setText("自检没有返回：" + str(error)))

    def show_diagnostics(self, info):
        """把「为什么连不上」需要的几条事实摆出来，同时复制到剪贴板。"""
        udp = info.get("udp") or {}
        lines = [f"地址 {', '.join(info.get('addresses') or []) or '（没有可用局域网地址）'}",
                 f"端口 {info.get('port')} · 配对码 {info.get('code') or '—'}",
                 f"UDP {udp.get('port')}："
                 + ("在听" if udp.get("bound") and udp.get("alive") else "没在听")
                 + (f"（{udp.get('error')}）" if udp.get("error") else "")]
        excluded = info.get("excluded") or []
        if excluded:
            lines.append("已排除 " + ", ".join(excluded))
        events = [item.get("text") or "" for item in (info.get("events") or [])][-3:]
        if events:
            lines.append("最近 " + " / ".join(events))
        text = "\n".join(lines)
        self.hint.setText(text)
        QGuiApplication.clipboard().setText(text)
        self.hint_until = time.time() + 30

    def failed(self, message):
        self.link_button.setEnabled(True)
        self.link_status.setText(str(message))
        self.timer.stop()

    def asset_failed(self, message):
        """资产那一步的失败要写在资产卡里：写到连接卡上会让人以为连接断了。"""
        self.start_button.setEnabled(True)
        self.asset_status.setText("没有开始：" + str(message))

    # -- 派发任务 ----------------------------------------------------------
    def toggle_pause(self):
        endpoint = "/handoff/dispatch/resume" if self.paused else "/handoff/dispatch/pause"
        payload = {} if self.paused else {"hard": True}
        self.owner.call(lambda client: checked(client.post(endpoint, json=payload)),
                        lambda result: self.poll(),
                        lambda message: self.dispatch_label.setText("任务池操作失败：" + str(message)))

    def clear_pool(self):
        """清空池子：没算完的活撤下，被占住的片段还给本机继续生成。

        这是「池子出问题」时的收尾动作：以前没有它，片段可能永远停在
        「派活暂停」——本地不取、从机也不再派，用户只能重启碰运气。
        """
        self.clear_button.setEnabled(False)

        def done(result):
            self.clear_button.setEnabled(True)
            resumed = int(result.get("resumed") or 0) + int(result.get("released") or 0)
            self.dispatch_label.setText(
                f"任务池已清空，{resumed} 段还给本机继续生成。" if resumed
                else "任务池已清空，没有需要还给本机的片段。")
            self.poll()

        def failed(message):
            self.clear_button.setEnabled(True)
            self.dispatch_label.setText("清空任务池失败：" + str(message))

        self.owner.call(lambda client: checked(client.post("/handoff/dispatch/clear")),
                        done, failed)

    def _render_stale(self, stale):
        """遗留段那一行：有多少段在等用户决定，在哪个作品里。"""
        info = stale if isinstance(stale, dict) else {}
        count = int(info.get("count") or 0)
        self.stale_count = count
        if not count:
            self.stale_note.hide()
            self.stale_row.hide()
            return
        works = int(info.get("works") or 0)
        name = str((info.get("jobs") or [{}])[0].get("title") or "").strip()
        text = f"{count} 段派过活但结果没回来，已停在队列外等你决定"
        if name and works:
            text += f"（{works} 个作品，最多的一批在「{name[:22]}」）"
        self.stale_note.setText(text)
        self.stale_note.setToolTip(
            "上一次派给从机的片段，从机没算完或结果没回传。程序不会替你决定在本机重算："
            "「在本机生成」把它们交给本机批量引擎；「取消这些段」则整批不算，"
            "作品里已生成的部分不受影响。")
        self.stale_note.show()
        self.stale_row.setVisible(count > 0)

    def resolve_stale(self, action):
        """遗留段的两个出口：在本机生成 / 取消这些段。"""
        if not self.stale_count:
            return
        for control in (self.stale_release_button, self.stale_cancel_button):
            control.setEnabled(False)

        def done(result):
            for control in (self.stale_release_button, self.stale_cancel_button):
                control.setEnabled(True)
            count = int(result.get("count") or 0)
            self.dispatch_label.setText(
                f"{'已交给本机生成' if action == 'release' else '已取消'} {count} 段遗留片段。"
                if count else "这些片段已经被处理过了（可能另一个入口刚点过）。")
            self.poll()

        def failed(message):
            for control in (self.stale_release_button, self.stale_cancel_button):
                control.setEnabled(True)
            self.dispatch_label.setText("处理遗留片段失败：" + str(message))

        self.owner.call(lambda client: checked(client.post("/handoff/dispatch/stale",
                                                           json={"action": action})),
                        done, failed)

    def retry_failed(self):
        """把失败的批次放回池子；已经交回的条目不重算。"""
        ids = list(self.failed_ids)
        if not ids:
            return
        self.retry_button.setEnabled(False)

        def done(result):
            self.retry_button.setEnabled(True)
            retried = int(result.get("retried") or 0)
            self.dispatch_label.setText(
                f"重派了 {retried} 个任务，从机会来领。" if retried
                else "没有可重派的任务（可能已经被别的入口重派了）。")
            self.poll()

        def failed(message):
            self.retry_button.setEnabled(True)
            self.dispatch_label.setText("重派失败：" + str(message))

        self.owner.call(lambda client: checked(client.post("/handoff/dispatch/retry",
                                                           json={"task_ids": ids})),
                        done, failed)

    def dispatch_plan(self):
        """把当前作品里还没生成的片段放进任务池。

        派发的是「文本」而不是整份资产：从机已经有同一个模型和同一批音色，
        再传一遍 9 GB 没有意义。所以从机必须先完成一次交接。
        """
        job = getattr(self.owner, "selected_job", None)
        if not job:
            self.dispatch_label.setText("先在主界面打开一个作品：派发的是它里面还没生成的片段。")
            return
        self.dispatch_button.setEnabled(False)

        def planned(result):
            self.dispatch_button.setEnabled(True)
            created, reused = len(result.get("created") or []), result.get("reused") or 0
            chunk = int(result.get("chunk") or self.state_chunk or 1)
            self.dispatch_label.setText(
                f"已派 {created} 个任务（每个 {chunk} 条）"
                + (f"，另有 {reused} 个之前就在池子里" if reused else "")
                + "。从机连上后会自己来领。")
            self.poll()

        def refused(message):
            self.dispatch_button.setEnabled(True)
            self.dispatch_label.setText("没有派出去：" + str(message))

        # 不传 chunk：每批几条由主端的 dispatch.chunk 决定，界面不替用户写死。
        self.owner.call(lambda client: checked(client.post("/handoff/dispatch",
                                                           json={"job_id": job})),
                        planned, refused)

    def _render_dispatch(self, snapshot):
        self.state_chunk = int(snapshot.get("chunk") or 0)
        self.paused = bool(snapshot.get("paused"))
        self.pause_button.setText("恢复任务池" if self.paused else "暂停任务池")
        self.pause_button.setToolTip(
            "任务池已暂停：不再发新活；恢复后继续派发。" if self.paused
            else "暂停后不再给从机发新活；正在跑的这一批会跑完。")
        counts = snapshot.get("counts") or {}
        # `total` / `counts` 是**任务数**（一个任务 = 一批文本，`chunk` 条），
        # `returned` 是**段数**。以前两者都写成「段」，于是 8 段的任务在界面上
        # 显示成「0/1 段已交回」，用户以为只派出去 1 段。
        total = int(snapshot.get("total") or 0)
        failed = snapshot.get("failed") or []
        self.failed_ids = [str(item.get("id")) for item in failed if item.get("id")]
        self.retry_button.setEnabled(bool(self.failed_ids))
        returned = snapshot.get("returned") or {}
        adopted = int(returned.get("adopted") or 0)
        skipped = int(returned.get("skipped") or 0)
        if time.time() >= self.auto_until:
            # 轮询带回来的勾选状态。宽限期内跳过：用户刚点的选择还在路上。
            self.auto_check.blockSignals(True)
            self.auto_check.setChecked(bool(snapshot.get("auto")))
            self.auto_check.blockSignals(False)
        if time.time() >= self.local_until:
            self.local_check.blockSignals(True)
            self.local_check.setChecked(snapshot.get("master_worker") is not False)
            self.local_check.blockSignals(False)
        self._render_local_worker(snapshot)
        # 遗留段这一行与「派过多少活」无关：池子空了（total=0）时更要看得见，
        # 所以放在下面那个提前 return 之前。
        self._render_stale(snapshot.get("stale"))
        if not total:
            # 没派过活：这一行是「下一步做什么」，不是空状态。
            self.dispatch_label.setText("还没有派过活。从主界面打开一个作品，点这里派发。")
            self.dispatch_label.setToolTip("")
            return
        done, running = int(counts.get("done", 0)), int(counts.get("running", 0))
        text = f"任务 {done} / {total} 个已完成"
        if running:
            text += f" · {running} 个正在算"
        else:
            text += " · 等从机来领"
        if failed:
            text += f" · {len(failed)} 个失败"
        # 「交回」是收到文件，「装回」才是进了作品。两者分开说：只报交回时，
        # 用户会去作品里找那一段，找不到就以为没收上来。
        text += f" · 装回作品 {adopted} 段"
        if skipped:
            text += f"（{skipped} 段未采用）"
        self.dispatch_label.setText(text)
        # 每批几条放提示里，不挤进行内：这一行已经带了「任务 / 装回 / 未采用」，
        # 再接一句长话在 804 px 的面板里会被折到折叠线以下。
        self.dispatch_label.setToolTip(
            "音频已写进作品，暂存副本在 " + str(snapshot.get("inbox") or "")
            + f"。每个任务 {snapshot.get('chunk') or 1} 条文本（主电脑 config.json 的 dispatch.chunk）。")

    def _render_local_worker(self, snapshot):
        """本机工人那一行：勾着不等于正在干活，出错更要说出来。"""
        worker = snapshot.get("local_worker") or {}
        if not isinstance(worker, dict):
            self.local_note.hide()
            return
        finished = int(worker.get("finished") or 0)
        failed = int(worker.get("failed") or 0)
        current = str(worker.get("current") or "")
        error = str(worker.get("error") or "")
        if snapshot.get("master_worker") is False:
            text = "本机工人已关闭：本机不从池子认领，只跑自己的作品。"
        elif current:
            text = f"本机工人正在算一单 · 已完成 {finished} 单"
        elif error:
            text = f"本机工人上次出错：{error}"
        else:
            text = f"本机工人空闲 · 已完成 {finished} 单"
        if failed:
            text += f" · {failed} 单失败"
        self.local_note.setText(text)
        self.local_note.setToolTip(
            "本机工人以「本机」身份从同一个池子认领任务：你在这台电脑上生成时它会自动让路，"
            "主端撤回任务时它会立刻停手。")
        self.local_note.show()

    def _metrics_line(self, peer) -> str:
        """一台设备的 CPU/GPU/内存 那一行。缺数据要说清为什么，不要留空。"""
        metrics = peer.get("metrics")
        if not isinstance(metrics, dict):
            return "CPU/GPU/内存 指标未上报（从机是旧版本）"
        parts = []
        cpu = metrics.get("cpu")
        parts.append(f"CPU {cpu:.0f}%" if isinstance(cpu, (int, float)) else "CPU 未采样")
        gpu = metrics.get("gpu")
        if isinstance(gpu, dict):
            parts.append(f"GPU {gpu.get('gpu_util', 0)}% · "
                         f"显存 {gpu.get('gpu_used_mb', 0) / 1024:.1f}/{gpu.get('gpu_total_mb', 0) / 1024:.1f} GB")
        else:
            parts.append("GPU 未采样")
        ram = metrics.get("ram")
        if isinstance(ram, (list, tuple)) and len(ram) == 2:
            parts.append(f"内存 {ram[0]}/{ram[1]} GB")
        else:
            parts.append("内存 未采样")
        warm = peer.get("warm")
        if warm is True:
            parts.append("批量模型已加载")
        elif warm is False:
            parts.append("冷启动（未加载模型）")
        line = " · ".join(parts)
        age = peer.get("metrics_age")
        if isinstance(age, (int, float)) and age > MetricsSampler.STALE_AFTER + 4:
            line += "（数据过期）"
        return line

    def _render_peers(self, peers, slaves, failed):
        """连着几台、每台的实时状态。先说台数，再逐台画：状态一行、指标一行。

        分两件事说清楚：**连着但没活**（pool 空或缺音色）与**压根没连上**。
        指标缺数据时给占位说明（旧版本从机 / 采样不可用 / 数据过期），不留空白。
        """
        running = {item.get("id"): item for item in slaves}
        failed_note = ""
        if failed:
            reason = (failed[0].get("error") or "未知原因").splitlines()[0][:40]
            failed_note = f"{len(failed)} 段失败：{reason}"
        if not peers:
            self._sync_device_rows([])
            self.device_rows.setVisible(False)
            self.devices_note.setText("还没有从机连着。让那台电脑打开「主仆模式 → 从电脑」，"
                                      "粘贴地址连上来，它就会自己来领活。"
                                      + (f"（{failed_note}）" if failed_note else ""))
            return
        self.device_rows.setVisible(True)
        summary = f"共 {len(peers)} 台在线"
        if failed_note:
            summary += f" · {failed_note}"
        self.devices_note.setText(summary)

        seen = set()
        for peer in peers:
            pid = str(peer.get("id") or "")
            seen.add(pid)
            who = peer.get("name") or pid or "从机"
            job = running.get(pid)
            if job:
                done, total = job.get("done") or 0, job.get("total") or 0
                phase = str(job.get("phase") or "")
                if phase == "loading":
                    # 冷启动：spawn+import+load 在这台机器上要几十秒，界面必须
                    # 说「加载模型」，否则 0/N 的静止画面看起来就是死机。
                    line = f"{who} · 正在加载模型（首次约 30–60 秒）"
                else:
                    line = f"{who} · 正在跑 {job.get('running') or 0} 单"
                    if total:
                        line += f"，这一段已出 {done} / {total} 段"
            else:
                line = f"{who} · 已连上，等活"
                voices = peer.get("voices") or []
                if voices:
                    line += f"（{len(voices)} 个音色）"
            # 这台设备在本次派发里交回的段数与生成耗时：干了多少一目了然，
            # 不用再去「装回作品 N 段」那一行里替每台机器分账。
            stats = peer.get("generation") or {}
            generated = int(stats.get("generated") or 0)
            if generated:
                line += f" · 已生成 {generated} 段"
                span = _span(stats.get("seconds"))
                if span:
                    line += f" · 用时 {span}"
            if pid not in self._device_rows:
                row = QWidget()
                layout = QVBoxLayout(row)
                layout.setContentsMargins(0, 0, 0, 0)
                layout.setSpacing(2)
                who_label = label("", "")
                who_label.setWordWrap(True)
                who_label.setToolTip(
                    "「已生成 / 用时」是这台设备在本次派发里交回的音频累计："
                    "从最近一次清空池子（或丢弃会话）算起；用时是各批生成耗时的累加，"
                    "不含排队等待与回传。")
                metrics_label = label("", "hint")
                metrics_label.setWordWrap(True)
                # 「每批 N 条」：这台设备一次处理几条（影响批量推理的合批上限）。
                # 从机随 poll 收到、落到它自己的批量后端；「本机」那行管主电脑自己。
                spin = QSpinBox()
                spin.setRange(1, 8)
                spin.setFixedWidth(70)
                spin.setSuffix(" 条/批")
                spin.setToolTip("这台设备一次处理几条文本（批量推理的合批上限，1–8）")
                spin.valueChanged.connect(lambda value, target=pid: self.set_device_batch(target, value))
                line_row = QHBoxLayout()
                line_row.setContentsMargins(0, 0, 0, 0)
                line_row.setSpacing(8)
                line_row.addWidget(metrics_label, 1)
                line_row.addWidget(spin)
                layout.addWidget(who_label)
                layout.addLayout(line_row)
                self.device_rows_layout.addWidget(row)
                self._device_rows[pid] = (row, who_label, metrics_label, spin)
            _, who_label, metrics_label, spin = self._device_rows[pid]
            who_label.setText(line)
            metrics_label.setText(self._metrics_line(peer))
            if time.time() >= self.batch_until.get(pid, 0.0):
                value = int((peer.get("limit") or {}).get("batch") or self.state_chunk or 8)
                spin.blockSignals(True)
                spin.setValue(max(1, min(8, value)))
                spin.blockSignals(False)
        self._sync_device_rows(seen)

    def set_device_batch(self, slave: str, value: int):
        """设备卡上的「每批 N 条」：写进主端配置并随 poll 下发给那台设备。"""
        self.batch_until[slave] = time.time() + 2.5
        action = lambda client: checked(client.post(f"/handoff/device/{slave}/batch",
                                                    json={"batch": int(value)}))
        self.owner.call(action, lambda answer: None, lambda message: None)

    def _sync_device_rows(self, seen):
        """下线/消失的设备把行撤掉，避免残留上次会话的幽灵。"""
        for pid in list(self._device_rows):
            if pid not in seen:
                row = self._device_rows.pop(pid)[0]
                row.setParent(None)
                row.deleteLater()

    # -- 渲染 --------------------------------------------------------------
    def apply(self, state):
        self.state = state
        link = _link_of(state)
        phase = state.get("assets") or state.get("phase") or "idle"
        self._render_link(link, phase, state)
        self._render_asset(link, phase, state)
        self._render_dispatch(state.get("dispatch") or {})
        self._render_peers((state.get("dispatch") or {}).get("peers") or [],
                           (state.get("dispatch") or {}).get("slaves") or [],
                           (state.get("dispatch") or {}).get("failed") or [])
        if link == "on":
            if not self.timer.isActive():
                self.timer.start()
        else:
            self.timer.stop()

    def _render_link(self, link, phase, state):
        """连接卡：地址、配对码、能不能开。资产的状态只作为一句附注。"""
        on = link == "on"
        self.link_button.setEnabled(link in ("off", "error"))
        self.unlink_button.setVisible(link in ("on", "starting"))
        self.link_detail.setVisible(on)
        if link == "starting":
            self.link_status.setText("正在开启连接…")
            return
        if link == "error":
            self.link_status.setText("连接开不起来："
                                     + (state.get("link_error") or "端口可能被别的程序占着") )
            return
        if not on:
            self.link_status.setText("连接没开。开启后另一台电脑才能连上来接活；"
                                     "程序与模型可以之后单独传。")
            self.address_shown = ""
            return
        peers = len((state.get("dispatch") or {}).get("peers") or [])
        # 引导包里装的是程序与模型：没有整理资产时它没有内容，摆在那里只会
        # 让人点了没反应（对端 404）。
        self.bootstrap_button.setVisible(phase == "ready")
        if peers:
            self.link_status.setText(f"已开启 · {peers} 台从机连着 · 配对码 {state.get('code', '')}")
        else:
            self.link_status.setText(f"已开启 · 等从机连接 · 配对码 {state.get('code', '')}")
        url = state.get("url", "")
        if url and url != self.address_shown:
            self.address_shown = url
            self.address.setText(url)
        if phase == "preparing":
            self.link_status.setText(f"已开启 · 正在整理要交给从机的资产 · 配对码 "
                                     f"{state.get('code', '')}")
        elif phase == "ready":
            self.link_status.setText(f"已开启 · 可下发 {state.get('files', 0)} 个文件 · 配对码 "
                                     f"{state.get('code', '')}")
        if time.time() >= self.hint_until:
            if state.get("discovery") is False and phase == "ready":
                self.hint.setText("同网段自动发现没有起来（UDP 47831 可能被别的程序占着）。"
                                  "把那台电脑的「主仆模式 → 从电脑」打开，把上面这行地址整行复制、"
                                  "粘进它的输入框，点「连接」——那条路不走 UDP。")
            elif phase == "ready":
                self.hint.setText("另一台也装着声笺：让它打开「主仆模式」，选「从电脑」，"
                                  "点「粘贴地址」再「连接」；这里会弹出提示，点「允许」就开始传。"
                                  "只想派活、不传资产的：把地址发给对方，让它填进「主电脑」那一格。")
            else:
                self.hint.setText("把上面这行地址复制到那台电脑的「从电脑」输入框里，点「连接」，"
                                  "它就会来领活。端口与配对码已固定：**主电脑重启后，从机会用记住的地址自动重连，"
                                  "不用再粘一次**；只有在提示端口被占、这次换了随机端口时才需要重新粘贴。"
                                  "它缺模型或音色时，再回来在下面「资产交接」里传一次。")

    def _render_asset(self, link, phase, state):
        """资产卡：可选的那一步。没有连接时不能开始（清单要有人来看）。"""
        enabled = link == "on" and phase not in ("preparing", "ready")
        self.start_button.setEnabled(enabled)
        self.stop_button.setVisible(phase in ("preparing", "ready"))
        busy = phase == "preparing"
        self.detail.setVisible(busy or phase == "ready" or phase == "error")
        if link != "on":
            self.asset_status.setText("先开启上面的连接，再来交接资产。")
            return
        if busy:
            prepared = state.get("prepared") or {}
            total_files = prepared.get("files") or 0
            done = prepared.get("done") or 0
            if total_files:
                percent = min(99, int(done * 100 / total_files))
                self.progress.setRange(0, 100)
                self.progress.setValue(percent)
                self.progress.setFormat(f"{percent}% · 正在校验 {done} / {total_files} 个文件")
                self.progress_caption.setText(f"{percent}% · 正在校验 {done} / {total_files} 个文件 · "
                                              f"{_size(prepared.get('bytes') or 0)}")
                self.asset_status.setText(f"正在整理清单：{total_files} 个文件 / "
                                          f"{_size(prepared.get('bytes') or 0)}，首次需要一两分钟…")
            else:
                self.progress.setRange(0, 0)
                self.progress.setFormat("正在统计文件…")
                self.progress_caption.setText("正在统计文件…")
                self.asset_status.setText("正在整理清单：统计文件并计算校验值，首次需要一两分钟…")
            self.devices_label.hide()
            return
        if phase == "error":
            self.asset_status.setText("清单没有整理成：" + (state.get("error") or "未知原因"))
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self.progress_caption.setText("")
            self.devices_label.hide()
            return
        if phase != "ready":
            self.asset_status.setText("可选：从机缺模型或音色时，从这里把程序和模型传过去。"
                                      "只派活不需要这一步。")
            self.progress_caption.setText("")
            self.detail.hide()
            return
        total = state.get("bytes", 0)
        self.asset_status.setText(f"已就绪 · {state.get('files', 0)} 个文件 · {_size(total)}")
        has_package = bool(state.get("package"))
        self.bootstrap_button.setEnabled(has_package)
        self.bootstrap_button.setToolTip(
            "" if has_package else "这台电脑是源码运行，没有打包好的程序可下发；对端请先装声笺")
        self.progress.setRange(0, 100)
        done = state.get("sent_bytes", 0)
        percent = min(100, int(done * 100 / total)) if total else 0
        self.progress.setValue(percent)
        self._render_devices(state.get("devices") or [], done, total)
        self.stop_button.setText("中断分发" if state.get("devices") else "中断")
        self._render_pending(state.get("requests") or state.get("pending_pairs") or [])

    def _render_devices(self, devices, done, total):
        if not devices:
            text = f"等待另一台电脑开始下载  ·  配对码 {self.state.get('code', '')}"
            self.progress.setFormat(text)
            self.progress_caption.setText(text)
            self.devices_label.hide()
            return
        percent = min(100, int(done * 100 / total)) if total else 0
        lines = []
        for item in devices:
            sent = item.get("sent") or 0
            name = item.get("name") or ""
            who = f"{item.get('address', '')}" + (f"（{name}）" if name and name != item.get("address") else "")
            lines.append(f"{who} · 已收 {_size(sent)}")
        text = f"已传 {_size(done)} / {_size(total)} · {len(devices)} 台设备正在收"
        # 百分比也写进「资产交接」那一行：进度块可能在折叠线以下，这行才是唯一
        # 恒定可见的位置。放不下长句，字节数留在下面的说明里。
        self.asset_status.setText(f"{percent}% · {len(devices)} 台设备正在收")
        self.progress.setFormat(f"{percent}% · {text}")
        self.progress_caption.setText(text)
        self.devices_label.setText("　".join(lines))
        self.devices_label.show()

    def _render_pending(self, pending):
        if not pending:
            self.pending_token = ""
            self._request_revealed = ""
            self.pending_row.hide()
            return
        item = pending[0]
        self.pending_token = item.get("token", "")
        self.pending_label.setText(
            f"{(item.get('label') or item.get('address')) or '同网段的另一台电脑'}"
            " 想接收这台电脑的模型与声音"
            + (f"（还有 {len(pending) - 1} 个请求在排队）" if len(pending) > 1 else ""))
        self.allow_button.setEnabled(True)
        self.pending_row.show()
        if self.pending_token != self._request_revealed:
            self._request_revealed = self.pending_token
            # 滚到「允许接入」这一行本身：它才是要人动手的地方。
            # 以前这里滚的是提示行，提示行在它下面，两行一起进视野；现在
            # 提示行搬到了连接卡里，滚它会把人留在页面顶部。
            QTimer.singleShot(0, lambda: self.reveal(self.pending_row))

    def refresh(self):
        """被窗口的 tick 调用：连接开着才真的去问。"""
        if self.state and _link_of(self.state) == "on":
            self.poll()
