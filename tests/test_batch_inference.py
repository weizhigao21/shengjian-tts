"""Real queue/HTTP/IPC with isolated audio; SDK contract tests do not fake throughput."""
from contextlib import nullcontext
from copy import deepcopy
import json
from pathlib import Path
import queue
import sys
import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from voice_workbench.api import create_app
from voice_workbench.batch_inference.backend import BatchBackend
from voice_workbench.batch_inference.policy import model_signature
from voice_workbench.batch_inference.process import BatchProcess, PROCESS_GRACE
from voice_workbench.batch_inference.qwen_worker import QwenEngine
from voice_workbench.batch_inference.schemas import BatchSettings
from voice_workbench.config import ConfigStore
from voice_workbench.errors import VoiceError
from voice_workbench.manager import Manager
from test_inline_generation import index_voice
from test_model_capabilities import gguf
from test_service import ControlledRunner, make_wave, wait_job


class PromptStub:
    """Stands in for a tensor: the cache only needs device and detach/cpu."""

    def __init__(self, value):
        self.value, self.device = value, 'cpu'

    def detach(self):
        return self

    def cpu(self):
        return self

    def to(self, device):
        return self


class PromptItem:
    """Module level so the fake torch.save below can pickle it."""

    def __init__(self, ref_code, ref_spk_embedding, x_vector_only_mode, icl_mode, ref_text=None):
        self.ref_code, self.ref_spk_embedding = ref_code, ref_spk_embedding
        self.x_vector_only_mode, self.icl_mode, self.ref_text = x_vector_only_mode, icl_mode, ref_text


class BatchProbe:
    def __init__(self):
        self.calls = []
        self.process = None
        self.loaded = False
        self.unloaded = False
        self.unloads = 0
        self.key = None
        self.last_used = time.monotonic()
        self.block = threading.Event()
        self.fail = False
        self.stall = 0

    def generate(self, settings, signature, payload, cancelled, timeout):
        self.calls.append(deepcopy(payload))
        warm = self.process is not None and self.loaded
        self.process = SimpleNamespace(poll=lambda: None)
        self.key = signature
        while self.block.is_set() and not cancelled.is_set():
            time.sleep(.01)
        if cancelled.is_set():
            raise RuntimeError('cancelled')
        if self.stall:
            self.stall -= 1
            raise VoiceError('INFERENCE_TIMEOUT', '批量推理超时：已渲染 78 帧后 95 秒没有任何进展，已缩小批量重试',
                             stage='批量推理')
        if self.fail:
            raise RuntimeError('CUDA out of memory')
        for item in payload['items']:
            make_wave(Path(item['output']))
        self.loaded = True
        self.unloaded = False
        self.last_used = time.monotonic()
        return {'ok': True, 'count': len(payload['items']), 'warm_model': warm, 'prompt_cache_hit': warm}

    def release(self, idle, unload_after):
        """Same two tiers as BatchProcess.release: weights, then the process."""
        if idle >= unload_after + PROCESS_GRACE:
            self.interrupt()
            return True
        if self.process is None or self.unloaded:
            return False
        self.unloaded = True
        self.unloads += 1
        self.loaded = False
        return True

    def interrupt(self):
        self.process = None
        self.loaded = False
        self.unloaded = False
        self.key = None


def assets(tmp_path):
    voice = index_voice(tmp_path)
    path = tmp_path / 'qwen.gguf'
    gguf(path, {'schema_version': 1, 'family': 'qwen3_tts', 'languages': ['zh', 'en'],
                'capabilities': {'clone': ['speaker_reference']}}, config={'tts_model_type': 'base'})
    voice.update(id='qwen', family='qwen3_tts', model_dir=str(path), voice_mode='clone',
                 reference_text='参考原文。', request_options={'seed': 42, 'max_tokens': 64})
    model = tmp_path / 'hf-model'
    (model / 'speech_tokenizer').mkdir(parents=True)
    (model / 'config.json').write_text(json.dumps({'model_type': 'qwen3_tts', 'tts_model_type': 'base'}))
    (model / 'model.safetensors').write_bytes(b'fixture')
    (model / 'speech_tokenizer/model.safetensors').write_bytes(b'fixture')
    settings = BatchSettings(python=sys.executable, model_dir=str(model), source_model=str(path))
    return voice, settings


@pytest.fixture
def batch_manager(tmp_path, monkeypatch):
    monkeypatch.setattr('voice_workbench.discovery.discover_yovoice', lambda _: [])
    voice, settings = assets(tmp_path)
    data = tmp_path / 'data'
    ConfigStore(data).save_voice(voice)
    native = ControlledRunner()
    manager = Manager(data, native)
    manager.batch.settings = settings
    manager.batch.reason = ''
    probe = BatchProbe()
    manager.batch.process = probe
    yield manager, native, probe
    probe.block.clear()
    manager.close()


def test_bilingual_queue_uses_one_batch_backend_and_finishes_odd_tail_warm(batch_manager):
    manager, native, probe = batch_manager
    # Equal lengths keep these rows in script order. Selection now gathers
    # similar lengths together, so lines of different lengths would group by
    # language instead of mixing -- correct for speed, but not what this test
    # is about: one batch backend must serve both languages.
    segments = [{'voice_id': 'qwen', 'text': text, 'overrides': {'language': language}} for text, language in
                [('你好', 'zh'), ('Hi', 'en'), ('欢迎', 'zh'), ('Yo', 'en'), ('再见', 'zh')]]
    job_id = manager.submit('双语测试', 'qwen', segments)
    done = wait_job(manager.store.get, job_id, ('done',))
    assert [len(call['items']) for call in probe.calls] == [2, 2, 1]
    assert [item['language'] for item in probe.calls[0]['items']] == ['Chinese', 'English']
    assert [s['text'] for s in done['segments']] == [s['text'] for s in segments]
    assert all(s['inference']['backend'] == 'qwen3_batch' for s in done['segments'])
    assert all(s['attempts'] == 1 for s in done['segments']) and not native.calls
    original = [s['audio'] for s in done['segments']]
    repeated = manager.submit('重复批次', 'qwen', segments)
    second = wait_job(manager.store.get, repeated, ('done',))
    assert [s['audio'] for s in second['segments']] == original
    assert all(s['cached'] for s in second['segments']) and len(probe.calls) == 3
    (manager.root/'audio'/original[0]).write_bytes(b'broken')
    repaired = manager.submit('修复不完整缓存', 'qwen', segments)
    repair = wait_job(manager.store.get, repaired, ('done',))
    assert not repair['segments'][0]['cached'] and len(probe.calls) == 4
    assert len(probe.calls[-1]['items']) == 2


