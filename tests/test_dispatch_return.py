"""回填：从机交回的音频要落成「和本地生成一模一样的那一段」。

这里不碰 GPU、不起服务：`ResultAdopter` 只依赖 store / workflow_audio / root，
所以用真的 Store 加一个假 Manager 就够验。真机链路留给 artifacts 脚本。

三条准入规则各有对应测试：本机正在跑、已经有音频、任务不挂在作品上。
它们都是「静默覆盖」这种最难查的故障的挡板。
"""
from __future__ import annotations

import hashlib
import wave

import pytest

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.adopter import ResultAdopter
from voice_workbench.dispatch.hub import MasterHub
from voice_workbench.store import Store
from voice_workbench.workflow_audio import WorkflowAudio


class FakeManager:
    """回填只需要三样东西：根目录、作品库、工作流音频目录。"""

    def __init__(self, root):
        self.root = root
        self.store = Store(root)
        self.workflow_audio = WorkflowAudio(self)


def real_wav(path, seconds=0.12):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x01\x00" * int(16000 * seconds))
    return path


@pytest.fixture
def manager(tmp_path):
    root = tmp_path / "data"
    (root / "audio").mkdir(parents=True)
    return FakeManager(root)


def make_job(manager, texts, fingerprint="fp-1"):
    segments = [{"text": text} for text in texts]
    return manager.store.create("作品", {"id": "voice-1"}, fingerprint, segments)


def only_segment(manager, job_id):
    return manager.store.get(job_id)["segments"][0]


def test_returned_audio_lands_as_that_segments_own_file(manager, tmp_path):
    job_id = make_job(manager, ["第一段"])
    segment = only_segment(manager, job_id)
    adopter = ResultAdopter(manager)
    hub = MasterHub(tmp_path / "dispatch", on_result=adopter.adopt)
    hub.plan("作品", "voice-1", None, [{"idx": segment["idx"], "text": segment["text"]}], job=job_id)
    task = hub.claim("slave-a", "STUDIO")

    source = real_wav(tmp_path / "from-slave.wav")
    data = source.read_bytes()
    answer = hub.accept_result("slave-a", task["id"], segment["idx"], data,
                               hashlib.sha256(data).hexdigest())

    assert answer["adopted"] is True
    row = only_segment(manager, job_id)
    assert row["status"] == "done"
    # 文件名必须照本地生成的规矩来：sha256(fingerprint + "\n" + text)
    expected = hashlib.sha256(("fp-1\n第一段").encode("utf-8")).hexdigest() + ".wav"
    assert row["audio"] == expected
    assert (manager.root / "audio" / expected).read_bytes() == data
    assert row["duration"] and row["duration"] > 0
    # 顺手进缓存：之后本机重算这一段不必再算一遍。
    assert manager.store.cache_get(expected[:-4]) is not None
    assert hub.snapshot()["returned"] == {"adopted": 1, "skipped": 0}


def test_a_second_result_never_overwrites_the_first(manager, tmp_path):
    job_id = make_job(manager, ["第一段"])
    segment = only_segment(manager, job_id)
    adopter = ResultAdopter(manager)
    hub = MasterHub(tmp_path / "dispatch", on_result=adopter.adopt)
    hub.plan("作品", "voice-1", None, [{"idx": segment["idx"], "text": segment["text"]}], job=job_id)
    task = hub.claim("slave-a", "STUDIO")

    first = real_wav(tmp_path / "first.wav").read_bytes()
    hub.accept_result("slave-a", task["id"], segment["idx"], first, hashlib.sha256(first).hexdigest())
    second = real_wav(tmp_path / "second.wav", seconds=0.4).read_bytes()
    answer = hub.accept_result("slave-a", task["id"], segment["idx"], second,
                               hashlib.sha256(second).hexdigest())

    assert answer["adopted"] is False
    assert "已经有音频" in answer["reason"]
    row = only_segment(manager, job_id)
    assert (manager.root / "audio" / row["audio"]).read_bytes() == first


