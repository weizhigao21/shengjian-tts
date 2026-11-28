"""自动分流（方案 A）：连接开着时，新提交的作品按从机音色推进池子。

双语工作流走 `POST /jobs` → 本地推理队列，从不经过派活池；池子的唯一入口
是「派发当前作品」按钮，而工作流的作品不在界面上。这里验的是接进提交路径
的那条分流：从机能做的片段进池子并暂停本地取活，做不了的留在本地。

不碰 GPU、不起真服务：分流只依赖 config / handoff.link / hub / store，用
真的 Store 加一个假 Manager 就够验。提交路径的接线由 TestClient 用例钉住。
"""
from __future__ import annotations

import hashlib
import time
import wave
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.auto import dispatch_submission, resume_dispatched
from voice_workbench.dispatch.hub import MasterHub
from voice_workbench.api import create_app
from voice_workbench.store import Store
from voice_workbench.workflow_audio import WorkflowAudio
from test_service import ControlledRunner
from test_generation_experience import clone_and_design_voice


class FakeConfig:
    def __init__(self, auto=True):
        self.auto = auto

    def dispatch_auto(self):
        return self.auto


class AutoManager:
    """分流只需要四样：config、handoff（link+hub）、store、wake。"""

    def __init__(self, root, auto=True, link="on"):
        self.root = root
        self.store = Store(root)
        self.workflow_audio = WorkflowAudio(self)
        self.config = FakeConfig(auto)
        self.handoff = SimpleNamespace(link=link, hub=MasterHub(root / "dispatch"))
        self.woken = 0
        self.wake = SimpleNamespace(set=lambda: setattr(self, "woken", self.woken + 1))

    def add_peer(self, slave, voices):
        self.handoff.hub.peers[slave] = {
            "id": slave, "name": slave.upper(), "online": True,
            "seen": time.time(), "voices": sorted(voices),
        }


@pytest.fixture
def manager(tmp_path):
    root = tmp_path / "data"
    (root / "audio").mkdir(parents=True)
    return AutoManager(root)


def make_job(manager, texts, fingerprint="fp-1", **kwargs):
    segments = [{"text": text} for text in texts]
    return manager.store.create("作品", {"id": "voice-1"}, fingerprint, segments, **kwargs)


def real_wav(path, seconds=0.12):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x01\x00" * int(16000 * seconds))
    return path


# -- 分流的四道门槛 -----------------------------------------------------------


def test_eligible_segments_go_to_the_pool_and_out_of_the_local_queue(manager):
    job_id = make_job(manager, ["一", "二", "三"])
    manager.add_peer("slave-a", {"voice-1"})

    dispatched = dispatch_submission(manager, manager.store.get(job_id))

    assert dispatched == 3
    assert manager.handoff.hub.snapshot()["total"] == 1, "3 条按 chunk=4 合成一个任务"
    for segment in manager.store.get(job_id)["segments"]:
        assert segment["queue_paused"] == 1
    assert manager.store.next(job_id) is None, "本地队列不能再碰这些片段"


def test_a_voice_the_slave_lacks_stays_local(manager):
    job_id = make_job(manager, ["一"])
    manager.add_peer("slave-a", {"voice-other"})

    assert dispatch_submission(manager, manager.store.get(job_id)) == 0
    assert manager.handoff.hub.snapshot()["total"] == 0
    assert manager.store.get(job_id)["segments"][0]["queue_paused"] == 0
    assert manager.store.next(job_id) is not None, "本地照常生成"


def test_without_auto_or_link_or_peers_nothing_is_dispatched(manager):
    job_id = make_job(manager, ["一"])
    manager.add_peer("slave-a", {"voice-1"})

    manager.config.auto = False
    assert dispatch_submission(manager, manager.store.get(job_id)) == 0
    manager.config.auto = True
    manager.handoff.link = "off"
    assert dispatch_submission(manager, manager.store.get(job_id)) == 0
    manager.handoff.link = "on"
    manager.handoff.hub.peers.clear()
    assert dispatch_submission(manager, manager.store.get(job_id)) == 0

    assert manager.handoff.hub.snapshot()["total"] == 0
    assert manager.store.next(job_id) is not None