def test_a_batch_gathers_lines_of_similar_length(batch_manager):
    """The longest line in a batch sets the frame count for every row in it.

    The SDK stops decoding only when the longest row emits its end token; the
    surplus frames of the shorter rows are trimmed afterwards, so that time is
    spent and then thrown away. Selection therefore gathers lengths around the
    row that opened the batch instead of taking the next seven in script order.
    """
    manager, native, probe = batch_manager
    manager.batch.settings.max_batch_size = 6
    lengths = [2, 20, 3, 19, 4, 18, 5, 17, 6, 16, 7, 15, 8, 14, 9, 13, 10, 12, 11, 21, 22, 23, 24, 25]
    job_id = manager.submit('长度聚拢', 'qwen', [{'text': '字' * n} for n in lengths])
    done = wait_job(manager.store.get, job_id, ('done',))
    sizes = [[len(item['text']) for item in call['items']] for call in probe.calls]
    # Script order opens with 2 and 20 in the same batch: a span of 18.
    assert len(probe.calls) == 4
    assert max(sizes[0]) - min(sizes[0]) <= 6
    budget = sum(max(s) * len(s) for s in sizes)
    assert sum(sum(s) for s in sizes) / budget > 0.72
    # Reordering the batch must not lose or duplicate a row.
    assert sorted(s['text'] for s in done['segments']) == sorted('字' * n for n in lengths)


def test_native_opt_out_and_cold_single_keep_existing_runner(batch_manager):
    manager, native, probe = batch_manager
    first = manager.submit('指定原生', 'qwen', [{'text': 'A'}, {'text': 'B'}], inference_mode='native')
    assert wait_job(manager.store.get, first, ('done',))['completed'] == 2
    single = manager.submit('单条', 'qwen', [{'text': 'C'}])
    assert wait_job(manager.store.get, single, ('done',))['segments'][0]['inference']['backend'] == 'native'
    assert native.calls == ['A', 'B', 'C'] and not probe.calls


@pytest.mark.parametrize('count,sizes', [(2, []), (7, []), (8, [8]), (9, [8, 1]), (20, [8, 8, 4])])
def test_auto_batch_start_threshold_preserves_small_jobs_and_warm_tails(batch_manager, count, sizes):
    manager, native, probe = batch_manager
    manager.batch.settings = manager.batch.settings.model_copy(update={'max_batch_size': 8, 'min_batch_size': 8})
    identity = manager.submit('启动门槛', 'qwen', [{'text': f'row {i}'} for i in range(count)])
    job = wait_job(manager.store.get, identity, ('done',))
    assert [len(call['items']) for call in probe.calls] == sizes
    assert len(native.calls) == (0 if sizes else count)
    assert all(row['attempts'] == 1 for row in job['segments'])
    assert [row['text'] for row in job['segments']] == [f'row {i}' for i in range(count)]


def test_explicit_batch_request_can_override_automatic_start_threshold(batch_manager):
    manager, native, probe = batch_manager
    manager.batch.settings = manager.batch.settings.model_copy(update={'max_batch_size': 8, 'min_batch_size': 8})
    identity = manager.submit('主动合批', 'qwen', [{'text': 'A'}, {'text': 'B'}], inference_mode='batch')
    assert wait_job(manager.store.get, identity, ('done',))['completed'] == 2
    assert len(probe.calls) == 1 and not native.calls


def test_start_threshold_counts_only_compatible_rows_and_plan_explains_native_route(batch_manager):
    manager, native, probe = batch_manager
    manager.batch.settings = manager.batch.settings.model_copy(update={'max_batch_size': 8, 'min_batch_size': 8})
    voice, _ = manager.config.resolve('qwen')
    assert manager.batch.plan(voice, ['A']*7)['backend'] == 'native'
    assert '8' in manager.batch.plan(voice, ['A']*7)['reason']
    assert manager.batch.plan(voice, ['A']*8)['batch_sizes'] == [8]
    rows = [{'text': str(i), 'voice_id': 'qwen', 'overrides': {'request_options': {'seed': i % 2}}} for i in range(8)]
    identity = manager.submit('不同参数不足门槛', 'qwen', rows)
    assert wait_job(manager.store.get, identity, ('done',))['completed'] == 8
    assert len(native.calls) == 8 and not probe.calls


def test_batch_start_threshold_configuration_is_bounded():
    assert BatchSettings().min_batch_size == 2
    with pytest.raises(ValueError, match='启动合批条数'):
        BatchSettings(min_batch_size=8, max_batch_size=4)


def test_different_seeds_are_grouped_separately_without_crossing_generations(batch_manager):
    manager, native, probe = batch_manager
    rows = [{'text': str(i), 'voice_id': 'qwen', 'overrides': {'request_options': {'seed': seed}}}
            for i, seed in enumerate((7, 8, 7, 8))]
    identity = manager.submit('独立种子', 'qwen', rows)
    done = wait_job(manager.store.get, identity, ('done',))
    assert [[i['text'] for i in call['items']] for call in probe.calls] == [['0', '2'], ['1', '3']]
    assert [call['seed'] for call in probe.calls] == [7, 8]
    assert done['completed'] == 4 and not native.calls


def test_backend_failure_requeues_once_and_falls_back_to_native(batch_manager):
    manager, native, probe = batch_manager
    probe.fail = True
    identity = manager.submit('回退', 'qwen', [{'text': '一'}, {'text': '二'}, {'text': '三'}])
    done = wait_job(manager.store.get, identity, ('done',))
    assert len(probe.calls) == 1 and native.calls == ['一', '二', '三']
    assert [s['attempts'] for s in done['segments']] == [2, 2, 1]
    assert all(s['inference']['backend'] == 'native' and '显存' in s['inference']['fallback_reason'] for s in done['segments'])
    assert not list((manager.root / 'temporary').glob('*-batch.wav'))


def test_a_stalled_batch_retries_smaller_before_the_native_engine(batch_manager):
    """A stall is resource pressure, not a broken batch: trim by two rows and stay."""
    manager, native, probe = batch_manager
    manager.batch.settings = manager.batch.settings.model_copy(update={'max_batch_size': 8, 'min_batch_size': 8})
    manager.batch.adaptive.reset(manager.batch.settings)
    probe.stall = 1
    identity = manager.submit('缩批重试', 'qwen', [{'text': f'row {i}'} for i in range(8)])
    done = wait_job(manager.store.get, identity, ('done',))
    assert [len(call['items']) for call in probe.calls] == [8, 6, 2]
    assert not native.calls and done['completed'] == 8
    assert manager.batch.adaptive.cap == 6
    assert all(s['inference']['backend'] == 'qwen3_batch' for s in done['segments'])
    assert not manager.batch.failures


