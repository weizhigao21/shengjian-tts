"""本机工人：主电脑以 master-local 身份从池子认领任务，与从机并行消化。

认领原子性、闸门、回填走的是与从机完全相同的账本/回填路径——这里的用例
用真 Store + 真回填器 + 一个同步完成生成的桩管理器（真实 store.next/finish
写入真 wav），不碰线程：`_tick` 可以同步调用是刻意设计。
"""
from __future__ import annotations

import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.adopter import ResultAdopter
from voice_workbench.dispatch.hub import MasterHub
from voice_workbench.dispatch.local_worker import LocalWorker
from voice_workbench.store import Store
from voice_workbench.workflow_audio import WorkflowAudio


class FakeConfig:
    def __init__(self, master_worker=True):
        self.master_worker = master_worker

    def dispatch_settings(self):
        return {"master_worker": self.master_worker}

    def voices(self):
        return [{"id": "voice-1"}, {"id": "voice-2"}]


class StubManager:
    """本机工人需要的全部：config、handoff、store、队列状态、同步的 submit。"""

    def __init__(self, root, master_worker=True, link="on"):
        self.root = Path(root)
        self.store = Store(root)
        self.workflow_audio = WorkflowAudio(self)
        self.config = FakeConfig(master_worker)
        self.handoff = SimpleNamespace(link=link, hub=MasterHub(root / "dispatch"))
        self.active = {}
        self.editing_busy = False
        self.stopping = None
        self.slow_until_call = 0        # >0 时 progress 先报 running 再报 done

    # 与真 Manager 相同的提交面：建 job → 逐段 next/finish（写真 wav）。
    def submit(self, title, voice, segments, overrides=None, **kwargs):
        voice_id = voice.get("id") if isinstance(voice, dict) else str(voice)
        job = self.store.create(title, {"id": voice_id}, "fp-" + voice_id, segments)
        for _ in segments:
            _, claimed = self.store.next(job)
            name = f"{job[:8]}-{claimed['idx']}.wav"
            make_wav(self.root / "audio" / name, label=str(claimed['idx']).encode())
            self.store.finish(job, claimed["idx"], audio=name, duration=0.2,
                              generation_seconds=7.6, inference={"backend": "qwen3_batch"})
        return job

    def cancel(self, job_id):
        self.store.cancel(job_id)


def make_wav(path: Path, label: bytes = b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(label * 1600)


@pytest.fixture
def manager(tmp_path):
    man = StubManager(tmp_path / "data")
    man.result_adopter = ResultAdopter(man)
    man.handoff.hub.on_result = man.result_adopter.adopt
    return man


def worker(manager, **kwargs):
    kwargs.setdefault("autostart", False)
    return LocalWorker(manager, **kwargs)


def test_local_worker_claims_and_fills_the_original_job(manager):
    """认领 → 本机生成 → 回填进原作品：主电脑的 GPU 不再闲置。"""
    job = manager.store.create("作品", {"id": "voice-1"}, "fp-voice-1",
                               [{"text": "一"}, {"text": "二"}])
    hub = manager.handoff.hub
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}],
             chunk=2, job=job)

    w = worker(manager)
    assert w._tick() is True

    assert hub.snapshot()["counts"][p.DONE] == 1
    for segment in manager.store.get(job)["segments"]:
        assert segment["status"] == "done" and segment["audio"]
        assert (manager.root / "audio" / segment["audio"]).is_file()
    assert w.finished == 1 and w.current == ""


def test_gates_keep_the_worker_idle(manager):
    """三个闸门：开关关、连接断、本机队列忙——都不认领。"""
    hub = manager.handoff.hub
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], chunk=1, job="job-1")

    off = worker(manager, autostart=False)
    off.manager.config.master_worker = False
    assert off._tick() is False
    off.manager.config.master_worker = True

    off.manager.handoff.link = "off"
    assert off._tick() is False
    off.manager.handoff.link = "on"

    off.manager.active = {0: {"job_id": "user-job"}}
    assert off._tick() is False, "用户在本机生成时工人让路"

    assert hub.snapshot()["counts"][p.QUEUED] == 1, "三道闸门期间池子分毫未动"


def test_worker_and_slave_never_claim_the_same_task(manager):
    """认领是账本原子操作：从机与本机工人各领各的，零重复。"""
    hub = manager.handoff.hub
    hub.plan("作品", "voice-1", None,
             [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}], chunk=1, job="job-1")

    slave_task = hub.claim("slave-a", "从机", ["voice-1"])
    w = worker(manager)
    assert w._tick() is True
    counts = hub.snapshot()["counts"]
    assert counts[p.DONE] == 1, "本机工人完成了自己领到的那一单"
    assert counts[p.RUNNING] + counts[p.QUEUED] == 1, "从机领走的那一单还完好"
    # 从机认领的那条没有被本机工人碰过：归属仍是 slave-a。
    assert hub.tasks[slave_task["id"]]["slave"] == "slave-a"


