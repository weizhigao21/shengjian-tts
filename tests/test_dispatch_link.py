"""连接与资产解耦：从机能不能接活，与主端有没有先传完几 GB 是两件事。

以前两者共用一个 `phase`：主端没点「开始交接」→ 服务没起 → 从机 claim 被
503 挡下 → 界面写「主电脑还没有开始分发」。真实的处境是：从机可能早就有
同一套音色（离线拷过、或者上一轮传过），它只差一个「连上来」的机会。

这里钉四件事：

1. 只开连接（`link_up`）就能派活，资产还是 `idle`；
2. 整理资产不能脱离连接（清单是给某台从机看的）；
3. 码错了要给带错误码的 JSON，而不是一段纯文本 403；
4. 从机报了自己有哪些音色时，主端不把做不到的活派给它——否则那一段会
   白烧三次尝试机会，然后被标成 failed。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import pytest

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.hub import MasterHub
from voice_workbench.handoff import server as handoff_server


def _post(url, payload, timeout=5):
    request = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    # 系统代理会把 192.168.x.x 送到代理那边去，这里必须直连。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def _get(url, timeout=5):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _wait(predicate, limit=30.0, message="等待超时"):
    deadline = time.time() + limit
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(message)


@pytest.fixture()
def linked(tmp_path):
    state = handoff_server.HandoffState(tmp_path)
    status = state.link_up(0)
    yield state, status
    state.stop()


# -- 只开连接 ---------------------------------------------------------------

def test_a_link_alone_can_hand_out_work(linked):
    """资产一次都没整理过，从机照样能领到活。"""
    state, status = linked
    assert status["link"] == "on"
    assert status["phase"] == "idle", "只开连接不该顺带整理清单"
    assert status["files"] == 0
    # 地址与配对码必须当场就有：没有它，人没法把地址带到另一台电脑上。
    assert status["address"] and status["url"] and status["code"]

    state.hub.plan("作品", "voice-1", None, [{"idx": 3, "text": "第一段"}], job="job-1")
    code = status["code"]
    answer, body = _post(f"http://127.0.0.1:{status['port']}/{code}/dispatch/claim",
                         {"slave": "slave-a", "name": "STUDIO", "protocol": p.LEGACY_PROTOCOL,
                          "voices": ["voice-1"]})
    assert answer == 200, body
    assert body["task"]["items"][0]["idx"] == 3
    assert body["task"]["voice"] == "voice-1"


def test_the_task_pool_is_readable_without_any_assets(linked):
    """任务池状态属于派活那一半，不该被资产门控挡住。

    这条挡的是一个真实误判：只开连接的机器上，`/dispatch/status` 落在资产
    门控之后，返回的是 403 纯文本「配对码不正确」——码明明是对的，人却会去
    核对配对码，或者以为连接断了。
    """
    state, status = linked
    state.hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "第一段"}], job="job-1")
    answer, body = _get(f"http://127.0.0.1:{status['port']}/{status['code']}/dispatch/status")
    assert answer == 200, body
    payload = json.loads(body)
    assert payload["protocol"] == p.PROTOCOL
    assert payload["total"] == 1


def test_asking_for_files_without_assets_blames_the_assets_not_the_code(linked):
    """没有清单时说「没有清单」，不要让人去核对配对码。"""
    state, status = linked
    answer, body = _get(f"http://127.0.0.1:{status['port']}/{status['code']}/manifest.json")
    assert answer == 403
    assert "清单" in body, body
    assert "配对码不正确" not in body, body


def test_a_wrong_code_is_answered_with_a_code_not_plain_text(linked):
    """403 也要是 JSON：从机要能区分「码错了」与「连不上」。"""
    state, status = linked
    answer, body = _post(f"http://127.0.0.1:{status['port']}/WRONGCODE/dispatch/claim",
                         {"slave": "slave-a", "protocol": p.PROTOCOL})
    assert answer == 403
    assert body["error"] == "DISPATCH_BAD_CODE"
    assert body["message"]


def test_assets_cannot_be_prepared_without_a_link(tmp_path):
    """清单是给某台从机看的：没有连接就没有接收者。"""
    state = handoff_server.HandoffState(tmp_path)
    try:
        with pytest.raises(ValueError):
            state.assets_start("batch")
        assert state.status()["phase"] == "idle"
    finally:
        state.stop()


def test_assets_start_after_the_link_and_leave_it_open(linked):
    state, status = linked
    state.assets_start("batch")
    final = _wait(lambda: (lambda s: s if s["phase"] in ("ready", "error") else None)(state.status()),
                  limit=60, message="清单一直没整理完")
    assert final["phase"] == "ready", final.get("error")
    assert final["link"] == "on"
    assert final["sharing"] is True


def test_a_link_only_master_announces_itself_and_says_why_a_pull_fails(linked):
    """只开连接的机器也要能被找到。

    否则接收方看到的是「同网段没有找到主电脑」——而真相是「找到了，但它这次
    没准备程序与模型」。后者才是能动手的那句话。
    """
    state, status = linked
    beacon = state._beacon()
    assert beacon is not None and beacon["port"] == status["port"]
    assert beacon["files"] == 0

    answer, body = _post(f"http://127.0.0.1:{status['port']}/request", {"token": "tok-1"})
    assert answer == 200
    # 不是 503「再等等」，而是一句「等下去不会有结果」。
    assert body["state"] == "no-assets"


def test_stop_closes_both_and_voids_the_session(linked):
    """关掉之后，还在跑的整理线程不能再把 phase 拨回 ready。"""
    state, status = linked
    old_session = state.session_id
    state.stop()
    final = state.status()
    assert final["link"] == "off" and final["phase"] == "idle"
    assert state.session_id != old_session
    assert final["address"] == "" and final["url"] == ""


# -- 音色匹配 ---------------------------------------------------------------

def test_a_slave_without_the_voice_is_not_handed_work(tmp_path):
    """做不到的活不派：派出去只会白烧三次尝试，然后把那一段标成 failed。"""
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-a", None, ["第一段"])
    assert hub.claim("slave-b", "B", {"voice-b"}) is None
    task = next(iter(hub.tasks.values()))
    assert task["state"] == p.QUEUED and task["attempts"] == 0

    hint = hub.hint_for({"voice-b"})
    assert "voice-a" in hint, "要说清缺哪个音色，否则用户不知道该传什么"

    claimed = hub.claim("slave-b", "B", {"voice-a"})
    assert claimed is not None and claimed["voice"] == "voice-a"


def test_an_old_slave_without_voices_still_gets_work(tmp_path):
    """没报音色的（旧版从机）按老规矩放行：宁撞一次 VOICE_NOT_FOUND，
    也不要因为一个可选字段缺失就让整个池子派不出去。"""
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-a", None, ["第一段"])
    assert hub.claim("slave-old", "OLD") is not None


def test_a_task_without_a_voice_is_open_to_everyone(tmp_path):
    hub = MasterHub(tmp_path)
    hub.plan("自测", "", None, ["第一段"])
    assert hub.claim("slave-b", "B", {"voice-b"}) is not None


def test_a_connected_slave_is_visible_even_with_an_empty_pool(tmp_path):
    """池子是空的，也要看得见「有一台连着」。这两种情况的下一步完全不同。"""
    now = [1000.0]
    hub = MasterHub(tmp_path, clock=lambda: now[0])
    assert hub.claim("slave-a", "STUDIO", {"voice-1"}) is None
    peers = hub.snapshot()["peers"]
    assert [peer["id"] for peer in peers] == ["slave-a"]
    assert peers[0]["voices"] == ["voice-1"]
    assert peers[0]["name"] == "STUDIO"
    # 关掉窗口之后不再来认领：30 秒后就不该再挂在界面上。
    now[0] += 40
    assert hub.snapshot()["peers"] == []


# -- 从机侧：报音色、显示提示 ------------------------------------------------

class VoiceRuntime:
    """只回音色，不真的生成：这些用例验的是「派不派」而不是「跑不跑」。"""

    def __init__(self, voices):
        self._voices = voices
        self.submitted = []

    def voices(self):
        return list(self._voices)

    def submit(self, *args, **kwargs):
        self.submitted.append(args)
        raise AssertionError("缺音色的从机不该被派到活")

    def progress(self, job_id):
        return {}


def test_the_agent_reports_its_voices_and_shows_what_is_missing(linked):
    state, status = linked
    state.hub.plan("作品", "voice-a", None, ["第一段"])
    from voice_workbench.dispatch.agent import Agent

    runtime = VoiceRuntime(["voice-b"])
    agent = Agent(runtime, interval=0.05, timeout=5)
    agent.start("127.0.0.1", status["port"], status["code"], "STUDIO")
    try:
        snapshot = _wait(lambda: (lambda s: s if s["hint"] else None)(agent.snapshot()),
                         limit=20, message="从机没有收到缺音色的说明")
        assert "voice-a" in snapshot["hint"]
        assert snapshot["state"] == p.WAITING
        assert snapshot["error"] == "", "缺音色不是故障，不该进红色错误框"
        assert runtime.submitted == []
    finally:
        agent.stop()

    # 主端那边同时看得见：这台从机连着、报了什么音色、一直没领到活。
    peers = state.status()["dispatch"]["peers"]
    assert [peer["id"] for peer in peers] and peers[0]["voices"] == ["voice-b"]
