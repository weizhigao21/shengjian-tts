"""Dialogue rows: a voice label, growing text editor and per-row actions."""
from __future__ import annotations
import json
import uuid
import math
from pathlib import Path

from PyQt6.QtCore import Qt, QEvent, QTimer, pyqtSignal
from PyQt6.QtGui import QTextCharFormat
from PyQt6.QtGui import QStandardItemModel
from PyQt6.QtWidgets import (
    QApplication, QHBoxLayout, QLineEdit, QMenu, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from ...services.dialogue import entry_revision, dialogue_id
from ...ui import DragHandle, button, generation_elapsed, icon, ElidedLabel
from ..model_labels import model_label
from .voice_mentions import PresetScriptEditor, VOICE_ROLE, fill_voice_model
from .delayed_tooltip import DelayedToolTip


class DialogueInput(PresetScriptEditor):
    next_requested = pyqtSignal()

    def __init__(self, parent=None, model=None):
        super().__init__(parent, model)
        self.setAcceptRichText(False)
        self.setObjectName("dialogueText")
        self.setPlaceholderText("输入 @ 选择音色，再输入这段对白…")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(78)
        self.document().documentLayout().documentSizeChanged.connect(self.fit_content)
        self.fit_content()

    def fit_content(self, *_):
        chrome = max(26, self.height() - self.viewport().height())
        height = min(720, max(78, math.ceil(self.document().size().height()) + chrome + 2))
        if height != self.height():
            self.setFixedHeight(height)

    def insert_preset(self, index):
        voice, prefix = index.data(VOICE_ROLE), self.mention_prefix()
        if not voice or prefix is None:
            return
        cursor = self.textCursor()
        self.suppress_completion = True
        cursor.beginEditBlock()
        cursor.setPosition(prefix[0])
        cursor.setPosition(prefix[1], cursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
        cursor.setCharFormat(QTextCharFormat())
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        self.completer.popup().hide()
        self.suppress_completion = False
        self.preset_chosen.emit(voice)

    def keyPressEvent(self, event):
        if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and not self.completer.popup().isVisible() and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self.next_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


def _entry_key(entry):
    """Everything a row shows, with blanks folded so a reload compares clean."""
    return (entry.get("id"), (entry.get("text") or "").strip(), entry.get("voice_id"),
            entry.get("voice_name") or "", entry.get("model_id"),
            json.dumps(entry.get("overrides") or {}, sort_keys=True),
            (entry.get("role_name") or "").strip())


class DialogueRow(QWidget):
    def __init__(self, panel, entry):
        super().__init__(panel.body)
        self.panel, self.identity = panel, entry["id"]
        self.voice_id, self.voice_name = entry.get("voice_id"), entry.get("voice_name", "")
        self.model_id, self.overrides = entry.get("model_id"), entry.get("overrides")
        self.latest = None
        self.record_count = 0
        self.effective_voice = None
        self.status_signature = None
        self.press = None
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.setObjectName("dialogueRow")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet("QWidget#dialogueRow { border: 1px solid transparent; border-bottom-color: #f0ece5;"
                          " border-left: 2px solid transparent; border-radius: 0px; }"
                          "QWidget#dialogueRow:hover { background: #fffdfa; border-bottom-color: #ece7de; }"
                          "QWidget#dialogueRow[selected=\"true\"] { background: #fbeee4; border-left-color: #d9601f;"
                          " border-bottom-color: #f3e4d8; }")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 10)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.setSpacing(4)
        self.drag_handle = DragHandle(self.audio_files, self.drag_title, self, texts=self.audio_texts)
        header.addWidget(self.drag_handle)
        self.name_edit = QLineEdit(entry.get("role_name") or "")
        self.name_edit.setObjectName("dialogueRoleName")
        self.name_edit.setFixedWidth(112)
        self.name_edit.setMaxLength(100)
        self.name_edit.setPlaceholderText(dialogue_id(self.identity))
        self.name_edit.setAccessibleName("角色名称")
        self.name_edit.setStyleSheet("QLineEdit#dialogueRoleName { border: 1px solid transparent; background: transparent;"
                                     " padding: 4px 6px; font-size: 13px; font-weight: 600; }"
                                     "QLineEdit#dialogueRoleName:hover { background: #ffffff; border-color: #efeae1; }"
                                     "QLineEdit#dialogueRoleName:focus { border-color: #e7b28d; background: #ffffff; }")
        self.name_edit.textChanged.connect(self.name_changed)
        self.name_edit.editingFinished.connect(self.finish_name)
        header.addWidget(self.name_edit)
        self.voice_button = button("", self.choose_voice, "voices", "small")
        self.voice_button.setMinimumWidth(104)
        self.voice_button.setMaximumWidth(320)
        self.voice_button.setFixedHeight(28)
        self.voice_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.voice_button.setAccessibleName("对白声音预设")
        header.addWidget(self.voice_button)
        header.addStretch()
        self.status = ElidedLabel("待生成")
        self.status.setProperty("role", "muted")
        self.status.setFixedWidth(70)
        self.status.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        header.addWidget(self.status)
        self.play_button = button("", lambda: panel.play_requested.emit((self.latest or {}).get("idx", -1)), "play", "icon")
        self.play_button.setToolTip("试听这条对白的最新音频")
        self.play_button.setAccessibleName("试听这条对白")
        self.play_button.setProperty("compact", True)
        self.play_button.setFixedSize(28, 28)
        self.play_button.setEnabled(False)
        header.addWidget(self.play_button)
        self.generate_button = button("", lambda: panel.submit_requested.emit(self.identity), "sparkle", "primary")
        self.generate_button.setFixedSize(30, 28)
        self.generate_button.setToolTip("生成这条对白")
        self.generate_button.setAccessibleName("生成这条对白")
        header.addWidget(self.generate_button)
        self.delete_button = button("", lambda: panel.remove_row(self), "trash", "icon")
        self.delete_button.setToolTip("移除这条对白，历史音频保留")
        self.delete_button.setAccessibleName("移除这条对白")
        self.delete_button.setProperty("compact", True)
        self.delete_button.setFixedSize(28, 28)
        self.delete_button.setIcon(icon("trash", "#a2462e"))
        header.addWidget(self.delete_button)
        layout.addLayout(header)
        self.text = DialogueInput(self, panel.voice_model)
        self.text.setPlainText(entry.get("text", ""))
        self.text.set_voices(panel.voices)
        self.text.textChanged.connect(self.changed)
        self.text.preset_chosen.connect(self.set_voice)
        self.text.next_requested.connect(lambda: panel.add_after(self))
        layout.addWidget(self.text)
        for control in (self, self.drag_handle, self.text, self.text.viewport(), self.name_edit, self.status,
                        self.voice_button, self.generate_button, self.play_button, self.delete_button):
            control.installEventFilter(self)
        self.detail_tip = DelayedToolTip(self, self.detail_text)
        for control in (self, self.name_edit, self.text, self.text.viewport(), self.status):
            self.detail_tip.watch(control)
        for control in (self.voice_button, self.generate_button, self.play_button, self.delete_button):
            self.detail_tip.watch(control, details=False)
        self.refresh_voice()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
            self.panel.select(self.identity)
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event):
        self.panel.select(self.identity)
        self.press = event.position().toPoint() if event.button() == Qt.MouseButton.LeftButton else None
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (self.press is not None and event.buttons() & Qt.MouseButton.LeftButton
                and (event.position().toPoint() - self.press).manhattanLength() >= QApplication.startDragDistance()):
            self.press = None
            self.drag_handle.begin_drag()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self.press = None
        super().mouseReleaseEvent(event)

    def audio_files(self):
        """The latest finished take of this line, ready to be dropped elsewhere."""
        latest = self.latest or {}
        root = getattr(self.panel, "audio_root", None)
        if root is None or latest.get("status") != "done" or not latest.get("audio"):
            return []
        return [Path(root) / latest["audio"]]

    def audio_texts(self):
        """The line itself names the dropped file."""
        return [self.text.toPlainText()] if self.audio_files() else None

    def drag_title(self):
        name = self.role_name or dialogue_id(self.identity)
        text = " ".join(self.text.toPlainText().split())[:16]
        return name + " · " + text if text else name

    def entry(self):
        return {"id": self.identity, "text": self.text.toPlainText(), "voice_id": self.voice_id, "voice_name": self.voice_name,
                "model_id": self.model_id, "overrides": self.overrides,
                **({"role_name": self.role_name} if self.role_name else {})}

    @property
    def role_name(self):
        return self.name_edit.text().strip()

    def name_changed(self):
        self.changed()
        self.panel.name_changed.emit(self.identity)

    def finish_name(self):
        self.name_edit.setText(self.role_name)
        self.name_edit.setCursorPosition(0)

    def detail_text(self):
        base = next((v for v in self.panel.voices if v["id"] == (self.voice_id or self.model_id)), None)
        voice = {**(base or self.effective_voice or {}), **(self.overrides or {})}
        lines = ["角色：" + (self.role_name or "未命名（点击名称区输入角色名称）"),
                 "对白 ID：" + self.identity, "音色：" + (self.voice_name or "当前参数"),
                 "模型：" + (model_label(voice) if voice.get("backend") else "未选择"), "状态：" + self.status.text(),
                 f"生成记录：{self.record_count} 条 · 正文：{len(self.text.toPlainText())} 字"]
        if self.latest:
            lines.append("最近生成：" + generation_elapsed(self.latest)[0])
        status_detail = self.status.toolTip().partition("\n")[2]
        if status_detail:
            lines.append(status_detail)
        return "\n".join(lines)

    def changed(self):
        self.panel.invalidate_records()
        self.panel.changed.emit()

    def set_voice(self, voice):
        self.voice_id, self.voice_name = voice["id"], voice["name"]
        self.model_id, self.overrides = None, None
        self.refresh_voice()
        self.panel.invalidate_records()
        self.panel.changed.emit()
        self.panel.voice_changed.emit(self.identity)
        self.text.setFocus()

    def refresh_voice(self):
        voice = next((v for v in self.panel.voices if v["id"] == self.voice_id), None)
        if voice:
            self.voice_name = voice["name"]
        name = self.voice_name or "默认音色"
        shown = self.voice_button.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, max(0, self.voice_button.width() - 44))
        self.voice_button.setText(shown)
        self.voice_button.setToolTip(name + ("\n" + model_label(voice) if voice else
            "\n预设已删除，请重新选择" if self.voice_id else "\n使用右侧的模型与当前参数；输入 @ 可选择其他音色"))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "voice_button"):
            self.refresh_voice()

    def choose_voice(self):
        menu = QMenu(self)
        menu.addAction("默认音色（右侧设置）", self.use_default)
        menu.addSeparator()
        for voice in self.panel.voices:
            if voice.get("is_template"):
                continue
            action = menu.addAction(icon("voices"), voice["name"] + " · " + model_label(voice),
                                    lambda checked=False, v=voice: self.set_voice(v))
            action.setToolTip(voice["name"] + "\n" + model_label(voice))
        menu.setToolTipsVisible(True)
        menu.exec(self.voice_button.mapToGlobal(self.voice_button.rect().bottomLeft()))

    def use_default(self):
        self.voice_id, self.voice_name = None, ""
        self.model_id, self.overrides = None, None
        self.refresh_voice()
        self.panel.invalidate_records()
        self.panel.changed.emit()
        self.panel.voice_changed.emit(self.identity)

    def update_status(self, records, default_voice, ready):
        self.effective_voice = default_voice
        self.record_count = len(records)
        latest = next((s for s in reversed(records) if s["status"] == "done" and s.get("audio")), None)
        self.latest = latest
        newest = records[-1] if records else None
        # Every refresh used to redo this row from scratch -- hash the entry,
        # re-price the tooltip, repaint the label -- even when nothing about the
        # line had changed. Ten of those passes ran inside one task switch, and
        # the rows are the bulk of it. Compare what the row draws instead.
        signature = (newest and newest.get("idx"), newest and newest.get("status"),
                     newest and newest.get("source_revision"), bool(latest),
                     ready, (default_voice or {}).get("id"), self.voice_id,
                     self.text.toPlainText().strip(), len(self.panel.voices))
        if signature == self.status_signature:
            return
        self.status_signature = signature
        self.play_button.setEnabled(bool(latest))
        self.generate_button.setEnabled(ready and bool(self.text.toPlainText().strip()) and not (newest and newest["status"] in ("queued", "running")))
        action = "重新生成这条对白" if newest else "生成这条对白"
        self.generate_button.setIcon(icon("retry" if newest else "play", "#ffffff"))
        self.generate_button.setToolTip(action)
        self.generate_button.setAccessibleName(action)
        if self.voice_id and not any(v["id"] == self.voice_id for v in self.panel.voices):
            status = "音色已删除"
        elif newest and newest.get("source_revision") != entry_revision(self.entry(), self.panel.voices, default_voice):
            status = "已修改" if newest["status"] in ("done", "failed", "cancelled") else "生成中 · 已修改"
        elif newest:
            from ..constants import STATES
            status = STATES[newest["status"]]
            if newest["status"] == "done":
                status = "已生成"
        else:
            status = "待生成"
        self.status.setText(status)
        color = "#a2462e" if "失败" in status or "已删除" in status else "#3c7a51" if "已生成" in status else "#c76726" if "修改" in status or "生成中" in status or "排队" in status else "#85858a"
        self.status.setStyleSheet("color: " + color + ";")
        detail = generation_elapsed(newest)[1] if newest and newest["status"] == "done" else ((newest or {}).get("error") or {}).get("message", "")
        self.status.setToolTip(status + ("\n" + detail if detail else ""))
        self.drag_handle.refresh()