def test_segments_with_their_own_voice_stay_local(manager):
    """多音色对白：带 prepared_voice 的段指纹与作品不同，派过去会被念错声音。"""
    job_id = make_job(manager, ["旁白", "对白", "旁白二"])
    manager.add_peer("slave-a", {"voice-1"})
    with manager.store.db:
        manager.store.db.execute("UPDATE segments SET fingerprint='fp-actor' WHERE idx=2")

    dispatched = dispatch_submission(manager, manager.store.get(job_id))

    assert dispatched == 2
    rows = {row["idx"]: row for row in manager.store.get(job_id)["segments"]}
    assert rows[1]["queue_paused"] == 1 and rows[3]["queue_paused"] == 1
    assert rows[2]["queue_paused"] == 0, "对白留在本地，用本来的声音"


def test_resubmitting_the_same_generation_does_not_double_plan(manager):
    job_id = make_job(manager, ["一", "二"])
    manager.add_peer("slave-a", {"voice-1"})
    job = manager.store.get(job_id)
    assert dispatch_submission(manager, job) == 2

    # 第二次提交同一批（内容相同）：池子认出已有任务，但片段仍在池子手里，
    # 本地仍然不许碰它们——这一步验的是「reused 也要暂停」。
    assert dispatch_submission(manager, manager.store.get(job_id)) == 0
    assert manager.handoff.hub.snapshot()["total"] == 1
    assert manager.store.next(job_id) is None


# -- 归还：清空池子把片段还给本地 ---------------------------------------------


def test_clearing_the_pool_hands_the_segments_back_to_the_local_queue(manager):
    job_id = make_job(manager, ["一", "二"])
    manager.add_peer("slave-a", {"voice-1"})
    dispatch_submission(manager, manager.store.get(job_id))
    assert manager.store.next(job_id) is None

    mapping = manager.handoff.hub.dispatched_items()
    assert mapping == {job_id: [1, 2]}
    manager.handoff.hub.clear()
    assert resume_dispatched(manager, mapping) == 2

    assert manager.store.next(job_id) is not None, "本地队列重新接手"
    for segment in manager.store.get(job_id)["segments"]:
        assert segment["queue_paused"] == 0


def test_dispatched_items_ignore_selftest_tasks(tmp_path):
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("自测", "voice-1", None, ["一"], chunk=1, job="")
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], chunk=1, job="job-1")
    assert hub.dispatched_items() == {"job-1": [1]}, "自测任务不挂在作品上，无可归还"


# -- 端到端：工作流作品的临时音频 ---------------------------------------------


def test_a_slave_result_lands_where_the_workflow_expects_it(manager, tmp_path):
    """record_only 作品：从机算完回填，文件名与路径必须和本地生成一字不差。

    工作流的完成判定是文件轮询——这条链路通了，工作流侧一行代码都不用改。
    """
    from voice_workbench.dispatch.adopter import ResultAdopter

    job_id = make_job(manager, ["第一段"], record_only=True)
    manager.add_peer("slave-a", {"voice-1"})
    job = manager.store.get(job_id)
    assert job["record_only"] == 1 and job["segments"][0]["audio_storage"] == "temporary"
    assert dispatch_submission(manager, job) == 1

    adopter = ResultAdopter(manager)
    hub = manager.handoff.hub
    hub.on_result = adopter.adopt
    task = hub.claim("slave-a", "STUDIO")
    source = real_wav(tmp_path / "from-slave.wav")
    data = source.read_bytes()
    answer = hub.accept_result("slave-a", task["id"], 1, data,
                               hashlib.sha256(data).hexdigest())

    assert answer["adopted"] is True
    row = manager.store.get(job_id)["segments"][0]
    inner = hashlib.sha256(("fp-1\n第一段").encode("utf-8")).hexdigest()
    expected = hashlib.sha256(f"{job_id}:1:{inner}".encode("ascii")).hexdigest() + ".wav"
    assert row["status"] == "done" and row["audio"] == expected
    assert (manager.workflow_audio.root / expected).read_bytes() == data, \
        "工作流音频目录里有它，/workflow/audio/{filename} 才取得到"


# -- 设置端点与提交路径的接线 --------------------------------------------------


def test_settings_dispatch_roundtrip(tmp_path):
    with TestClient(create_app(tmp_path, runner=ControlledRunner())) as client:
        got = client.get("/settings/dispatch").json()
        assert got["auto"] is False and got["master_worker"] is True, "本机工人默认开"
        answer = client.put("/settings/dispatch", json={"auto": True}).json()
        assert answer["auto"] is True and answer["master_worker"] is True
        client.put("/settings/dispatch", json={"master_worker": False})
        assert client.get("/settings/dispatch").json()["master_worker"] is False


