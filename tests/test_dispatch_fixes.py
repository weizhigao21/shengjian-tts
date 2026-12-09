"""回归：这次主从优化的几个关键边界。

这些用例只碰 MasterHub 纯标准库部分：不是替代端到端真机验证，而是保证
「失败可重派、旧 run 不串批、旧 spec/坏音频不落账、deadline 会回收」不再
被后续改动悄悄退回去。
"""
from __future__ import annotations

import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.hub import MasterHub
from test_dispatch import Clock, wav_bytes


def _plan(hub, texts, **kwargs):
    kwargs.setdefault("chunk", 1)
    return hub.plan("作品", "voice-1", None, texts,
                    job="job-fix", fingerprint="fp-1", **kwargs)


def test_plan_identity_uses_fingerprint_and_overrides_but_not_title(tmp_path):
    hub = MasterHub(tmp_path)
    first = _plan(hub, [{"idx": 1, "text": "一"}])["created"]
    assert len(first) == 1

    # 同一份内容、只改标题：不算新任务。
    again = hub.plan("另一个标题", "voice-1", None, [{"idx": 1, "text": "一"}],
                     chunk=1, job="job-fix", fingerprint="fp-1")
    assert again["created"] == [] and again["reused"] == 1

    # 参考音频指纹变了：旧任务作废，必须新建。
    changed = hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}],
                       chunk=1, job="job-fix", fingerprint="fp-2")
    assert len(changed["created"]) == 1
    assert hub.tasks[first[0]]["state"] == p.CANCELLED


def test_failed_task_can_be_retried_without_recomputing_receipts(tmp_path):
    hub = MasterHub(tmp_path)
    ident = _plan(hub, [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}],
                  chunk=2)["created"][0]
    task = hub.poll("slave-a", "STUDIO")
    run = task["run"]
    hub.start("slave-a", run["id"], run["epoch"])
    data = wav_bytes(b"one")
    hub.upload("slave-a", run["id"], run["items"][0]["id"], run["epoch"], data,
               hashlib.sha256(data).hexdigest(), spec=run["items"][0]["spec"])
    # 连续失败到判死（单 peer 第二次就会触发「没有其他机器能接」）。
    hub.commit("slave-a", run["id"], run["epoch"], [], "failed", "模型失败")
    second = hub.poll("slave-a", "STUDIO")["run"]
    hub.commit("slave-a", second["id"], second["epoch"], [], "failed", "模型失败")
    assert hub.poll("slave-a", "STUDIO")["run"] is None       # 单 peer 吃满次数，判死
    assert hub.retry([ident]) == 1
    retried = hub.poll("slave-b", "LAPTOP")
    assert retried is not None
    # 已交回的第 1 条不再下发，只重算缺的第 2 条。
    assert len(retried["run"]["items"]) == 1
    assert retried["run"]["items"][0]["idx"] == 2
    assert retried["run"]["epoch"] > run["epoch"]


def test_poll_with_a_lost_run_does_not_snatch_a_new_one(tmp_path):
    hub = MasterHub(tmp_path)
    _plan(hub, [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}])
    first = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", first["id"], first["epoch"])
    hub.cancel_task(first["id"])
    answer = hub.poll("slave-a", "STUDIO", run=first["id"], epoch=first["epoch"])
    assert answer["run"] is None and answer.get("lost") is True
    assert any(task["state"] == p.QUEUED for task in hub.tasks.values())


def test_stale_spec_and_bad_audio_are_refused(tmp_path):
    hub = MasterHub(tmp_path)
    _plan(hub, [{"idx": 1, "text": "一"}])
    run = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", run["id"], run["epoch"])
    item = run["items"][0]
    data = wav_bytes(b"ok")
    digest = hashlib.sha256(data).hexdigest()
    with pytest.raises(ValueError, match="DISPATCH_STALE_SPEC"):
        hub.upload("slave-a", run["id"], item["id"], run["epoch"], data, digest, spec="old")
    bad = b"not a wav"
    with pytest.raises(ValueError, match="DISPATCH_BAD_AUDIO"):
        hub.upload("slave-a", run["id"], item["id"], run["epoch"], bad,
                   hashlib.sha256(bad).hexdigest(), spec=item["spec"])
    answer = hub.upload("slave-a", run["id"], item["id"], run["epoch"], data, digest,
                        spec=item["spec"])
    assert answer["ok"] is True and answer["adopted"] is False


