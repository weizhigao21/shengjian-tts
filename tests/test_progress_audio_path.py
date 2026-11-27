"""progress 的 audio 必须是能打开的完整路径。

账本里存的是裸文件名（真音频在 data\\audio 或临时目录），而自测与从机代理
的回传代码拿它当路径 `is_file()`——裸名相对进程工作目录解析，永远 False，
真机上表现为「生成成功却交不回去：音频文件不在磁盘上」。此前单测用
FakeRuntime 返回全路径，把这条真实链路盖住了；这里的用例用**真的
Store + 真的 finish 写入**，钉住解析行为。
"""
from __future__ import annotations

import wave
from pathlib import Path

from voice_workbench.dispatch.manager_runtime import ManagerRuntime
from voice_workbench.store import Store
from voice_workbench.workflow_audio import WorkflowAudio


class ManagerStub:
    def __init__(self, root):
        self.root = Path(root)
        self.store = Store(root)
        self.workflow_audio = WorkflowAudio(self)


def make_wav(path: Path):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x01\x00" * 3200)


def test_progress_resolves_permanent_audio_to_a_readable_path(tmp_path):
    manager = ManagerStub(tmp_path / "data")
    job = manager.store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}])
    _, claimed = manager.store.next(job)
    (manager.root / "audio").mkdir(parents=True, exist_ok=True)
    make_wav(manager.root / "audio" / "abc.wav")
    manager.store.finish(job, claimed["idx"], audio="abc.wav", duration=0.2)

    progress = ManagerRuntime(manager).progress(job)
    segment = progress["segments"][0]
    assert segment["status"] == "done"
    resolved = Path(segment["audio"])
    assert resolved.is_absolute(), "必须是绝对路径，相对解析永远找不到文件"
    assert resolved.is_file(), "拿到就能读，回传不再报「音频文件不在磁盘上」"


def test_progress_resolves_temporary_audio_into_the_workflow_folder(tmp_path):
    manager = ManagerStub(tmp_path / "data")
    job = manager.store.create("工作流作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}],
                               record_only=True)
    _, claimed = manager.store.next(job)
    make_wav(manager.workflow_audio.root / "tmp1.wav")
    manager.store.finish(job, claimed["idx"], audio="tmp1.wav", duration=0.2)

    segment = ManagerRuntime(manager).progress(job)["segments"][0]
    assert Path(segment["audio"]).parent == manager.workflow_audio.root
    assert Path(segment["audio"]).is_file()
