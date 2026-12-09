"""派活的临时任务不是作品：执行端列表一律不显示。

派活/本机工人/自测在执行端会建一个本地计算任务（前缀「[主电脑] 」等）。
以前它是普通作品——派一批 100 段就把「最近作品」刷满一屏（用户报过的
bug）。现在带 `dispatch_hidden` 标记：列表不显示，但生成、缓存、回填
全部照旧；音频照旧进内容寻址缓存，同一段文字重派时直接命中。
"""
from __future__ import annotations

import wave
from pathlib import Path

from voice_workbench.dispatch.manager_runtime import ManagerRuntime
from voice_workbench.store import Store


class RecordingManager:
    """捕获 submit 的 kwargs，并把生成走完（真 store.next/finish）。"""

    def __init__(self, root):
        self.root = Path(root)
        self.store = Store(root)
        self.kwargs = None

    def submit(self, title, model_name, segments, overrides=None, **kwargs):
        self.kwargs = kwargs
        kwargs.pop("inference_mode", None)      # 引擎选择发生在真管理器里
        job = self.store.create(title, {"id": "voice-1"}, "fp-1", segments, **kwargs)
        for _ in segments:
            _, claimed = self.store.next(job)
            path = self.root / "audio" / f"{job[:8]}-{claimed['idx']}.wav"
            path.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(path), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(16000)
                handle.writeframes(b"\x01\x00" * 3200)
            self.store.finish(job, claimed["idx"], audio=path.name, duration=0.2)
        return job


def test_dispatched_jobs_are_hidden_from_the_works_list(tmp_path):
    manager = RecordingManager(tmp_path)
    job = ManagerRuntime(manager).submit("双语配音 · 某某", "voice-1", None, ["一", "二"])

    listed = manager.store.list()
    assert listed == [], "派活的临时任务不该出现在「最近作品」里"
    job_row = manager.store.get(job)
    assert job_row is not None and job_row["dispatch_hidden"] == 1, "作品本身还在：生成与回填照常"
    assert manager.kwargs.get("dispatch_hidden") is True


def test_visible_jobs_are_untouched(tmp_path):
    """普通作品（界面/工作流建的）照常显示——隐藏只属于派活提交那条路。"""
    manager = RecordingManager(tmp_path)
    job = manager.store.create("正常作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}])
    assert [item["id"] for item in manager.store.list()] == [job]


def test_hidden_job_still_generates_and_feeds_the_queue(tmp_path):
    """隐藏只是显示层的过滤：本地队列照样取活、照样完成。"""
    manager = RecordingManager(tmp_path)
    job = ManagerRuntime(manager).submit("派活", "voice-1", None, ["一"])
    row = manager.store.get(job)
    assert row["status"] == "done" and row["segments"][0]["audio"]
    assert manager.store.pending() is False


def test_read_recent_hides_dispatched_jobs(tmp_path):
    """桌面「最近作品」走的是 Store.read_recent，不是 Store.list。

    这里漏掉 dispatch_hidden 时，派活任务会占满 100 条窗口，把真正的作品挤掉。
    """
    manager = RecordingManager(tmp_path)
    hidden = ManagerRuntime(manager).submit("派活", "voice-1", None, ["一"])
    visible = manager.store.create("正常作品", {"id": "voice-1"}, "fp-1", [{"text": "二"}])

    recent = Store.read_recent(tmp_path)
    assert [item["id"] for item in recent] == [visible]
    assert hidden not in [item["id"] for item in recent]


def test_audio_library_hides_dispatched_audio(tmp_path):
    """隐藏任务的声音也不该出现在音频库；缓存仍由 segments 保留。"""
    manager = RecordingManager(tmp_path)
    ManagerRuntime(manager).submit("派活", "voice-1", None, ["一"])
    visible = manager.store.create("正常作品", {"id": "voice-1"}, "fp-1", [{"text": "二"}])
    _, claimed = manager.store.next(visible)
    path = tmp_path / "audio" / f"{visible[:8]}-{claimed['idx']}.wav"
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x01\x00" * 3200)
    manager.store.finish(visible, claimed["idx"], audio=path.name, duration=0.2)

    records = manager.store.generated_audio()
    assert {record["job_id"] for record in records} == {visible}