def test_deadline_returns_a_stuck_run_to_the_pool(tmp_path):
    clock = Clock()
    hub = MasterHub(tmp_path, clock=clock, settings={"deadline": 10})
    _plan(hub, [{"idx": 1, "text": "一"}])
    run = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", run["id"], run["epoch"])
    clock.advance(20)
    hub.snapshot()          # snapshot 会触发 _expire
    assert hub.tasks[run["id"]]["state"] == p.QUEUED
    assert hub.poll("slave-b", "LAPTOP") is not None


def test_peer_is_cooled_down_after_three_failures(tmp_path):
    hub = MasterHub(tmp_path)
    tasks = _plan(hub, [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}])["created"]

    # 前两次把第一条在同一台机器上失败掉；第三次 poll 会先判死第一条，
    # 再把第二条交给 A——这一次失败让 peer 累计到 3 次，触发冷却。
    for _ in range(3):
        run = hub.poll("slave-a", "STUDIO")["run"]
        hub.start("slave-a", run["id"], run["epoch"])
        hub.commit("slave-a", run["id"], run["epoch"], [], "failed", "模型失败")
    assert hub.tasks[tasks[0]]["state"] == p.FAILED
    peer = hub.peers["slave-a"]
    assert peer["cooldown_until"] > hub.clock()
    assert hub.poll("slave-a", "STUDIO")["run"] is None

    # 冷却只影响坏机器；另一台从机还能接手。
    other = hub.poll("slave-b", "LAPTOP")["run"]
    assert other is not None and other["id"] == tasks[1]


def test_priority_tasks_go_before_normal_but_keep_fifo(tmp_path):
    hub = MasterHub(tmp_path)
    low = hub.plan("低", "voice-1", None, [{"idx": 1, "text": "低"}],
                   chunk=1, job="j-low")["created"][0]
    high = hub.plan("高", "voice-1", None, [{"idx": 1, "text": "高"}],
                    chunk=1, job="j-high", priority=5)["created"][0]

    run = hub.poll("slave-a", "STUDIO")["run"]
    assert run["id"] == high
    assert hub.tasks[low]["state"] == p.QUEUED

    # 同优先级仍按入池顺序：先派先入池的那条。
    high2 = hub.plan("高2", "voice-1", None, [{"idx": 1, "text": "高2"}],
                     chunk=1, job="j-high2", priority=5)["created"][0]
    other = hub.poll("slave-b", "LAPTOP")["run"]
    assert other["id"] == high2


def test_aging_lets_an_old_low_priority_task_catch_up(tmp_path):
    clock = Clock()
    hub = MasterHub(tmp_path, clock=clock)
    low = hub.plan("低", "voice-1", None, [{"idx": 1, "text": "低"}],
                   chunk=1, job="j-aged")["created"][0]
    clock.advance(900)          # 低优先级任务等满 3 个 aging 周期
    high = hub.plan("高", "voice-1", None, [{"idx": 1, "text": "高"}],
                    chunk=1, job="j-fresh", priority=2)["created"][0]

    run = hub.poll("slave-a", "STUDIO")["run"]
    assert run["id"] == low, "等得够久的低优先级任务应追上新鲜的高优先级任务"
    assert hub.tasks[high]["state"] == p.QUEUED