def test_worker_skips_voices_it_does_not_have(manager):
    """本机没有的音色不认领（那些段本来就归本地队列/有那个音色的工人）。"""
    hub = manager.handoff.hub
    hub.plan("作品", "voice-9", None, [{"idx": 1, "text": "一"}], chunk=1, job="job-1")

    w = worker(manager)
    assert w._tick() is False, "本机没有 voice-9，不该抢这单"
    assert hub.snapshot()["counts"][p.QUEUED] == 1


def test_partial_local_failure_still_returns_the_good_segments(manager):
    """一条坏文本不该让同批已经算好的音频白跑。"""
    hub = manager.handoff.hub
    job = manager.store.create("作品", {"id": "voice-1"}, "fp-voice-1",
                               [{"text": "一"}, {"text": "二"}])
    hub.plan("作品", "voice-1", None,
             [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}], chunk=2, job=job)
    ident = hub.task_list(job=job)[0]["id"]

    def submit(title, voice, segments, overrides=None, **kwargs):
        local = manager.store.create(title, {"id": "voice-1"}, "fp-voice-1", segments)
        _, first = manager.store.next(local)
        make_wav(manager.root / "audio" / f"{local[:8]}-{first['idx']}.wav")
        manager.store.finish(local, first["idx"],
                             audio=f"{local[:8]}-{first['idx']}.wav")
        _, second = manager.store.next(local)
        manager.store.finish(local, second["idx"], error="模型失败")
        return local

    manager.submit = submit
    w = worker(manager)
    assert w._tick() is True

    task = hub.tasks[ident]
    assert len(task["received"]) == 1, "好的那段要交回主端账本"
    assert task["state"] == p.QUEUED, "缺的那段回池子重排，不是整单判死"
    assert manager.store.get(job)["segments"][0]["status"] == "done"


def test_the_local_worker_stops_when_the_master_takes_the_task_back(manager):
    """主端撤下这一单后，本机必须立刻停手——以前它不看指令，会把整批算完。

    算完也交不回去（账本已经不认这单），音频白烧一遍显存；紧接着同一段被
    重新派发、又算一遍，用户看到的就是「算完就丢、丢了再算」。
    """
    hub = manager.handoff.hub
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}],
             chunk=2, job="job-1")
    task = hub.claim("master-local", "本机", ["voice-1"])

    running = []

    def submit(title, voice, segments, overrides=None, **kwargs):
        # 一单永远算不完：模拟「正在跑的时候主端把它撤了」。
        local = manager.store.create(title, {"id": "voice-1"}, "fp-voice-1", segments)
        running.append(local)
        return local

    manager.submit = submit
    hub.cancel_task(task["id"])

    w = worker(manager)
    w._run_task(hub, task)

    assert w.current == "", "撤单之后不能还挂着这一单"
    assert w.finished == 0 and w.failed == 0, "被撤下的任务既不算完成也不算失败"
    assert hub.tasks[task["id"]]["state"] == p.CANCELLED
    assert manager.store.get(running[0])["status"] == "cancelled", "本机引擎必须真的停下"


def test_a_report_for_a_task_the_ledger_no_longer_knows_does_not_raise(manager):
    """账本换了会话/撤了任务，上报抛 PermissionError；不能让整轮直接炸掉。"""
    w = worker(manager)
    hub = manager.handoff.hub
    w._report(hub, "task-that-vanished", p.DONE, 0, 0)
    assert hub.snapshot()["counts"][p.DONE] == 0


def test_lease_is_renewed_while_the_local_job_runs(manager, tmp_path):
    """生成本来就可能超过 90 秒租约（冷加载）：续租必须跟得上。

    桩管理器的 progress 先报 running 再报 done；注入的时钟每跳一次 +10 秒，
    验证 RUNNING 上报把租约往前推了。
    """
    now = [1000.0]
    man = StubManager(tmp_path / "data2")
    man.result_adopter = ResultAdopter(man)
    man.handoff.hub.on_result = man.result_adopter.adopt

    hub = man.handoff.hub
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], chunk=1, job="job-1")

    def clock():
        now[0] += 10.0
        return now[0]

    w = LocalWorker(man, clock=clock, autostart=False)
    task = hub.claim("master-local", "本机", ["voice-1"])
    initial_lease = hub.tasks[task["id"]]["lease_until"]
    w._run_task(hub, task)
    fresh = hub.tasks[task["id"]]
    assert fresh["state"] == p.DONE
    assert fresh["lease_until"] > initial_lease, "生成期间的 RUNNING 上报必须续租"
