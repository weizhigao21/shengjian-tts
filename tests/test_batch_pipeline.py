"""批量流水线预取：下一批在上一批入库之前就交给 GPU，且任何时候都不丢段。"""
from pathlib import Path
import time

import pytest

from voice_workbench.config import ConfigStore
from voice_workbench.manager import Manager
from voice_workbench.store import Store
from test_batch_inference import BatchProbe, assets
from test_service import ControlledRunner, make_wave


def settle(store, job_id, expected=("done",), timeout=30):
    """等任务落到某个状态：`wait_job` 的 5 秒在多线程交接里太紧。"""
    deadline = time.monotonic() + timeout
    job = None
    while time.monotonic() < deadline:
        job = store.get(job_id)
        if job and job["status"] in expected:
            return job
        time.sleep(.02)
    raise AssertionError(f"任务没有落到 {expected}：{job}")


def wait_prefetch(manager, timeout=10):
    """等预取线程把下一批备出来；备不出来就直接失败，别默默退回串行。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = manager.batch.pipeline.peek()
        if item is not None:
            return item
        time.sleep(.02)
    raise AssertionError(f"没有预取出下一批：{manager.batch.pipeline.snapshot()}")


class PipelineProbe(BatchProbe):
    """假批量进程：`submit` 只写请求，`collect` 才给答案。

    真管道里 wav 是 worker 在答案之前落盘的，这里同样在 submit 就写好；两次
    调用之间留 `gap` 秒，模拟 GPU 还在算——那正是预取要利用的时间窗。
    """

    def __init__(self, gap=0.4):
        super().__init__()
        self.gap = gap
        self.events = []
        self.fail_collect = False
        self.reject = False

    def ready(self, settings, signature):
        return self.loaded and self.process is not None

    def submit(self, settings, signature, payload, force=False):
        if self.reject:
            return None
        count = len(payload['items'])
        self.events.append(("submit", count, time.monotonic()))
        for item in payload['items']:
            make_wave(Path(item['output']))
        self.process = SimpleProcess()
        self.loaded, self.unloaded = True, False
        self.key = signature
        self.last_used = time.monotonic()
        return {"count": count}

    def collect(self, handle, cancelled, timeout):
        deadline = time.monotonic() + self.gap
        while time.monotonic() < deadline:
            if cancelled.is_set():
                self.events.append(("collect", handle["count"], time.monotonic()))
                raise RuntimeError('cancelled')
            time.sleep(.01)
        # 时间戳记在答案到手那一刻：要比较的是「下一批写进管道」和「上一批入库」
        # 谁先谁后，起点没有意义。
        self.events.append(("collect", handle["count"], time.monotonic()))
        if self.fail_collect:
            raise RuntimeError('CUDA out of memory')
        return {'ok': True, 'count': handle['count'], 'warm_model': True, 'prompt_cache_hit': True}

    def generate(self, settings, signature, payload, cancelled, timeout):
        """老接口：写了就等。留着它是为了确认退回串行也算得完。"""
        return self.collect(self.submit(settings, signature, payload), cancelled, timeout)


class SimpleProcess:
    def poll(self):
        return None


@pytest.fixture
def pipeline_manager(tmp_path, monkeypatch):
    monkeypatch.setattr('voice_workbench.discovery.discover_yovoice', lambda _: [])
    monkeypatch.delenv('SHENGJIAN_BATCH_PIPELINE', raising=False)
    voice, settings = assets(tmp_path)
    data = tmp_path / 'data'
    ConfigStore(data).save_voice(voice)
    native = ControlledRunner()
    manager = Manager(data, native)
    manager.batch.settings = settings
    manager.batch.reason = ''
    probe = PipelineProbe()
    manager.batch.process = probe
    yield manager, native, probe
    manager.close()


def timeline(probe, commits):
    """把「写入管道」和「入库提交」按时间排在一起，顺序对不对一眼可见。"""
    merged = [(stamp, kind, count) for kind, count, stamp in probe.events]
    merged += [(stamp, 'commit', count) for count, stamp in commits]
    return [kind for _, kind, _ in sorted(merged, key=lambda row: row[0])]


def watch_commits(manager):
    """在 `_commit_batch` 出口记一笔：证明交 GPU 是排在入库前面还是后面。"""
    recorded, original = [], manager._commit_batch

    def wrapped(slot, prepared, answer):
        result = original(slot, prepared, answer)
        recorded.append((len(prepared['items']), time.monotonic()))
        return result
    manager._commit_batch = wrapped
    return recorded


def texts(count, prefix="句子"):
    # 长度一致，合批顺序才只由 idx 决定，不受长度分组干扰。
    unit = "这段话要说得足够长一些"
    return [f"{prefix}{index}：{unit * 4}" for index in range(1, count + 1)]


def test_next_batch_reaches_the_gpu_before_the_last_one_is_committed(pipeline_manager):
    manager, native, probe = pipeline_manager
    commits = watch_commits(manager)
    job_id = manager.submit('流水线', 'qwen', [{'voice_id': 'qwen', 'text': text} for text in texts(8)])
    done = settle(manager.store, job_id, ('done',))
    assert all(s['status'] == 'done' for s in done['segments'])
    assert not native.calls, "预取不该把任何一段挤到原生引擎"
    assert all(s['attempts'] == 1 for s in done['segments'])
    sequence = timeline(probe, commits)
    assert sequence.count('submit') == sequence.count('collect') == sequence.count('commit')
    first_commit = sequence.index('commit')
    assert 'submit' in sequence[:first_commit], sequence
    # 关键证据：下一批写进管道，排在上一批入库之前——显卡不用等收尾。
    assert sequence.index('submit', 1) < first_commit, sequence
    assert ('submit', 'commit') in list(zip(sequence, sequence[1:])), sequence
    assert [s['inference'] for s in done['segments'] if s['inference'].get('pipelined')], \
        "应该有批次是预取上来的"
    handoff = [s['inference']['handoff_seconds'] for s in done['segments'] if s['inference'].get('pipelined')]
    assert handoff and max(handoff) < 0.2, handoff


def test_prefetched_batch_is_not_run_when_the_user_cancels_it(pipeline_manager):
    manager, native, probe = pipeline_manager
    job_id = manager.submit('取消预取', 'qwen', [{'voice_id': 'qwen', 'text': t} for t in texts(6)])
    held = wait_prefetch(manager)
    pending = {i['idx'] for i in held['items']}
    submitted = len([e for e in probe.events if e[0] == 'submit'])
    manager.cancel(job_id)
    job = settle(manager.store, job_id, ('cancelled',))
    statuses = {s['idx']: s['status'] for s in job['segments']}
    for idx in pending:
        assert statuses[idx] == 'cancelled', statuses
    # 取消之后不许再把新的批交给显卡。
    time.sleep(.6)
    assert len([e for e in probe.events if e[0] == 'submit']) == submitted, probe.events


def test_hard_pause_returns_the_prefetched_batch_to_the_queue(pipeline_manager):
    manager, native, probe = pipeline_manager
    # 把首批的「显卡时间」拉长，确保暂停一定落在「预取批已备好、还没交接」这一秒里。
    probe.gap = 1.2
    job_id = manager.submit('暂停预取', 'qwen', [{'voice_id': 'qwen', 'text': t} for t in texts(6)])
    held = wait_prefetch(manager)
    pending = [i['idx'] for i in held['items']]
    generation = held['items'][0]['generation']
    manager.pause(job_id, generation, True, hard=True)
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and manager.batch.pipeline.snapshot()['ready']:
        time.sleep(.05)
    snapshot = manager.batch.pipeline.snapshot()
    assert snapshot['ready'] is False, f"预取批该被退回队列：{snapshot}"
    assert snapshot['dropped'] >= 1, snapshot
    with manager.store.lock, manager.store.db:
        rows = manager.store.db.execute(
            "SELECT idx, status, queue_paused FROM segments WHERE job_id=?", (job_id,)).fetchall()
    state = {row['idx']: (row['status'], row['queue_paused']) for row in rows}
    for idx in pending:
        assert state[idx] == ('queued', 1) or state[idx][0] == 'running', state
    assert not any(status == 'done' for idx, status in state.items() if idx in pending)
    manager.pause(job_id, generation, False)
    done = settle(manager.store, job_id, ('done',), timeout=40)
    assert all(s['status'] == 'done' for s in done['segments'])


def test_failure_after_handoff_does_not_lose_the_next_batch(pipeline_manager):
    manager, native, probe = pipeline_manager
    job_id = manager.submit('失败预取', 'qwen', [{'voice_id': 'qwen', 'text': t} for t in texts(8)])
    wait_prefetch(manager)
    probe.fail_collect = True
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        job = manager.store.get(job_id)
        if all(s['status'] in ('queued', 'failed', 'done') for s in job['segments']):
            break
        time.sleep(.05)
    job = manager.store.get(job_id)
    running = [s['idx'] for s in job['segments'] if s['status'] == 'running']
    assert not running, f"失败之后还有段卡在 running：{running}"
    probe.fail_collect = False
    done = settle(manager.store, job_id, ('done',), timeout=40)
    assert all(s['status'] == 'done' for s in done['segments'])


def test_process_without_submit_keeps_the_serial_path(pipeline_manager):
    manager, native, probe = pipeline_manager
    probe.submit = None            # 只认老接口的进程：不许领活、不许交接
    job_id = manager.submit('串行', 'qwen', [{'voice_id': 'qwen', 'text': t} for t in texts(6)])
    done = settle(manager.store, job_id, ('done',))
    assert all(s['status'] == 'done' for s in done['segments'])
    assert all(not s['inference'].get('pipelined') for s in done['segments'])
    snapshot = manager.batch.pipeline.snapshot()
    assert snapshot['prepared'] == 0 and snapshot['ready'] is False


def test_environment_switch_turns_the_pipeline_off(pipeline_manager, monkeypatch):
    manager, native, probe = pipeline_manager
    monkeypatch.setenv('SHENGJIAN_BATCH_PIPELINE', '0')
    job_id = manager.submit('开关', 'qwen', [{'voice_id': 'qwen', 'text': t} for t in texts(6)])
    done = settle(manager.store, job_id, ('done',))
    assert all(s['status'] == 'done' for s in done['segments'])
    assert all(not s['inference'].get('pipelined') for s in done['segments'])
    assert manager.batch.pipeline.snapshot()['enabled'] is False


def test_health_reports_the_prefetch_state(pipeline_manager):
    manager, native, probe = pipeline_manager
    snapshot = manager.status()['inference']['pipeline']
    assert set(snapshot) >= {'enabled', 'ready', 'job_id', 'indices', 'prepared', 'dropped', 'reason'}
    assert snapshot['enabled'] is True


def test_shutdown_returns_a_held_batch_to_the_queue(pipeline_manager):
    manager, native, probe = pipeline_manager
    job_id = manager.submit('停机', 'qwen', [{'voice_id': 'qwen', 'text': t} for t in texts(6)])
    held = wait_prefetch(manager)
    pending = [i['idx'] for i in held['items']]
    # 只走停机时的那一段收尾：整只 manager 关掉会把库一起关了，查不到状态。
    manager.batch.pipeline.stop()
    manager.batch.pipeline.drain()
    with manager.store.lock, manager.store.db:
        rows = manager.store.db.execute(
            "SELECT idx, status FROM segments WHERE job_id=?", (job_id,)).fetchall()
    state = {row['idx']: row['status'] for row in rows}
    for idx in pending:
        assert state[idx] != 'running', f"停机后 {idx} 还挂在 running：{state}"


def test_running_rows_filter_ignores_cancelled_paused_and_other_generations(tmp_path):
    store = Store(tmp_path / 'data')
    job_id = store.create('复查', {'id': 'qwen'}, 'f' * 64, [{'text': '一'}, {'text': '二'}, {'text': '三'}])
    pairs = {(job_id, 1), (job_id, 2), (job_id, 3)}
    with store.lock, store.db:
        store.db.execute("UPDATE segments SET status='running' WHERE job_id=?", (job_id,))
        store.db.execute("UPDATE segments SET status='cancelled' WHERE job_id=? AND idx=2", (job_id,))
        store.db.execute("UPDATE segments SET queue_paused=1 WHERE job_id=? AND idx=3", (job_id,))
    assert store.running_rows(pairs, {1}) == {(job_id, 1)}
    assert store.running_rows(pairs, {2}) == set()
    assert store.running_rows(set(), {1}) == set()