def test_length_pairing_groups_similar_lengths_when_asked(tmp_path):
    hub = MasterHub(tmp_path)
    texts = [
        {"idx": 1, "text": "七八九十"},
        {"idx": 2, "text": "一"},
        {"idx": 3, "text": "四五六"},
        {"idx": 4, "text": "二三"},
    ]
    created = hub.plan("作品", "voice-1", None, texts, chunk=2,
                       job="j-pair", pair_lengths=True)["created"]
    assert len(created) == 2
    first = {item["idx"] for item in hub.tasks[created[0]]["items"]}
    second = {item["idx"] for item in hub.tasks[created[1]]["items"]}
    assert first == {2, 4}, "短文本应配成同一批，而不是和长文本混在一起"
    assert second == {1, 3}


def test_capacity_prefers_a_task_that_fits_the_peer_batch(tmp_path):
    hub = MasterHub(tmp_path)
    big = hub.plan("大", "voice-1", None,
                   [{"idx": i, "text": f"第{i}段"} for i in range(1, 5)],
                   chunk=4, job="j-big")["created"][0]
    small = hub.plan("小", "voice-1", None,
                     [{"idx": i, "text": f"第{i}段"} for i in range(1, 3)],
                     chunk=2, job="j-small")["created"][0]
    hub.set_peer_limit("slave-a", 2)

    run = hub.poll("slave-a", "STUDIO")["run"]
    assert run["id"] == small, "同优先级下应先派刚好放得进设备批量的任务"
    assert hub.tasks[big]["state"] == p.QUEUED


def test_priority_still_beats_capacity_fit(tmp_path):
    hub = MasterHub(tmp_path)
    big_high = hub.plan("大", "voice-1", None,
                        [{"idx": i, "text": f"第{i}段"} for i in range(1, 5)],
                        chunk=4, job="j-big", priority=5)["created"][0]
    small_low = hub.plan("小", "voice-1", None,
                         [{"idx": i, "text": f"第{i}段"} for i in range(1, 3)],
                         chunk=2, job="j-small")["created"][0]
    hub.set_peer_limit("slave-a", 2)

    run = hub.poll("slave-a", "STUDIO")["run"]
    assert run["id"] == big_high, "容量只是次级排序，不能压过高优先级任务"
    assert hub.tasks[small_low]["state"] == p.QUEUED


def test_gpu_pressure_prefers_a_small_batch(tmp_path):
    hub = MasterHub(tmp_path)
    big = hub.plan("大", "voice-1", None,
                   [{"idx": i, "text": f"第{i}段"} for i in range(1, 5)],
                   chunk=4, job="j-big")["created"][0]
    small = hub.plan("小", "voice-1", None,
                     [{"idx": i, "text": f"第{i}段"} for i in range(1, 3)],
                     chunk=2, job="j-small")["created"][0]
    hub.set_peer_limit("slave-a", 8)
    hub.set_peer_metrics("slave-a", {"gpu": {"gpu_util": 99, "gpu_used_mb": 8000,
                                             "gpu_total_mb": 8192}})

    run = hub.poll("slave-a", "STUDIO")["run"]
    assert run["id"] == small, "显存紧张时先派小批，把余量留给正在跑的段"
    assert hub.tasks[big]["state"] == p.QUEUED


def test_stale_gpu_metrics_do_not_change_order(tmp_path):
    clock = Clock()
    hub = MasterHub(tmp_path, clock=clock)
    big = hub.plan("大", "voice-1", None,
                   [{"idx": i, "text": f"第{i}段"} for i in range(1, 5)],
                   chunk=4, job="j-big")["created"][0]
    small = hub.plan("小", "voice-1", None,
                     [{"idx": i, "text": f"第{i}段"} for i in range(1, 3)],
                     chunk=2, job="j-small")["created"][0]
    hub.set_peer_limit("slave-a", 8)
    hub.set_peer_metrics("slave-a", {"gpu": {"gpu_util": 99, "gpu_used_mb": 8000,
                                             "gpu_total_mb": 8192}})
    clock.advance(p.PEER_METRICS_TTL + 1.0)

    run = hub.poll("slave-a", "STUDIO")["run"]
    assert run["id"] == big, "过期资源快照不应再参与调度"
    assert hub.tasks[small]["state"] == p.QUEUED


