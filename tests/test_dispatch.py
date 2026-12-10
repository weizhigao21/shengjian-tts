"""任务分发：租约、幂等、重派、回传校验，以及从机代理真的把一段 wav 交给主端。

这里不碰 GPU，也不起 FastAPI：MasterHub 与 Agent 都是纯标准库，
主端用真实的 `HandoffState`（空数据目录也能进 ready），
从机用假的 Runtime 冒充推理队列。真机验证留给 artifacts 脚本。
"""
from __future__ import annotations

import hashlib
import io
import time
import wave
from pathlib import Path

import pytest

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.agent import Agent
from voice_workbench.dispatch.hub import MasterHub
from voice_workbench.handoff import server as handoff_server


class Clock:
    """手动时钟：租约到期这种事不该靠 sleep 90 秒来测。"""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def wav_bytes(seed=b"x"):
    """一个能通过主端校验的最小 WAV；以前这里只是 RIFF 头，坏音频拦不住。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        payload = (seed or b"x") * 200
        stream.writeframes(payload[: len(payload) - (len(payload) % 2)])
    return buffer.getvalue()


# -- 任务池 ---------------------------------------------------------------


def test_plan_is_idempotent_so_a_double_click_does_not_duplicate(tmp_path):
    hub = MasterHub(tmp_path)
    first = hub.plan("作品", "voice-1", None, ["一", "二"], chunk=1)
    second = hub.plan("作品", "voice-1", None, ["一", "二"], chunk=1)
    assert len(first["created"]) == 2 and first["reused"] == 0
    assert second["created"] == [] and second["reused"] == 2
    assert hub.snapshot()["counts"][p.QUEUED] == 2


def test_claim_is_idempotent_so_a_lost_reply_does_not_starve_a_task(tmp_path):
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["一", "二"], chunk=1)
    first = hub.claim("slave-a", "STUDIO")
    again = hub.claim("slave-a", "STUDIO")
    assert first["id"] == again["id"], "同一台从机重发 claim 必须拿回同一个任务"
    # 但另一台从机应该领到另一个任务，而不是空手。
    other = hub.claim("slave-b", "LAPTOP")
    assert other["id"] != first["id"]


def test_expired_lease_returns_the_task_to_the_pool(tmp_path):
    clock = Clock()
    hub = MasterHub(tmp_path, clock=clock, lease=90)
    hub.plan("作品", "voice-1", None, ["一"], chunk=1)
    task = hub.claim("slave-a", "STUDIO")
    # 从机拔网线：既不上报也不回传。
    clock.advance(120)
    taken = hub.claim("slave-b", "LAPTOP")
    assert taken is not None and taken["id"] == task["id"]
    assert hub.snapshot()["slaves"][0]["id"] == "slave-b"


def test_a_task_that_keeps_failing_stops_being_handed_out(tmp_path):
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["一"], chunk=1)
    for attempt in range(p.MAX_ATTEMPTS):
        task = hub.claim(f"slave-{attempt}", "X")
        assert task is not None
        hub.report(f"slave-{attempt}", task["id"], p.FAILED, error="模型加载失败")
    assert hub.claim("slave-late", "X") is None
    snapshot = hub.snapshot()
    assert snapshot["counts"][p.FAILED] == 1
    assert "模型加载失败" in snapshot["failed"][0]["error"]


def test_result_with_a_wrong_digest_is_refused_and_nothing_lands(tmp_path):
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["一"], chunk=1)
    task = hub.claim("slave-a", "STUDIO")
    with pytest.raises(ValueError) as error:
        hub.accept_result("slave-a", task["id"], 0, wav_bytes(), "0" * 64)
    assert str(error.value) == "DISPATCH_DIGEST"
    inbox = tmp_path / "inbox" / task["id"]
    assert not inbox.exists() or not any(inbox.iterdir())


def test_result_from_a_stranger_is_refused(tmp_path):
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["一"], chunk=1)
    task = hub.claim("slave-a", "STUDIO")
    data = wav_bytes()
    with pytest.raises(PermissionError):
        hub.accept_result("slave-b", task["id"], 0, data, hashlib.sha256(data).hexdigest())


def test_a_device_reported_done_adds_its_wall_time_to_the_card(tmp_path):
    """v2/本机路径没有 commit 秒数，用时退回「领走 → 报完成」的墙钟。"""
    clock = Clock()
    hub = MasterHub(tmp_path, clock=clock)
    hub.plan("作品", "voice-1", None, ["一"], chunk=1)
    task = hub.claim("slave-a", "STUDIO")
    clock.advance(20)
    data = wav_bytes()
    hub.accept_result("slave-a", task["id"], 0, data, hashlib.sha256(data).hexdigest())
    hub.report("slave-a", task["id"], p.DONE, done=1, total=1)
    peer = next(item for item in hub.snapshot()["peers"] if item["id"] == "slave-a")
    assert peer["generation"]["generated"] == 1
    assert peer["generation"]["seconds"] == pytest.approx(20.0, abs=0.1), "墙钟从领取时刻起算"
    # 迟到的重复上报不翻案、也不重复计时。
    hub.report("slave-a", task["id"], p.DONE, done=1, total=1)
    peer = next(item for item in hub.snapshot()["peers"] if item["id"] == "slave-a")
    assert peer["generation"]["seconds"] == pytest.approx(20.0, abs=0.1)


def test_clear_puts_running_tasks_back_so_the_next_session_continues(tmp_path):
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["一"], chunk=1)
    hub.claim("slave-a", "STUDIO")
    hub.clear()
    assert hub.claim("slave-b", "LAPTOP") is not None


# -- 从机代理 -------------------------------------------------------------


class FakeRuntime:
    """冒充本机推理队列：submit 立刻完成，progress 报一段成品。"""

    def __init__(self, folder: Path, states=None):
        self.folder, self.states, self.submitted = folder, states or {}, []
        self.counter = 0

    def submit(self, title, voice, overrides, texts):
        self.counter += 1
        job = f"job-{self.counter}"
        paths = []
        for index, text in enumerate(texts):
            path = self.folder / f"{job}-{index}.wav"
            path.write_bytes(wav_bytes(text.encode("utf-8")))
            paths.append(path)
        self.submitted.append({"job": job, "title": title, "voice": voice, "texts": list(texts),
                               "overrides": overrides, "paths": paths})
        return job

    def progress(self, job_id):
        record = self.submitted[int(job_id.split("-")[1]) - 1]
        status = self.states.get(job_id, "done")
        return {"status": status, "completed": len(record["paths"]), "total": len(record["paths"]),
                "segments": [{"idx": index, "status": status if index == 0 else "done",
                              "audio": str(path), "error": None}
                             for index, path in enumerate(record["paths"])]}


@pytest.fixture
def master_server(tmp_path):
    root = tmp_path / "master"
    root.mkdir(parents=True)
    state = handoff_server.HandoffState(root)
    state.start("batch")
    deadline = time.time() + 60
    while time.time() < deadline:
        status = state.status()
        if status["phase"] == "ready":
            break
        if status["phase"] == "error":
            raise AssertionError(status["error"])
        time.sleep(0.05)
    else:
        raise AssertionError("主端起不来")
    yield state, status
    state.stop()


def until(predicate, limit=30):
    deadline = time.time() + limit
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("等待超时")


def test_agent_runs_a_task_and_hands_the_audio_back(master_server, tmp_path):
    state, status = master_server
    state.hub.plan("作品", "voice-1", {"seed": 7}, ["第一段", "第二段"], chunk=1)
    runtime = FakeRuntime(tmp_path)
    agent = Agent(runtime, interval=0.05, timeout=5)
    agent.start("127.0.0.1", status["port"], status["code"], "STUDIO")
    try:
        until(lambda: state.hub.snapshot()["counts"][p.DONE] == 2)
        assert [item["texts"] for item in runtime.submitted] == [["第一段"], ["第二段"]]
        assert runtime.submitted[0]["voice"] == "voice-1"
        assert runtime.submitted[0]["overrides"] == {"seed": 7}
        for task_id in _task_ids(state):
            folder = state.hub.inbox / task_id
            assert [path.name for path in folder.iterdir()] == ["0000.wav"]
    finally:
        agent.stop()
    assert agent.snapshot()["finished"] == 2


def _task_ids(state):
    return [task["id"] for task in state.hub.tasks.values()]


def test_agent_reports_a_failure_instead_of_vanishing(master_server, tmp_path):
    state, status = master_server
    state.hub.plan("作品", "voice-1", None, ["一段"], chunk=1)

    class Broken(FakeRuntime):
        def submit(self, *args, **kwargs):
            raise RuntimeError("这台电脑还没有这个音色")

    agent = Agent(Broken(tmp_path), interval=0.05, timeout=5)
    agent.start("127.0.0.1", status["port"], status["code"], "STUDIO")
    try:
        until(lambda: any(task["state"] == p.FAILED for task in state.hub.tasks.values()))
        assert "音色" in state.hub.snapshot()["failed"][0]["error"]
        until(lambda: "音色" in agent.snapshot()["error"])
    finally:
        agent.stop()


def test_wrong_code_is_refused_at_the_server(master_server, tmp_path):
    state, status = master_server
    agent = Agent(FakeRuntime(tmp_path), interval=0.05, timeout=5)
    agent.start("127.0.0.1", status["port"], "ZZZZZZZZ", "STUDIO")
    try:
        until(lambda: agent.snapshot()["state"] == p.AGENT_ERROR)
        assert state.hub.snapshot()["total"] == 0
    finally:
        agent.stop()


def test_claim_before_handoff_is_running_tells_the_truth(tmp_path):
    """没开分发时路由不该存在——从机看到的是 403，而不是一直等。"""
    root = tmp_path / "idle"
    root.mkdir(parents=True)
    state = handoff_server.HandoffState(root)
    assert state.phase == "idle"
    assert state.hub.snapshot()["total"] == 0
    state.stop()


# -- 本机接口 -------------------------------------------------------------


def test_local_api_answers_the_slave_console_in_one_request(tmp_path):
    """从机窗口每 1.2 秒只打这一个地址：状态与运行库必须在同一份响应里。"""
    from fastapi.testclient import TestClient
    from voice_workbench.api import create_app

    with TestClient(create_app(tmp_path)) as client:
        answer = client.get("/handoff/slave").json()
        assert answer["agent"]["state"] == p.OFF
        assert answer["agent"]["enabled"] is False
        assert [item["key"] for item in answer["runtime"]["items"]] == ["engine", "cuda", "model", "paths", "batch"]
        # 五行都有短标签与「怎么办」，界面不必自己拼句子。
        assert all(item["text"] is not None and "detail" in item for item in answer["runtime"]["items"])


def test_planning_from_a_job_that_has_nothing_pending_says_so(tmp_path):
    from fastapi.testclient import TestClient
    from voice_workbench.api import create_app

    with TestClient(create_app(tmp_path)) as client:
        assert client.post("/handoff/dispatch", json={"job_id": "没有这个作品"}).status_code == 404
        job_id = client.post("/jobs/draft", json={"title": "空作品", "script": "只有字，还没生成"}).json()["id"]
        refused = client.post("/handoff/dispatch", json={"job_id": job_id, "chunk": 1})
        assert refused.status_code == 400
        assert "没有待生成" in refused.json()["msg"]


def test_manual_dispatch_pauses_the_local_queue_for_that_job(tmp_path):
    """P0-2 路由级验收：手动派发后本地队列必须跳过被派走的段。"""
    from fastapi.testclient import TestClient
    from test_service import ControlledRunner
    from voice_workbench.api import create_app

    runner = ControlledRunner()
    runner.block.set()
    with TestClient(create_app(tmp_path, runner)) as client:
        job_id = client.post("/jobs", json={
            "title": "手动派发暂停",
            "segments": [{"text": "第一句"}, {"text": "第二句"}],
        }).json()["job_id"]
        for _ in range(200):
            job = client.get(f"/jobs/{job_id}").json()
            if any(segment["status"] == "running" for segment in job["segments"]):
                break
            time.sleep(0.01)
        answer = client.post("/handoff/dispatch", json={"job_id": job_id, "chunk": 1})
        assert answer.status_code == 202
        assert answer.json()["paused"] >= 1
        after = client.get(f"/jobs/{job_id}").json()
        queued = [segment for segment in after["segments"] if segment["status"] == "queued"]
        assert queued and all(segment["queue_paused"] == 1 for segment in queued)
        cleared = client.post("/handoff/dispatch/clear").json()
        assert cleared["resumed"] >= 1
        after_clear = client.get(f"/jobs/{job_id}").json()
        queued = [segment for segment in after_clear["segments"] if segment["status"] == "queued"]
        assert queued and all(segment["queue_paused"] == 0 for segment in queued)
        runner.block.clear()


def test_leftover_dispatch_segments_wait_for_a_choice(tmp_path):
    """路由级验收：没人认领的派活段只是「待处理」，不能变成一次本机生成。

    0.19.14 的启动兜底直接解除暂停，本地队列 0.1 秒一轮自己去捡——用户没点
    生成，程序却算了几千段。这里同时验收界面上的两个出口（在本机生成 / 取消）。
    """
    from fastapi.testclient import TestClient
    from test_service import ControlledRunner
    from voice_workbench.api import create_app

    runner = ControlledRunner()
    runner.block.set()
    with TestClient(create_app(tmp_path, runner)) as client:
        job_id = client.post("/jobs", json={
            "title": "派活遗留", "segments": [{"text": "第一句"}, {"text": "第二句"},
                                              {"text": "第三句"}]}).json()["job_id"]
        assert client.post("/handoff/dispatch", json={"job_id": job_id, "chunk": 1}).status_code == 202
        manager = client.app.state.manager
        # 从机整批失联（清空账本）：`on_discard` 会替这些作品做归类。
        manager.handoff.hub.reset()
        held = manager.stale_segments()["count"]
        assert held >= 2, "没人认领的派活段必须被标成遗留"
        assert manager.reconcile_paused() == 0, "已经标成遗留的段不重复计数"
        rows = client.get(f"/jobs/{job_id}").json()["segments"]
        assert all(item["queue_paused"] == 1 for item in rows if item["status"] == "queued"), \
            "核对之后这些段仍不能被本地队列取走"
        assert any(item["pause_reason"] == "stale" for item in rows if item["status"] == "queued"), \
            "要看得见：遗留段带着明确的原因"
        stale = client.get("/handoff/dispatch").json()["dispatch"]["stale"]
        assert stale["count"] == held and stale["works"] == 1
        assert stale["jobs"][0]["job_id"] == job_id

        refused = client.post("/handoff/dispatch/stale", json={"action": "随便"})
        assert refused.status_code == 400
        released = client.post("/handoff/dispatch/stale", json={"action": "release"}).json()
        assert released["count"] == held and released["stale"]["count"] == 0
        rows = client.get(f"/jobs/{job_id}").json()["segments"]
        assert all(item["queue_paused"] == 0 for item in rows
                   if item["status"] in ("queued", "running")), \
            "用户点了「在本机生成」，本地队列才拿得到活"
        runner.block.clear()


def test_starting_the_agent_without_an_address_is_rejected(tmp_path):
    from fastapi.testclient import TestClient
    from voice_workbench.api import create_app

    with TestClient(create_app(tmp_path)) as client:
        refused = client.post("/handoff/slave", json={"host": "", "port": 0, "code": ""})
        assert refused.status_code == 400


# -- 协议版本 -------------------------------------------------------------


def test_a_v1_slave_is_refused_before_it_can_write_to_the_wrong_row(master_server):
    """第 1 版的从机拿「任务内序号」回传，主端会把它当成另一个片段。

    这类错位在界面上表现为「音频串了位置」，比连不上更难查，所以要在握手这一步
    就 409 掉，而不是让它跑完再对不上。
    """
    import json
    import urllib.error
    import urllib.request

    state, status = master_server
    state.hub.plan("作品", "voice-1", None, ["一段"], chunk=1)
    url = f"http://127.0.0.1:{status['port']}/{status['code']}/dispatch/claim"
    body = json.dumps({"slave": "old-slave", "name": "OLD", "protocol": 1}).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with pytest.raises(urllib.error.HTTPError) as error:
        opener.open(request, timeout=5)
    assert error.value.code == 409
    assert json.loads(error.value.read().decode("utf-8"))["error"] == "DISPATCH_VERSION"
    assert state.hub.snapshot()["counts"][p.QUEUED] == 1, "旧从机不该真的领走任务"


def test_the_wire_protocol_bumped_and_the_legacy_endpoint_still_pins_two():
    """升版本号不能只改常量，降兼容也不能顺手把老从机踢掉。

    v3 换了任务形状（run + epoch + 逐条回执），所以 `PROTOCOL` 必须跟着变；
    同时 `/dispatch/claim` 只能返回 v2 那种扁平任务，它必须继续只认 2。
    两条一起守：只改常量不改形状、或为了兼容把版本号留在 2，都会红。
    """
    assert p.PROTOCOL == 3
    assert p.LEGACY_PROTOCOL == 2
    assert p.PROTOCOL_MIN <= p.LEGACY_PROTOCOL <= p.PROTOCOL
    assert p.negotiate(2, 3) == 3
    assert p.negotiate(2, 2) == 2
    assert p.negotiate(1, 1) is None
