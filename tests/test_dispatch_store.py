"""派活账本：重启之后池子、登记与回执都还在。

这些用例都直接开两个 `MasterHub`（同一个目录，先写后读），因为要守的正是
「主端重启」这一件事——它以前表现为「队列清空、从机全部掉线、算了一半的段重来」。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.hub import MasterHub, PEER_TTL
from voice_workbench.dispatch.store import DispatchStore, DB_NAME
from test_dispatch import Clock, wav_bytes


def plan(hub, texts=("一", "二"), chunk=1, job="job-1", title="作品"):
    return hub.plan(title, "voice-1", None, list(texts), chunk=chunk, job=job)


def test_the_pool_survives_a_restart(tmp_path):
    first = MasterHub(tmp_path)
    created = plan(first, texts=("一", "二", "三"))["created"]
    assert len(created) == 3
    del first

    second = MasterHub(tmp_path)
    assert [task["id"] for task in second.tasks.values()] == created, "顺序也要保住（FIFO 派活靠它）"
    assert second.snapshot()["counts"][p.QUEUED] == 3
    assert second.claim("slave-a", "STUDIO")["id"] == created[0]


def test_a_running_batch_can_be_resumed_by_the_same_slave(tmp_path):
    """重启前正在算的那一批：租约还新鲜，就该还给同一台机器接着算。"""
    first = MasterHub(tmp_path)
    plan(first, texts=("一",))
    run = first.poll("slave-a", "STUDIO", None)["run"]
    assert run is not None
    epoch, run_id = run["epoch"], run["id"]
    del first

    second = MasterHub(tmp_path)
    answer = second.poll("slave-a", "STUDIO", None, run=run_id, epoch=epoch)
    assert answer["run"] and answer["run"]["id"] == run_id
    assert answer["run"]["epoch"] == epoch, "重启不该换凭据：换了就等于把在算的结果作废"
    # 另一台机器拿不走它。
    assert second.poll("slave-b", "LAPTOP", None)["run"] is None


def test_registration_tokens_survive_a_restart(tmp_path):
    first = MasterHub(tmp_path)
    answer = first.enroll("slave-a", "STUDIO", p.PROTOCOL)
    token = answer["token"]
    assert first.authorize("slave-a", token) == ""
    del first

    second = MasterHub(tmp_path)
    assert second.authorize("slave-a", token) == "", "重启后不该让所有从机重新登记"
    assert second.authorize("slave-a", "wrong") == "DISPATCH_BAD_TOKEN"


def test_receipts_survive_so_a_batch_can_finish_after_restart(tmp_path):
    """传了一半断电：重启后只补缺的那条，已经收到的不用重传。"""
    import hashlib

    first = MasterHub(tmp_path)
    plan(first, texts=("一", "二"), chunk=2)
    run = first.poll("slave-a", "STUDIO", None)["run"]
    first.start("slave-a", run["id"], run["epoch"])
    data = wav_bytes(b"store")
    first.upload("slave-a", run["id"], run["items"][0]["id"], run["epoch"], data,
                 hashlib.sha256(data).hexdigest())
    del first

    second = MasterHub(tmp_path)
    task = second.tasks[run["id"]]
    assert len(task["received"]) == 1, "回执必须一起活下来"
    assert second.poll("slave-a", "STUDIO", None, run=run["id"], epoch=run["epoch"])["run"]
    # 只补第二条，然后正常收尾。
    other = wav_bytes(b"store2")
    second.upload("slave-a", run["id"], run["items"][1]["id"], run["epoch"], other,
                  hashlib.sha256(other).hexdigest())
    answer = second.commit("slave-a", run["id"], run["epoch"],
                           [item["id"] for item in run["items"]], "ok", "")
    assert answer["state"] == p.DONE and answer["received"] == 2


def test_returned_counts_and_throughput_survive_a_restart(tmp_path):
    """P1-5：adopted/skipped 与 throughput 不能只活在进程内。"""
    import hashlib

    first = MasterHub(tmp_path, on_result=lambda task, index, path: {"adopted": False,
                                                                    "reason": "test"})
    plan(first, texts=("一", "二"), chunk=2)
    run = first.poll("slave-a", "STUDIO", None)["run"]
    first.start("slave-a", run["id"], run["epoch"])
    for item in run["items"]:
        data = wav_bytes(str(item["idx"]).encode("utf-8"))
        first.upload("slave-a", run["id"], item["id"], run["epoch"], data,
                     hashlib.sha256(data).hexdigest(), spec=item["spec"])
    first.commit("slave-a", run["id"], run["epoch"],
                 [{"id": item["id"], "seconds": 1.2} for item in run["items"]], "ok", "")
    before = first.snapshot()
    assert before["returned"] == {"adopted": 0, "skipped": 2}
    assert before["throughput"] and before["throughput"]["items"] == 2
    first.store.close()

    second = MasterHub(tmp_path)
    after = second.snapshot()
    assert after["returned"] == {"adopted": 0, "skipped": 2}
    assert after["throughput"] and after["throughput"]["items"] == 2


def test_many_terminal_tasks_do_not_pollute_the_fifo_order(tmp_path):
    """长跑：终态任务退场后，order 不能仍按每次派活线性增长。"""
    hub = MasterHub(tmp_path)
    created = hub.plan("批量", "voice-1", None, [f"第{i}段" for i in range(300)],
                       chunk=1)["created"]
    for ident in created:
        task = hub.tasks[ident]
        task["state"] = p.DONE
        task["updated"] = hub.clock()
        hub.store.save_task(task)
    snapshot = hub.snapshot()
    assert snapshot["counts"][p.DONE] == 300
    assert hub.order == []


def test_restored_queued_tasks_are_discarded_instead_of_redispatching(tmp_path):
    """上一次进程没派完的排队任务，重启后不能自作主张继续烧 GPU。"""
    first = MasterHub(tmp_path)
    task_id = plan(first, texts=("上次没派完",), job="old-job")["created"][0]
    first.store.close()

    second = MasterHub(tmp_path)
    assert second.tasks[task_id]["state"] == p.QUEUED
    discarded = second.discard_restored()

    assert discarded == ["old-job"]
    assert second.tasks[task_id]["state"] == p.CANCELLED
    assert second.tasks[task_id]["error"] == "上次连接未完成，已丢弃"
    reply = second.poll("slave-a", "STUDIO", None)
    assert reply["run"] is None, "旧任务不能重新派出去"


def test_restored_running_task_with_a_fresh_lease_is_kept(tmp_path):
    """正在跑、租约还新鲜的任务允许续传，不要和过期排队任务一起丢。"""
    first = MasterHub(tmp_path)
    task_id = plan(first, texts=("正在跑",), job="live-job")["created"][0]
    run = first.poll("slave-a", "STUDIO", None)["run"]
    first.start("slave-a", run["id"], run["epoch"])
    first.store.close()

    second = MasterHub(tmp_path)
    second.discard_restored()

    assert second.tasks[task_id]["state"] == p.RUNNING


def test_new_peer_session_discards_previous_sessions_queued_tasks(tmp_path):
    """旧程序掉线、新程序连上来：旧排队任务不能塞给新程序白算。"""
    clock = Clock()
    hub = MasterHub(tmp_path, clock=clock)
    dropped = []
    hub.on_discard = dropped.extend
    assert hub.poll("old-program", "OLD", None)["run"] is None
    task_id = plan(hub, texts=("上一会话留下的",), job="old-session-job")["created"][0]

    clock.advance(PEER_TTL + 1)
    answer = hub.poll("new-program", "NEW", None)

    assert answer["run"] is None
    assert hub.tasks[task_id]["state"] == p.CANCELLED
    assert "上一次连接已结束" in hub.tasks[task_id]["error"]
    assert dropped == ["old-session-job"]


def test_clear_can_discard_queued_tasks_at_session_end(tmp_path):
    """明确断开连接时，排队中的旧任务也不能留给下一次开启。"""
    hub = MasterHub(tmp_path)
    task_id = plan(hub, texts=("不要留给下一次",), job="leaving-job")["created"][0]
    dropped = []
    hub.on_discard = dropped.extend

    assert hub.clear(discard_queued=True) == ["leaving-job"]
    assert hub.tasks[task_id]["state"] == p.CANCELLED
    assert dropped == ["leaving-job"]


def test_prune_drops_only_old_finished_tasks(tmp_path):
    hub = MasterHub(tmp_path)
    done_id = plan(hub, texts=("完成",), job="j1")["created"][0]
    todo_id = plan(hub, texts=("待办",), job="j2")["created"][0]
    task = hub.tasks[done_id]
    task["state"] = p.DONE
    task["updated"] = 0.0
    hub.store.save_task(task)
    del hub

    again = MasterHub(tmp_path)
    assert done_id not in again.tasks, "过了保留期的成品任务该清掉"
    assert todo_id in again.tasks, "没跑完的任务永远不清"


def test_a_stale_revision_cannot_overwrite_a_newer_one(tmp_path):
    """两个进程同时改一条：后知后觉的那个必须放弃，而不是盖掉新租约。"""
    store = DispatchStore(tmp_path)
    task = {"id": "t-1", "state": "queued", "updated": 1.0}
    rev = store.save_task(task)
    task["state"] = "running"
    assert store.save_task(task, expect_rev=rev - 1) == 0
    assert store.get("t-1")["state"] == "queued"

    task["state"] = "running"
    fresh = store.save_task(task, expect_rev=rev)
    assert fresh > rev and store.get("t-1")["state"] == "running"


def test_a_old_terminal_task_is_evicted_from_memory_too(tmp_path):
    """只清收件箱不够：长跑时内存里的终态任务也要按保留期退场。"""
    import time

    hub = MasterHub(tmp_path)
    ident = plan(hub, texts=("完成",), job="j-mem")["created"][0]
    task = hub.tasks[ident]
    task["state"] = p.DONE
    task["updated"] = time.time() - 8 * 86400
    hub.store.save_task(task)
    hub.snapshot()          # snapshot 触发 _expire 与一小时一次的 GC
    assert ident not in hub.tasks


def test_a_broken_database_is_quarantined_and_work_continues(tmp_path):
    root = tmp_path / "dispatch"
    root.mkdir(parents=True)
    (root / DB_NAME).write_bytes(b"this is not a sqlite file")
    hub = MasterHub(root)
    assert hub.store.error, "坏库要留下原因，而不是静默当空库"
    assert hub.store.quarantined and Path(hub.store.quarantined).is_file()
    # 仍然能派活：账本坏了顶多多算一遍，不该让派活功能起不来。
    assert plan(hub, texts=("一段",))["created"]
    assert hub.claim("slave-a", "STUDIO") is not None


def test_disabled_store_touches_no_file(tmp_path):
    hub = MasterHub(tmp_path, settings={"database": {"enabled": False}})
    assert hub.store.enabled is False
    plan(hub, texts=("一段",))
    assert not (tmp_path / DB_NAME).exists()
    assert hub.claim("slave-a", "STUDIO") is not None


def test_a_custom_path_is_honoured(tmp_path):
    target = tmp_path / "elsewhere" / "ledger.sqlite3"
    hub = MasterHub(tmp_path / "data", settings={"database": {"path": str(target)}})
    plan(hub, texts=("一段",))
    assert target.is_file()
    assert hub.snapshot()["store"]["path"] == str(target)


def test_store_keeps_peers_without_tokens_out_of_the_file(tmp_path):
    hub = MasterHub(tmp_path)
    hub.claim("ghost", "只看不接活")          # 没有 enroll，没有 token
    hub.enroll("slave-a", "STUDIO", p.PROTOCOL)
    del hub
    again = MasterHub(tmp_path)
    assert "slave-a" in again.peers
    assert "ghost" not in again.peers, "没登记过的设备不该被写进设备表"


def test_store_status_is_reported_for_diagnostics(tmp_path):
    hub = MasterHub(tmp_path)
    status = hub.snapshot()["store"]
    assert status["enabled"] is True and status["schema"] == 2, "2 = 加了修订号 rev（多进程对账）"
    assert status["path"].endswith(DB_NAME)


# -- 多进程：账本就是队列，不需要「谁是主」 --------------------------------


def test_active_items_ignores_tasks_that_already_ended(tmp_path):
    """「还有人占着这一段吗」只能看排队中/正在跑的任务，历史任务不算。"""
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}],
             chunk=1, job="job-1")
    first = hub.claim("slave-a", "STUDIO")
    hub.cancel_task(first["id"])                 # 历史：已取消，已经不占任何片段

    assert hub.dispatched_items() == {"job-1": [1, 2]}, "清空池子用的快照要含历史"
    assert hub.active_items() == {"job-1": [2]}, "已取消的 1 号任务不能再算成「有人认领」"


def test_stranded_times_reports_tasks_that_never_delivered(tmp_path):
    """账本里 cancelled / failed 的任务，是「这段派出去过、结果没回来」的唯一证据。

    0.19.13 之前没有 `pause_reason`，0.19.14 的兜底又把标记清空——片段行本身
    已经说不出自己的来路。启动核对要靠这份证据决定「按住等用户」还是「照常开算」。
    """
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None,
             [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}], chunk=1, job="job-1")
    hub.plan("自测", "voice-1", None, [{"idx": 1, "text": "一"}], chunk=1)  # 不挂作品
    first = hub.claim("slave-a", "STUDIO")
    hub.cancel_task(first["id"])
    stranded = hub.stranded_times()

    assert set(stranded) == {"job-1"}, "自测任务不挂在作品上，不该出现在遗留证据里"
    assert set(stranded["job-1"]) == {1}, "还在跑的 2 号任务不算遗留"
    assert stranded["job-1"][1] > 0, "要带撤销时间，才能和用户的本地请求比先后"
    assert hub.snapshot()["stale"]["count"] == 0, "没注入 provider 时给零，不要炸界面"

    hub.stale_provider = lambda: {"count": 7, "works": 2, "jobs": []}
    assert hub.snapshot()["stale"]["count"] == 7, "任务池那一行读的就是这个数"


def test_clearing_the_pool_empties_the_ledger_and_announces_the_jobs(tmp_path):
    """界面上的「清空池子」：池子回到零，账本也一起清，并把作品号交给本地队列放行。"""
    hub = MasterHub(tmp_path / "dispatch")
    plan(hub, texts=("一", "二"), chunk=1, job="job-1")
    seen = []
    hub.on_discard = lambda jobs: seen.append(list(jobs))

    hub.reset()

    assert hub.snapshot()["total"] == 0
    assert seen and seen[0] == ["job-1"], "本地队列要靠它把派活暂停放开"
    assert MasterHub(tmp_path / "dispatch").snapshot()["total"] == 0, "重启后也不该把旧任务读回来"


def test_two_processes_never_hand_out_the_same_task(tmp_path):
    """两个进程共用一本账：领活是一次原子更新，做完再回来领下一条。"""
    first = MasterHub(tmp_path)
    ids = plan(first, texts=("一", "二", "三"))["created"]
    second = MasterHub(tmp_path)            # 同一个目录 = 同一本账

    taken_a = first.claim("slave-a", "A")
    taken_b = second.claim("slave-b", "B")
    assert taken_a["id"] != taken_b["id"], "同一条不能被两个进程派出去两次"
    assert first.claim("slave-a", "A")["id"] == taken_a["id"], "幂等：手上还有活就先还给它"
    taken_c = first.claim("slave-c", "C")
    assert {taken_a["id"], taken_b["id"], taken_c["id"]} == set(ids)
    assert second.claim("slave-d", "D") is None, "池子空了，第二个进程也看得到"


def test_work_added_by_one_process_is_seen_by_the_other(tmp_path):
    first = MasterHub(tmp_path)
    second = MasterHub(tmp_path)
    created = plan(first, texts=("新活",))["created"][0]
    assert second.claim("slave-b", "B")["id"] == created, "别人入池的活，我这边也要领得到"


def test_a_lease_is_persisted_periodically_not_on_every_heartbeat(tmp_path):
    now = [1000.0]
    hub = MasterHub(tmp_path, clock=lambda: now[0])
    plan(hub, texts=("一",))
    run = hub.poll("slave-a", "S", None)["run"]
    base = hub.store.current_rev()
    for _ in range(4):                      # 8 秒，4 次心跳
        now[0] += 2
        hub.poll("slave-a", "S", None, run=run["id"], epoch=run["epoch"])
    assert hub.store.current_rev() == base, "2 秒一次的心跳每次都写盘，账本会长得很快"
    now[0] += 6                             # 跨过 1/3 个租约（10 秒）
    hub.poll("slave-a", "S", None, run=run["id"], epoch=run["epoch"])
    assert hub.store.current_rev() == base + 1, "但隔一段必须写一次，别的进程才知道它还活着"


def test_another_process_does_not_steal_live_work_because_the_lease_is_visible(tmp_path):
    """别的进程靠账本里的租约判断「这台是不是死了」。

    领取时写的租约是 30 秒；我每 12 秒心跳一次并跨过 10 秒的落盘间隔，
    账本里的租约就跟着往前走。只看领取时那一版的话，另一个进程会以为这批过期了。
    """
    now = [1000.0]
    mine = MasterHub(tmp_path, clock=lambda: now[0])
    plan(mine, texts=("一",))
    run = mine.poll("slave-a", "S", None)["run"]
    # 第二个进程的时钟快 20 秒。
    other = MasterHub(tmp_path, clock=lambda: now[0] + 20)
    assert other.poll("slave-b", "B", None)["run"] is None, "租约还在：别抢"
    now[0] += 12                            # 1012：账本里的租约还剩 18 秒，但它那边是 1032
    mine.poll("slave-a", "S", None, run=run["id"], epoch=run["epoch"])
    # 不落盘的话它看到的是 1030 < 1032，会把这批抢走；落盘了，租约已经是 1042。
    assert other.poll("slave-b", "B", None)["run"] is None, "还活着就还轮不到别人"
    # 我真的不吭声了：租约到期，另一个进程才接手，而且是新的凭据。
    now[0] += 40
    taken = other.poll("slave-b", "B", None)["run"]
    assert taken and taken["id"] == run["id"] and taken["epoch"] > run["epoch"]


def test_replanning_in_another_process_does_not_reset_running_work(tmp_path):
    """内容一样的任务 id 也一样。重复入池在账本里必须认出「已经有了」。

    另一个进程的内存里可能还是「排队中」（它构造得早）；照新建去覆盖，
    就等于把正在算的那条重置回队列、再派一次。
    """
    first = MasterHub(tmp_path)
    made = plan(first, texts=("一",))["created"]
    taken = first.claim("slave-a", "A")
    second = MasterHub(tmp_path)
    second.tasks[made[0]]["state"] = "queued"       # 模拟它手里那份过期的副本

    answer = plan(second, texts=("一",))
    assert answer["created"] == [] and answer["reused"] == 1
    assert second.claim("slave-b", "B") is None, "正在跑的那条不该被重置回队列"
    assert first.claim("slave-a", "A")["id"] == taken["id"], "原来那台手上的活还在"