def test_cancel_job_takes_a_running_task_away(tmp_path):
    hub = MasterHub(tmp_path)
    ident = _plan(hub, [{"idx": 1, "text": "一"}])["created"][0]
    run = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", run["id"], run["epoch"])
    assert hub.cancel_job("job-fix") == 1
    assert hub.tasks[ident]["state"] == p.CANCELLED
    assert hub.poll("slave-a", "STUDIO", run=run["id"], epoch=run["epoch"])["lost"] is True


def test_four_item_uploads_survive_parallel_writers(tmp_path):
    """P1-6 压测：4 路同时写不同条目，唯一 .part 不能互相踩，回执也不能丢。"""
    hub = MasterHub(tmp_path)
    ident = _plan(hub, [{"idx": i, "text": f"第{i}段"} for i in range(1, 5)],
                  chunk=4)["created"][0]
    run = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", run["id"], run["epoch"])

    def send(item):
        data = wav_bytes(f"parallel-{item['idx']}".encode())
        return hub.upload("slave-a", run["id"], item["id"], run["epoch"], data,
                          hashlib.sha256(data).hexdigest(), spec=item["spec"])

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="upload-test") as pool:
        results = list(pool.map(send, run["items"]))
    assert all(answer["ok"] and not answer["duplicate"] for answer in results)
    assert len(hub.tasks[ident]["received"]) == 4
    assert hub.tasks[ident]["done"] == 4
    assert sorted(answer["index"] for answer in results) == [1, 2, 3, 4]


def test_eight_item_uploads_survive_parallel_writers(tmp_path):
    """P2-4 规模回归：超过 4 路并发时，.part 与回执仍然不能互相踩。"""
    hub = MasterHub(tmp_path)
    ident = _plan(hub, [{"idx": i, "text": f"第{i}段"} for i in range(1, 9)],
                  chunk=8)["created"][0]
    run = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", run["id"], run["epoch"])

    def send(item):
        data = wav_bytes(f"eight-{item['idx']}".encode())
        return hub.upload("slave-a", run["id"], item["id"], run["epoch"], data,
                          hashlib.sha256(data).hexdigest(), spec=item["spec"])

    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="upload-eight") as pool:
        results = list(pool.map(send, run["items"]))
    assert all(answer["ok"] and not answer["duplicate"] for answer in results)
    assert len(hub.tasks[ident]["received"]) == 8
    assert hub.tasks[ident]["done"] == 8
    assert sorted(answer["index"] for answer in results) == list(range(1, 9))


def test_expired_run_keeps_upload_grace_for_the_same_epoch(tmp_path):
    """P1-3：租约到期但已有回执时先 ORPHANED；原从机同 epoch 仍可补传。"""
    clock = Clock()
    hub = MasterHub(tmp_path, clock=clock)
    ident = _plan(hub, [{"idx": 1, "text": "一"}, {"idx": 2, "text": "二"}],
                  chunk=2)["created"][0]
    run = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", run["id"], run["epoch"])
    first = run["items"][0]
    data = wav_bytes(b"first")
    hub.upload("slave-a", run["id"], first["id"], run["epoch"], data,
               hashlib.sha256(data).hexdigest(), spec=first["spec"])

    clock.advance(hub.lease_v3 + 1.0)
    resumed = hub.poll("slave-a", "STUDIO", run=run["id"], epoch=run["epoch"])
    assert resumed["run"]["id"] == run["id"]
    assert hub.tasks[ident]["run_state"] == p.ORPHANED

    second = run["items"][1]
    data2 = wav_bytes(b"second")
    hub.upload("slave-a", run["id"], second["id"], run["epoch"], data2,
               hashlib.sha256(data2).hexdigest(), spec=second["spec"])
    assert len(hub.tasks[ident]["received"]) == 2
    assert hub.commit("slave-a", run["id"], run["epoch"],
                      items=[first["id"], second["id"]])["state"] == p.DONE


