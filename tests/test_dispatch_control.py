"""P0：暂停/取消必须真的停到执行端。

- 从机的 `ManagerRuntime.cancel` 不能再只改 store：必须走 `Manager.cancel`，
  否则 GPU 上正在跑的这一批会继续算完。
- 任务池支持全局/作品级暂停：暂停后不再发新活；hard 暂停把在跑的批换 epoch
  放回队列，从机下一次 poll 收到 lost。
- 恢复作品时，仍被池子占着的 idx 要继续对本机队列暂停，避免两边重复计算。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from voice_workbench.dispatch.hub import MasterHub
from voice_workbench.dispatch.manager_runtime import ManagerRuntime
from voice_workbench.manager import Manager
from voice_workbench.store import Store


class FakeManager:
    def __init__(self):
        self.cancelled = []

    def cancel(self, job_id):
        self.cancelled.append(job_id)


class FakeHub:
    def __init__(self):
        self.calls = []

    def pause_job(self, job, hard=False):
        self.calls.append(("pause", job, hard))
        return 0

    def resume_job(self, job):
        self.calls.append(("resume", job))

    def dispatched_items(self):
        return {"job-1": [1]}

    def active_items(self):
        return {"job-1": [1]}


def test_runtime_cancel_delegates_to_manager_cancel():
    manager = FakeManager()
    ManagerRuntime(manager).cancel("job-1")
    assert manager.cancelled == ["job-1"], "只改 store 不够，必须让 Manager 停掉当前批"


def test_hub_pause_stops_new_work_and_resume_continues(tmp_path):
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["一", "二"], job="job-1", chunk=1)

    first = hub.poll("slave-a", "A", ["voice-1"])
    assert first["run"] is not None

    hub.pause()
    blocked = hub.poll("slave-b", "B", ["voice-1"])
    assert blocked["run"] is None and blocked["paused"] is True

    hub.resume()
    resumed = hub.poll("slave-b", "B", ["voice-1"])
    assert resumed["run"] is not None


def test_hub_hard_pause_requeues_running_and_slave_sees_lost(tmp_path):
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["一", "二"], job="job-1", chunk=1)
    first = hub.poll("slave-a", "A", ["voice-1"])
    run = first["run"]

    assert hub.pause(hard=True) == 1
    task = next(item for item in hub.task_list() if item["id"] == run["id"])
    assert task["state"] == "queued" and task["slave"] == ""
    assert task["epoch"] == run["epoch"] + 1

    lost = hub.poll("slave-a", "A", ["voice-1"], run=run["id"], epoch=run["epoch"])
    assert lost.get("lost") is True
    hub.resume()


def test_hub_job_pause_only_blocks_that_job(tmp_path):
    hub = MasterHub(tmp_path)
    hub.plan("A", "voice-1", None, ["a"], job="job-a", chunk=1)
    hub.plan("B", "voice-1", None, ["b"], job="job-b", chunk=1)

    hub.pause_job("job-a")
    answer = hub.poll("slave-a", "A", ["voice-1"])
    assert answer["run"] is not None and answer["run"]["job"] == "job-b"

    hub.resume_job("job-a")


def test_resume_generation_keeps_dispatched_segments_paused(tmp_path):
    store = Store(tmp_path)
    job = store.create("作品", {"id": "voice-1"}, "fp-1",
                       [{"text": "一"}, {"text": "二"}, {"text": "三"}])
    store.pause_generation(job, 1, True)

    store.pause_generation(job, 1, False, keep_paused=[1])
    paused = [item["queue_paused"] for item in store.get(job)["segments"]]
    assert paused == [1, 0, 0], "仍在池子里的 idx 不能跟着恢复"


def test_a_dispatch_pause_is_released_once_the_pool_has_nothing_left(tmp_path):
    """池子里已经没有任务占着的片段，不能继续以「派活暂停」把本地队列堵死。

    真实账本里这样卡过 5000 多段：池子空了，片段 `queue_paused=1`，本地不取、
    从机也不再派，只能等用户手动清空任务池。
    """
    store = Store(tmp_path)
    job = store.create("作品", {"id": "voice-1"}, "fp-1",
                       [{"text": "一"}, {"text": "二"}, {"text": "三"}])

    store.pause_generation(job, 1, True)
    assert store.release_orphan_pauses({}) == 0, "用户自己按的暂停不能动"

    store.pause_generation(job, 1, False)
    store.pause_segments(job, [2], True)
    assert store.release_orphan_pauses({job: [2]}) == 0, "还被池子占着的不能放开"
    assert store.release_orphan_pauses({}) == 1, "池子空了就该还给本地队列"
    assert [item["queue_paused"] for item in store.get(job)["segments"]] == [0, 0, 0]
    assert store.next(job) is not None, "放开之后本地队列必须真的能捡到活"


def test_reconcile_releases_segments_whose_tasks_all_ended(tmp_path):
    """账本里全是历史任务（done/cancelled）时，`hold=False` 必须把片段还给本地。

    真实数据里卡住 5000 多段的直接原因：`dispatched_items()` 把历史任务也算成
    「有人占着」，于是核对永远释放 0 条。`hold=False` 是用户显式「清空池子」的
    语义——活回到本机；启动那条路走 `hold`，见下面两个用例。
    """
    store = Store(tmp_path)
    job = store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}, {"text": "二"}])
    store.pause_segments(job, [1, 2], True)
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], job=job)
    task = hub.claim("slave-a", "A")
    hub.cancel_task(task["id"])

    manager = object.__new__(Manager)
    manager.store = store
    manager.lock = threading.RLock()
    manager.wake = threading.Event()
    manager.config = SimpleNamespace(dispatch_release_on_start=lambda: "local")
    manager.handoff = SimpleNamespace(hub=hub)

    assert manager.reconcile_paused() == 2
    assert [item["queue_paused"] for item in store.get(job)["segments"]] == [0, 0]
    assert store.next(job) is not None


def test_reconcile_keeps_segments_a_live_task_still_covers(tmp_path):
    """还在池子里排队的段不能放开：否则本地和从机会同时算同一段。"""
    store = Store(tmp_path)
    job = store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}, {"text": "二"}])
    store.pause_segments(job, [1, 2], True)
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], job=job)

    manager = object.__new__(Manager)
    manager.store = store
    manager.lock = threading.RLock()
    manager.wake = threading.Event()
    manager.config = SimpleNamespace(dispatch_release_on_start=lambda: "local")
    manager.handoff = SimpleNamespace(hub=hub)

    assert manager.reconcile_paused() == 1
    assert [item["queue_paused"] for item in store.get(job)["segments"]] == [1, 0]


def test_startup_reconcile_holds_leftovers_instead_of_generating(tmp_path):
    """默认（hold）模式下，无人认领的派活段只是「待处理」，不能变成生成指令。

    0.19.14 的启动兜底一次放开 5475 段，本地队列每 0.1 秒轮询一次、不等人点
    生成，于是程序自己烧了一下午显卡。救活与开算是两件事。
    """
    store = Store(tmp_path)
    job = store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}, {"text": "二"}])
    store.pause_segments(job, [1, 2], True)

    manager = object.__new__(Manager)
    manager.store = store
    manager.lock = threading.RLock()
    manager.wake = threading.Event()
    manager.config = SimpleNamespace(dispatch_release_on_start=lambda: "hold")
    manager.handoff = SimpleNamespace(hub=MasterHub(tmp_path / "dispatch"))

    assert manager.reconcile_paused() == 2
    segments = store.get(job)["segments"]
    assert [item["queue_paused"] for item in segments] == [1, 1], "按住：不能变成自动开算"
    assert {item["pause_reason"] for item in segments} == {"stale"}, "要看得见，不能隐形卡死"
    assert store.next(job) is None, "遗留段不能立刻被本地队列取走"
    assert not manager.wake.is_set(), "hold 模式不该把队列叫醒"
    assert manager.stale_segments()["count"] == 2


def test_leftovers_released_by_an_older_build_are_held_again(tmp_path):
    """上一版已经把暂停标记清掉的派活段，靠账本证据重新按住。

    0.19.13/0.19.14 的兜底把 `pause_reason` 写成了空，单看片段行分不出
    「用户本来就想在本机排队」与「这是派给从机的」；派活账本是唯一还能说清
    来路的记录。
    """
    store = Store(tmp_path)
    job = store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}, {"text": "二"}])
    store.pause_segments(job, [1, 2], True)
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], job=job)
    task = hub.claim("slave-a", "A")
    hub.cancel_task(task["id"])
    # 模拟 0.19.14 已经跑过一次兜底：标记被清空，两段现在都躺在本地队列里。
    assert store.release_orphan_pauses({}) == 2

    manager = object.__new__(Manager)
    manager.store = store
    manager.lock = threading.RLock()
    manager.wake = threading.Event()
    manager.config = SimpleNamespace(dispatch_release_on_start=lambda: "hold")
    manager.handoff = SimpleNamespace(hub=hub)

    assert manager.reconcile_paused() == 1, "只有账本证明派出去过的段才被按住"
    segments = {item["idx"]: item for item in store.get(job)["segments"]}
    assert segments[1]["pause_reason"] == "stale"
    assert segments[2]["pause_reason"] is None and segments[2]["queue_paused"] == 0
    taken_job, item = store.next(job)
    assert item["idx"] == 2, "没派活证据的那一段仍按用户自己的排队处理"


def test_local_retry_after_a_discard_is_not_held_again(tmp_path):
    """用户后来在本机点过重试/继续生成的，不能被启动兜底再次按住。"""
    store = Store(tmp_path)
    job = store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}])
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], job=job)
    task = hub.claim("slave-a", "A")
    hub.cancel_task(task["id"])
    # Windows 的 time.time() 约 15.6ms 一跳：撤销与本机重试落在同一跳时，
    # 「晚于撤销」会变成「等于撤销」，判据就只是在掷硬币。拉开一个跳再往下走。
    time.sleep(0.05)
    # 归还本地（清空池子 / 继续生成 / 重试 都算一次本地请求）
    store.pause_segments(job, [1], True)
    store.pause_segments(job, [1], False)

    manager = object.__new__(Manager)
    manager.store = store
    manager.lock = threading.RLock()
    manager.wake = threading.Event()
    manager.config = SimpleNamespace(dispatch_release_on_start=lambda: "hold")
    manager.handoff = SimpleNamespace(hub=hub)

    assert manager.reconcile_paused() == 0, "本地请求晚于派活撤销，用户的话算数"
    assert store.next(job) is not None


def test_stale_segments_can_be_released_or_cancelled(tmp_path):
    """遗留段只有两个出口：在本机生成 / 取消这些段。"""
    store = Store(tmp_path)
    job = store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "一"}, {"text": "二"}])
    store.pause_segments(job, [1, 2], True)
    assert store.release_orphan_pauses({}, hold=True) == 2

    manager = object.__new__(Manager)
    manager.store = store
    manager.lock = threading.RLock()
    manager.wake = threading.Event()

    summary = manager.stale_segments()
    assert summary["count"] == 2 and summary["works"] == 1
    assert summary["jobs"][0]["job_id"] == job

    assert manager.release_stale() == 2
    segments = store.get(job)["segments"]
    assert all(item["queue_paused"] == 0 for item in segments)
    assert all(item["local_request"] for item in segments), "放行要记成一次本地请求"
    old = time.time() - 600          # 派活任务是在放行之前被撤掉的
    assert store.release_orphan_pauses({}, hold=True,
                                       stranded={job: {1: old, 2: old}}) == 0, \
        "放行过的段下次启动不能再被按住"
    taken_job, item = store.next(job)
    assert taken_job["id"] == job, "放行后本地队列必须真的能捡到活"
    store.finish(job, item["idx"])

    store.pause_segments(job, [2], True)
    assert store.release_orphan_pauses({}, hold=True) == 1
    assert manager.cancel_stale() == 1
    assert store.get(job)["segments"][1]["status"] == "cancelled"
    assert manager.stale_segments()["count"] == 0


def test_manager_pause_wires_hub_and_local_queue(tmp_path):
    store = Store(tmp_path)
    job = store.create("作品", {"id": "voice-1"}, "fp-1",
                       [{"text": "一"}, {"text": "二"}])
    hub = FakeHub()
    manager = object.__new__(Manager)
    manager.store = store
    manager.lock = threading.RLock()
    manager.wake = threading.Event()
    manager.handoff = SimpleNamespace(hub=hub)
    hub.dispatched_items = lambda: {job: [1]}
    hub.active_items = lambda: {job: [1]}

    manager.pause(job, 1, True, hard=True)
    assert ("pause", job, True) in hub.calls
    assert all(item["queue_paused"] for item in store.get(job)["segments"])

    manager.pause(job, 1, False)
    assert ("resume", job) in hub.calls
    paused = [item["queue_paused"] for item in store.get(job)["segments"]]
    assert paused == [1, 0], "idx 1 还在池子里，恢复后本机仍要跳过它"


def test_hidden_batch_claims_across_requests(tmp_path):
    """两个外部 batch 请求可以合成一次 GPU batch，结果仍回各自 job。"""
    store = Store(tmp_path)
    voice = {"id": "voice-1", "language": "zh"}
    first_job = store.create("批量 A", voice, "fp-1", [{"text": "一"}, {"text": "二"}],
                             dispatch_hidden=True)
    second_job = store.create("批量 B", voice, "fp-1", [{"text": "三"}, {"text": "四"}],
                              dispatch_hidden=True)

    job, first = store.next(job_id=first_job)
    selected = store.claim_batch(job, first, lambda item: True, limit=4, max_chars=1000, minimum=2)

    assert {item["job_id"] for item in selected} == {first_job, second_job}
    assert len(selected) == 4
    assert all(item["status"] == "running" for item in selected)
    assert store.get(second_job)["status"] == "running"
    assert all(row["status"] == "running" for row in store.get(second_job)["segments"])


def test_hidden_batches_rotate_after_a_batch_is_served(tmp_path):
    """大请求先到，也不能把后面的小请求一直饿着。"""
    store = Store(tmp_path)
    voice = {"id": "voice-1", "language": "zh"}
    big = store.create("大批量", voice, "fp-1", [{"text": f"大{i}"} for i in range(8)],
                       dispatch_hidden=True)
    small = store.create("小批量", voice, "fp-1", [{"text": "小"}], dispatch_hidden=True)
    store.db.execute("UPDATE jobs SET created=created-10 WHERE id=?", (big,))

    job, first = store.next()
    assert job["id"] == big
    store.claim_batch(job, first, lambda item: True, limit=8, max_chars=10000, minimum=2)

    job, first = store.next()
    assert job["id"] == small, "大请求服务过一批后应轮转到小请求"


def test_visible_and_hidden_jobs_round_robin_after_one_batch(tmp_path):
    """可见的长工作流不能把刚领的本机派活单压住几分钟。"""
    store = Store(tmp_path)
    voice = {"id": "voice-1", "language": "zh"}
    visible = store.create("可见长任务", voice, "fp-1",
                           [{"text": f"可见{i}"} for i in range(16)], record_only=True)
    hidden = store.create("本机派活", voice, "fp-1", [{"text": "派活"}],
                          dispatch_hidden=True)
    store.db.execute("UPDATE jobs SET created=created-10 WHERE id=?", (visible,))

    job, first = store.next()
    assert job["id"] == visible
    store.claim_batch(job, first, lambda item: True, limit=8, max_chars=10000, minimum=2)

    job, first = store.next()
    assert job["id"] == hidden, "可见任务服务过一批后必须轮到派活单"


def test_batch_pause_does_not_freeze_user_works(tmp_path):
    """对外批量暂停只动 hidden job；用户作品不能被顺手冻住。"""
    store = Store(tmp_path)
    user = store.create("作品", {"id": "voice-1"}, "fp-1", [{"text": "用户"}])
    hidden = store.create("批量", {"id": "voice-1"}, "fp-1", [{"text": "批量"}],
                          dispatch_hidden=True)
    hub = MasterHub(tmp_path)
    hub.plan("作品", "voice-1", None, ["用户"], job=user, chunk=1)
    hub.plan("批量", "voice-1", None, ["批量"], job=hidden, chunk=1)
    hub.poll("slave-a", "A", ["voice-1"])
    hub.poll("slave-b", "B", ["voice-1"])

    manager = object.__new__(Manager)
    manager.store = store
    manager.lock = threading.RLock()
    manager.wake = threading.Event()
    manager.active = {}
    manager.handoff = SimpleNamespace(hub=hub)

    manager.pause_batches(True, hard=True)

    assert hub.paused is False, "全局批量暂停不能按任务池总闸"
    assert all(item["queue_paused"] == 0 for item in store.get(user)["segments"])
    assert all(item["queue_paused"] == 1 for item in store.get(hidden)["segments"])

    manager.pause_batches(False)
    assert all(item["queue_paused"] == 0 for item in store.get(hidden)["segments"])
    assert all(item["queue_paused"] == 0 for item in store.get(user)["segments"]), \
        "恢复隐藏批量时不能把池子里用户作品的段再按回去"


def test_batch_view_reports_pause_for_a_local_single_item_batch(tmp_path):
    """本机只有一条、正在跑、没有 queued 行时，也要显示 paused。"""
    store = Store(tmp_path)
    job = store.create("批量", {"id": "voice-1"}, "fp-1", [{"text": "一"}],
                       dispatch_hidden=True)
    manager = object.__new__(Manager)
    manager.store = store
    manager.batches_paused = False
    manager.handoff = SimpleNamespace(hub=SimpleNamespace(
        dispatched_items=lambda: {}, active_items=lambda: {}, paused_jobs={job}))

    assert manager.batch_pause_state(job) == {"dispatched": False, "paused": True}


def test_agent_honors_a_pause_command_without_waiting_for_lost(tmp_path):
    from voice_workbench.dispatch.agent import Agent

    class Runtime:
        def __init__(self):
            self.cancelled = []
            self.manager = SimpleNamespace(
                root=tmp_path,
                config=SimpleNamespace(dispatch_settings=lambda: {"max_runs_per_peer": 1}),
            )

        def submit(self, title, voice, overrides, texts):
            return "job-1"

        def progress(self, job_id):
            return {"status": "running", "completed": 0, "segments": []}

        def cancel(self, job_id):
            self.cancelled.append(job_id)

        def voices(self):
            return []

        def warm(self):
            return False

    runtime = Runtime()
    agent = Agent(runtime)
    agent.master = "127.0.0.1:9000"
    agent._start = lambda run: None
    run = {"id": "run-1", "epoch": 1, "title": "暂停测试", "voice": "v",
           "overrides": None, "items": [{"id": "item-1", "text": "一"}]}
    agent._poll = lambda **kwargs: {"run": run, "commands": [
        {"action": "pause", "reason": "主电脑暂停了任务池"}]}

    agent._run_task_v3(run)

    assert runtime.cancelled == ["job-1"], "命令到了也要停本地 GPU，不能等 lost"


def test_agent_stop_cancels_the_local_job_it_left_running(tmp_path):
    """从机窗口点停止：轮询线程退出还不够，已提交到本机 Manager 的 job 也要停。"""
    from voice_workbench.dispatch.agent import Agent

    class Runtime:
        def __init__(self):
            self.cancelled = []
            self.manager = SimpleNamespace(
                root=tmp_path,
                config=SimpleNamespace(dispatch_settings=lambda: {"max_runs_per_peer": 1}),
            )

        def cancel(self, job_id):
            self.cancelled.append(job_id)

        def voices(self):
            return []

        def warm(self):
            return False

    runtime = Runtime()
    agent = Agent(runtime)
    agent.master = "127.0.0.1:9000"
    agent._write_state({"id": "run-1", "epoch": 3}, "job-1", [{"id": "item-1", "text": "一"}])

    agent.stop()

    assert runtime.cancelled == ["job-1"]
    assert agent._load_state() == {}, "停止后不能留下会被下一次启动续跑的断点"