def test_a_batch_that_keeps_stalling_past_the_floor_falls_back_to_native(batch_manager):
    """Below four rows the native engine is not slower, so stop trimming there."""
    manager, native, probe = batch_manager
    manager.batch.settings = manager.batch.settings.model_copy(update={'max_batch_size': 8, 'min_batch_size': 8})
    manager.batch.adaptive.reset(manager.batch.settings)
    probe.stall = 4
    identity = manager.submit('降到底', 'qwen', [{'text': f'row {i}'} for i in range(8)])
    done = wait_job(manager.store.get, identity, ('done',))
    assert [len(call['items']) for call in probe.calls] == [8, 6, 4, 4]
    assert len(native.calls) == 8 and done['completed'] == 8
    assert all(s['inference'].get('fallback_reason') for s in done['segments'])


def test_three_finished_batches_restore_the_trimmed_size():
    from voice_workbench.batch_inference.adaptation import AdaptiveBatches
    adaptive = AdaptiveBatches(BatchSettings(max_batch_size=8))
    stalled = {'code': 'INFERENCE_TIMEOUT', 'message': '批量推理超时'}
    assert adaptive.cap == 8
    assert '6' in adaptive.degrade('job', stalled) and adaptive.cap == 6
    assert '4' in adaptive.degrade('job', stalled) and adaptive.cap == 4
    assert [adaptive.succeeded('job') for _ in range(2)] == ['', '']
    assert '6' in adaptive.succeeded('job') and adaptive.cap == 6
    assert [adaptive.succeeded('job') for _ in range(2)] == ['', '']
    assert '8' in adaptive.succeeded('job') and adaptive.cap == 8
    assert adaptive.status()['degraded'] is False


def test_a_size_that_cannot_be_trimmed_or_an_unrelated_failure_is_not_retried():
    from voice_workbench.batch_inference.adaptation import AdaptiveBatches
    adaptive = AdaptiveBatches(BatchSettings(max_batch_size=8))
    assert adaptive.degrade('job', {'code': 'BATCH_MODEL_CHANGED', 'message': '模型变化'}) == ''
    assert adaptive.cap == 8
    small = AdaptiveBatches(BatchSettings(max_batch_size=2))
    assert small.degrade('job', {'code': 'GPU_OUT_OF_MEMORY', 'message': 'GPU 显存不足'}) == ''


def test_cancellation_is_scoped_to_one_generation_and_never_triggers_fallback(batch_manager):
    manager, _, probe = batch_manager
    probe.block.set()
    identity = manager.submit('取消前批', 'qwen', [{'text': '旧一'}, {'text': '旧二'}])
    deadline = time.monotonic() + 3
    while not probe.calls and time.monotonic() < deadline: time.sleep(.01)
    manager.submit('继续后批', 'qwen', [{'text': '新一'}, {'text': '新二'}], job_id=identity)
    manager.cancel(identity, generation=1)
    probe.block.clear()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = manager.store.get(identity)
        if [s['status'] for s in result['segments']] == ['cancelled', 'cancelled', 'done', 'done']: break
        time.sleep(.01)
    assert [s['status'] for s in result['segments']] == ['cancelled', 'cancelled', 'done', 'done']
    assert not manager.batch.failures


def test_changed_hf_assets_and_batch_composition_do_not_reuse_old_audio(batch_manager):
    manager, _, probe = batch_manager
    rows = [{'text': '一'}, {'text': '二'}]
    first = manager.submit('首批', 'qwen', rows)
    old = wait_job(manager.store.get, first, ('done',))
    model = Path(manager.batch.settings.model_dir) / 'model.safetensors'
    model.write_bytes(b'changed fixture')
    second = manager.submit('新权重', 'qwen', rows)
    new = wait_job(manager.store.get, second, ('done',))
    assert old['segments'][0]['audio'] != new['segments'][0]['audio']
    third = manager.submit('不同组合', 'qwen', [{'text': '一'}, {'text': '三'}])
    other = wait_job(manager.store.get, third, ('done',))
    assert other['segments'][0]['audio'] != new['segments'][0]['audio'] and len(probe.calls) == 3


def test_api_readiness_plan_and_legacy_submission_are_backward_compatible(tmp_path, monkeypatch):
    monkeypatch.setattr('voice_workbench.discovery.discover_yovoice', lambda _: [])
    native = ControlledRunner()
    with TestClient(create_app(tmp_path, native)) as client:
        manager = client.app.state.manager
        assert {'batch_inference', 'inference_plan'} <= set(client.get('/health').json()['capabilities'])
        before = manager.config.path.read_bytes()
        assert client.get('/inference/backends').json()['backends'][1]['ready'] is False
        plan = client.post('/inference/plan', json={'texts': ['一', '二']}).json()
        assert plan['backend'] == 'native' and plan['requires_setup']
        assert manager.config.path.read_bytes() == before and not manager.store.list()
        assert not manager.batch.process.process
        bad = client.put('/settings/batch-inference', json={'max_batch_size': 100})
        assert bad.status_code == 422
        result = client.post('/jobs', json={'segments': [{'text': '一'}, {'text': '二'}], 'inference_mode': 'batch'})
        done = wait_job(lambda identity: client.get('/jobs/'+identity).json(), result.json()['job_id'])
        assert done['completed'] == 2 and native.calls == ['一', '二']
        assert all(s['inference']['fallback_reason'] for s in done['segments'])
        assert client.post('/jobs', json={'segments': [{'text': 'x'}], 'inference_mode': 'invalid'}).status_code == 422


def test_setting_changes_are_rejected_while_batch_is_running(batch_manager):
    manager, _, probe = batch_manager
    before = manager.config.path.read_bytes()
    probe.block.set()
    identity = manager.submit('运行中', 'qwen', [{'text': '一'}, {'text': '二'}])
    deadline = time.monotonic()+3
    while not probe.calls and time.monotonic() < deadline: time.sleep(.01)
    with pytest.raises(Exception, match='正在使用'):
        manager.batch.configure(BatchSettings(enabled=False))
    assert before == manager.config.path.read_bytes() and manager.batch.settings.enabled
    manager.cancel(identity)


