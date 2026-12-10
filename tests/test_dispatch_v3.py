"""协议 3：登记、心跳、epoch 栅栏、逐条回执与 commit。

这些用例都走真实 HTTP（`HandoffState` 起在临时目录上），因为要守的正是
「两端在线上怎么对话」：401 的边界、409 的两种含义、以及迟到写入到底会不会
落到磁盘上。纯函数那几条（`negotiate` / `spec_digest`）单独放在最前面。
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request

import pytest

from test_dispatch import FakeRuntime, until, wav_bytes

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.agent import Agent
from voice_workbench.handoff import server as handoff_server


# -- 纯函数 ---------------------------------------------------------------


def test_negotiate_picks_the_highest_common_version():
    assert p.negotiate(2, 3) == 3
    assert p.negotiate(2, 2) == 2
    assert p.negotiate(3, 9) == 3
    assert p.negotiate(1, 1) is None
    assert p.negotiate(None, None) is None


def test_settings_default_and_rollback_switch():
    default = p.settings()
    assert default["protocol"] == p.PROTOCOL and default["lease_seconds"] > 0
    # 回滚：把 protocol 设成 2，主端就不该再接受 v3 的登记。
    pinned = p.settings({"protocol": 2, "lease_seconds": 5})
    assert pinned["protocol"] == 2 and pinned["lease_seconds"] == 5
    assert p.settings({"protocol": 99})["protocol"] == p.PROTOCOL
    # 0 不是合法版本（缺省也是 0），按「没配置」处理；1 是明确写了旧版，夹到下限。
    assert p.settings({"protocol": 0})["protocol"] == p.PROTOCOL
    assert p.settings({"protocol": 1})["protocol"] == p.LEGACY_PROTOCOL
    assert p.settings({"lease_seconds": -1})["lease_seconds"] == p.DEFAULT_LEASE


def test_item_identity_changes_with_the_spec_not_with_position():
    base = p.spec_digest("你好", "fp-1", {"seed": 1}, "m1")
    assert base == p.spec_digest("你好", "fp-1", {"seed": 1}, "m1")
    assert base != p.spec_digest("你好", "fp-1", {"seed": 2}, "m1")
    assert base != p.spec_digest("你好", "fp-2", {"seed": 1}, "m1")
    assert base != p.spec_digest("你好", "fp-1", {"seed": 1}, "m1", take=1)
    # 同一个作品段位 + 同一份 spec 必须得到同一个 id，换 take 就是另一条。
    first = p.item_id("job-1", 3, base)
    assert first == p.item_id("job-1", 3, base)
    assert first != p.item_id("job-1", 3, p.spec_digest("你好", "fp-1", {"seed": 1}, "m1", take=1))


# -- HTTP 夹具 ------------------------------------------------------------


@pytest.fixture
def master(tmp_path):
    """按需起一台主端；`protocol` 用来模拟「把回滚开关拨回 2」。"""
    states = []

    def build(protocol=None):
        root = tmp_path / f"master-{protocol or 'default'}-{len(states)}"
        root.mkdir(parents=True, exist_ok=True)
        if protocol is not None:
            (root / "config.json").write_text(
                json.dumps({"dispatch": {"protocol": protocol}}), encoding="utf-8")
        state = handoff_server.HandoffState(root)
        state.start("batch")
        deadline = 60
        import time
        limit = time.time() + deadline
        while time.time() < limit:
            status = state.status()
            if status["phase"] == "ready":
                break
            if status["phase"] == "error":
                raise AssertionError(status["error"])
            time.sleep(0.05)
        else:
            raise AssertionError("主端起不来")
        states.append(state)
        return state

    yield build
    for state in states:
        state.stop()


def call(state, path, payload=None, headers=None, raw=None):
    """一次 POST；HTTP 错误也返回 (status, body)，测试里好断言。"""
    url = f"http://127.0.0.1:{state.port}/{state.code}{path}"
    if raw is not None:
        body, ctype = raw, "application/octet-stream"
    else:
        body = json.dumps(payload if payload is not None else {}).encode("utf-8")
        ctype = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": ctype, **(headers or {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            raw_body = response.read()
            return response.status, (json.loads(raw_body.decode("utf-8")) if raw_body else {})
    except urllib.error.HTTPError as exc:
        raw_body = exc.read()
        try:
            value = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            value = {"raw": raw_body.decode("utf-8", "replace")}
        return exc.code, value


def enrolled(state, slave="slave-a", name="STUDIO"):
    status, answer = call(state, "/dispatch/enroll", {
        "slave": slave, "name": name, "protocol_min": 2, "protocol_max": 3})
    assert status == 200, answer
    return {"Authorization": "Bearer " + answer["token"], "X-Slave": slave}


def plan_one(state, chunk=1, texts=("一段",)):
    return state.hub.plan("作品", "voice-1", None, list(texts), chunk=chunk, job="job-1")


# -- 登记与鉴权 -----------------------------------------------------------


def test_enroll_is_idempotent_and_poll_requires_the_token(master):
    state = master()
    headers = enrolled(state)
    again = call(state, "/dispatch/enroll", {
        "slave": "slave-a", "name": "STUDIO", "protocol_min": 2, "protocol_max": 3,
        "token": headers["Authorization"].split(" ", 1)[1]})
    assert again[0] == 200
    assert again[1]["token"] == headers["Authorization"].split(" ", 1)[1], "同一个 token 再来登记必须拿回同一个"

    refused = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3})
    assert refused[0] == 401 and refused[1]["error"] == "DISPATCH_BAD_TOKEN"

    wrong = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3},
                 headers={"Authorization": "Bearer nope", "X-Slave": "slave-a"})
    assert wrong[0] == 401


def test_enroll_refuses_a_master_pinned_to_two(master):
    state = master(protocol=2)
    status, answer = call(state, "/dispatch/enroll", {
        "slave": "slave-a", "name": "STUDIO", "protocol_min": 2, "protocol_max": 3})
    assert status == 409
    assert answer["error"] == "DISPATCH_VERSION"
    assert answer["max_protocol"] == 2, "回滚开关拨到 2 时，必须告诉从机上限在哪"


def test_revoked_peer_is_cut_off_immediately(master):
    state = master()
    headers = enrolled(state)
    plan_one(state)
    assert call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[0] == 200
    assert state.hub.revoke("slave-a") is True
    status, answer = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)
    assert status == 403 and answer["error"] == "DISPATCH_REVOKED"
    assert state.hub.snapshot()["counts"][p.QUEUED] == 1, "被吊销的从机手上的活要立刻回池子"


# -- 领活与 epoch ---------------------------------------------------------


def test_poll_is_idempotent_and_keeps_the_same_epoch(master):
    state = master()
    headers = enrolled(state)
    plan_one(state, chunk=2, texts=("一", "二"))
    first = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]
    again = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]
    assert first["run"]["id"] == again["run"]["id"], "回包丢了重发，必须拿回同一批"
    assert first["run"]["epoch"] == again["run"]["epoch"]
    assert len(first["run"]["items"]) == 2
    assert all(item["id"].startswith("it-") for item in first["run"]["items"])


def test_a_stale_epoch_cannot_write_even_from_the_same_machine(master):
    """v2 的死角：任务重派给**同一台**机器时，上一次的迟到结果仍会被收下。

    v3 用 epoch 挡住：凭据变了，旧写入一律 409，文件不落盘。
    这里用第二份主端（同一个账本、时钟走得快）扮演「另一个进程」把批收回重派，
    而不是直接改内存里的数字——要验的正是「写入前以账本为准」。
    """
    import time

    from voice_workbench.dispatch.hub import MasterHub

    state = master()
    headers = enrolled(state)
    plan_one(state)
    run = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    other = MasterHub(state.hub.root, clock=lambda: time.time() + 120)
    again = other.poll("slave-a", "STUDIO", None)["run"]
    assert again["id"] == run["id"], "租约过期后放回池子，这次还是派给同一台"
    assert again["epoch"] > run["epoch"], "重派必须换凭据"

    data = wav_bytes(b"stale")
    status, answer = call(state, f"/dispatch/run/{run['id']}/item/{run['items'][0]['id']}",
                          headers={**headers, "X-Epoch": str(run["epoch"]),
                                   "X-Digest": hashlib.sha256(data).hexdigest()}, raw=data)
    assert status == 409 and answer["error"] == "DISPATCH_STALE_EPOCH"
    folder = state.hub.inbox / run["id"]
    assert not folder.exists() or not any(folder.iterdir()), "被拒的字节不该落盘"


def test_uploading_an_item_from_another_run_is_refused(master):
    state = master()
    headers = enrolled(state)
    plan_one(state)
    run = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    data = wav_bytes(b"x")
    status, answer = call(state, f"/dispatch/run/{run['id']}/item/it-0000000000",
                          headers={**headers, "X-Epoch": str(run["epoch"]),
                                   "X-Digest": hashlib.sha256(data).hexdigest()}, raw=data)
    assert status == 404 and answer["error"] == "DISPATCH_ITEM_UNKNOWN"


def test_inventory_says_it_is_not_implemented(master):
    """宁可 501：回一个空的 bundle 列表会让从机以为「什么都不缺」。"""
    state = master()
    headers = enrolled(state)
    status, answer = call(state, "/dispatch/inventory", {"slave": "slave-a"}, headers=headers)
    assert status == 501 and answer["error"] == "DISPATCH_NOT_IMPLEMENTED"


# -- 回执与 commit --------------------------------------------------------


def test_a_receipt_carries_only_the_identity_and_the_digest(tmp_path):
    """回执里不写落盘路径。

    路径是主端的内部安排：数据目录一搬家，账本里那串旧路径就开始骗人，而它
    本来也不参与任何判断（找文件走的是 inbox/<run>/<idx>.wav 这套规则）。
    这条同时挡住「以后顺手把别的内部字段塞进回执」。
    """
    from voice_workbench.dispatch.hub import MasterHub
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["一段"], chunk=1, job="job-1")
    run = hub.poll("slave-a", "STUDIO", None)["run"]
    item = run["items"][0]
    data = wav_bytes(b"x")
    hub.upload("slave-a", run["id"], item["id"], run["epoch"], data,
               hashlib.sha256(data).hexdigest())
    receipt = hub.tasks[run["id"]]["received"][item["id"]]
    assert set(receipt) == {"sha256", "bytes", "at", "index"}
    assert receipt["sha256"] == hashlib.sha256(data).hexdigest()
    assert receipt["index"] == item["idx"]


def test_upload_then_commit_marks_done_and_lands_in_inbox(master):
    state = master()
    headers = enrolled(state)
    plan_one(state, chunk=2, texts=("一", "二"))
    run = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    assert call(state, f"/dispatch/run/{run['id']}/start", {"epoch": run["epoch"]}, headers=headers)[0] == 200
    for item in run["items"]:
        data = wav_bytes(str(item["idx"]).encode())
        status, answer = call(state, f"/dispatch/run/{run['id']}/item/{item['id']}",
                              headers={**headers, "X-Epoch": str(run["epoch"]),
                                       "X-Digest": hashlib.sha256(data).hexdigest()}, raw=data)
        assert status == 200 and answer["duplicate"] is False
    status, answer = call(state, f"/dispatch/run/{run['id']}/commit",
                          {"epoch": run["epoch"], "outcome": "ok",
                           "items": [{"id": item["id"]} for item in run["items"]]}, headers=headers)
    assert status == 200 and answer["received"] == 2 and answer["total"] == 2
    task = state.hub.tasks[run["id"]]
    assert task["state"] == p.DONE and task["run_state"] == p.COMMITTED
    assert sorted(path.name for path in (state.hub.inbox / run["id"]).iterdir()) == ["0000.wav", "0001.wav"]


def test_a_duplicate_upload_is_answered_without_writing_again(master):
    state = master()
    headers = enrolled(state)
    plan_one(state)
    run = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    data = wav_bytes(b"same")
    path = f"/dispatch/run/{run['id']}/item/{run['items'][0]['id']}"
    extra = {**headers, "X-Epoch": str(run["epoch"]),
             "X-Digest": hashlib.sha256(data).hexdigest()}
    assert call(state, path, headers=extra, raw=data)[1]["duplicate"] is False
    second = call(state, path, headers=extra, raw=data)[1]
    assert second["duplicate"] is True and second["bytes"] == len(data)
    assert state.hub.snapshot()["receipts"]["duplicate"] == 1


def test_commit_without_every_item_is_refused_but_keeps_what_arrived(master):
    state = master()
    headers = enrolled(state)
    plan_one(state, chunk=2, texts=("一", "二"))
    run = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    item = run["items"][0]
    data = wav_bytes(b"one")
    call(state, f"/dispatch/run/{run['id']}/item/{item['id']}",
         headers={**headers, "X-Epoch": str(run["epoch"]),
                  "X-Digest": hashlib.sha256(data).hexdigest()}, raw=data)
    status, answer = call(state, f"/dispatch/run/{run['id']}/commit",
                          {"epoch": run["epoch"], "outcome": "ok",
                           "items": [{"id": item["id"]}]}, headers=headers)
    assert status == 409 and answer["error"] == "DISPATCH_PARTIAL"
    task = state.hub.tasks[run["id"]]
    assert task["state"] == p.RUNNING, "缺一条不该判完成，也不该判失败"
    assert len(task["received"]) == 1, "已经收到的条目必须保留"
    assert task["lease_until"] > 0, "续租让它接着补，而不是重算"


def test_partial_failure_keeps_the_received_items_and_requeues(master):
    state = master()
    headers = enrolled(state)
    plan_one(state, chunk=2, texts=("一", "二"))
    run = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    item = run["items"][0]
    data = wav_bytes(b"good")
    call(state, f"/dispatch/run/{run['id']}/item/{item['id']}",
         headers={**headers, "X-Epoch": str(run["epoch"]),
                  "X-Digest": hashlib.sha256(data).hexdigest()}, raw=data)
    status, answer = call(state, f"/dispatch/run/{run['id']}/commit",
                          {"epoch": run["epoch"], "outcome": "partial",
                           "items": [{"id": item["id"]}], "error": "第二条显存不足"},
                          headers=headers)
    assert status == 200 and answer["partial"] is True
    task = state.hub.tasks[run["id"]]
    assert task["state"] == p.QUEUED and task["slave"] == ""
    assert len(task["received"]) == 1, "部分成功是合法结果，好的一条不该被丢掉"
    assert "显存不足" in task["error"]


def test_abort_puts_the_run_back_for_another_peer(master):
    state = master()
    headers = enrolled(state)
    plan_one(state)
    run = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    status, answer = call(state, f"/dispatch/run/{run['id']}/abort",
                          {"epoch": run["epoch"], "reason": "这台电脑要关机"}, headers=headers)
    assert status == 200 and answer["state"] == p.QUEUED
    other = enrolled(state, slave="slave-b", name="LAPTOP")
    taken = call(state, "/dispatch/poll", {"slave": "slave-b", "protocol": 3}, headers=other)[1]
    assert taken["run"]["id"] == run["id"]
    assert taken["run"]["epoch"] > run["epoch"], "换一台机器必须是新的凭据"


# -- 兼容 ----------------------------------------------------------------


def test_claim_still_speaks_two_and_points_v3_clients_at_poll(master):
    state = master()
    plan_one(state)
    status, answer = call(state, "/dispatch/claim",
                          {"slave": "slave-a", "name": "OLD", "protocol": 3})
    assert status == 409 and answer["error"] == "DISPATCH_VERSION"
    assert answer["legacy"] == 2 and "poll" in (answer.get("hint") or "")
    assert state.hub.snapshot()["counts"][p.QUEUED] == 1

    status, answer = call(state, "/dispatch/claim",
                          {"slave": "slave-a", "name": "OLD", "protocol": 2})
    assert status == 200 and answer["task"]["total"] == 1
    assert answer["protocol"] == 2, "老端点回老版本号，别让 v2 从机以为要换形状"


def test_agent_negotiates_v3_and_leaves_receipts(master, tmp_path):
    state = master()
    plan_one(state)
    runtime = FakeRuntime(tmp_path)
    agent = Agent(runtime, interval=0.05, timeout=5)
    agent.start("127.0.0.1", state.port, state.code, "STUDIO")
    try:
        until(lambda: state.hub.snapshot()["counts"][p.DONE] == 1)
        assert agent.snapshot()["protocol"] == 3
        task = next(iter(state.hub.tasks.values()))
        assert task["epoch"] >= 1
        assert task["run_state"] == p.COMMITTED
        assert len(task["received"]) == 1, "v3 的收尾必须留下逐条回执"
        assert agent.snapshot()["finished"] == 1
    finally:
        agent.stop()


def test_agent_re_enrolls_when_the_master_forgets_its_token(master, tmp_path):
    """主端重启后 token 表是空的（现在存在内存里）。

    从机不能因此每 5 秒撞一次 401 等人来救：它手里还有配对码，应该自己
    重新登记，然后接着干下一批。
    """
    state = master()
    plan_one(state)
    agent = Agent(FakeRuntime(tmp_path), interval=0.05, timeout=5)
    agent.start("127.0.0.1", state.port, state.code, "STUDIO")
    try:
        until(lambda: state.hub.snapshot()["counts"][p.DONE] == 1)
        # 模拟主端重启：登记表清空，token 全部失效。
        state.hub.peers.clear()
        state.hub.plan("第二个作品", "voice-1", None, ["另一段"], chunk=1, job="job-2")
        until(lambda: state.hub.snapshot()["counts"][p.DONE] == 2, limit=20)
        assert agent.snapshot()["state"] == p.WAITING
        assert state.hub.snapshot()["peers"], "重新登记之后，设备列表里应该有这一台"
    finally:
        agent.stop()


# -- 每批几条：由配置决定，重排只给缺的那一条 --------------------------------


def test_plan_uses_the_configured_chunk_unless_told_otherwise(tmp_path):
    """每批几条不能写死 1：批量后端只在同一个任务内合批，任务 1 条就是最慢的一档。"""
    from voice_workbench.dispatch.hub import MasterHub
    texts = ["一", "二", "三", "四", "五", "六", "七"]
    default = MasterHub(tmp_path / "a")
    default.plan("作品", "voice-1", None, texts)
    # 默认 8 条一组（与「每批最多 8 条」对齐；4 条一组时批量永远用不满上限）
    assert default.snapshot()["chunk"] == 8 and default.snapshot()["total"] == 1

    sized = MasterHub(tmp_path / "b", settings={"chunk": 3})
    sized.plan("作品", "voice-1", None, texts)
    sizes = sorted(len(task["items"]) for task in sized.tasks.values())
    assert sizes == [3, 4], "7 条按 3 切会剩 1 条尾巴，并回上一组（1 条任务在批量后端凑不成批）"
    explicit = sized.plan("另一个", "voice-1", None, texts, chunk=1)
    assert len(explicit["created"]) == 7, "明确传了就按传的"
    # 越界收口：上限是批量后端的 8。
    assert MasterHub(tmp_path / "c", settings={"chunk": 99}).snapshot()["chunk"] == 8


def test_redispatch_only_hands_out_the_missing_item(master):
    """一批 4 条坏 1 条：好的 3 条已经交回，重排时只给那 1 条，不是 4 条全部重来。"""
    import hashlib

    state = master()
    headers = enrolled(state)
    state.hub.plan("作品", "voice-1", None, ["一", "二"], chunk=2, job="job-1")
    first = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    good = first["items"][0]
    data = wav_bytes(b"good")
    call(state, f"/dispatch/run/{first['id']}/item/{good['id']}",
         headers={**headers, "X-Epoch": str(first["epoch"]),
                  "X-Digest": hashlib.sha256(data).hexdigest()}, raw=data)
    call(state, f"/dispatch/run/{first['id']}/commit",
         {"epoch": first["epoch"], "outcome": "partial", "items": [{"id": good["id"]}],
          "error": "第二条显存不足"}, headers=headers)

    second = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    assert second["id"] == first["id"], "还是同一个任务：记录里记着全部条目"
    assert second["epoch"] > first["epoch"]
    assert [item["id"] for item in second["items"]] == [first["items"][1]["id"]], "只给缺的那一条"
    assert second["total"] == 1

    other = wav_bytes(b"other")
    call(state, f"/dispatch/run/{second['id']}/item/{second['items'][0]['id']}",
         headers={**headers, "X-Epoch": str(second["epoch"]),
                  "X-Digest": hashlib.sha256(other).hexdigest()}, raw=other)
    answer = call(state, f"/dispatch/run/{second['id']}/commit",
                  {"epoch": second["epoch"], "outcome": "ok",
                   "items": [{"id": second["items"][0]["id"]}]}, headers=headers)[1]
    assert answer["state"] == p.DONE and answer["received"] == 2 and answer["total"] == 2


def test_a_fully_received_task_is_closed_without_being_dispatched_again(tmp_path):
    """收尾那句话没送到（断网、进程被杀）：条目都齐了就直接关单，不再派一次。"""
    import hashlib

    from voice_workbench.dispatch.hub import MasterHub

    now = [1000.0]
    hub = MasterHub(tmp_path, clock=lambda: now[0])
    hub.plan("作品", "voice-1", None, ["一", "二"], chunk=2, job="job-1")
    run = hub.poll("slave-a", "STUDIO", None)["run"]
    for item in run["items"]:
        data = wav_bytes(item["id"].encode())
        hub.upload("slave-a", run["id"], item["id"], run["epoch"], data,
                   hashlib.sha256(data).hexdigest())
    # 没有 commit 就断了。租约还在时别人拿不到它……
    assert hub.poll("slave-b", "LAPTOP", None)["run"] is None
    # ……租约过期后也不会被再派一次：两条都交回了，直接关单。
    now[0] += 200
    assert hub.poll("slave-b", "LAPTOP", None)["run"] is None
    assert hub.snapshot()["counts"][p.DONE] == 1
    assert next(iter(hub.tasks.values()))["run_state"] == p.COMMITTED


def test_a_slave_hands_back_the_good_items_when_one_line_fails(master, tmp_path):
    """一批 2 条坏 1 条：好的那条照常交回，只让失败的那条重排。

    以前是整批按失败报——批只有 1 条时看不出问题，一批多条就是白白重算。
    """
    import hashlib
    from pathlib import Path

    state = master()
    state.hub.plan("作品", "voice-1", None, ["第一段", "第二段"], chunk=2, job="job-1")

    class OneBad(FakeRuntime):
        """第一次让第 2 条失败；重排后只剩那一条，让它成功。"""

        def progress(self, job_id):
            answer = super().progress(job_id)
            if len(answer["segments"]) == 2 and self.counter == 1:
                answer["segments"][1] = {"idx": 1, "status": "failed", "audio": None,
                                         "error": {"message": "这一条显存不足"}}
            return answer

    runtime = OneBad(tmp_path)
    agent = Agent(runtime, interval=0.05, timeout=5)
    agent.start("127.0.0.1", state.port, state.code, "STUDIO")
    try:
        until(lambda: state.hub.snapshot()["counts"][p.DONE] == 1)
        assert [item["texts"] for item in runtime.submitted] == [["第一段", "第二段"], ["第二段"]], \
            "重排时只该提交失败的那一条"
        task = next(iter(state.hub.tasks.values()))
        assert task["state"] == p.DONE and len(task["received"]) == 2
    finally:
        agent.stop()


def test_nothing_hardcodes_one_text_per_task_anymore():
    """每批几条只能有一个来源：`dispatch.chunk`。

    界面写死过 `chunk: 1`，接口里也兜底过 `or 1`——两处任一回退，
    从机就又跑回最慢的那一档，而且没有任何报错，只是慢 4–5 倍。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    page = (root / "voice_workbench/desktop/pairing/master.py").read_text(encoding="utf-8")
    api = (root / "voice_workbench/http_api/dispatch.py").read_text(encoding="utf-8")
    assert '"chunk": 1' not in page, "界面又在替用户写死每批 1 条"
    assert 'body.get("chunk") or 1' not in api, "接口又把缺省兜底成 1 条"


