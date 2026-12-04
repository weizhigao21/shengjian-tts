"""DocumentController responsibilities, composed by the owning Qt widget."""
from __future__ import annotations
import json
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QInputDialog, QMenu, QMessageBox, QPushButton, QTableWidgetItem
from ...subtitles import parse_text
from ...naming import display_title, work_type
from ...config import atomic_json
from datetime import datetime
from ...ui import icon
from ..api_client import checked
from ..constants import STATES
from ..model_labels import model_key
from ...recent_works import read_recent, segment_audio_records, task_type, WORK_NAMES


class DocumentController:
    def load_saved_jobs(self):
        try:
            self.render_jobs(read_recent(self.data_dir))
        except Exception as exc:
            self.service_log.append("启动时读取作品记录失败，服务连接后将重试：" + str(exc))

    @staticmethod
    def update_table_cell(table, row, col, text, tooltip=None, color=None):
        cell = table.item(row, col)
        if cell is None:
            cell = QTableWidgetItem(text)
            table.setItem(row, col, cell)
        elif cell.text() != text:
            cell.setText(text)
        tooltip = text if tooltip is None else tooltip
        if cell.toolTip() != tooltip:
            cell.setToolTip(tooltip)
        if color is not None and cell.foreground().color() != color:
            cell.setForeground(color)
        return cell

    def render_jobs(self, jobs):
        jobs = [j for j in jobs if j["id"] not in self.deleted_job_ids and not j.get("pending_import")]
        importing = self.recognition.controller.importing
        if importing:
            jobs = [importing["work"], *jobs]
        self.jobs_empty.setVisible(not jobs)
        self.jobs_table.blockSignals(True)
        if jobs != self.jobs:
            self.jobs_table.setUpdatesEnabled(False)
            self.jobs_table.setRowCount(len(jobs))
            for row, value in enumerate(jobs):
                category = WORK_NAMES.get(task_type(value), "文章")
                stamp = datetime.fromtimestamp(value["created"]).strftime("%Y-%m-%d %H:%M:%S")
                status = "导入中" if value["status"] == "importing" else STATES.get(value["status"], value["status"])
                tooltip = f"{category} · {display_title(value)}\n创建时间：{stamp}\n{status} · {value['completed']}/{value['total']}"
                if task_type(value) == "float":
                    tooltip += "\n点击这一行，在小窗里接着配音"
                elif task_type(value) == "recognition_batch":
                    tooltip += "\n批次 ID：" + value.get("source_id", "") + "\n点击这一行，打开批次里的全部字幕"
                elif task_type(value) not in ("audio", "recognition"):
                    tooltip += "\n把这一行拖到其他程序，可带走该作品最新生成的音频"
                for col, text in enumerate((display_title(value), status, f"{value['completed']}/{value['total']}")):
                    cell = self.update_table_cell(self.jobs_table, row, col, text, tooltip)
                    if cell.data(256) != value["id"]:
                        cell.setData(256, value["id"])
                    if cell.data(257) != value:
                        cell.setData(257, value)
            self.jobs = jobs
            self.jobs_table.setUpdatesEnabled(True)
        selected = self.active_recent_key()
        selected_row = next((row for row, value in enumerate(jobs) if value["id"] == selected), -1)
        if self.jobs_table.currentRow() != selected_row:
            if selected_row >= 0:
                self.jobs_table.selectRow(selected_row)
            else:
                self.jobs_table.clearSelection()
                self.jobs_table.setCurrentCell(-1, -1)
        self.jobs_table.blockSignals(False)

    def active_recent_key(self):
        if getattr(self, "recent_requested", None):
            return self.recent_requested
        mode = self.creation_pages.currentIndex()
        recognition = self.recognition.controller
        if mode == 3:
            if recognition.importing and recognition.importing.get("preview", True):
                return recognition.importing["work"]["id"]
            if recognition.session:
                return "recognition:" + recognition.session["id"]
        if mode == 2 and self.audio_editor.controller.project:
            return "audio:" + self.audio_editor.controller.project["id"]
        if mode == 4 and self.batch_recognition.batch_id:
            return "recognition_batch:" + self.batch_recognition.batch_id
        return self.selected_job

    def open_other_recent(self, value):
        if value.get("pending_import"):
            return
        kind, identity = task_type(value), value["source_id"]
        if kind == "recognition_batch":
            self.batch_recognition.pause()
            self.open_batch_recognition(identity)
            return
        if kind == "recognition":
            controller = self.recognition.controller
            if not controller.importing or not controller.importing.get("preview", True):
                controller.name_timer.stop()
                controller.save_name()
            controller.open_sequence += 1
            if controller.importing:
                controller.importing["preview"] = False
                controller.rendered_session = None
            self.open_recognition()
            endpoint, panel_index = "/recognition/sessions/", 3
        else:
            self.audio_editor.controller.save()
            self.audio_editor.controller.open_sequence += 1
            self.open_audio_editor()
            endpoint, panel_index = "/audio-editor/projects/", 2
        self.recent_sequence = getattr(self, "recent_sequence", 0) + 1
        sequence = self.recent_sequence
        self.recent_requested = value["id"]
        def done(record):
            if sequence != self.recent_sequence:
                return
            self.recent_requested = None
            if self.tabs.currentIndex() == 0 and self.creation_pages.currentIndex() == panel_index:
                controller = self.recognition.controller if kind == "recognition" else self.audio_editor.controller
                if kind == "recognition":
                    controller.open_session(record)
                else:
                    controller.open_project(record)
            self.render_jobs(self.jobs)
        def failed(message):
            if sequence == self.recent_sequence:
                self.recent_requested = None
                self.render_jobs(self.jobs)
                self.show_error(message)
        self.call(lambda c: checked(c.get(endpoint + identity)), done, failed)

    def select_job(self):
        if self.submitting:
            return
        row = self.jobs_table.currentRow()
        if row >= 0 and self.jobs_table.item(row, 0):
            value = self.jobs_table.item(row, 0).data(257)
            if task_type(value) == "float":
                # A float work belongs to the panel, so picking its row must not load
                # it into the article editor and take the page away from the timeline.
                self.open_float_work(self.jobs_table.item(row, 0).data(256))
                return
            if task_type(value) in ("audio", "recognition", "recognition_batch"):
                self.open_other_recent(value)
                return
            self.recent_sequence = getattr(self, "recent_sequence", 0) + 1
            self.recent_requested = None
            selected = self.jobs_table.item(row, 0).data(256)
            if selected != self.selected_job:
                if not self.selected_job and self._has_unsaved_content():
                    if not self._confirm_unsaved_discard():
                        return
                    self._clear_unsaved_draft()
                elif self.selected_job:
                    self.save_document()
                self.document_dirty = False
                self.clear_autoplay()
                self.job_data = None
                self.editor_job_id = None
                self.segments_table.setRowCount(0)
                self.segments_table.setCurrentCell(-1, -1)
                self.auto_select_audio = True
                self.clip_list.hide()
                self.preview_segment()
            self.selected_job = selected
            self.set_page(0)
            self.call(lambda c: checked(c.get(f"/jobs/{selected}")), self.open_job_data)

    def open_job_data(self, job):
        from ..model_labels import model_key
        if job["id"] != self.selected_job:
            return
        self.capture_document_save()
        pending = self.draft_saves.pending.get(job["id"])
        if pending:
            job = {**job, **pending.body, "display_title": pending.body["title"]}
        self.loading_document = True
        self.title_edit.setText(display_title(job))
        self.text_edit.setPlainText(job.get("script") if job.get("script") is not None else
            "\n".join((f"[{s['timestamp']}]" if s["timestamp"] else "") + s["text"] for s in job["segments"]))
        self.text_edit.restore_mentions(job.get("script_mentions"))
        self.load_editor_state(job)
        self.document_dirty = bool(pending)
        self._clear_unsaved_draft()
        self.set_save_status("有未同步修改" if pending else "已保存", "saving" if pending else "saved")
        base = next((v for v in self.voices if v["id"] == job["voice"].get("id") and model_key(v) == model_key(job["voice"])), None)
        base = base or next((v for v in self.voices if job["voice"] and model_key(v) == model_key(job["voice"])), None)
        if base:
            self.refresh_generation_models(base["id"])
            self.active_voice_snapshot = {**job["voice"], "model_name": "job:" + job["id"]}
            provenance = (job["segments"][-1].get("provenance") or {}) if job["segments"] else {}
            if base["id"] != job["voice"].get("id") or provenance.get("preset_used") is False:
                self.voice_combo.blockSignals(True)
                self.voice_combo.setCurrentIndex(0)
                self.voice_combo.blockSignals(False)
            self.update_voice_summary(reapply=True)
        self.loading_document = False
        if self.editor_mode == "dialogue":
            self.select_dialogue_entry(self.dialogue_editor.selected_id)
        self.render_job(job)
        self.editor_job_id = job["id"]
        if pending:
            self.document_timer.start(650)

    def job_menu(self, row):
        from ...ui import icon
        item = self.jobs_table.item(row, 0)
        if not item:
            return None
        value = item.data(257)
        menu = QMenu(self)
        def open_task():
            self.jobs_table.blockSignals(True)
            self.jobs_table.selectRow(row)
            self.jobs_table.blockSignals(False)
            self.select_job()
        floating = task_type(value) == "float"
        if floating:
            menu.addAction(icon("float"), "在小窗里打开", lambda: self.open_float_work(value["id"]))
        else:
            menu.addAction(icon("pen"), "打开任务", open_task)
        if task_type(value) in ("audio", "recognition", "recognition_batch"):
            return menu
        if not floating:
            menu.addAction(icon("pen"), "重命名", lambda: self.rename_job(value))
        menu.addSeparator()
        action = menu.addAction(icon("trash", "#b24932"), "取消并删除任务" if value["status"] in ("running", "queued") else "删除任务",
                               lambda: self.delete_job(value["id"]))
        action.setObjectName("deleteJob")
        return menu

    def job_audio_records(self, row):
        """Every finished audio of the dragged work, paired with the line that produced it."""
        if not 0 <= row < len(self.jobs):
            return []
        value = self.jobs[row]
        if task_type(value) in ("audio", "recognition", "recognition_batch"):
            return []
        folder = (self.data_dir / "audio").resolve()
        records = []
        for record in segment_audio_records(self.data_dir, value["id"]):
            path = (folder / record["audio"]).resolve()
            if path.parent == folder and path.is_file():
                records.append({**record, "path": path})
        return records

    def job_audio_files(self, row):
        """Every finished audio of the dragged work; other work kinds open their own page."""
        return [record["path"] for record in self.job_audio_records(row)]

    def job_audio_texts(self, row):
        return [record["text"] for record in self.job_audio_records(row)] or None

    def job_audio_title(self, row):
        return display_title(self.jobs[row]) if 0 <= row < len(self.jobs) else ""

    def job_context_menu(self, position):
        menu = self.job_menu(self.jobs_table.rowAt(position.y()))
        if menu:
            menu.exec(self.jobs_table.viewport().mapToGlobal(position))

    def delete_job(self, job_id):
        self.call(lambda c: checked(c.delete(f"/jobs/{job_id}")), lambda r: self.job_deleted(job_id))

    def job_deleted(self, job_id):
        self.draft_saves.discard(job_id)
        self.deleted_job_ids.add(job_id)
        if self.selected_job == job_id:
            self.clear_autoplay()
            self.selected_job = self.job_data = self.editor_job_id = None
            self.active_voice_snapshot = None
            self.segments_table.setRowCount(0)
            self.segments_table.setCurrentCell(-1, -1)
            self.clip_list.hide()
            self.job_summary.setText("还没有生成记录")
            self.job_progress.setValue(0)
            self.job_progress.hide()
            for control in (self.retry_button, self.cancel_button, self.export_button):
                control.setEnabled(False)
            self.preview_segment()
        self.statusBar().showMessage("任务已删除，可撤销。音频与已导出文件保留。", 10000)
        self.show_undo(lambda: self.restore_job(job_id))
        self.poll()

    def show_dialogue_undo(self, action, message):
        self.statusBar().showMessage(message, 10000)
        def restore():
            self.undo_timer.stop()
            self.undo_button.hide()
            action()
            self.statusBar().showMessage("已恢复 1 条对白。", 3500)
        self.show_undo(restore)

    def show_undo(self, action):
        if not hasattr(self, "undo_button"):
            self.undo_button = QPushButton("撤销删除")
            self.toast_layout.addWidget(self.undo_button)
            self.undo_timer = QTimer(self)
            self.undo_timer.setSingleShot(True)
            self.undo_timer.timeout.connect(self.undo_button.hide)
        else:
            try:
                self.undo_button.clicked.disconnect()
            except TypeError:
                pass
        self.undo_button.clicked.connect(action)
        self.undo_button.show()
        self.undo_timer.start(10000)
        self.show_toast(self.statusBar().currentMessage())

    def restore_job(self, job_id):
        def restored(value):
            self.deleted_job_ids.discard(job_id)
            self.undo_button.hide()
            self.statusBar().showMessage("任务已恢复；已取消的片段可手动重试。", 6000)
            self.poll()
        self.call(lambda c: checked(c.post(f"/jobs/{job_id}/restore")), restored)

    def rename_job(self, job):
        name, accepted = QInputDialog.getText(self, "重命名任务", "任务名称", text=job["title"])
        if accepted and name.strip():
            self.call(lambda c: checked(c.patch(f"/jobs/{job['id']}", json={"title": name.strip()})), lambda r: self.poll())

    def set_save_status(self, text, state=""):
        if not hasattr(self, "save_status"):
            return
        self.save_status.setText(text)
        self.save_status.setVisible(bool(text))
        if self.save_status.property("state") != state:
            self.save_status.setProperty("state", state)
            self.save_status.style().unpolish(self.save_status)
            self.save_status.style().polish(self.save_status)

    def _has_unsaved_content(self):
        if self.text_edit.toPlainText().strip():
            return True
        if any(row.text.toPlainText().strip() for row in self.dialogue_editor.rows):
            return True
        return self.title_edit.text().strip() not in ("", "未命名配音")

    def _confirm_unsaved_discard(self):
        if self.selected_job or not self._has_unsaved_content():
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("未保存的内容")
        box.setText("当前内容还没有生成作品。")
        box.setInformativeText("继续会清空编辑区，且不会保留这份草稿。")
        discard = box.addButton("放弃并继续", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        return box.clickedButton() is discard

    def _clear_unsaved_draft(self):
        path = self.data_dir / "unsaved-draft.json"
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            self.service_log.append("清理未保存草稿失败：" + str(exc))

    def save_unsaved_draft(self):
        """Persist a new document before it has a server-side job."""
        if self.selected_job or self.loading_document:
            return True
        path = self.data_dir / "unsaved-draft.json"
        if not self._has_unsaved_content():
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                self.service_log.append("清理未保存草稿失败：" + str(exc))
            self.document_dirty = False
            self.set_save_status("", "")
            return True
        try:
            payload = self.document_payload()
            payload["saved_at"] = datetime.now().isoformat(timespec="seconds")
            atomic_json(path, payload)
        except OSError as exc:
            self.set_save_status("草稿保存失败 · 请检查数据目录", "error")
            self.service_log.append("未保存草稿写入失败：" + str(exc))
            return False
        self.document_dirty = False
        self.set_save_status("草稿已保存", "saved")
        return True

    def restore_unsaved_draft(self):
        """Restore the local draft for a document that never got a job id."""
        path = self.data_dir / "unsaved-draft.json"
        if not path.is_file():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("草稿根节点格式无效")
            state = data.get("editor_state") or {}
            if not isinstance(state, dict):
                raise ValueError("editor_state 格式无效")
        except (OSError, ValueError, TypeError) as exc:
            self.service_log.append("恢复未保存草稿失败：" + str(exc))
            return False
        article = str(state.get("article_text") or "")
        entries = state.get("dialogue_entries") or []
        has_text = bool(article.strip()) or any(
            isinstance(entry, dict) and str(entry.get("text") or "").strip() for entry in entries)
        if not has_text and self.title_edit.text().strip() in ("", "未命名配音"):
            return False
        self.loading_document = True
        try:
            self.title_edit.setText(str(data.get("title") or "未命名配音"))
            self.text_edit.setPlainText(article)
            self.text_edit.restore_mentions(state.get("article_mentions"))
            self.dialogue_editor.load(entries)
            self.choose_creation_mode(state.get("mode") or "article", dirty=False)
        except Exception as exc:
            self.service_log.append("恢复未保存草稿失败：" + str(exc))
            return False
        finally:
            self.loading_document = False
        self.document_dirty = False
        self.set_save_status("草稿已恢复", "saved")
        return True

    def document_changed(self, *_):
        if self.loading_document:
            return
        self.document_dirty = True
        if self.selected_job and self.ready:
            self.set_save_status("保存中…", "saving")
            self.document_timer.start(650)
        elif not self.selected_job:
            self.set_save_status("草稿待保存", "saving")
            self.document_timer.start(650)

    def save_document(self):
        self.document_timer.stop()
        self.capture_document_save()
        if not self.draft_saves.pending:
            if not self.selected_job:
                self.save_unsaved_draft()
                return
            if not self.ready:
                if self.document_dirty:
                    self.set_save_status("未保存 · 等待本地服务", "error")
                return
            if not self.document_dirty:
                self.set_save_status("已保存", "saved")
            return
        if not self.ready:
            if self.selected_job:
                self.set_save_status("未保存 · 等待本地服务", "error")
            return
        if self.document_save_running or self.submitting:
            return
        snapshot = next(iter(self.draft_saves.pending.values()))
        target, body = snapshot.task_id, snapshot.body
        self.document_save_running = True
        def finished(_=None):
            self.capture_document_save()
            self.draft_saves.acknowledge(snapshot)
            if self.selected_job == target and self.document_payload() == body:
                self.document_dirty = False
                self.set_save_status("已保存", "saved")
            if isinstance(_, dict) and _.get("title") and self.selected_job == target and self.title_edit.text().strip() == body["title"]:
                self.title_edit.blockSignals(True)
                self.title_edit.setText(_.get("display_title", _["title"]))
                self.title_edit.blockSignals(False)
            self.document_save_running = False
            callbacks, self.after_save = self.after_save, []
            for callback in callbacks:
                callback()
            if not self.submitting:
                self.save_document()
        def failed(message):
            self.draft_saves.retry_later(snapshot)
            if self.selected_job == target:
                self.document_dirty = True
                self.set_save_status("保存失败 · 重试中", "error")
            self.statusBar().showMessage("草稿保存失败：" + message, 8000)
            self.document_save_running = False
            callbacks, self.after_save = self.after_save, []
            for callback in callbacks:
                callback()
            self.document_timer.start(5000)
        self.call(lambda c: checked(c.patch(f"/jobs/{target}/document", json=body)), finished, failed)

    def capture_document_save(self):
        if self.document_dirty and self.selected_job and not self.loading_document:
            snapshot = self.draft_saves.stage(self.selected_job, self.document_payload())
            if self.draft_saves.write_error:
                self.statusBar().showMessage("本地草稿暂存失败：" + self.draft_saves.write_error, 8000)
            return snapshot

    def set_page(self, index):
        self.tabs.setCurrentIndex(index)

    def sync_navigation(self, index):
        self.transport.setVisible(index != 0 or self.creation_pages.currentIndex() not in (2, 3, 4))
        if index != 0:
            self.audio_editor.controller.save()
            self.audio_editor.controller.stop()
            self.recognition.controller.pause()
            if hasattr(self, "batch_recognition"):
                self.batch_recognition.pause()
        names = ("语音创作", "声音库", "工作流联动", "设置")
        self.page_title.setText("工作台  /  " + names[index])
        for i, control in enumerate(self.nav_buttons):
            control.setChecked(index == i)
        self.workspace_header.setVisible(True)
        self.page_title.setVisible(True)
        if index == 3:
            self.clip_list.hide()
            self.settings.refresh()
        else:
            self.settings.player.pause()
            if index == 0 and self.creation_pages.currentIndex() == 4 and hasattr(self, "batch_recognition"):
                self.batch_recognition.resume()

    def new_document(self):
        if getattr(self, "submitting", False):
            return False
        unsaved = not self.selected_job and self._has_unsaved_content()
        if unsaved and not self._confirm_unsaved_discard():
            return False
        if self.selected_job:
            self.save_document()
        elif unsaved:
            self.document_timer.stop()
            self._clear_unsaved_draft()
        self.clear_autoplay()
        self.set_page(0)
        self.selected_job = self.job_data = self.editor_job_id = None
        self.active_voice_snapshot = None
        self.jobs_table.blockSignals(True)
        self.jobs_table.clearSelection()
        self.jobs_table.blockSignals(False)
        self.segments_table.setRowCount(0)
        self.segments_table.setCurrentCell(-1, -1)
        self.clip_list.hide()
        self.auto_select_audio = True
        self.job_summary.setText("还没有生成记录")
        self.job_progress.setValue(0)
        self.job_progress.hide()
        self.preview_segment()
        for control in (self.retry_button, self.cancel_button, self.export_button):
            control.setEnabled(False)
        self.loading_document = True
        self.title_edit.setText("未命名配音")
        self.text_edit.clear()
        self.dialogue_editor.load([])
        self.editor_mode = "article"
        self.document_dirty = False
        self.loading_document = False
        self.set_save_status("", "")
        self.open_creation_home()
        return True

    def update_script_stats(self):
        from ...subtitles import parse_text
        text = self.document_text()
        # Walking the script for its segment count was part of the per-refresh
        # work, five times per switch. The count only moves with the text.
        if (self.editor_mode, text) != getattr(self, "stats_key", None):
            self.stats_key = (self.editor_mode, text)
            try:
                segments = self.document_segments() if text.strip() else []
                count = len(segments)
                self.script_stats.setText(f"{len(text.strip())} 字  ·  {count} 个片段")
                self.script_stats.setToolTip("")
            except ValueError as exc:
                self.script_stats.setText(f"{len(text.strip())} 字  ·  请检查音色或文本")
                self.script_stats.setToolTip(str(exc))
        self.update_generation_actions()