def test_readiness_detects_missing_dependencies_and_rejects_non_base_model(tmp_path, monkeypatch):
    voice, settings = assets(tmp_path)
    manager = SimpleNamespace(root=tmp_path, config=ConfigStore(tmp_path/'data'))
    backend = BatchBackend(manager)
    monkeypatch.setattr('voice_workbench.batch_inference.backend.subprocess.run',
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=json.dumps({'missing': ['qwen_tts'], 'versions': {'torch': 'test'}})))
    assert 'qwen_tts' in backend.diagnose(settings)[0]
    config = Path(settings.model_dir)/'config.json'
    config.write_text(json.dumps({'model_type': 'qwen3_tts', 'tts_model_type': 'custom_voice'}))
    assert 'Base' in backend.diagnose(settings)[0]


def test_worker_sdk_contract_reuses_one_model_and_one_prompt_for_real_batch_lists(tmp_path, monkeypatch):
    voice, settings = assets(tmp_path)
    calls, prompts, loads, seeds = [], [], [], []
    model = SimpleNamespace(
        create_voice_clone_prompt=lambda **kw: prompts.append(kw) or ['cached-prompt'],
        generate_voice_clone=lambda **kw: (calls.append(kw) or [[0], [0]], 24000))
    torch = SimpleNamespace(float32='float32', cuda=SimpleNamespace(is_available=lambda: False),
        inference_mode=nullcontext, set_num_threads=lambda _: None, manual_seed=seeds.append)
    monkeypatch.setitem(sys.modules, 'torch', torch)
    monkeypatch.setitem(sys.modules, 'soundfile', SimpleNamespace(write=lambda path, *a, **kw: make_wave(Path(path))))
    monkeypatch.setitem(sys.modules, 'qwen_tts', SimpleNamespace(Qwen3TTSModel=SimpleNamespace(
        from_pretrained=lambda *a, **kw: loads.append((a, kw)) or model)))
    message = {'settings': settings.model_copy(update={'device':'cpu'}).model_dump(), 'voice': voice,
        'seed': 42, 'options': {'max_new_tokens': 64, 'subtalker_dosample': False},
        'items': [{'text': '你好', 'language': 'Chinese', 'output': str(tmp_path/'一.wav')},
                  {'text': 'Hello', 'language': 'English', 'output': str(tmp_path/'二.wav')}]}
    engine = QwenEngine()
    reads = []
    original = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda self: reads.append(self) or original(self))
    first, second = engine.run(message), engine.run(message)
    assert len(loads) == len(prompts) == 1 and len(calls) == 2
    assert loads[0][1]['local_files_only'] and loads[0][1]['attn_implementation'] == 'sdpa'
    assert calls[0]['text'] == ['你好', 'Hello'] and calls[0]['language'] == ['Chinese', 'English']
    assert calls[0]['voice_clone_prompt'] is calls[1]['voice_clone_prompt']
    assert seeds == [42, 42] and not first['prompt_cache_hit'] and second['prompt_cache_hit']
    # The reference is read and hashed once per process, not once per batch.
    assert len(reads) == 1
    # The batch report has to add up: model + writes is the window the panel has
    # always shown, and the import time is what happens before it can start.
    assert first['generate_seconds'] + first['write_seconds'] == pytest.approx(first['inference_seconds'])
    assert first['import_seconds'] >= 0 and first['server_seconds'] >= first['inference_seconds']
    assert first['entered_at'] <= time.time()
    assert (tmp_path/'一.wav').is_file() and (tmp_path/'二.wav').is_file()


def test_voice_prompt_is_reused_after_a_process_restart(tmp_path, monkeypatch):
    """Encoding the reference costs 1.2 s and gives the same answer every time.

    It used to live only in the worker's memory, so an idle unload or a restart
    paid it again. On disk it has to survive both -- and a file written by another
    torch build must fall back to rebuilding rather than failing the batch.
    """
    import pickle, types
    voice, settings = assets(tmp_path)
    built = []

    Item, Stub = PromptItem, PromptStub

    model = SimpleNamespace(
        create_voice_clone_prompt=lambda **kw: built.append(kw) or [
            Item(Stub('code'), Stub('embedding'), False, True, '参考')],
        generate_voice_clone=lambda **kw: ([[0]], 24000))
    torch = SimpleNamespace(float32='float32', cuda=SimpleNamespace(is_available=lambda: False),
        inference_mode=nullcontext, set_num_threads=lambda _: None, manual_seed=lambda _: None,
        save=lambda payload, path: Path(path).write_bytes(pickle.dumps(payload)),
        load=lambda path, **kw: pickle.loads(Path(path).read_bytes()))
    sdk = types.ModuleType('qwen_tts.inference.qwen3_tts_model')
    sdk.VoiceClonePromptItem = Item
    package, inner = types.ModuleType('qwen_tts'), types.ModuleType('qwen_tts.inference')
    package.__path__, inner.__path__ = [], []
    package.Qwen3TTSModel = SimpleNamespace(from_pretrained=lambda *a, **kw: model)
    package.inference, inner.qwen3_tts_model = inner, sdk
    monkeypatch.setitem(sys.modules, 'torch', torch)
    monkeypatch.setitem(sys.modules, 'soundfile', SimpleNamespace(write=lambda path, *a, **kw: make_wave(Path(path))))
    monkeypatch.setitem(sys.modules, 'qwen_tts', package)
    monkeypatch.setitem(sys.modules, 'qwen_tts.inference', inner)
    monkeypatch.setitem(sys.modules, 'qwen_tts.inference.qwen3_tts_model', sdk)
    message = {'settings': settings.model_copy(update={'device': 'cpu'}).model_dump(),
        'root': str(tmp_path), 'voice': voice, 'seed': 1,
        'options': {'max_new_tokens': 64, 'subtalker_dosample': False},
        'items': [{'text': '你好', 'language': 'Chinese', 'output': str(tmp_path/'一.wav')}]}

    cold = QwenEngine()
    first = cold.run(message)
    assert not first['prompt_cache_hit'] and not first['prompt_disk_hit']
    assert not cold.prompt_error, cold.prompt_error
    assert len(built) == 1 and list((tmp_path/'runtime'/'prompt-cache').glob('*.pt'))

    # A brand new engine stands in for a restarted worker: nothing in memory.
    restarted = QwenEngine()
    second = restarted.run(message)
    assert len(built) == 1, '参考音频不该被重新编码'
    assert second['prompt_disk_hit'] and not second['prompt_cache_hit']
    assert second['prompt_seconds'] < first['prompt_seconds'] + 0.2

    # A file this build cannot read must cost a rebuild, not the batch.
    for path in (tmp_path/'runtime'/'prompt-cache').glob('*.pt'):
        path.write_bytes(b'not a torch file')
    third = QwenEngine()
    rebuilt = third.run(message)
    assert len(built) == 2 and not rebuilt['prompt_disk_hit'] and rebuilt['ok']