def test_the_device_card_can_say_what_a_device_generated(master):
    """设备卡上的「已生成 / 用时」：按设备累计，不再只看全局的「装回 N 段」。

    段数随回执落账；耗时用 commit 带回的每条生成秒数累加。清空池子后归零，
    那是下一次派发的账。
    """
    import hashlib

    state = master()
    headers = enrolled(state)
    state.hub.plan("作品", "voice-1", None, ["一", "二"], chunk=2, job="job-1")
    run = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    assert call(state, f"/dispatch/run/{run['id']}/start", {"epoch": run["epoch"]}, headers=headers)[0] == 200
    entries = []
    for item in run["items"]:
        data = wav_bytes(item["id"].encode())
        entries.append({"id": item["id"], "seconds": 1.5})
        call(state, f"/dispatch/run/{run['id']}/item/{item['id']}",
             headers={**headers, "X-Epoch": str(run["epoch"]),
                      "X-Digest": hashlib.sha256(data).hexdigest()}, raw=data)
    call(state, f"/dispatch/run/{run['id']}/commit",
         {"epoch": run["epoch"], "outcome": "ok", "items": entries}, headers=headers)
    peer = next(item for item in state.hub.snapshot()["peers"] if item["id"] == "slave-a")
    assert peer["generation"]["generated"] == 2
    assert peer["generation"]["seconds"] == pytest.approx(3.0, abs=0.05)
    # 清空池子：设备卡的累计跟着归零。
    state.hub.reset()
    peer = next(item for item in state.hub.snapshot()["peers"] if item["id"] == "slave-a")
    assert peer["generation"] == {}


