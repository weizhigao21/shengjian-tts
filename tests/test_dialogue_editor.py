"""Real dialogue editing, persistence and independent generation histories."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import sqlite3

import pytest
from fastapi.testclient import TestClient
from PyQt6.QtCore import Qt

from voice_workbench.api import create_app
from voice_workbench.config import ConfigStore
from voice_workbench.desktop.components.dialogue import DialogueEditor
from voice_workbench.gui import Window
from voice_workbench.store import Store
from test_inline_generation import Runner, index_voice
from test_library_and_deletion import wait_job
from test_voice_mentions import presets, type_at


def panel(qtbot):
    widget = DialogueEditor()
    qtbot.addWidget(widget)
    widget.resize(720, 500)
    widget.set_voices(presets())
    widget.show()
    return widget


def test_dialogue_at_binds_voice_icon_and_mouse_hover_tracks_choice(qtbot):
    widget = panel(qtbot)
    row = widget.rows[0]
    row.text.setFocus()
    qtbot.waitUntil(row.text.hasFocus)
    popup = type_at(qtbot, row.text)
    second = row.text.completer.completionModel().index(1, 0)
    qtbot.mouseMove(popup.viewport(), popup.visualRect(second).center())
    qtbot.waitUntil(lambda: popup.currentIndex().row() == 1)
    assert "萝莉" in second.data(Qt.ItemDataRole.ToolTipRole)
    qtbot.mouseClick(popup.viewport(), Qt.MouseButton.LeftButton, pos=popup.visualRect(second).center())
    assert row.voice_id == "young" and not row.voice_button.icon().isNull()
    assert row.text.toPlainText() == "" and popup.isHidden()
    row.text.insertPlainText("你好呀！")
    assert widget.segments()[0]["text"] == "你好呀！"
    assert widget.segments()[0]["voice_id"] == "young"
    qtbot.keyClick(row.text, Qt.Key.Key_Return)
    assert len(widget.rows) == 2 and len(widget.segments()) == 1
    widget.rows[1].text.insertPlainText("第一行")
    qtbot.keyClick(widget.rows[1].text, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    widget.rows[1].text.insertPlainText("第二行")
    assert len(widget.rows) == 2 and widget.rows[1].text.toPlainText() == "第一行\n第二行"


def test_text_grows_without_clipping_and_invalid_tags_or_deleted_presets_are_explicit(qtbot):
    widget = panel(qtbot)
    row = widget.rows[0]
    initial = row.text.height()
    row.text.setPlainText("一段完整的长对白。" * 240)
    qtbot.waitUntil(lambda: row.text.height() > initial)
    assert row.text.toPlainText().endswith("长对白。")
    row.text.setPlainText("@不存在 正文")
    with pytest.raises(ValueError, match="选择音色"):
        widget.segments()
    row.text.setPlainText("@@字面符号")
    assert widget.segments()[0]["text"] == "@字面符号"
    row.set_voice(presets()[0])
    widget.set_voices(presets()[1:])
    with pytest.raises(ValueError, match="已删除"):
        widget.segments()


def test_creation_type_is_fixed_and_return_keeps_separate_tasks(tmp_path, qtbot, monkeypatch):
    with TestClient(create_app(tmp_path, runner=Runner())) as client:
        window = Window(8791, tmp_path, autostart=False)
        qtbot.addWidget(window)
        window.timer.stop()
        monkeypatch.setattr(window, "call", lambda action, success=None, failure=None: success(action(client)) if success else action(client))
        window.poll()
        window.show()
        window.navigate(0)
        assert window.creation_pages.currentIndex() == 0
        window.new_document()
        assert window.selected_job is None and client.get('/jobs').json() == []
        assert window.creation_pages.currentIndex() == 0
        window.creation_choices["article"].click()
        article = window.selected_job
        window.text_edit.setPlainText("文章保留原样")
        window.choose_creation_mode('dialogue')
        assert window.editor_mode == 'article' and window.selected_job == article
        assert not hasattr(window, 'mode_buttons')
        assert window.generation_actions.indexOf(window.generate_button) == 1
        assert window.editor_header.indexOf(window.return_button) == 0
        assert window.return_button.text() == '返回'
        window.return_button.click()
        assert window.creation_pages.currentIndex() == 0
        assert client.get('/jobs/'+article).json()['script'] == '文章保留原样'
        window.creation_choices['dialogue'].click()
        target = window.selected_job
        assert target != article and window.editor_mode == 'dialogue'
        assert window.editor_header.indexOf(window.generate_button) == 2
        row = window.dialogue_editor.rows[0]
        identity = row.identity
        row.text.setPlainText("你好，对话")
        row.set_voice(next(v for v in window.voices if not v.get("is_template")))
        window.choose_creation_mode('article')
        assert window.editor_mode == 'dialogue'
        window.save_document()
        saved = client.get(f"/jobs/{target}").json()
        assert saved["editor_state"]["mode"] == "dialogue"
        assert saved["editor_state"]["article_text"] == ""
        assert saved["editor_state"]["dialogue_entries"][0]["id"] == identity
        window.dialogue_editor.load([])
        window.open_job_data(saved)
        assert window.editor_mode == "dialogue"
        assert window.dialogue_editor.rows[0].identity == identity
        assert window.dialogue_editor.rows[0].text.toPlainText() == "你好，对话"
        assert window.dialogue_editor.rows[0].voice_id == row.voice_id
        window.selected_job = article
        window.open_job_data(client.get('/jobs/'+article).json())
        assert window.editor_mode == 'article' and window.text_edit.toPlainText() == '文章保留原样'
        assert window.generation_actions.indexOf(window.generate_button) == 1
        assert not window.dialogue_editor.isVisible()
        assert window.text_edit.height() > 200
        window.close()


@pytest.mark.parametrize('mode', ['article', 'dialogue'])
def test_type_changes_are_rejected_before_saving_or_generating(tmp_path, mode):
    other = 'dialogue' if mode == 'article' else 'article'
    with TestClient(create_app(tmp_path, runner=Runner())) as client:
        draft = client.post('/jobs/draft', json={'title':'保留任务','script':'原稿', 'editor_state':{'mode':mode}}).json()
        target = draft['id']
        for path, method, body in (
            ('/document', client.patch, {'title':'不应写入','script':'不应替换', 'editor_state':{'mode':other}}),
            ('/generate', client.post, {'voice_id':'不存在', 'segments':[{'text':'不应生成'}], 'editor_state':{'mode':other}})):
            result = method('/jobs/'+target+path, json=body)
            assert result.status_code == 400 and result.json()['error']['code'] == 'TASK_TYPE_LOCKED'
            assert client.get('/jobs/'+target).json() == draft
        result = client.patch('/jobs/'+target+'/document', json={'title':'仍保留任务','script':'正常保存'})
        assert result.status_code == 200
        assert client.get('/jobs/'+target).json()['work_type'] == mode


def test_mixed_dialogue_generates_in_one_work_and_force_really_infers_without_overwriting(tmp_path, qtbot):
    class RecordingRunner(Runner):
        def __init__(self):
            self.calls = []
        def generate(self, request, cancelled):
            self.calls.append(request["voice"]["id"])
            super().generate(request, cancelled)
    runner = RecordingRunner()
    voice = index_voice(tmp_path)
    data = tmp_path / "data"
    config = ConfigStore(data)
    for identity, name, speed in (("older", "御姐", .9), ("young", "萝莉", 1.2)):
        config.save_voice({**voice, "id": identity, "name": name, "speed": speed})
    widget = panel(qtbot)
    with TestClient(create_app(data, runner=runner)) as client:
        voices = client.get("/voices").json()
        widget.set_voices(voices)
        row = widget.rows[0]
        row.set_voice(next(v for v in voices if v["id"] == "older"))
        row.text.setPlainText("你好")
        second = widget.add_after(row)
        second.set_voice(next(v for v in voices if v["id"] == "young"))
        second.text.setPlainText("你好")
        draft = client.post("/jobs/draft", json={"editor_state": {"mode": "dialogue", "dialogue_entries": widget.entries()}}).json()
        target = draft["id"]
        result = client.post(f"/jobs/{target}/generate", json={"segments": widget.segments()})
        assert result.status_code == 202
        job = wait_job(client, target)
        assert runner.calls == ["older", "young"]
        assert len(client.get("/jobs").json()) == 1
        assert [s["source_id"] for s in job["segments"]] == [row.identity, second.identity]
        assert job["editor_state"]["mode"] == "dialogue"
        widget.update_records(job["segments"], None, True)
        assert "已生成" in row.status.text()
        original = data / "audio" / job["segments"][0]["audio"]
        contents = original.read_bytes()
        row.text.setPlainText("修改正文")
        widget.update_records(job["segments"], None, True)
        assert row.status.text() == "已修改" and row.play_button.isEnabled()
        row.text.setPlainText("你好")
        result = client.post(f"/jobs/{target}/generate", json={"segments": widget.segments(identity=row.identity, force=True)})
        assert result.status_code == 202
        job = wait_job(client, target)
        assert runner.calls == ["older", "young", "older"]
        assert job["segments"][-1]["cached"] == 0
        assert job["segments"][-1]["audio"] != original.name
        assert original.read_bytes() == contents
        widget.remove_row(second)
        widget.update_records(job["segments"], None, True)
        assert row.latest["idx"] == 3


def test_existing_database_is_backed_up_before_dialogue_migration(tmp_path):
    store = Store(tmp_path)
    target = store.create("旧文章", {"id": "old"}, "fingerprint", [{"text": "原文"}], script="原文")
    store.db.execute("ALTER TABLE jobs DROP COLUMN editor_state")
    store.db.execute("DROP INDEX dialogue_audio_history")
    for column in ("source_id", "source_revision", "force_generate"):
        store.db.execute(f"ALTER TABLE segments DROP COLUMN {column}")
    store.db.commit()
    old = store.get(target)
    store.close()
    restored = Store(tmp_path)
    assert restored.get(target)["script"] == "原文"
    assert restored.get(target)["segments"][0]["audio"] == old["segments"][0]["audio"]
    backups = list((tmp_path / "backups").glob("before-dialogue-editor-*.sqlite3"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as db:
        assert db.execute("SELECT script FROM jobs WHERE id=?", (target,)).fetchone()[0] == "原文"
        assert "editor_state" not in {r[1] for r in db.execute("PRAGMA table_info(jobs)")}
    restored.close()


def overflow_page(qtbot, rows=12):
    widget = panel(qtbot)
    widget.resize(700, 320)
    widget.load([{"id": f"id{index:06d}", "text": f"第 {index} 条对白，用来把页面撑满。", "role_name": f"角色{index}"}
                 for index in range(rows)])
    qtbot.waitUntil(lambda: widget.verticalScrollBar().maximum() > 0, timeout=2000)
    return widget, widget.verticalScrollBar()


def test_adding_a_row_keeps_the_page_on_the_new_row(qtbot):
    """新行还没有布局位置就 ensureWidgetVisible 会把滚动条甩回顶部，必须等布局落定再滚。"""
    widget, bar = overflow_page(qtbot)
    bar.setValue(bar.maximum())
    row = widget.add_after(widget.rows[-1])
    qtbot.wait(250)
    assert bar.value() > 0, "添加对白后回到了顶部"
    assert bar.value() >= bar.maximum() - 1
    assert row.mapTo(widget.viewport(), row.rect().topLeft()).y() >= 0
    assert row.mapTo(widget.viewport(), row.rect().bottomLeft()).y() <= widget.viewport().height()


def test_adding_a_row_from_the_top_scrolls_down_to_it(qtbot):
    widget, bar = overflow_page(qtbot)
    bar.setValue(0)
    row = widget.add_after(widget.rows[-1])
    qtbot.wait(250)
    assert bar.value() > 0
    assert row.mapTo(widget.viewport(), row.rect().bottomLeft()).y() <= widget.viewport().height()


def test_reloading_the_same_lines_keeps_the_rows_already_on_screen(qtbot):
    """Re-opening the same work rebuilt every row: a new editor and completer each."""
    widget = panel(qtbot)
    entries = [{"id": f"id{index:06d}", "text": f"第 {index} 条", "role_name": f"角色{index}"}
               for index in range(4)]
    widget.load(entries)
    rows = list(widget.rows)
    widget.load([dict(entry) for entry in entries])
    assert widget.rows == rows


def test_a_cached_refresh_still_notices_an_edited_line(qtbot):
    """The row list is only skipped while nothing about a line changed."""
    from voice_workbench.services.dialogue import entry_revision
    widget = panel(qtbot)
    row = widget.rows[0]
    voice = widget.voices[1]
    row.set_voice(voice)
    row.text.setPlainText("第一版台词")
    record = {"idx": 1, "status": "done", "audio": "1.wav", "source_id": row.identity,
              "source_revision": entry_revision(row.entry(), widget.voices, voice)}
    widget.update_records([record], voice, True)
    assert row.status.text() == "已生成"
    widget.update_records([dict(record)], voice, True)
    assert row.status.text() == "已生成"
    row.text.setPlainText("改过的台词")
    widget.update_records([dict(record)], voice, True)
    assert row.status.text() == "已修改"


def test_a_second_identical_refresh_does_not_walk_every_row(qtbot, monkeypatch):
    widget = panel(qtbot)
    seen = []
    for row in widget.rows:
        monkeypatch.setattr(row, "update_status", lambda *args, _row=row: seen.append(_row))
    widget.update_records([], {}, True)
    widget.update_records([], {}, True)
    assert len(seen) == 1


def test_an_unchanged_row_is_not_repainted(qtbot):
    widget = panel(qtbot)
    row = widget.rows[0]
    row.text.setPlainText("一句台词")
    painted, original = [], row.status.setText
    row.status.setText = lambda text: (painted.append(text), original(text))[1]
    widget.update_records([], {}, True)
    assert painted
    painted.clear()
    widget.invalidate_records()          # the row pass runs again, the row did not change
    widget.update_records([], {}, True)
    assert painted == []

def test_delete_row_offers_undo_and_restores_the_line(qtbot):
    widget = panel(qtbot)
    row = widget.rows[0]
    row.text.setPlainText("这句删掉还能找回")
    actions = []
    widget.undo_requested.connect(lambda action, message: actions.append((action, message)))
    widget.remove_row(row)
    assert len(widget.rows) == 1 and widget.rows[0].text.toPlainText() == ""
    assert actions and "1 条对白" in actions[0][1]
    actions[0][0]()
    assert len(widget.rows) == 1
    assert widget.rows[0].text.toPlainText() == "这句删掉还能找回"


def test_dialogue_row_fits_the_1080_viewport(qtbot):
    widget = panel(qtbot)
    widget.resize(472, 500)
    widget.show()
    qtbot.wait(30)
    row = widget.rows[0]
    for control in (row.name_edit, row.voice_button, row.status,
                    row.play_button, row.generate_button, row.delete_button):
        point = control.mapTo(widget.viewport(), control.rect().topLeft())
        assert point.x() >= 0
        assert point.x() + control.width() <= widget.viewport().width()