def test_each_batch_tidies_pooled_vram_once_before_it_generates(tmp_path, monkeypatch):
    """Same graph, same batch size: 0.118 s/frame, then 1.3 s/frame for four batches.

    Nothing was captured or evicted in between; the card had simply drifted to its
    VRAM limit, and only the batch that happened to capture a new shape got its
    speed back. So the tidy has to be a per-batch step, never a per-frame one.
    """
    voice, settings = assets(tmp_path)
    tidies, calls = [], []

    class FakePath:
        progress = None
        calls = fallbacks = 0
        reliefs = 0
        def snapshot(self): return (0, 0, 0, 0, 0, FakePath.reliefs)
        def status(self, before=(0, 0, 0, 0, 0, 0)):
            return {'predictor_graph_reliefs': FakePath.reliefs - before[5]}
        def tidy(self):
            FakePath.reliefs += 1
            tidies.append(len(calls))
            return True
        # Both graph paths are retried between batches and settle afterwards;
        # the tidy above is the only one this test is about.
        def rearm(self, device=None): return False
        def settle(self): pass

    model = SimpleNamespace(
        create_voice_clone_prompt=lambda **kw: ['cached-prompt'],
        generate_voice_clone=lambda **kw: (calls.append(kw) or [[0] for _ in kw['text']], 24000))
    torch = SimpleNamespace(float32='float32', cuda=SimpleNamespace(is_available=lambda: False),
        inference_mode=nullcontext, set_num_threads=lambda _: None, manual_seed=lambda _: None)
    monkeypatch.setitem(sys.modules, 'torch', torch)
    monkeypatch.setitem(sys.modules, 'soundfile',
                        SimpleNamespace(write=lambda path, *a, **kw: make_wave(Path(path))))
    monkeypatch.setitem(sys.modules, 'qwen_tts', SimpleNamespace(Qwen3TTSModel=SimpleNamespace(
        from_pretrained=lambda *a, **kw: model)))
    monkeypatch.setattr('voice_workbench.batch_inference.qwen_fastpath.install', lambda *a, **kw: FakePath())
    message = {'settings': settings.model_copy(update={'device': 'cpu'}).model_dump(), 'voice': voice,
        'seed': 42, 'options': {'max_new_tokens': 64, 'subtalker_dosample': False},
        'items': [{'text': '你好', 'language': 'Chinese', 'output': str(tmp_path / '一.wav')},
                  {'text': 'Hello', 'language': 'English', 'output': str(tmp_path / '二.wav')}]}
    engine = QwenEngine()
    first, second = engine.run(message), engine.run(message)
    # One tidy per batch, and it runs before that batch calls generate -- not once
    # per rendered frame.
    assert tidies == [0, 1] and len(calls) == 2
    # Each batch reports its own reclamation. Taking the snapshot after the tidy
    # would fold it into the baseline and always report zero.
    assert first['predictor_graph_reliefs'] == 1 and second['predictor_graph_reliefs'] == 1


def test_real_worker_ipc_is_persistent_and_cancellable_without_torch(tmp_path, monkeypatch):
    folder = tmp_path/'voice_workbench/batch_inference'
    folder.mkdir(parents=True)
    worker = folder/'qwen_worker.py'
    worker.write_text("import sys,json,time\nn=0\nfor line in sys.stdin:\n p=json.loads(line);n+=1\n if p.get('block'): time.sleep(30)\n print(json.dumps({'ok':True,'count':n}),flush=True)\n")
    monkeypatch.setattr('voice_workbench.batch_inference.process.resource_root', lambda: tmp_path)
    process = BatchProcess(tmp_path)
    settings = BatchSettings(python=sys.executable)
    event = threading.Event()
    try:
        assert process.generate(settings, 'one', {}, event, 3)['count'] == 1
        identity = process.process.pid
        assert process.generate(settings, 'one', {}, event, 3)['count'] == 2
        assert process.process.pid == identity
        with pytest.raises(Exception, match='超时'):
            process.generate(settings, 'one', {'block': True}, event, .2)
        assert process.process is None
    finally:
        process.interrupt()


def test_real_worker_keeps_one_unanswered_request_in_the_pipe(tmp_path, monkeypatch):
    """拆成 submit/collect 之后，配对关系仍然靠「一次只挂一条」维持。

    worker 按写入顺序吐结果：只要同一时刻不超过一条未回请求，谁写谁收就不会
    错配，所以协议不用加序号——但这条纪律必须由 `submit` 守住。
    """
    folder = tmp_path / 'voice_workbench/batch_inference'
    folder.mkdir(parents=True)
    (folder / 'qwen_worker.py').write_text(
        "import sys,json,time\n"
        "for line in sys.stdin:\n"
        "    p=json.loads(line)\n"
        "    time.sleep(.3)\n"
        "    print(json.dumps({'ok':True,'count':len(p.get('items') or []),'tag':p.get('tag')}),flush=True)\n",
        encoding='utf-8')
    monkeypatch.setattr('voice_workbench.batch_inference.process.resource_root', lambda: tmp_path)
    process = BatchProcess(tmp_path)
    settings = BatchSettings(python=sys.executable)
    event = threading.Event()
    try:
        handle = process.submit(settings, 'one', {"tag": 1, "items": [{"text": "一"}]})
        assert handle is not None and process.busy is True
        assert process.submit(settings, 'one', {"tag": 2, "items": []}) is None, "上一条没收，不许再写"
        answer = process.collect(handle, event, 5)
        assert answer['tag'] == 1 and answer['count'] == 1
        assert process.busy is False
        second = process.submit(settings, 'one', {"tag": 3, "items": [{"text": "二"}, {"text": "三"}]})
        assert second is not None
        assert process.collect(second, event, 5)['count'] == 2
        # 老接口没被拆坏：写了就等，结果照样对上。
        assert process.generate(settings, 'one', {"tag": 4, "items": []}, event, 5)['count'] == 0
    finally:
        process.interrupt()