def test_a_segment_running_locally_keeps_the_local_result(manager, tmp_path):
    job_id = make_job(manager, ["第一段"])
    segment = only_segment(manager, job_id)
    with manager.store.db:
        manager.store.db.execute("UPDATE segments SET status='running' WHERE job_id=? AND idx=?",
                                 (job_id, segment["idx"]))
    adopter = ResultAdopter(manager)
    hub = MasterHub(tmp_path / "dispatch", on_result=adopter.adopt)
    hub.plan("作品", "voice-1", None, [{"idx": segment["idx"], "text": segment["text"]}], job=job_id)
    task = hub.claim("slave-a", "STUDIO")

    data = real_wav(tmp_path / "late.wav").read_bytes()
    answer = hub.accept_result("slave-a", task["id"], segment["idx"], data,
                               hashlib.sha256(data).hexdigest())

    assert answer["adopted"] is False
    assert "本机正在生成" in answer["reason"]
    assert only_segment(manager, job_id)["status"] == "running"
    assert not list((manager.root / "audio").glob("*.wav"))


def test_a_task_without_a_work_lands_in_the_inbox_only(manager, tmp_path):
    """自测没有作品：收下就好，不该因为找不到作品而报错。"""
    adopter = ResultAdopter(manager)
    hub = MasterHub(tmp_path / "dispatch", on_result=adopter.adopt)
    hub.plan("[自测] 一条", "voice-1", None, ["随便一句"], chunk=1)
    task = hub.claim("selftest", "自测")

    data = real_wav(tmp_path / "selftest.wav").read_bytes()
    answer = hub.accept_result("selftest", task["id"], 0, data, hashlib.sha256(data).hexdigest())

    assert answer["ok"] is True and answer["adopted"] is False
    assert "不挂在作品上" in answer["reason"]
    assert (hub.inbox / task["id"] / "0000.wav").read_bytes() == data


def test_the_same_sentence_in_two_works_gets_two_tasks(manager, tmp_path):
    """同一句话出现在两个作品里时，任务不能合并——否则音频只回填进其中一个。"""
    hub = MasterHub(tmp_path / "dispatch")
    one = hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "同一句"}], job="job-a")
    two = hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "同一句"}], job="job-b")
    assert len(one["created"]) == 1 and len(two["created"]) == 1
    assert one["created"] != two["created"]


def test_a_wrong_index_is_refused_so_audio_cannot_land_on_the_wrong_row(manager, tmp_path):
    job_id = make_job(manager, ["第一段", "第二段"])
    adopter = ResultAdopter(manager)
    hub = MasterHub(tmp_path / "dispatch", on_result=adopter.adopt)
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "第一段"}], job=job_id)
    task = hub.claim("slave-a", "STUDIO")

    data = real_wav(tmp_path / "x.wav").read_bytes()
    with pytest.raises(ValueError) as error:
        hub.accept_result("slave-a", task["id"], 2, data, hashlib.sha256(data).hexdigest())
    assert str(error.value) == "DISPATCH_BAD_REQUEST"


def test_a_replayed_return_does_not_undo_an_adoption(manager, tmp_path):
    """重启后同一份音频被再走一遍回填：不能把「已装回」改写成「未采用」。

    真实账本里 301 个完成任务有 176 个「既采纳又跳过」：第二次回填把回执和
    计数改了回去，界面于是显示一半装上、一半丢掉。
    """
    job_id = make_job(manager, ["第一段"])
    segment = only_segment(manager, job_id)
    adopter = ResultAdopter(manager)
    hub = MasterHub(tmp_path / "dispatch", on_result=adopter.adopt)
    hub.plan("作品", "voice-1", None, [{"idx": segment["idx"], "text": segment["text"]}], job=job_id)
    task = hub.claim("slave-a", "STUDIO")

    data = real_wav(tmp_path / "first.wav").read_bytes()
    hub.accept_result("slave-a", task["id"], segment["idx"], data,
                      hashlib.sha256(data).hexdigest())
    landed = hub.inbox / task["id"] / f"{int(segment['idx']):04d}.wav"

    again = hub._return(dict(hub.tasks[task["id"]]), segment["idx"], landed)

    assert again["adopted"] is True and again.get("duplicate") is True
    assert hub.snapshot()["returned"] == {"adopted": 1, "skipped": 0}, "计数不能被重放翻倍/翻面"
    assert only_segment(manager, job_id)["audio"] == hashlib.sha256(
        ("fp-1\n第一段").encode("utf-8")).hexdigest() + ".wav"
    assert (manager.root / "audio" / only_segment(manager, job_id)["audio"]).read_bytes() == data