def test_local_accept_result_keeps_every_receipt_before_done(tmp_path):
    """8 条异步回填后 report DONE，账本必须仍有 8 条 received。"""
    hub = MasterHub(tmp_path, on_result=lambda task, index, path: {"adopted": False, "reason": "test"})
    assert hub.start_returner()
    items = [{"idx": i, "text": f"第{i}段"} for i in range(1, 9)]
    ident = _plan(hub, items, chunk=8)["created"][0]
    run = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", run["id"], run["epoch"])
    for item in run["items"]:
        data = wav_bytes(str(item["idx"]).encode())
        hub.accept_result("slave-a", run["id"], item["idx"], data,
                          hashlib.sha256(data).hexdigest(), wait_adoption=False)
    hub.report("slave-a", run["id"], p.DONE, 8, 8)
    with hub.lock:
        task = hub.tasks[ident]
        assert task["state"] == p.DONE
        assert len(task["received"]) == 8


def test_local_accept_result_returns_before_the_adoption_finishes(tmp_path):
    """本机工人也不能一条条等采纳；否则 8 条回传会串行堵住本地引擎。"""
    started = threading.Event()
    release = threading.Event()

    def slow_adopt(task, index, path):
        started.set()
        release.wait(2.0)
        return {"adopted": True, "reason": "", "audio": "adopted.wav"}

    hub = MasterHub(tmp_path, on_result=slow_adopt)
    assert hub.start_returner()
    ident = _plan(hub, [{"idx": 1, "text": "一"}])["created"][0]
    run = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", run["id"], run["epoch"])
    data = wav_bytes(b"local-async")
    answer = hub.accept_result("slave-a", run["id"], 1, data,
                               hashlib.sha256(data).hexdigest(),
                               wait_adoption=False)

    assert answer["ok"] is True and answer["queued"] is True
    assert answer["adopted"] is False
    assert started.wait(1.0), "本机回填没有进入后台队列"
    release.set()
    deadline = time.time() + 2.0
    while time.time() < deadline and hub.snapshot()["returner"]["pending"]:
        time.sleep(0.02)
    assert hub.tasks[ident]["adopted_count"] == 1
    assert hub.tasks[ident]["received"][run["items"][0]["id"]]["adoption"] == "adopted"


def test_http_upload_returns_before_the_adoption_finishes(tmp_path):
    """回填不能堵在 HTTP 响应里：从机最后一条上传要立刻放 GPU 接下一包。"""
    started = threading.Event()
    release = threading.Event()

    def slow_adopt(task, index, path):
        started.set()
        release.wait(2.0)
        return {"adopted": True, "reason": "", "audio": "adopted.wav"}

    hub = MasterHub(tmp_path, on_result=slow_adopt)
    assert hub.start_returner()
    ident = _plan(hub, [{"idx": 1, "text": "一"}])["created"][0]
    run = hub.poll("slave-a", "STUDIO")["run"]
    hub.start("slave-a", run["id"], run["epoch"])
    item = run["items"][0]
    data = wav_bytes(b"async")
    answer = hub.upload("slave-a", run["id"], item["id"], run["epoch"], data,
                        hashlib.sha256(data).hexdigest(), spec=item["spec"],
                        wait_adoption=False)

    assert answer["ok"] is True and answer["queued"] is True
    assert answer["adopted"] is None
    assert started.wait(1.0), "后台回填没有启动"
    # 回填还卡着时，commit 仍应按「文件到齐」完成，从机才能立刻领下一包。
    assert hub.commit("slave-a", run["id"], run["epoch"], items=[item["id"]])["state"] == p.DONE
    release.set()
    deadline = time.time() + 2.0
    while time.time() < deadline and hub.snapshot()["returner"]["pending"]:
        time.sleep(0.02)
    assert hub.tasks[ident]["adopted_count"] == 1
    assert hub.tasks[ident]["received"][item["id"]]["adoption"] == "adopted"