def test_a_duplicate_upload_does_not_inflate_the_count(tmp_path):
    """重复上传（同 sha256 重传）不算新的一段。"""
    import hashlib

    from voice_workbench.dispatch.hub import MasterHub
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["一段"], chunk=1, job="job-1")
    run = hub.poll("slave-a", "STUDIO", None)["run"]
    item = run["items"][0]
    data = wav_bytes(b"same")
    digest = hashlib.sha256(data).hexdigest()
    hub.upload("slave-a", run["id"], item["id"], run["epoch"], data, digest)
    hub.upload("slave-a", run["id"], item["id"], run["epoch"], data, digest)
    peer = next(item for item in hub.snapshot()["peers"] if item["id"] == "slave-a")
    assert peer["generation"]["generated"] == 1


def test_commit_records_backend_and_seconds_into_the_ledger(master):
    """回执要能回答「这批用了哪个后端、一条几秒」。

    没有这两个字段，派活的性能问题只能去从机日志里翻——那不是排障，是考古。
    """
    import hashlib

    state = master()
    headers = enrolled(state)
    state.hub.plan("作品", "voice-1", None, ["一", "二"], chunk=2, job="job-1")
    run = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]["run"]
    assert call(state, f"/dispatch/run/{run['id']}/start", {"epoch": run["epoch"]}, headers=headers)[0] == 200
    entries = []
    for item in run["items"]:
        data = wav_bytes(item["id"].encode())
        entries.append({"id": item["id"], "seconds": 0.31, "backend": "qwen3_batch"})
        call(state, f"/dispatch/run/{run['id']}/item/{item['id']}",
             headers={**headers, "X-Epoch": str(run["epoch"]),
                      "X-Digest": hashlib.sha256(data).hexdigest()}, raw=data)
    answer = call(state, f"/dispatch/run/{run['id']}/commit",
                  {"epoch": run["epoch"], "outcome": "ok", "items": entries}, headers=headers)[1]
    assert answer["metrics"]["backend"] == "qwen3_batch"
    assert answer["metrics"]["per_item"] == 0.31
    task = state.hub.tasks[run["id"]]
    receipt = task["received"][run["items"][0]["id"]]
    assert receipt["backend"] == "qwen3_batch" and receipt["seconds"] == 0.31
    assert "path" not in receipt, "回执仍然不该有落盘路径"
    snapshot = state.hub.snapshot()
    assert snapshot["throughput"]["per_item"] == 0.31