def test_a_voided_receipt_gives_the_segment_back_to_the_local_queue(manager, tmp_path):
    """任务被撤下后迟到的音频装不回去，但那段不能永远卡在「派活暂停」。"""
    job_id = make_job(manager, ["第一段", "第二段"])
    segment = only_segment(manager, job_id)
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None, [{"idx": segment["idx"], "text": segment["text"]}], job=job_id)
    task = hub.claim("slave-a", "STUDIO")
    hub.cancel_task(task["id"])
    released = []
    hub.on_release = lambda job, idxs: released.append((job, list(idxs))) or len(idxs)

    hub._release_item(dict(hub.tasks[task["id"]]), segment["idx"], "任务已取消")

    assert released == [(job_id, [segment["idx"]])]


def test_a_segment_still_covered_by_another_task_stays_put(manager, tmp_path):
    """同一段已经被新任务接住时不许放开：否则本地和从机会同时算它。"""
    job_id = make_job(manager, ["第一段"])
    segment = only_segment(manager, job_id)
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None, [{"idx": segment["idx"], "text": segment["text"]}], job=job_id)
    first = hub.claim("slave-a", "STUDIO")
    hub.cancel_task(first["id"])
    hub.plan("作品", "voice-1", None, [{"idx": segment["idx"], "text": segment["text"]}], job=job_id)
    released = []
    hub.on_release = lambda job, idxs: released.append((job, list(idxs))) or len(idxs)

    hub._release_item(dict(hub.tasks[first["id"]]), segment["idx"], "任务已取消")

    assert released == [], "还有别的任务占着这一段，不能提前放开"


def test_a_returned_wav_lands_in_the_work_through_the_real_http_path(tmp_path):
    """走一遍真实的 HTTP 回传：路径里的 idx 是字符串，转换成 int 再匹配片段。

    这条链路是 hub 之外的一层，最容易出的错是「参数没转成数字」或「拿它当列表下标」。
    """
    import json
    import time
    import urllib.request

    from voice_workbench.handoff import server as handoff_server

    root = tmp_path / "data"
    (root / "audio").mkdir(parents=True)
    manager = FakeManager(root)
    job_id = make_job(manager, ["第一段"])
    segment = manager.store.get(job_id)["segments"][0]

    master_root = tmp_path / "master"
    master_root.mkdir()
    state = handoff_server.HandoffState(master_root)
    state.hub.on_result = ResultAdopter(manager).adopt
    state.start("batch")
    deadline = time.time() + 60
    while time.time() < deadline and state.status()["phase"] != "ready":
        time.sleep(0.05)
    assert state.status()["phase"] == "ready", state.status().get("error")
    try:
        state.hub.plan("作品", "voice-1", None,
                       [{"idx": segment["idx"], "text": segment["text"]}], job=job_id)
        task = state.hub.claim("slave-http", "HTTP")
        port = state.status()["port"]
        code = state.status()["code"]
        data = real_wav(tmp_path / "over-http.wav").read_bytes()
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/{code}/dispatch/result/{task['id']}/{segment['idx']}",
            data=data, method="POST",
            headers={p.DIGEST_HEADER: hashlib.sha256(data).hexdigest(),
                     p.SLAVE_HEADER: "slave-http"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=10) as response:
            answer = json.loads(response.read().decode("utf-8"))
    finally:
        state.stop()

    assert answer["adopted"] is True
    row = only_segment(manager, job_id)
    assert row["status"] == "done" and row["audio"]
    assert (manager.root / "audio" / row["audio"]).read_bytes() == data