class DialogueEditor(QScrollArea):
    changed = pyqtSignal()
    name_changed = pyqtSignal(str)
    submit_requested = pyqtSignal(str)
    play_requested = pyqtSignal(int)
    selection_changed = pyqtSignal(str)
    voice_changed = pyqtSignal(str)
    undo_requested = pyqtSignal(object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.voices, self.rows = [], []
        self.voices_key = ()
        self.records_signature = None
        self.voice_model = QStandardItemModel(self)
        self.voice_presets = []
        fill_voice_model(self.voice_model, [])
        self.selected_id = None
        self.audio_root = None
        self.reveal_row, self.reveal_margin, self.reveal_frames = None, 16, 0
        self.reveal_timer = QTimer(self)
        self.reveal_timer.setSingleShot(True)
        self.reveal_timer.timeout.connect(self.follow_reveal)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = QWidget()
        self.body.setObjectName("dialogueBody")
        self.body.setStyleSheet("QWidget#dialogueBody { background: white; }")
        self.layout = QVBoxLayout(self.body)
        self.layout.setContentsMargins(0, 0, 0, 8)
        self.layout.setSpacing(0)
        self.add_button = button("添加对白", lambda: self.add_after(self.rows[-1] if self.rows else None), "plus", "dashedAdd")
        self.add_button.setFixedHeight(36)
        self.layout.addSpacing(8)
        self.layout.addWidget(self.add_button)
        self.layout.addStretch()
        self.setWidget(self.body)
        self.load([])

    def load(self, entries):
        entries = list(entries or [{"id": uuid.uuid4().hex, "text": ""}])
        # Opening the task that is already in the editor rebuilt every row: a
        # fresh text editor, completer and voice picker for each line. Compare
        # the content first and leave the rows standing when nothing differs.
        if self.rows and [_entry_key(r.entry()) for r in self.rows] == [_entry_key(e) for e in entries]:
            return
        for row in self.rows:
            self.layout.removeWidget(row)
            row.hide()
            row.deleteLater()
        self.rows = []
        self.selected_id = None
        for entry in entries:
            self._insert(len(self.rows), entry)

    def _insert(self, index, entry):
        row = DialogueRow(self, entry)
        self.rows.insert(index, row)
        self.layout.insertWidget(index, row)
        return row

    def selected_row(self):
        return next((r for r in self.rows if r.identity == self.selected_id), None)

    def select(self, identity):
        if self.selected_id == identity or not any(r.identity == identity for r in self.rows):
            return
        self.selected_id = identity
        for row in self.rows:
            row.setProperty("selected", row.identity == identity)
            row.style().unpolish(row)
            row.style().polish(row)
            row.update()
        self.selection_changed.emit(identity)

    def add_after(self, previous):
        row = self._insert(self.rows.index(previous) + 1 if previous in self.rows else len(self.rows),
                           {"id": uuid.uuid4().hex, "text": ""})
        self.changed.emit()
        self.select(row.identity)
        row.text.setFocus()
        self.reveal(row)
        return row

    def reveal(self, row, margin=16, frames=10):
        """Follow the new row for a few frames: its geometry only lands after the layout pass."""
        self.reveal_row, self.reveal_margin, self.reveal_frames = row, margin, frames
        self.reveal_timer.start(0)

    def follow_reveal(self):
        row, frames = self.reveal_row, self.reveal_frames
        if row is None or frames <= 0 or row not in self.rows:
            self.reveal_row, self.reveal_frames = None, 0
            return
        if self.rows[-1] is row:
            # Appending at the end: pin to the bottom until the page stops growing.
            bar = self.verticalScrollBar()
            bar.setValue(bar.maximum())
        else:
            self.scroll_to(row, self.reveal_margin)
        self.reveal_frames = frames - 1
        if self.reveal_frames:
            self.reveal_timer.start(16)

    def scroll_to(self, row, margin=16):
        bar, view = self.verticalScrollBar(), self.viewport().height()
        bottom = row.mapTo(self.body, row.rect().bottomLeft()).y() + margin
        bar.setValue(max(bar.minimum(), min(bar.maximum(), bottom - view)))

    def remove_row(self, row):
        was_selected = self.selected_id == row.identity
        index = self.rows.index(row)
        entry = row.entry()
        self.rows.remove(row)
        self.layout.removeWidget(row)
        row.text.completer.popup().hide()
        row.hide()
        row.deleteLater()
        if not self.rows:
            self._insert(0, {"id": uuid.uuid4().hex, "text": ""})
        if was_selected:
            self.select(self.rows[min(index, len(self.rows)-1)].identity)
        self.changed.emit()
        self.undo_requested.emit(lambda: self.restore_entry(index, entry), "已删除 1 条对白，可撤销。")

    def restore_entry(self, index, entry):
        if any(row.identity == entry.get("id") for row in self.rows):
            return
        if (len(self.rows) == 1 and not self.rows[0].text.toPlainText().strip()
                and self.rows[0].identity != entry.get("id")):
            blank = self.rows[0]
            self.rows.remove(blank)
            self.layout.removeWidget(blank)
            blank.hide()
            blank.deleteLater()
        row = self._insert(min(index, len(self.rows)), entry)
        self.select(row.identity)
        self.reveal(row)
        self.changed.emit()

    def entries(self):
        return [r.entry() for r in self.rows]

    def set_voices(self, voices):
        # Every poll handed the same presets to every row and re-rendered each
        # voice chip for nothing; the list only changes when the library does.
        key = tuple((v["id"], v.get("name"), v.get("model_name")) for v in voices)
        if key == self.voices_key:
            return
        self.voices_key = key
        self.records_signature = None
        self.voices = list(voices)
        self.voice_presets = [dict(v) for v in self.voices if not v.get("is_template")]
        fill_voice_model(self.voice_model, self.voice_presets)
        for row in self.rows:
            row.text.voices = self.voice_presets
            row.refresh_voice()

    def segments(self, default_voice=None, identity=None, force=False):
        result = []
        for row in self.rows:
            entry = row.entry()
            if identity and identity != entry["id"] or not entry["text"].strip():
                continue
            base_id = entry["voice_id"] or entry["model_id"]
            if base_id and not any(v["id"] == base_id for v in self.voices):
                raise ValueError("声音预设「" + entry["voice_name"] + "」已删除，请点击音色标签重新选择。")
            if len(entry["text"]) > 5000:
                raise ValueError("单条对白超过 5000 字，请分为多条后生成。")
            text = entry["text"].strip()
            if text.startswith("@") and not text.startswith("@@"):
                raise ValueError("请先从 @ 列表选择音色；需要朗读行首 @ 时输入 @@。")
            result.append({"text": text[1:] if text.startswith("@@") else text, "timestamp": "", "voice_id": base_id,
                           "source_id": entry["id"], "source_revision": entry_revision(entry, self.voices, default_voice),
                           "force_generate": force, "use_preset": bool(entry["voice_id"]), "overrides": entry["overrides"]})
        if not result:
            raise ValueError("请在对白文本框中输入要生成的内容。")
        return result

    def script(self):
        return "\n".join(("@" + r.voice_name + " " if r.voice_id else "") + r.text.toPlainText()
                          for r in self.rows if r.text.toPlainText().strip())

    def update_records(self, records, default_voice, ready):
        # One switch walked the whole row list a dozen times because each
        # refresh asked this to run again with the same records. Anything that
        # changes a row -- typing, picking a voice -- clears the signature.
        newest = records[-1] if records else None
        signature = (len(records), newest and newest["idx"], newest and newest["status"],
                     newest and newest.get("source_revision"), ready,
                     (default_voice or {}).get("id"), self.voices_key)
        if signature == self.records_signature:
            return
        self.records_signature = signature
        grouped = {}
        for record in records:
            grouped.setdefault(record.get("source_id"), []).append(record)
        for row in self.rows:
            row.update_status(grouped.get(row.identity, []), default_voice, ready)

    def invalidate_records(self, *_):
        """A row changed on its own, so the next refresh must look at it again."""
        self.records_signature = None

    def close_popups(self):
        for row in self.rows:
            row.text.completer.popup().hide()
