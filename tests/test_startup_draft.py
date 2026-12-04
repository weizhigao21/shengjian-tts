"""Regression coverage for the cold-start home and unsaved new-document draft."""
from pathlib import Path

from voice_workbench.gui import Window


def make_window(tmp_path: Path, qtbot) -> Window:
    window = Window(65531, tmp_path / "data", autostart=False)
    qtbot.addWidget(window)
    window.timer.stop()
    window.settings.timer.stop()
    return window


def test_cold_start_opens_creation_home(tmp_path, qtbot):
    window = make_window(tmp_path, qtbot)
    assert window.creation_pages.currentIndex() == 0
    assert window.selected_job is None
    assert window.resume_creation.isEnabled() is False
    assert "还没有" in window.resume_creation.description
    window.close()


def test_new_document_keeps_unsaved_draft_until_resume(tmp_path, qtbot):
    window = make_window(tmp_path, qtbot)
    window.start_creation("article")
    window.title_edit.setText("草稿保护")
    window.text_edit.setPlainText("这一段还没有生成作品。")
    window.document_timer.stop()
    assert window.save_document() is not False
    draft = tmp_path / "data" / "unsaved-draft.json"
    assert draft.is_file()
    assert "还没有生成作品" in draft.read_text(encoding="utf-8")
    window.close()

    restored = make_window(tmp_path, qtbot)
    assert restored.creation_pages.currentIndex() == 0
    assert restored.resume_creation.isEnabled() is True
    assert "保留未保存" in restored.resume_creation.description
    assert restored.title_edit.text() == "草稿保护"
    restored.resume_creation_editor()
    assert restored.text_edit.toPlainText() == "这一段还没有生成作品。"
    restored.close()


def test_new_document_can_cancel_discarding_unsaved_content(tmp_path, qtbot, monkeypatch):
    window = make_window(tmp_path, qtbot)
    window.start_creation("article")
    window.text_edit.setPlainText("不要丢")
    monkeypatch.setattr(window, "_confirm_unsaved_discard", lambda: False)
    assert window.new_document() is False
    assert window.text_edit.toPlainText() == "不要丢"
    monkeypatch.setattr(window, "_confirm_unsaved_discard", lambda: True)
    assert window.new_document() is True
    assert window.text_edit.toPlainText() == ""
    assert window.creation_pages.currentIndex() == 0
    window.close()

def test_service_banner_exposes_reconnect_and_log_entries(tmp_path, qtbot, monkeypatch):
    from voice_workbench.desktop.controllers import service as service_module
    window = make_window(tmp_path, qtbot)
    seen = []

    class FakeMenu:
        def __init__(self, parent=None):
            pass
        def addAction(self, text):
            seen.append(text)
            return text
        def setMinimumWidth(self, width):
            pass
        def exec(self, point):
            return None

    monkeypatch.setattr(service_module, "QMenu", FakeMenu)
    assert window.banner.accessibleName()
    window.service_banner_clicked()
    assert "重新连接本地服务" in seen
    assert "查看服务日志" in seen
    window.close()


def test_service_banner_online_opens_workflow_diagnostics(tmp_path, qtbot):
    window = make_window(tmp_path, qtbot)
    window.ready = True
    window.navigate(0)
    window.service_banner_clicked()
    assert window.tabs.currentIndex() == 2
    window.close()


def test_dialogue_undo_replaces_the_delete_toast(tmp_path, qtbot):
    window = make_window(tmp_path, qtbot)
    window.show()
    window.start_creation("dialogue")
    row = window.dialogue_editor.rows[0]
    row.text.setPlainText("这句可以撤销")
    window.dialogue_editor.remove_row(row)
    assert "已删除 1 条对白" in window.statusBar().currentMessage()
    window.undo_button.click()
    assert window.statusBar().currentMessage() == "已恢复 1 条对白。"
    assert window.undo_button.isHidden()
    window.close()


def test_model_page_shows_offline_state_instead_of_loading_forever(tmp_path, qtbot):
    window = make_window(tmp_path, qtbot)
    window.show()
    window.navigate(3)
    window.settings.set_section(0)
    assert window.settings.installed_label.text() == "已下载 · 服务未连接"
    assert window.settings.catalog_label.text() == "可下载 · 服务未连接"
    assert window.settings.model_scan_button.isEnabled() is False
    window.close()


def test_copying_empty_api_config_explains_what_is_missing(tmp_path, qtbot):
    window = make_window(tmp_path, qtbot)
    window.copy_api_config()
    assert "保存声音预设" in window.statusBar().currentMessage()
    window.close()