def test_a_job_with_rows_still_waiting_keeps_the_batch_worker_resident(batch_manager, monkeypatch):
    """Unloading between two batches of one job turned every later batch cold."""
    manager, native, probe = batch_manager
    assert manager.batch_idle() is True and manager.store.pending() is False
    probe.block.set()
    job_id = manager.submit('两批', 'qwen', [{'text': f'第{i}句'} for i in range(6)])
    for _ in range(200):
        if probe.calls:
            break
        time.sleep(.02)
    assert probe.calls
    assert manager.store.pending() is True
    assert manager.batch_idle() is False
    probe.block.clear()
    wait_job(manager.store.get, job_id, ('done',))
    assert manager.store.pending() is False
    # The lane is popped a moment after the last row is written to the store, so
    # "done" and "no lane held" are not the same instant.
    for _ in range(100):
        if manager.batch_idle():
            break
        time.sleep(.01)
    assert manager.batch_idle() is True
    # The gap between two batches of one job looks idle to `active` alone.
    monkeypatch.setattr(manager.store, 'pending', lambda: True)
    assert manager.batch_idle() is False


def test_the_guard_bounds_the_wait_for_a_first_frame_not_the_whole_batch():
    from voice_workbench.batch_inference.process import COLD_ALLOWANCE, FIRST_FRAME, batch_budget, batch_stall
    # A batch that is producing frames is judged by its pace, not by the clock.
    assert batch_budget(600) == FIRST_FRAME
    assert batch_budget(600, loaded=False) == FIRST_FRAME + COLD_ALLOWANCE
    assert batch_stall(600) == 90
    # The user's preset stays the ceiling for both.
    assert batch_budget(20) == 20 and batch_budget(20, loaded=False) == 20 and batch_stall(30) == 30


def test_the_stall_guard_is_told_whether_the_worker_is_already_warm(monkeypatch):
    """A cold worker loads its weights first, so the guard must know which one it is."""
    seen = []
    monkeypatch.setattr('voice_workbench.batch_inference.process.batch_budget',
                        lambda timeout, loaded=True: seen.append(loaded) or 5)
    process = BatchProcess(Path('.'))

    class Pipe:
        def write(self, _): pass
        def flush(self): pass

    answers = queue.Queue()
    answers.put({'ok': True})
    answers.put({'ok': True})
    monkeypatch.setattr(process, 'start', lambda settings, signature: (SimpleNamespace(stdin=Pipe()), answers))
    for warm in (False, True):
        assert process.loaded is warm
        answer = process.generate(BatchSettings(python=sys.executable), 'one',
                                  {'items': [{'text': '一条文本'}]}, threading.Event(), 600)
        # The worker's own fields pass through untouched; the round trip is the
        # parent's measurement and rides alongside them.
        assert answer['ok'] is True and answer['roundtrip_seconds'] >= 0
    assert seen == [False, True]


def stall_worker(tmp_path, monkeypatch, body, first=.8, stall=.4):
    folder = tmp_path/'voice_workbench/batch_inference'
    folder.mkdir(parents=True)
    (folder/'qwen_worker.py').write_text(body)
    monkeypatch.setattr('voice_workbench.batch_inference.process.resource_root', lambda: tmp_path)
    monkeypatch.setattr('voice_workbench.batch_inference.process.batch_budget', lambda timeout, loaded=True: first)
    monkeypatch.setattr('voice_workbench.batch_inference.process.batch_stall', lambda timeout: stall)
    return BatchProcess(tmp_path)


def test_frames_arriving_keep_a_slow_batch_alive_past_its_first_frame_budget(tmp_path, monkeypatch):
    """A batch that is still drawing frames is slow, not wedged, and must not be killed."""
    process = stall_worker(tmp_path, monkeypatch, "import json,sys,time\n"
                          "for line in sys.stdin:\n"
                          " for n in range(1, 11):\n"
                          "  print(json.dumps({'progress': n}), flush=True)\n"
                          "  time.sleep(.1)\n"
                          " print(json.dumps({'ok': True, 'count': 1, 'frames': 10}), flush=True)\n")
    try:
        started = time.monotonic()
        answer = process.generate(BatchSettings(python=sys.executable), 'one',
                                  {'items': [{'text': '一条文本'}]}, threading.Event(), 600)
        assert answer['count'] == 1 and answer['frames'] == 10
        assert time.monotonic() - started > .9      # well past the .8 s first-frame budget
    finally:
        process.interrupt()


def test_a_batch_that_stops_drawing_frames_is_dropped_and_says_how_far_it_got(tmp_path, monkeypatch):
    process = stall_worker(tmp_path, monkeypatch, "import json,sys,time\n"
                          "for line in sys.stdin:\n"
                          " for n in (1, 2, 3): print(json.dumps({'progress': n}), flush=True)\n"
                          " time.sleep(30)\n")
    try:
        with pytest.raises(Exception, match='已渲染 3 帧'):
            process.generate(BatchSettings(python=sys.executable), 'one',
                             {'items': [{'text': '一条文本'}]}, threading.Event(), 600)
        assert process.process is None
    finally:
        process.interrupt()


def test_a_runaway_line_cannot_drag_a_batch_to_the_voice_token_cap():
    from voice_workbench.batch_inference.policy import token_budget
    # 20 characters is 57 frames of speech; the cap leaves room for pauses, not for
    # the 1024-frame preset, which is 85 seconds of audio for a five second line.
    assert token_budget(['看来封口还不太够呢', '既然已经被人知道了 那也没必要再隐瞒了吧'], 1024) == 174
    assert token_budget(['短句'], 1024) >= 96
    assert token_budget(['字' * 4000], 1024) == 1024      # never above the preset
    assert token_budget(['短句'], 64) == 64               # nor above a tighter voice
    assert token_budget([], 1024) >= 96


def test_a_batch_cannot_decode_past_what_its_longest_line_needs(batch_manager):
    """The preset is 1024 frames; a five second line needs about sixty."""
    manager, _, probe = batch_manager
    voice = next(v for v in manager.config.voices() if v['id'] == 'qwen')
    manager.config.save_voice({**voice, 'request_options': {'seed': 42, 'max_tokens': 1024}})
    texts = ['看来封口还不太够呢', '既然已经被人知道了 那也没必要再隐瞒了吧']
    identity = manager.submit('令牌上限', 'qwen', [{'text': text} for text in texts])
    wait_job(manager.store.get, identity, ('done',))
    assert probe.calls[0]['options']['max_new_tokens'] == 174


