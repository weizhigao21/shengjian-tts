"""从机控制台：这台电脑只干一件事——接主电脑派来的文本，算完交回去。

为什么另开一个窗口而不是在设置页里加一块：从机通常是一台放在角落的机器，
操作它的人不需要音色库、不需要编辑器、也不该误点「删除作品」。整个窗口只有
三张卡片，高度按 720 的屏幕留够，不再有侧栏与折叠线。

数据全部来自本机服务的 `/handoff/slave`：界面自己不判断状态、不拼文案，
只把一份 view-model 画出来。这样「为什么没在干活」只有一个源头可以查。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLineEdit, QMainWindow, QProgressBar,
    QScrollArea, QVBoxLayout, QWidget,
)

from ..ui import STYLE, application_icon, button, label
from .api_client import ApiWorker, checked

OK_COLOR = "#2f7d4f"
BAD_COLOR = "#a5432b"
IDLE_COLOR = "#9a948a"

# 提示里必须写主端真实的按钮文案。原来写的是「点开始分发」——主端那个按钮
# 实际叫「发送到另一台电脑」，照着提示在界面上找一个不存在的按钮，等于没写。
HINT_ADDRESS = ("在另一台电脑打开「主仆模式」，选「主电脑」，点「开启连接」。"
                "等它出现地址那一行，点右边的「复制地址」，回到这里按「粘贴」再点「连接」。")


def _parse(text: str):
    from ..handoff.client import parse_address
    return parse_address(text)


class SlaveConsole(QWidget):
    """从电脑这一页的全部内容：连接、指令、运行库、自测。

    做成普通 QWidget 而不是窗口，是因为它现在有两个宿主：
    `python -m voice_workbench slave` 的独立控制台，以及「主仆模式」窗口里
    的角色页。两边必须是同一套代码——否则修一处提示语要改两个地方。
    """

    def __init__(self, port, data_dir, autostart=True, embedded=False, on_connected=None):
        super().__init__()
        self.port = port
        self.data_dir = Path(data_dir)
        self.url = f"http://127.0.0.1:{port}"
        self.workers = set()
        self.polling = False
        self.closing = False
        self.state = {}
        self._reveal = False
        self._note_until = 0.0      # 粘贴提示的停留期限，别被轮询立刻抹掉
        # 手动点「连接」= 接受了别人的邀请；宿主（主仆模式窗口）据此把这台定为从。
        # 自动重连不回调：那是上次已经决定过的事，不该每次开窗都把角色翻一遍。
        self.on_connected = on_connected
        # embedded=True：作为「主仆模式 → 从电脑」页的一部分。此时不要自带
        # 滚动区——两层 QScrollArea 嵌套时内层会被压到只剩几十像素，
        # 「运行库」卡就只剩第一行。「从机控制台」标题也不重复画。
        self.embedded = embedded
        self.setStyleSheet(STYLE)
        self._build()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        # 不在这里 start：作为角色页嵌进「主仆模式」时，不在前台就不该每 1.2 秒
        # 打一次本机接口。showEvent 里起，hideEvent 里停。
        if autostart:
            remembered = self._remembered()
            if remembered:
                self.address.setText(remembered)
                QTimer.singleShot(400, self._autoconnect)
            else:
                QTimer.singleShot(200, self.poll)

    def _autoconnect(self):
        """上次连过就自动连回去。这不是「接受邀请」的那一刻，所以不改角色。"""
        self.connect_master(assume=False)

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start(1200)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    # -- 布局 --------------------------------------------------------------
    def _build(self):
        body = QWidget()
        body.setObjectName("shell")
        layout = QVBoxLayout(body)
        if self.embedded:
            layout.setContentsMargins(0, 0, 0, 0)
        else:
            layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        # 「三张卡片都长到最长」这个状态在 440×680 里装不下：错误框 2 行 +
        # 运行库解释 2 行 + 自测结论 2 行，需求约 750 px。硬塞的结果是布局把
        # error_box 压到 25 px，里面 fixedHeight=34 的标签被裁掉下半截——
        # 而那正是最需要看清的时刻。所以这里给一个滚动区，任何状态都不裁字。
        # 最小尺寸由宿主决定：独立窗口是 440×660，窗口里的角色页更宽。

        self.self_label = None
        if not self.embedded:
            head = QHBoxLayout()
            head.setSpacing(8)
            head.addWidget(label("从机控制台", "title"))
            head.addStretch()
            self.self_label = label("", "crumb")
            head.addWidget(self.self_label)
            layout.addLayout(head)
        # -- 主电脑 ---------------------------------------------------------
        card = QFrame()
        card.setObjectName("settingsGroup")
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 14, 16, 14)
        box.setSpacing(8)
        box.addWidget(label("主电脑", "groupTitle"))
        self.address = QLineEdit()
        self.address.setPlaceholderText("192.168.1.5:9000/ABCD2345")
        self.address.setClearButtonEnabled(True)
        self.address.returnPressed.connect(self.connect_master)
        box.addWidget(self.address)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.connect_button = button("连接", self.connect_master, "check", "primary")
        self.disconnect_button = button("断开", self.disconnect_master, "close", "ghost")
        self.disconnect_button.hide()
        self.paste_button = button("粘贴", self.paste_address, "import", "ghost")
        row.addWidget(self.connect_button)
        row.addWidget(self.disconnect_button)
        row.addWidget(self.paste_button)
        row.addStretch()
        box.addLayout(row)
        self.link_note = label(HINT_ADDRESS, "hint")
        self.link_note.setWordWrap(True)
        box.addWidget(self.link_note)
        layout.addWidget(card)

        # -- 指令 -----------------------------------------------------------
        card = QFrame()
        card.setObjectName("settingsGroup")
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 14, 16, 14)
        box.setSpacing(8)
        box.addWidget(label("批量指令", "groupTitle"))
        self.task_state = label("尚未连接主电脑", "section")
        self.task_state.setWordWrap(True)
        box.addWidget(self.task_state)
        self.task_progress = QProgressBar()
        self.task_progress.setObjectName("handoffProgress")
        self.task_progress.setRange(0, 100)
        self.task_progress.setTextVisible(False)
        self.task_progress.setValue(0)
        box.addWidget(self.task_progress)
        self.task_note = label("", "muted")
        self.task_note.setWordWrap(True)
        box.addWidget(self.task_note)
        # 错误信息单独包一层：样式表给 QLabel 加的 padding 会让 QLabel 的
        # heightForWidth 少算两行，长句（WinError 那种）会被直接切掉下半截。
        self.error_box = QFrame()
        self.error_box.setObjectName("slaveError")
        self.error_box.setStyleSheet("QFrame#slaveError { background:#fbece6; border-radius:8px; }")
        error_layout = QVBoxLayout(self.error_box)
        error_layout.setContentsMargins(10, 8, 10, 8)
        self.task_error = label("", "muted")
        self.task_error.setWordWrap(True)
        self.task_error.setStyleSheet("color:#a5432b; font-size:12px;")
        error_layout.addWidget(self.task_error)
        self.error_box.hide()
        box.addWidget(self.error_box)
        layout.addWidget(card)

        # -- 运行库 ---------------------------------------------------------
        card = QFrame()
        card.setObjectName("settingsGroup")
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 14, 16, 14)
        box.setSpacing(6)
        box.addWidget(label("运行库", "groupTitle"))
        self.runtime_rows = {}
        for key, title_text in (("engine", "推理程序"), ("cuda", "CUDA 运行库"),
                                ("model", "批量模型"), ("batch", "批量后端")):
            row = QHBoxLayout()
            row.setSpacing(8)
            dot = label("●")
            dot.setStyleSheet(f"color:{IDLE_COLOR};")
            row.addWidget(dot)
            name = label(title_text, "settingLabel")
            row.addWidget(name)
            row.addStretch()
            value = label("检查中…", "muted")
            # 右侧只放短标签（「已就绪」「缺少」），整句解释放在卡片底部的说明行：
            # 420 px 里一行塞不下两句完整的话，硬塞就是右侧被切掉。
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(value)
            box.addLayout(row)
            self.runtime_rows[key] = (dot, value)
        self.runtime_note = label("", "hint")
        self.runtime_note.setWordWrap(True)
        box.addWidget(self.runtime_note)
        layout.addWidget(card)

        # -- 自测 -----------------------------------------------------------
        # 放在最后：它是交付前才用的工具，不是每天要盯的东西。
        card = QFrame()
        card.setObjectName("settingsGroup")
        self.selftest_card = card
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 14, 16, 14)
        box.setSpacing(6)
        head_row = QHBoxLayout()
        head_row.setSpacing(8)
        head_row.addWidget(label("自测", "groupTitle"))
        head_row.addStretch()
        self.selftest_button = button("跑 50 条", self.toggle_selftest, "play", "ghost")
        head_row.addWidget(self.selftest_button)
        box.addLayout(head_row)
        self.selftest_note = label("", "hint")
        self.selftest_note.setWordWrap(True)
        box.addWidget(self.selftest_note)
        layout.addWidget(card)
        layout.addStretch()

        self.footer = label("", "crumb")
        self.footer.setWordWrap(True)
        layout.addWidget(self.footer)
        # 宿主想往这几张卡之间塞东西（「资产接收」）时要有落脚点。
        self.body_layout = layout

        shell = QVBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self.scroll = None
        if self.embedded:
            shell.addWidget(body)
        else:
            scroll = QScrollArea()
            scroll.setObjectName("shell")
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            # 横向永不滚动：440 px 是这台机器的设计宽度，横向滚动等于没排版。
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setWidget(body)
            self.scroll = scroll
            shell.addWidget(scroll)

    # -- 轮询 --------------------------------------------------------------
    def add_before_selftest(self, widget):
        """把一块插到「自测」前面。

        「自测」是交付前才用的工具，「资产接收」是第一次上机才做的一步。两者
        都排在最后，但顺序反了会让第一次来的人先看见「跑 50 条」——那是开发
        用的东西，不是他此刻该做的事。
        """
        layout = getattr(self, "body_layout", None)
        card = getattr(self, "selftest_card", None)
        if layout is None or card is None:
            return
        index = layout.indexOf(card)
        if index >= 0:
            layout.insertWidget(index, widget)

    def call(self, action, success, failure=None):
        worker = ApiWorker(self.url, action)
        self.workers.add(worker)

        def guard(callback):
            def deliver(value):
                # 关窗/嵌进角色页被销毁时，排队中的请求回来找不到控件——
                # 在 Qt 事件循环里抛 RuntimeError，会算到「下一个碰巧在跑的测试」头上。
                from PyQt6 import sip
                if self.closing or sip.isdeleted(self):
                    return
                callback(value)
            return deliver

        worker.result.connect(guard(success))
        worker.error.connect(guard(failure or (lambda message: None)))
        worker.finished.connect(lambda: self.workers.discard(worker))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def poll(self):
        if self.polling:
            return
        self.polling = True
        self.call(lambda client: checked(client.get("/handoff/slave")), self.render,
                  lambda message: self._offline(str(message)))

    def _offline(self, message):
        self.polling = False
        self.task_state.setText("本地服务还没有起来…")
        self.task_note.setText(message)

    def render(self, value):
        self.polling = False
        self.state = value or {}
        agent = (value or {}).get("agent") or {}
        runtime = (value or {}).get("runtime") or {}
        if self.self_label is not None:
            self.self_label.setText(f"本机 · {os.environ.get('COMPUTERNAME') or '这台电脑'}")
        self._render_agent(agent)
        self._render_runtime(runtime)
        self._render_selftest((value or {}).get("selftest") or {})
        if self._reveal:
            self._reveal = False
            QTimer.singleShot(0, self._reveal_selftest)

    def _render_agent(self, agent):
        state = agent.get("state") or "off"
        task = agent.get("task") or {}
        received, finished = agent.get("received") or 0, agent.get("finished") or 0
        # 交回不等于装进作品：主电脑拒收的那些段必须在这里有一笔，否则用户
        # 只知道「交回了」，却在自己的作品里找不到这一段。
        skipped = int(agent.get("skipped") or 0)
        handoff_line = f"已接 {received} 单 · 交回 {finished} 单"
        if skipped:
            handoff_line += f" · {skipped} 段主电脑未采用"
        connected = state not in ("off",)
        self.connect_button.setEnabled(not connected)
        self.address.setEnabled(not connected)
        self.paste_button.setEnabled(not connected)
        self.disconnect_button.setVisible(connected)
        # 输入框保持用户粘进来的原文：它带着配对码，改写一次就少一段，
        # 下次「连接」会变成没有码的请求。
        if connected:
            self._set_note(f"已连上 {agent.get('master') or '主电脑'}")
        elif time.monotonic() >= self._note_until:
            self._set_note(HINT_ADDRESS)
        if state == "off":
            self.task_state.setText("尚未连接主电脑")
            self.task_note.setText("")
            self.task_progress.setRange(0, 100)
            self.task_progress.setValue(0)
        elif state == "connecting":
            self.task_state.setText("正在连主电脑…")
            self.task_note.setText("")
            self.task_progress.setRange(0, 0)
        elif state == "waiting":
            hint = agent.get("hint") or ""
            if hint:
                # 连着、池子里也有活，但一个都做不了：这不是「等活」，
                # 说成「等主电脑派活」会让人一直等下去。
                self.task_state.setText("已连上 · 缺主电脑要用的音色")
                self.task_note.setText(hint)
            else:
                self.task_state.setText("已连上，等待主电脑派活")
                voices = agent.get("voices") or []
                self.task_note.setText(handoff_line
                                       + (f" · 本机 {len(voices)} 个音色" if voices else ""))
            self.task_progress.setRange(0, 100)
            self.task_progress.setValue(0)
        elif state == "running":
            total = int(task.get("total") or 0)
            done = int(task.get("done") or 0)
            percent = min(100, int(done * 100 / total)) if total else 0
            self.task_state.setText(f"正在生成 {done} / {total} 段")
            # 百分比写进这一行：进度条很窄，屏幕阅读器与远看都指望这行。
            self.task_note.setText(f"{percent}% · 来自「{task.get('title') or '主电脑'}」"
                                   f" · {handoff_line}")
            self.task_progress.setRange(0, 100)
            self.task_progress.setValue(percent)
        else:
            self.task_state.setText("连不上主电脑")
            self.task_note.setText(handoff_line)
            self.task_progress.setRange(0, 100)
            self.task_progress.setValue(0)
        error = agent.get("error") or ""
        self.task_error.setText(error)
        self.error_box.setVisible(bool(error))
        if error:
            self._wrap(self.task_error, error)
        # 缺音色那条提示有两三行，样式表的 padding 会让 heightForWidth 少算一行。
        if self.task_note.text():
            self._wrap(self.task_note, self.task_note.text())
        events = [item.get("text") for item in (agent.get("events") or [])][-1:]
        self.footer.setText(events[0] if events else "")

    def _set_note(self, text):
        """提示行既要换文案也要重算高度——两步分开写，迟早漏掉一边。"""
        self.link_note.setText(text)
        self._wrap(self.link_note, text)

    def _wrap(self, widget, text, extra=0):
        """把自动换行的标签高度算准。

        QLabel 的 heightForWidth 在「嵌在布局里、字号来自样式表、又刚换了文字」
        这三件事同时成立时会少算一行，长句的下半截就被切掉——WinError 那种
        一行两百字符的错误信息正好每次都踩上。按字体实测算高度最稳。

        宽度优先用标签自己的：窗口第一次 layout 之前 `self.width()` 还是默认
        640，用它算出来的行数会偏少，字就溢出到框外。
        """
        width = max(160, min(widget.width() or 10 ** 6, self.width() - 88 - extra))
        rect = widget.fontMetrics().boundingRect(0, 0, width, 10000,
                                                 Qt.TextFlag.TextWordWrap, text)
        widget.setFixedHeight(rect.height() + 2)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 换行高度依赖宽度：窗口一改大小就得重算，否则上一档宽度算出的高度
        # 会把这一段切在半行上。
        if self.task_error.text():
            self._wrap(self.task_error, self.task_error.text())
        if self.task_note.text():
            self._wrap(self.task_note, self.task_note.text())
        if self.runtime_note.text():
            self._wrap(self.runtime_note, self.runtime_note.text())
        if self.selftest_note.text():
            self._wrap(self.selftest_note, self.selftest_note.text())
        if self.link_note.text():
            self._wrap(self.link_note, self.link_note.text())

    def _render_runtime(self, runtime):
        for item in runtime.get("items") or []:
            widgets = self.runtime_rows.get(item.get("key"))
            if not widgets:
                continue
            dot, value = widgets
            dot.setStyleSheet(f"color:{OK_COLOR if item.get('ok') else BAD_COLOR};")
            value.setText(item.get("text") or "")
        ready = runtime.get("ready")
        note = "" if ready else (runtime.get("blocker") or "")
        self.runtime_note.setText(note)
        self.runtime_note.setStyleSheet("" if ready else "color:#a5432b;")
        if note:
            self._wrap(self.runtime_note, note)

    def _render_selftest(self, test):
        state = test.get("state") or "idle"
        running = state in ("preparing", "planning", "running")
        self.selftest_button.setText("停止" if running else
                                     "再跑一次" if state in ("done", "failed", "stopped") else "跑 50 条")
        note, color = "", ""
        if state == "idle":
            note = "自己给自己派 50 条，验证批量合批与任务池。会占用显卡，可以中途停。"
        elif running:
            note = (f"运行中 {test.get('done', 0)} / {test.get('count', 0)}"
                    f" · {test.get('elapsed', 0):.0f} 秒")
            if test.get("tasks"):
                note += f" · 已交回 {test.get('finished', 0)} / {test.get('tasks')} 单"
        elif state == "done":
            row = test.get("summary") or {}
            note = (f"{row.get('ok')}/{row.get('count')} 成功 · {row.get('wall')} 秒"
                    f" · {row.get('per_item')} 秒/条 · {row.get('batches')} 批"
                    f"（平均 {row.get('batch_avg')} 条）")
            # 光看总耗时会漏掉「批量没接上、全走原生引擎」，这两项才是判活的证据。
            extra = " · ".join(item for item in (
                f"主模型 {row['talker']}" if row.get("talker") else "",
                f"编码 {row['predictor']}" if row.get("predictor") else "",
                "" if row.get("backend") in ("qwen3_batch", None, "") else f"引擎 {row['backend']}",
            ) if item)
            if extra:
                note += " · " + extra
            color = OK_COLOR
        else:
            note = test.get("error") or "上次自测没有跑完"
            color = BAD_COLOR
        self.selftest_note.setText(note)
        self.selftest_note.setStyleSheet(f"color:{color};" if color else "")
        self._wrap(self.selftest_note, note)

    # -- 动作 --------------------------------------------------------------
    def paste_address(self, *_):
        """把剪贴板内容塞进地址框。

        主端「复制地址」给的是整行 URL（带配对码）。没有这个按钮时，操作的人
        得先点进输入框、按 Ctrl+V——听上去是小事，但这台机器通常没接键盘鼠标，
        只有远程桌面，多一步就多一次「复制到哪去了」的疑问。
        """
        text = (QApplication.clipboard().text() or "").strip()
        self._note_until = time.monotonic() + 8
        if not text:
            self._set_note("剪贴板是空的。先在那台电脑点「复制地址」。")
            return
        self.address.setText(text)
        self._set_note("已粘贴。核对一下末尾那串配对码，再点「连接」。")

    def connect_master(self, *_args, assume=True):
        host, port, code = _parse(self.address.text())
        if not host or not port:
            self.task_state.setText("地址要写成 192.168.1.5:9000 这样")
            self.task_note.setText("端口在那台电脑地址行的末尾；配对码在斜杠后面。")
            return
        self._remember(self.address.text().strip())
        data = {"host": host, "port": port, "code": code, "name": os.environ.get("COMPUTERNAME", "")}
        self.call(lambda client: checked(client.post("/handoff/slave", json=data)),
                  lambda value: self._connected(value, assume),
                  lambda message: self._connect_failed(str(message)))

    def _connected(self, value, assume=True):
        self.render(value)
        self._assume_slave(value, assume)

    def _assume_slave(self, value, assume=True):
        """连上了就回调宿主，把这台记为从——除非这是自动重连。

        `assume=False` 的那条路（开窗自动连回去）不改角色：那次「接受邀请」
        发生在过去，角色当时已经记下了；每次开窗都翻一遍会让一台主电脑
        因为昨天连过别人而变成从电脑。
        """
        if assume and self.on_connected and (value.get("agent") or {}).get("enabled"):
            self.on_connected()

    def _connect_failed(self, message):
        self.task_state.setText("没能开始连接")
        self.task_note.setText("")
        self.task_error.setText(message)
        self.task_error.show()

    def disconnect_master(self, *_):
        self.call(lambda client: checked(client.post("/handoff/slave/stop")), self.render)

    def toggle_selftest(self, *_):
        """一个按钮两种含义：跑着的时候是停，其余时候是开跑。

        「跑 50 条」不是让你再点一次决定要不要真跑——自测的意义就是一次点完，
        中途唯一的操作是停手。
        """
        state = ((self.state or {}).get("selftest") or {}).get("state") or "idle"
        if state in ("preparing", "planning", "running"):
            # 不能用 render 接这两个响应：它们只有 selftest 一段，缺 agent 与
            # runtime，直接画会把「已连上」闪成「尚未连接」。
            self.call(lambda client: checked(client.post("/handoff/selftest/stop")),
                      lambda _value: self.poll())
            return
        self._reveal = True      # 点完就把结论滚到眼前：自测卡在最下面
        self.call(lambda client: checked(client.post("/handoff/selftest", json={"count": 50})),
                  lambda _value: self.poll(), lambda message: self._selftest_failed(str(message)))

    def _reveal_selftest(self):
        """把自测卡带进视野。滚两遍：刚换过文字的行第一遍高度还是 0。"""
        target = self.selftest_note
        scroll = self.scroll
        if scroll is None:
            parent = self.parentWidget()
            while parent is not None and not isinstance(parent, QScrollArea):
                parent = parent.parentWidget()
            scroll = parent
        if scroll is None:
            return
        scroll.ensureWidgetVisible(target, 0, 16)
        QTimer.singleShot(60, lambda: scroll.ensureWidgetVisible(target, 0, 16))

    def _selftest_failed(self, message):
        self._reveal = False
        self.selftest_note.setText(message)
        self.selftest_note.setStyleSheet(f"color:{BAD_COLOR};")
        self._wrap(self.selftest_note, message)

    # -- 记住上次的地址 ----------------------------------------------------
    def _path(self) -> Path:
        return self.data_dir / "handoff" / "slave.json"

    def _remembered(self) -> str:
        try:
            return str(json.loads(self._path().read_text(encoding="utf-8")).get("master") or "")
        except (OSError, ValueError):
            return ""

    def _remember(self, text: str):
        try:
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"master": text}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass


    # -- 关闭 --------------------------------------------------------------
    def closeEvent(self, event):
        self.closing = True
        self.timer.stop()
        for worker in list(self.workers):
            worker.blockSignals(True)
            if not worker.wait(3000):
                worker.terminate()
                worker.wait(500)
            worker.deleteLater()
        self.workers.clear()
        event.accept()


class SlaveWindow(QMainWindow):
    """独立窗口形态：命令行 `slave` 模式与旧入口用它。

    属性一律委托给 `SlaveConsole`：调用方（渲染脚本、测试）原先拿的是
    `window.render` / `window.timer` / `window.state`，没有理由让它们改。
    """

    def __init__(self, port, data_dir, autostart=True):
        super().__init__()
        self.console = SlaveConsole(port, data_dir, autostart=autostart)
        self.setWindowTitle("声笺 · 从机控制台")
        self.setWindowIcon(application_icon())
        self.setCentralWidget(self.console)
        self.resize(440, 680)
        self.setMinimumSize(440, 640)

    def render(self, value):
        """显式转发：QWidget 自带 render(painter)，`__getattr__` 永远不会被问到。"""
        self.console.render(value)

    def __getattr__(self, name):
        # 只在自身属性缺失时才会走到这里；用 object.__getattribute__ 取
        # console，避免 __init__ 期间 self.console 还没赋值时递归。
        console = object.__getattribute__(self, "console")
        return getattr(console, name)

    def closeEvent(self, event):
        self.console.close()
        super().closeEvent(event)


def _start_service(port, data_dir):
    """在后台线程里跑本机服务；已经有服务在听就直接复用。"""
    import httpx
    try:
        with httpx.Client(timeout=1.0, trust_env=False) as client:
            if client.get(f"http://127.0.0.1:{port}/health").status_code == 200:
                return None
    except Exception:            # noqa: BLE001 - 连不上就是没有，接着自己起一个
        pass
    import uvicorn
    from ..api import create_app
    app = create_app(data_dir)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           loop="asyncio", http="h11", ws="none", lifespan="on"))
    app.state.server = server
    import threading
    threading.Thread(target=server.run, name="slave-service", daemon=True).start()
    return server


def launch(port, data_dir):
    import sys
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("声笺 · 从机")
    app.setStyle("Fusion")
    from .window import configure_font, configure_language
    configure_language(app)
    configure_font(app)
    server = _start_service(port, data_dir)
    window = SlaveWindow(port, data_dir)
    window.show()
    try:
        raise SystemExit(app.exec())
    finally:
        if server is not None:
            server.should_exit = True
