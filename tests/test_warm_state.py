"""冷启动可见性与「领走后无进度」提示。

真机现场：从机重启后领到任务，界面显示「正在跑 1 单·已出 0/8 段」，而它其实
还在 spawn 进程、导入 torch/qwen、加载权重（40–70 秒），GPU 空着。主电脑
（权重常驻）同时在正常出活——同一张卡里两种状态看起来一模一样。

这组守卫钉住三件事：阶段要能从执行层一路传到界面；冷暖要能上报；领走太久
没进度要有可见事件。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.hub import MasterHub
from voice_workbench.dispatch.manager_runtime import ManagerRuntime


# -- 阶段：执行层 → progress ------------------------------------------------


def test_progress_carries_the_loading_phase(tmp_path):
    from voice_workbench.store import Store
    from voice_workbench.workflow_audio import WorkflowAudio

    class Manager:
        pass

    man = Manager()
    man.root = tmp_path / "data"
    man.store = Store(man.root)
    man.workflow_audio = WorkflowAudio(man)
    job = man.store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}])
    _, claimed = man.store.next(job)
    man.store.finish(job, claimed["idx"], audio="a.wav", duration=0.2)
    # 槽位里还是 loading（冷启动），即使这一段已经落库
    man.active = {0: {"job_id": job, "index": 1, "phase": "loading"}}

    progress = ManagerRuntime(man).progress(job)
    assert progress["phase"] == "loading", "顶层阶段要能传出去"
    assert progress["segments"][0]["phase"] == "loading", "逐段阶段也要给"


def test_a_warm_backend_reports_generating(tmp_path):
    from voice_workbench.store import Store
    from voice_workbench.workflow_audio import WorkflowAudio

    class Manager:
        pass

    man = Manager()
    man.root = tmp_path / "data"
    man.store = Store(man.root)
    man.workflow_audio = WorkflowAudio(man)
    job = man.store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}])
    _, claimed = man.store.next(job)
    man.store.finish(job, claimed["idx"], audio="a.wav", duration=0.2)
    man.active = {0: {"job_id": job, "index": 1, "phase": "generating"}}

    assert ManagerRuntime(man).progress(job)["phase"] == "generating"


def test_process_ready_means_warm():
    """进程活着且签名一致才算暖——签名不同说明要重新加载权重。"""
    from voice_workbench.batch_inference.process import BatchProcess

    class Proc:
        def __init__(self, alive):
            self._alive = alive

        def poll(self):
            return None if self._alive else 1

    batch = BatchProcess.__new__(BatchProcess)
    batch.lock = threading.RLock()
    batch.process = Proc(True)
    batch.key = "sig-1"
    assert batch.ready(None, "sig-1") is True
    assert batch.ready(None, "sig-2") is False, "签名变了就不是暖机"
    batch.process = Proc(False)
    assert batch.ready(None, "sig-1") is False, "进程死了也不算暖"


# -- 冷暖与阶段：poll → 账本 → 快照 -----------------------------------------


def test_poll_stores_phase_and_warmth(tmp_path):
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], chunk=1, job="j1")
    answer = hub.poll("slave-a", "STUDIO", ["voice-1"], loaded=False)
    run = answer.get("run")
    assert run and run["phase"] == "", "刚领走还没有阶段"
    hub.poll("slave-a", "STUDIO", ["voice-1"], run=run["id"], epoch=run["epoch"],
             progress=0, phase="loading", loaded=False)
    snapshot = hub.snapshot()
    slave = next(item for item in snapshot["slaves"] if item["id"] == "slave-a")
    assert slave["phase"] == "loading", "设备卡的运行行要能显示阶段"
    peer = next(item for item in snapshot["peers"] if item["id"] == "slave-a")
    assert peer["warm"] is False, "冷机要标出来"


# -- 「领走 45 秒没进度」事件 ------------------------------------------------


def test_a_task_without_progress_raises_a_visible_note(tmp_path):
    now = [1000.0]
    hub = MasterHub(tmp_path / "dispatch", clock=lambda: now[0])
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], chunk=1, job="j1")
    run = hub.poll("slave-a", "STUDIO", ["voice-1"], loaded=False)["run"]
    hub.poll("slave-a", "STUDIO", ["voice-1"], run=run["id"], epoch=run["epoch"],
             progress=0, phase="loading", loaded=False)

    # 真实节奏：从机每 2 秒 poll 一次（续租但不产出）。这里每 10 秒续一次，
    # 保证租约始终活着——这正是「在加载模型」与「已卡死」的区别所在。
    for moment in (1010, 1020, 1030, 1040, 1050):
        now[0] = float(moment)
        hub.poll("slave-a", "STUDIO", ["voice-1"], run=run["id"], epoch=run["epoch"],
                 progress=0, phase="loading", loaded=False)
    hub.snapshot()
    notes = [event["text"] for event in hub.events]
    assert any("没有进度" in text and "加载模型" in text for text in notes), notes

    count = len(hub.events)
    now[0] = 1060.0
    hub.poll("slave-a", "STUDIO", ["voice-1"], run=run["id"], epoch=run["epoch"],
             progress=0, phase="loading", loaded=False)
    hub.snapshot()
    assert len(hub.events) == count, "同一条任务只提示一次，不要刷屏"


def test_progress_resets_the_stall_clock(tmp_path):
    now = [1000.0]
    hub = MasterHub(tmp_path / "dispatch", clock=lambda: now[0])
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}],
             chunk=2, job="j1")
    run = hub.poll("slave-a", "STUDIO", ["voice-1"], loaded=True)["run"]
    now[0] += 50
    hub.poll("slave-a", "STUDIO", ["voice-1"], run=run["id"], epoch=run["epoch"],
             progress=1, phase="generating", loaded=True)      # 有进度
    hub.snapshot()
    assert not any("没有进度" in event["text"] for event in hub.events)