def test_stalled_batch_is_dropped_on_the_estimated_budget_not_the_preset_timeout(tmp_path, monkeypatch):
    folder = tmp_path/'voice_workbench/batch_inference'
    folder.mkdir(parents=True)
    (folder/'qwen_worker.py').write_text("import sys,time\nfor line in sys.stdin:\n time.sleep(30)\n")
    monkeypatch.setattr('voice_workbench.batch_inference.process.resource_root', lambda: tmp_path)
    monkeypatch.setattr('voice_workbench.batch_inference.process.batch_budget', lambda timeout, loaded=True: .3)
    process = BatchProcess(tmp_path)
    try:
        started = time.monotonic()
        with pytest.raises(Exception, match='超时'):
            process.generate(BatchSettings(python=sys.executable), 'one',
                             {'items': [{'text': '一条卡住的文本'}]}, threading.Event(), 600)
        assert time.monotonic() - started < 5 and process.process is None
    finally:
        process.interrupt()


def test_batch_limits_and_idle_release_keep_model_residency_bounded(batch_manager):
    manager, _, probe = batch_manager
    manager.batch.settings = manager.batch.settings.model_copy(update={'max_batch_chars': 100})
    voice = next(v for v in manager.config.voices() if v['id'] == 'qwen')
    assert manager.batch.plan(voice, ['一'*60, '二'*60])['backend'] == 'native'
    identity = manager.submit('限制', 'qwen', [{'text': '一'*60}, {'text': '二'*60}, {'text': '三'*30}])
    assert wait_job(manager.store.get, identity, ('done',))['completed'] == 3
    assert all(sum(len(item['text']) for item in call['items']) <= 100 for call in probe.calls)
    assert [len(call['items']) for call in probe.calls] == [2, 1]
    # Idle: the weights go back to the card first, the interpreter stays -- it is
    # the interpreter, not the weights, that costs the next job its first minute.
    # 200 秒落在「空闲阈值 120」和「空闲 + 进程宽限」之间：先交还权重，还不结束进程。
    probe.last_used -= 200
    manager.batch.expire()
    assert probe.unloads == 1 and probe.process is not None and not probe.loaded
    manager.batch.expire()
    assert probe.unloads == 1, '一次空闲只交还一次权重'
    # Only a long silence releases the process itself.
    probe.last_used -= PROCESS_GRACE
    manager.batch.expire()
    assert probe.process is None


def test_an_idle_worker_gives_the_weights_back_and_keeps_its_interpreter(tmp_path, monkeypatch):
    """Killing the worker at the first idle minute threw its imports away.

    Measured on this machine: 8-50 s of interpreter and library import before a
    worker can read a request, then 5-8 s of weights. So the weights go back to
    the card alone, and the process outlives them by the grace period.
    """
    folder = tmp_path/'voice_workbench/batch_inference'
    folder.mkdir(parents=True)
    (folder/'qwen_worker.py').write_text(
        "import sys,json,time\n"
        "for line in sys.stdin:\n"
        " p=json.loads(line)\n"
        " if p.get('unload'):\n"
        "  print(json.dumps({'ok':True,'unloaded':True}),flush=True)\n"
        "  continue\n"
        " print(json.dumps({'ok':True,'count':len(p.get('items') or []),"
        "'server_seconds':0.01,'entered_at':time.time()}),flush=True)\n")
    monkeypatch.setattr('voice_workbench.batch_inference.process.resource_root', lambda: tmp_path)
    process = BatchProcess(tmp_path)
    settings = BatchSettings(python=sys.executable)
    event = threading.Event()
    items = {'items': [{'text': '一'}]}
    try:
        first = process.generate(settings, 'one', items, event, 5)
        assert first['count'] == 1
        # Four numbers that add up to the round trip: interpreter start, what the
        # worker saw, and whatever is left in the pipe.
        assert 0 <= first['spawn_seconds'] < 30 and first['roundtrip_seconds'] >= 0.01
        assert first['ipc_seconds'] >= 0
        pid, spawned = process.process.pid, process.spawned_at
        assert process.loaded and spawned
        assert process.release(200, 120) and process.unloaded and not process.loaded
        assert process.process is not None and process.process.pid == pid, '进程必须活着'
        assert process.release(200, 120) is False, '权重只交还一次'
        # The rest reply travels on the same pipe: a batch must never read it as
        # its own answer, whether it lands before or during the next request.
        warm = process.generate(settings, 'one', items, event, 5)
        assert warm['count'] == 1
        # Interpreter start belongs to the first batch of the process, not to
        # every one after it: subtracting it again each time flattened the
        # leftover to zero and hid exactly what these fields were added to find.
        assert warm['spawn_seconds'] == 0
        assert warm['ipc_seconds'] >= 0
        assert process.loaded and not process.unloaded
        assert process.release(200, 120) is True
        assert process.release(120 + PROCESS_GRACE, 120) is True
        assert process.process is None
    finally:
        process.interrupt()


def test_unloading_states_what_the_card_still_holds(tmp_path):
    """卸载不能只是丢引用：回一句占用，日志里也留一行，卡还不还在数据上说话。

    现场：119 段跑完，卸载后 `nvidia-smi` 仍显示 4.4 GB（约等于权重），一次卸载
    只还回来 0.8 GB，而进程要留一小时才消失。
    """
    from voice_workbench.batch_inference.qwen_worker import QwenEngine
    engine = QwenEngine()
    engine.model = SimpleNamespace()
    engine.predictor_path = engine.talker_path = SimpleNamespace()
    engine.prompts['k'] = object()

    result = engine.unload()
    assert result['ok'] and result['unloaded']
    assert engine.model is None and engine.talker_path is None and not engine.prompts
    # 没有 CUDA 的机器上给空字典，但不许把卸载本身弄失败。
    assert 'memory' in result
    assert engine.unload()['unloaded'] is False, '权重只交还一次'


def test_the_interpreter_does_not_outlive_the_job_by_an_hour():
    """收工的机器不该被空转的解释器按住 4~5 GB 卡片内存一小时。"""
    assert PROCESS_GRACE <= 300, PROCESS_GRACE