def test_progress_carries_backend_and_seconds(tmp_path):
    """从机本机库里的后端与耗时，要随 progress 交上来。"""
    from voice_workbench.dispatch.manager_runtime import ManagerRuntime
    from voice_workbench.store import Store
    from voice_workbench.workflow_audio import WorkflowAudio

    store = Store(tmp_path)

    class Manager:
        pass

    manager = Manager()
    manager.store = store
    manager.root = tmp_path
    manager.workflow_audio = WorkflowAudio(manager)   # progress 解析临时音频路径用
    job = store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}, {"text": "二"}])
    # finish 只认 status='running' 的行（和真实生成路径一致），先把它标成 running。
    _, claimed = store.next(job)     # 标成 running（真实路径就是这么走的）；idx 从 1 起
    store.finish(job, claimed["idx"], audio="a.wav", duration=1.0, generation_seconds=0.31,
                 inference={"backend": "qwen3_batch"})
    answer = ManagerRuntime(manager).progress(job)
    segment = answer["segments"][0]
    assert segment["seconds"] == 0.31
    assert segment["inference"]["backend"] == "qwen3_batch"


def test_dispatched_jobs_prefer_the_batch_backend(master, tmp_path):
    """派活任务固定 inference_mode=batch：门槛降到 2，4 条也能成批。

    生产配置 min_batch_size=6，任务只有 4 条时 claim_batch 凑不满，会整条
    悄悄落回原生引擎——慢 5–10 倍且没有报错。这条守卫钉住 `submit` 里的
    `inference_mode="batch"`。
    """
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1]
              / "voice_workbench/dispatch/manager_runtime.py").read_text(encoding="utf-8")
    assert 'inference_mode="batch"' in source
    # 也验行为：ManagerRuntime.submit 交给 manager 的段必须带着 batch 标记。
    from voice_workbench.dispatch.manager_runtime import ManagerRuntime

    class Manager:
        def submit(self, title, model_name, segments, overrides=None, **kwargs):
            self.kwargs = kwargs
            self.segments = segments
            return "job-1"

    manager = Manager()
    ManagerRuntime(manager).submit("作品", "voice-1", None, ["一"])
    assert manager.kwargs.get("inference_mode") == "batch"