def test_submit_path_wires_auto_dispatch(tmp_path):
    """真提交路径：auto + 连接开着时 POST /jobs 直接进池子，本地队列不动。

    暂停发生在提交的同一把锁里，所以 POST 返回时状态已经确定——这条用例
    没有任何等待与轮询，靠的是顺序而不是运气。
    """
    from voice_workbench.config import ConfigStore

    voice = clone_and_design_voice(tmp_path)
    root = tmp_path / "data"
    ConfigStore(root).save_voice(voice)
    app = create_app(root, runner=ControlledRunner())
    with TestClient(app) as client:
        manager = app.state.manager
        assert client.put("/settings/dispatch", json={"auto": True}).json()["auto"] is True
        manager.handoff.link = "on"
        manager.handoff.hub.peers["slave-a"] = {
            "id": "slave-a", "name": "STUDIO", "online": True,
            "seen": time.time(), "voices": [voice["id"]],
        }

        answer = client.post("/jobs", json={"voice_id": voice["id"],
                                            "segments": [{"text": "你好"}, {"text": "再见"}]})
        assert answer.status_code == 202, answer.text
        job_id = answer.json()["job_id"]

        snapshot = manager.handoff.hub.snapshot()
        assert snapshot["total"] == 1, "2 条进池子（chunk=4 合一个任务）"
        rows = manager.store.get(job_id)["segments"]
        assert all(row["queue_paused"] == 1 for row in rows)
        assert all(row["status"] == "queued" for row in rows), "本地队列没碰它们"

        # 关掉自动派发再提交：同样的作品只走本地，池子不再生长。
        client.put("/settings/dispatch", json={"auto": False})
        answer = client.post("/jobs", json={"voice_id": voice["id"], "segments": [{"text": "本地的"}]})
        assert answer.status_code == 202
        assert manager.handoff.hub.snapshot()["total"] == 1


# -- 执行端的临时任务不许再被分流（自我递归） ----------------------------------


def test_worker_jobs_are_never_dispatched_again(tmp_path):
    """本机工人/派活的临时计算任务走 `_submit` 时不许再被自动派发。

    再派一次会把它的分段暂停、推进池子——工人等在池子里等自己的活，
    自我递归，两台机器一起空转（0.18.8 真机复现）。
    """
    from voice_workbench.manager import Manager
    from test_service import ControlledRunner

    voice = clone_and_design_voice(tmp_path)
    manager = Manager(tmp_path / "data", runner=ControlledRunner())
    try:
        manager.config.save_voice(voice)
        manager.config.save_dispatch({"auto": True})
        manager.handoff.link = "on"
        manager.handoff.hub.peers["slave-a"] = {
            "id": "slave-a", "name": "STUDIO", "online": True,
            "seen": time.time(), "voices": [voice["id"]],
        }
        worker_job = manager.submit("[主电脑] 派来的", voice["id"], [{"text": "一"}, {"text": "二"}],
                                    inference_mode="batch", dispatch_hidden=True)
        assert manager.handoff.hub.snapshot()["total"] == 0, "工人的临时任务不该进池子"
        assert all(row["queue_paused"] == 0
                   for row in manager.store.get(worker_job)["segments"]), "它必须在本地跑"

        normal_job = manager.submit("用户自己的作品", voice["id"], [{"text": "三"}])
        assert manager.handoff.hub.snapshot()["total"] == 1, "普通作品照常分流"
        assert all(row["queue_paused"] == 1
                   for row in manager.store.get(normal_job)["segments"])
    finally:
        manager.close()


def test_cancelling_a_work_withdraws_its_pool_tasks(tmp_path):
    """取消作品要把池子里它还没开算的任务一起撤下，别让工人给废活打工。"""
    from voice_workbench.manager import Manager
    from test_service import ControlledRunner

    voice = clone_and_design_voice(tmp_path)
    manager = Manager(tmp_path / "data", runner=ControlledRunner())
    try:
        manager.config.save_voice(voice)
        manager.config.save_dispatch({"auto": True})
        manager.handoff.link = "on"
        manager.handoff.hub.peers["slave-a"] = {
            "id": "slave-a", "name": "STUDIO", "online": True,
            "seen": time.time(), "voices": [voice["id"]],
        }
        job = manager.submit("要取消的作品", voice["id"], [{"text": "一"}, {"text": "二"}])
        hub = manager.handoff.hub
        assert hub.snapshot()["counts"][p.QUEUED] == 1

        manager.cancel(job)
        assert hub.snapshot()["counts"][p.QUEUED] == 0, "排队任务已撤下"
        assert sum(1 for task in hub.tasks.values() if task["state"] == p.CANCELLED) == 1
    finally:
        manager.close()