def test_unloading_clears_the_cublas_workspace_before_asking_for_the_blocks(monkeypatch):
    """现场量到的那 3.6 GB 不是权重，是 cuBLAS 工作区别住的一整段。

    卸载后活着的张量只剩 30 MB，分配器却还占着 3680 MiB 一整段——段里压着一块
    8 MiB 工作区，`empty_cache` 只在整段空闲时才还段。所以顺序是硬要求：先点名
    放掉工作区，再交缓存块；反过来做，那一大段仍然被别着。
    """
    calls = []
    cuda = SimpleNamespace(synchronize=lambda *a, **k: calls.append('synchronize'),
                           empty_cache=lambda: calls.append('empty_cache'),
                           ipc_collect=lambda: calls.append('ipc_collect'),
                           memory_allocated=lambda: 0, memory_reserved=lambda: 0)
    internal = SimpleNamespace(_cuda_clearCublasWorkspaces=lambda: calls.append('workspaces'))
    fake = SimpleNamespace(cuda=cuda, _C=internal)
    monkeypatch.setitem(sys.modules, 'torch', fake)

    engine = QwenEngine()
    engine.model = SimpleNamespace()
    assert engine.unload()['unloaded'] is True
    assert 'workspaces' in calls, '不退工作区，那 3.6 GB 会一直跟着进程'
    assert calls.index('workspaces') < calls.index('empty_cache')
    assert calls.index('synchronize') < calls.index('empty_cache')


def test_the_unload_reply_reaches_status_without_waiting_for_the_next_batch(tmp_path):
    """回执落在两批之间时不能一直躺着，否则界面永远显示 memory={}。

    `collect` 只在一批的等待期内读管道；这里补的是空闲期的读法，且只吃卸载
    回执，别的回执（含「进程已退出」哨兵）原样留队列。
    """
    process = BatchProcess(tmp_path)
    process.answers = queue.Queue()
    process.answers.put({'ok': True, 'unloaded': True, 'memory': {'allocated': 1, 'reserved': 2}})
    process.answers.put({'ok': False, 'message': '批量后端进程已退出'})
    process.drain()
    assert process.memory == {'allocated': 1, 'reserved': 2}
    assert process.answers.qsize() == 1
    assert process.answers.get_nowait()['message'] == '批量后端进程已退出'


def test_missing_queued_reference_does_not_crash_scheduler(batch_manager):
    manager, native, _ = batch_manager
    with manager.lock:
        identity = manager.submit('缺失音频', 'qwen', [{'text': '一'}, {'text': '二'}])
        source = Path(manager.store.get(identity)['voice']['reference_audio'])
        source.unlink()
    result = wait_job(manager.store.get, identity)
    assert result['status'] == 'failed' and result['failed'] == 2
    assert manager.thread.is_alive() and not native.calls


def test_batch_settings_ui_applies_config_without_replacing_dirty_input(tmp_path, qtbot, monkeypatch):
    from voice_workbench.gui import Window
    monkeypatch.setattr('voice_workbench.discovery.discover_yovoice', lambda _: [])
    with TestClient(create_app(tmp_path, ControlledRunner())) as client:
        window = Window(18992, tmp_path, autostart=False)
        qtbot.addWidget(window)
        for timer in (window.timer, window.settings.timer, window.document_timer): timer.stop()
        def call(action, success=None, failure=None):
            try:
                result = action(client)
                if success: success(result)
            except Exception as exc:
                if failure: failure(str(exc))
                else: raise
        window.call = call
        control = window.settings.batch_inference
        control.refresh()
        assert '选择' in control.status.text()
        control.python.setText('my-edited-python.exe')
        control.refresh()
        assert control.python.text() == 'my-edited-python.exe'
        control.enabled.setChecked(False)
        assert control.predictor_fastpath.isChecked()
        assert not control.predictor_cuda_graph.isChecked()
        control.predictor_fastpath.setChecked(False)
        assert not control.predictor_cuda_graph.isEnabled()
        control.save()
        saved = client.get('/settings/batch-inference').json()['settings']
        assert saved['enabled'] is False and saved['predictor_fastpath'] is False
        assert saved['predictor_cuda_graph'] is False
        assert '关闭' in control.status.text() and control.isEnabled()
        # Where a batch's seconds went, including the part the model never sees:
        # a cold worker's interpreter and imports.
        control.dirty = False
        control.bind({'ready': True, 'settings': {**control.settings, 'enabled': True}, 'reason': '',
                      'loaded': False, 'resident': True,
                      'last_result': {'batch_size': 8, 'batch_seconds': 71.28, 'import_seconds': 45.2,
                                      'spawn_seconds': 0.4, 'load_seconds': 7.4, 'prompt_seconds': 1.3,
                                      'write_seconds': 0.02, 'ipc_seconds': 0.01}})
        assert '环境驻留' in control.status_badge.text()
        line = control.status.text()
        assert '冷启动 45.6 秒' in line and '加载权重 7.4 秒' in line and '音色编码 1.3 秒' in line
        assert '写盘' not in line and '其它' not in line
        window.close()


def test_optional_setup_plans_isolated_commands_without_creating_files(tmp_path):
    from scripts.setup_qwen_batch import commands
    args = SimpleNamespace(target=tmp_path/'runtime', device='cuda', download_model='1.7B', model_dir=tmp_path/'model')
    python, plan = commands(args)
    assert not args.target.exists() and not args.model_dir.exists()
    assert plan[0][1:3] == ['-m', 'venv']
    assert any('qwen-tts==0.1.1' in command for command in plan)
    assert plan[-1][-2] == 'Qwen/Qwen3-TTS-12Hz-1.7B-Base'
    assert 'revision=revision' in plan[-1][2]


def test_optional_setup_refuses_existing_program_files(tmp_path):
    from scripts.setup_qwen_batch import commands
    original = tmp_path/'original.txt'; original.write_text('keep')
    args = SimpleNamespace(target=tmp_path, device='cpu', download_model=None, model_dir=None)
    with pytest.raises(ValueError, match='其他文件'):
        commands(args)
    assert original.read_text() == 'keep'


def test_batch_workflow_audio_is_delivered_and_cleaned_without_losing_backend_metadata(batch_manager):
    manager, _, probe = batch_manager
    identity = manager.submit('批量交付', 'qwen', [{'text': '一'}, {'text': '二'}],
                              workflow_key='tensor-delivery', record_only=True, delivery_ack=True)
    result = wait_job(manager.store.get, identity, ('done',))
    files = [row['audio'] for row in result['segments']]
    records = manager.store.workflow_records()
    assert all(row['inference']['backend'] == 'qwen3_batch' for row in records)
    assert all((manager.workflow_audio.root/name).is_file() for name in files)
    assert not list((manager.root/'audio').glob('*.wav'))
    for name in files:
        assert manager.workflow_audio.delivered(name)['released']
    assert not any((manager.workflow_audio.root/name).exists() for name in files)
    assert all(row['audio_release_reason'] == 'delivered' for row in manager.store.workflow_records())