def test_pause_hard_sends_a_command_to_the_running_slave(master):
    state = master()
    headers = enrolled(state)
    plan_one(state)
    first = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]
    run = first["run"]

    state.hub.pause_job("job-1", hard=True)
    answer = call(state, "/dispatch/poll", {
        "slave": "slave-a", "protocol": 3, "run": run["id"], "epoch": run["epoch"],
    }, headers=headers)[1]

    assert answer["lost"] is True
    assert [item["action"] for item in answer["commands"]] == ["pause"]
    assert answer["commands"][0]["run"] == run["id"]
    again = call(state, "/dispatch/poll", {
        "slave": "slave-a", "protocol": 3, "run": run["id"], "epoch": run["epoch"],
    }, headers=headers)[1]
    assert again["commands"] == [], "同一条暂停命令只能交付一次"


def test_cancel_sends_a_command_before_the_task_is_marked_cancelled(master):
    state = master()
    headers = enrolled(state)
    plan_one(state)
    first = call(state, "/dispatch/poll", {"slave": "slave-a", "protocol": 3}, headers=headers)[1]
    run = first["run"]

    state.hub.cancel_job("job-1")
    answer = call(state, "/dispatch/poll", {
        "slave": "slave-a", "protocol": 3, "run": run["id"], "epoch": run["epoch"],
    }, headers=headers)[1]

    assert answer["lost"] is True
    assert [item["action"] for item in answer["commands"]] == ["cancel"]
    assert answer["commands"][0]["reason"] == "作品已取消"


def test_the_agent_reports_backend_and_seconds_on_commit(master, tmp_path):
    """端到端：从机算完的 backend 与秒/条要出现在主端的账本里。"""
    state = master()
    state.hub.plan("作品", "voice-1", None, ["第一段", "第二段"], chunk=2, job="job-1")

    class Timed(FakeRuntime):
        def progress(self, job_id):
            answer = super().progress(job_id)
            for position, segment in enumerate(answer["segments"]):
                segment["seconds"] = 0.3 + position * 0.05
                segment["inference"] = {"backend": "qwen3_batch"}
            return answer

    agent = Agent(Timed(tmp_path), interval=0.05, timeout=5)
    agent.start("127.0.0.1", state.port, state.code, "STUDIO")
    try:
        until(lambda: state.hub.snapshot()["counts"][p.DONE] == 1)
        throughput = state.hub.snapshot()["throughput"]
        assert throughput["backend"] == "qwen3_batch"
        assert throughput["items"] == 2
        assert 0.6 <= throughput["seconds"] <= 0.8
        assert throughput["per_item"] == round(throughput["seconds"] / 2, 3)
    finally:
        agent.stop()
