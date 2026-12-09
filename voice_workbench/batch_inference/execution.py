"""Queue integration, isolated result cache, cancellation and one-time native fallback."""
import hashlib
import json
import os
from pathlib import Path
from time import perf_counter

from ..config import atomic_json, file_digest, voice_fingerprint
from ..errors import describe_error, VoiceError
from ..runner import validate_wave
from ..audio_trim import trim_leading_silence
from .policy import LANGUAGES, PARAMETERS, model_signature, options, token_budget


class BatchExecution:
    @staticmethod
    def _item_job(job, item):
        # 跨请求合批时 items 来自不同 job；结果必须回到各自的作品/批次。
        return str(item.get("job_id") or job["id"])

    def _execute_batch(self, slot, job, items, cancelled):
        paths = [self.root / 'temporary' / f"{self._item_job(job, item)}-{item['idx']}-batch.wav"
                 for item in items]
        try:
            for item in items:
                if voice_fingerprint(item["voice"]) != item["fingerprint"]:
                    raise VoiceError("VOICE_VERSION_CHANGED", "排队期间模型或参考音频发生变化")
            settings = self.batch.settings
            signature = model_signature(settings, self.batch.versions)
            # Batch composition affects RNG consumption. Partition the result cache
            # by the complete ordered batch as well as model/backend identity.
            composition = [(i["fingerprint"], i["text"]) for i in items]
            cohort = hashlib.sha256((signature + json.dumps(composition, ensure_ascii=False)).encode()).hexdigest()
            targets, keys, cached = [], [], []
            for position, item in enumerate(items):
                key = hashlib.sha256(f"qwen-batch-v1:{cohort}:{position}".encode()).hexdigest()
                transient = item["audio_storage"] == "temporary"
                if transient or item.get("force_generate"):
                    key = hashlib.sha256(f"take:{self._item_job(job, item)}:{item['idx']}:{key}".encode()).hexdigest()
                output = (self.workflow_audio.root if transient else self.root / 'audio') / (key + '.wav')
                record = None if transient or item.get("force_generate") else self.store.cache_get(key)
                valid = False
                if record:
                    try:
                        validate_wave(output)
                        valid = record['checksum'] == file_digest(str(output))
                    except Exception:
                        pass
                targets.append(output); keys.append(key); cached.append(valid)
            elapsed, answer = 0.0, {}
            if not all(cached):
                with self.lock:
                    if cancelled.is_set() or self.stopping.is_set():
                        return
                    # Retain only one resident inference backend on the GPU.
                    for runner in self.runners.values():
                        runner.interrupt()
                first = items[0]['voice']
                request = options(first)
                decoding = {target: request[source] for source, target in PARAMETERS.items() if source in request}
                if 'max_new_tokens' in decoding:
                    decoding['max_new_tokens'] = token_budget([item['text'] for item in items],
                                                              decoding['max_new_tokens'])
                payload = {"voice": {k: first[k] for k in ('reference_audio', 'reference_text')},
                           "seed": request.get('seed', -1),
                           "cpu_threads": self.config.performance()['cpu_threads'],
                           "options": decoding,
                           "items": [{"text": item['text'], "language": LANGUAGES[item['voice']['language']], "output": str(path)}
                                     for item, path in zip(items, paths)]}
                started = perf_counter()
                # 冷启动（进程要重新 spawn、导入 torch/qwen、加载权重）与普通生成
                # 在界面上从来分不出来：两者都显示「生成中 0/N」。真机实测从机
                # 首个批次要 40–70 秒，这段时间用户只能看到 GPU 空着、进度不动。
                # 按「进程是否已预热」标出真实阶段，界面才能说「加载模型…」。
                probe = getattr(self.batch.process, 'ready', None)
                warm = bool(probe(settings, signature)) if callable(probe) else True
                self.execution_phase(slot, 'generating' if warm else 'loading')
                answer = self.batch.process.generate(settings, signature, payload, cancelled,
                    max(i['voice']['timeout'] for i in items))
                elapsed = perf_counter() - started
                if answer.get('count') != len(items):
                    raise VoiceError('BATCH_RESULT_COUNT', '批量音频数量与请求不符')
                # Validate every output before committing any result. A malformed
                # batch cannot leave half a batch marked successful.
                for path in paths:
                    validate_wave(path)
                    # The worker writes the engine's raw answer; the lead-in
                    # silence varies per take, so it is cut before the result
                    # reaches the library or the cache.
                    if self.config.trim_silence():
                        trim_leading_silence(path)
                if model_signature(settings, self.batch.versions) != signature:
                    raise VoiceError('BATCH_MODEL_CHANGED', '批量推理期间原始模型文件发生变化')
            metadata = {"backend": 'qwen3_batch', "batch_size": len(items), "batch_seconds": elapsed,
                        "model_signature": signature, **{k: answer[k] for k in
                        ('warm_model', 'prompt_cache_hit', 'prompt_disk_hit', 'load_seconds', 'prompt_seconds', 'inference_seconds',
                         # Where the seconds outside the model go: interpreter start,
                         # weight load, prompt build, the WAV writes, and the IPC
                         # left over when those four do not add up to the round trip.
                         'import_seconds', 'generate_seconds', 'write_seconds',
                         'spawn_seconds', 'roundtrip_seconds', 'ipc_seconds',
                         # `batch_seconds - call_seconds` is the caller's own
                         # queueing around the call; `call_seconds - roundtrip`
                         # is the worker lock; `start_seconds` splits the latter
                         # down to the wait before the request is even written.
                         'call_seconds', 'start_seconds',
                         'precision', 'precision_reason',
                         'predictor_mode', 'predictor_revision', 'predictor_calls', 'predictor_fallback_calls', 'predictor_reason',
                         'predictor_graph_captures', 'predictor_graph_replays', 'predictor_graph_fallbacks', 'predictor_graph_reliefs', 'predictor_graph_lights', 'predictor_graph_downgraded', 'predictor_graph_reason',
                         'predictor_downgrades', 'predictor_graph_rearms',
                         'talker_mode', 'talker_revision', 'talker_calls', 'talker_fallback_calls', 'talker_reason',
                         'talker_graph_captures', 'talker_graph_replays', 'talker_graph_fallbacks', 'talker_graph_downgraded', 'talker_graph_reason',
                         'talker_downgrades', 'talker_graph_rearms') if k in answer}}
            with self.lock:
                if cancelled.is_set() or self.stopping.is_set():
                    return
                for item, path, output, key in zip(items, paths, targets, keys):
                    if not all(cached):
                        os.replace(path, output)
                        if item['audio_storage'] != 'temporary':
                            self.store.cache_put(key, output, file_digest(str(output)))
                    details = validate_wave(output)
                    self.store.finish(self._item_job(job, item), item['idx'], audio=output.name, cached=all(cached),
                        duration=details['duration'], generation_seconds=elapsed, inference=metadata)
                # Only real inference proves the pressure is gone; a fully cached
                # batch never touched the GPU and must not restore the size.
                if not all(cached):
                    self.batch.adaptive.succeeded(job['id'])
                self.batch.last_result = dict(metadata, job_id=job['id'], indices=[i['idx'] for i in items])
                self.execution_finished(slot, 'done', cached=all(cached), inference=metadata)
        except Exception as exc:
            self.batch.process.interrupt()
            if not cancelled.is_set() and not self.stopping.is_set():
                error = describe_error(exc, '批量推理')
                try:
                    atomic_json(self.root / 'logs' / f"batch-{job['id']}-{items[0]['idx']}.json",
                                {'error': error, 'traceback': getattr(exc, 'engine_traceback', '')})
                except OSError:
                    pass
                with self.lock:
                    if cancelled.is_set() or self.stopping.is_set():
                        return
                    # A retryable failure first trims the micro-batch and keeps the
                    # rows on this engine; only a batch that stalls at the floor
                    # hands them to the native engine.
                    retry = self.batch.adaptive.degrade(job['id'], error)
                    if retry:
                        self.execution_finished(slot, 'degraded', inference={
                            'degraded_reason': retry, 'batch_limit': self.batch.adaptive.cap})
                    else:
                        self.batch.fallback(job, items[0], error['message'])
                        self.execution_finished(slot, 'fallback', inference={'fallback_reason': error['message']})
                    for item in items:
                        self.store.requeue(self._item_job(job, item), item['idx'])
        finally:
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            with self.lock:
                if cancelled.is_set():
                    # hard 暂停会把本机在跑的批 interrupt 掉；这些行还停在
                    # running，必须放回队列（并保留 queue_paused），恢复后才
                    # 能继续。真正取消时 store.cancel 已把行改成 cancelled，
                    # requeue 只认 running，不会把取消的任务复活。
                    for item in items:
                        self.store.requeue(self._item_job(job, item), item['idx'])
                    self.execution_finished(slot, 'cancelled')
                self.active.pop(slot, None)
                self.current = next(((a['job_id'], a['index']) for a in self.active.values()), None)
                self.wake.set()
