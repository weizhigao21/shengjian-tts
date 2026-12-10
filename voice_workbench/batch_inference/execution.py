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


# 一批的账本：除了模型自己报的秒数，管道、进程、精度、CUDA 图重捕获全部留痕。
ANSWER_FIELDS = ('warm_model', 'prompt_cache_hit', 'prompt_disk_hit', 'load_seconds', 'prompt_seconds',
                 'inference_seconds',
                 # Where the seconds outside the model go: interpreter start,
                 # weight load, prompt build, the WAV writes, and the IPC left
                 # over when those four do not add up to the round trip.
                 'import_seconds', 'generate_seconds', 'write_seconds',
                 'spawn_seconds', 'roundtrip_seconds', 'ipc_seconds',
                 # `batch_seconds - call_seconds` is the caller's own queueing
                 # around the call; `call_seconds - roundtrip` is the worker lock;
                 # `start_seconds` splits the latter down to the wait before the
                 # request is even written.
                 'call_seconds', 'start_seconds',
                 'precision', 'precision_reason',
                 'predictor_mode', 'predictor_revision', 'predictor_calls', 'predictor_fallback_calls',
                 'predictor_reason', 'predictor_graph_captures', 'predictor_graph_replays',
                 'predictor_graph_fallbacks', 'predictor_graph_reliefs', 'predictor_graph_lights',
                 'predictor_graph_downgraded', 'predictor_graph_reason', 'predictor_downgrades',
                 'predictor_graph_rearms',
                 'talker_mode', 'talker_revision', 'talker_calls', 'talker_fallback_calls', 'talker_reason',
                 'talker_graph_captures', 'talker_graph_replays', 'talker_graph_fallbacks',
                 'talker_graph_downgraded', 'talker_graph_reason', 'talker_downgrades', 'talker_graph_rearms')


class BatchExecution:
    @staticmethod
    def _item_job(job, item):
        # 跨请求合批时 items 来自不同 job；结果必须回到各自的作品/批次。
        return str(item.get("job_id") or job["id"])

    def _pipeline(self):
        """预取器；替身对象没有这一项时返回 None，整条道退回串行。"""
        return getattr(self.batch, 'pipeline', None)

    def _execute_batch(self, slot, job, items, cancelled, prepared=None):
        """批道入口：一批接一批，中间不留 GPU 空档。

        上一版是「算完 k → 提交 k → 才去领 k+1」，于是领活加备货那 0.6~2.5 秒全
        花在显卡空转上（实测每批之间空 0.8~2.5 秒）。现在改成「收 k → 把预取好的
        k+1 写进管道 → 提交 k」：显卡一腾出手就有的算，入库收尾与推理并行。预取批
        取不到、复查没过、或者进程只认老接口，都退回一步一批的原样，最坏等于上一版。
        """
        try:
            prepared = prepared or self._prepare_batch(job, items, cancelled)
            if prepared.get("cancelled") is not cancelled:
                prepared = dict(prepared, cancelled=cancelled)
        except Exception as exc:
            self._fail_batch(slot, {"job": job, "items": items, "cancelled": cancelled}, exc)
            prepared = None
        written = []
        last = None
        pipeline = self._pipeline()
        while prepared is not None:
            last = prepared
            written.append(prepared["paths"])
            if prepared.get("handle") is not None:
                # 交接时已经写进管道了（这正是流水线省下的那段时间）。
                mode, handle = "pipelined", prepared["handle"]
            else:
                mode, handle = self._submit_batch(slot, prepared, cancelled)
                prepared["handle"] = handle
            following = None
            if mode != "skip":
                # 请求已经进管道，显卡开始算这批 → 趁这段时间备下一批。
                if pipeline is not None:
                    pipeline.request()
                try:
                    answer = self._answer(prepared, mode, prepared["cancelled"])
                    following = self._take_prefetch() if mode != "cached" else None
                    if not self._commit_batch(slot, prepared, answer):
                        if following is not None:
                            written.append(following["paths"])
                            if pipeline is not None:
                                pipeline.discard(following, 'not-committed')
                        following = None
                        break
                except Exception as exc:
                    if following is not None:
                        # 已经交给显卡的下一批会被 interrupt 一起带走，先归还队列。
                        written.append(following["paths"])
                        if pipeline is not None:
                            pipeline.discard(following, 'batch-failed')
                    self._fail_batch(slot, prepared, exc)
                    following = None
                    break
            prepared = following
            if prepared is not None:
                self._swap_slot(slot, prepared)
        self._release_slot(slot, last or {"job": job, "items": items, "cancelled": cancelled}, written)

    def _prepare_batch(self, job, items, cancelled):
        """备货：核对音色版本、算载荷、查结果缓存。不碰 GPU，也不碰管道。"""
        paths = [self.root / 'temporary' / f"{self._item_job(job, item)}-{item['idx']}-batch.wav"
                 for item in items]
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
        payload, timeout, warm = None, 0.0, True
        if not all(cached):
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
                       "items": [{"text": item['text'], "language": LANGUAGES[item['voice']['language']],
                                  "output": str(path)} for item, path in zip(items, paths)]}
            timeout = max(i['voice']['timeout'] for i in items)
            # 冷启动（进程要重新 spawn、导入 torch/qwen、加载权重）与普通生成在
            # 界面上从来分不出来：两者都显示「生成中 0/N」。真机实测从机首个批次
            # 要 40-70 秒，这段时间用户只能看到 GPU 空着、进度不动。按「进程是否
            # 已预热」标出真实阶段，界面才能说「加载模型…」。
            probe = getattr(self.batch.process, 'ready', None)
            warm = bool(probe(settings, signature)) if callable(probe) else True
        return {"job": job, "items": items, "paths": paths, "targets": targets, "keys": keys,
                "cached": cached, "cached_all": all(cached), "settings": settings, "signature": signature,
                "payload": payload, "timeout": timeout, "warm": warm, "cancelled": cancelled,
                "elapsed": 0.0, "prefetched": False, "handoff_seconds": 0.0, "handle": None}

    def _submit_batch(self, slot, prepared, cancelled):
        """把这批交给 GPU。返回 (mode, handle)，mode 为 cached/pipelined/serial/skip。"""
        if prepared["cached_all"]:
            return "cached", None
        with self.lock:
            if cancelled.is_set() or self.stopping.is_set():
                return "skip", None
            # Retain only one resident inference backend on the GPU.
            for runner in self.runners.values():
                runner.interrupt()
            self.execution_phase(slot, 'generating' if prepared["warm"] else 'loading')
        return self._write(prepared)

    def _write(self, prepared):
        """写入载荷；只实现老接口的进程（含测试替身）退回 generate 串行路径。"""
        submit = getattr(self.batch.process, 'submit', None)
        if callable(submit):
            handle = submit(prepared["settings"], prepared["signature"], prepared["payload"])
            if handle is not None:
                return "pipelined", handle
        return "serial", None

    def _answer(self, prepared, mode, cancelled):
        """取这批的结果：流水线走 collect，老路径走 generate（写了就等）。"""
        if mode == "cached":
            prepared["elapsed"] = 0.0
            return {}
        started = perf_counter()
        try:
            if mode == "pipelined":
                answer = self.batch.process.collect(prepared["handle"], cancelled, prepared["timeout"])
            else:
                answer = self.batch.process.generate(prepared["settings"], prepared["signature"],
                                                    prepared["payload"], cancelled, prepared["timeout"])
            return answer or {}
        finally:
            prepared["elapsed"] = perf_counter() - started

    def _take_prefetch(self):
        """把预取好的下一批立刻写进管道；拿不到、或者它已经不该算了，返回 None。"""
        pipeline = getattr(self.batch, 'pipeline', None)
        if pipeline is None:
            return None
        following = pipeline.take()
        if following is None:
            return None
        started = perf_counter()
        if not self._prefetch_still_valid(following):
            # 预取之后用户取消了、暂停了，或者换了音色版本：整批原样退回队列。
            pipeline.discard(following, 'handoff-check')
            return None
        mode, handle = "serial", None
        try:
            mode, handle = self._write(following)
        except Exception as exc:
            # 交接失败绝不能连累刚算完的那一批：这批退回队列，下一轮重新领。
            pipeline.discard(following, f'handoff-{type(exc).__name__}')
            return None
        following["handoff_seconds"] = round(perf_counter() - started, 3)
        if mode != "pipelined":
            pipeline.discard(following, f'submit-{mode}')
            return None
        following["handle"] = handle
        following["prefetched"] = True
        return following

    def _prefetch_still_valid(self, prepared):
        """交给 GPU 前的复查：这些行必须还在跑、没被暂停、没换 Generation。"""
        wanted = {(self._item_job(prepared["job"], item), int(item['idx'])) for item in prepared["items"]}
        generations = {int(item['generation'] or 0) for item in prepared['items']}
        try:
            return self.store.running_rows(wanted, generations) == wanted
        except (OSError, ValueError):
            return False

    def _swap_slot(self, slot, prepared):
        """槽位改登记已经交给 GPU 的那一批，取消/暂停才找得到它。"""
        job, items = prepared["job"], prepared["items"]
        with self.lock:
            self.active[slot] = {"job_id": job["id"], "index": items[0]["idx"],
                                 "jobs": sorted({str(i.get("job_id") or job["id"]) for i in items}),
                                 "generation": items[0]["generation"], "capacity": 1,
                                 "cancelled": prepared["cancelled"], "batch": True,
                                 "indices": [i["idx"] for i in items],
                                 "phase": 'generating' if prepared["warm"] else 'loading'}
            self.current = (job["id"], items[0]["idx"])
            self.wake.set()

    def _commit_batch(self, slot, prepared, answer):
        """校验结果并入库。逻辑与上一版逐字相同，只是挪到了 GPU 已经转起来之后。"""
        job, items = prepared["job"], prepared["items"]
        paths, targets, keys, cached = prepared["paths"], prepared["targets"], prepared["keys"], prepared["cached"]
        cached_all = prepared["cached_all"]
        elapsed, signature = prepared["elapsed"], prepared["signature"]
        if not cached_all:
            if answer.get('count') != len(items):
                raise VoiceError('BATCH_RESULT_COUNT', '批量音频数量与请求不符')
            # Validate every output before committing any result. A malformed
            # batch cannot leave half a batch marked successful.
            for path in paths:
                validate_wave(path)
                # The worker writes the engine's raw answer; the lead-in silence
                # varies per take, so it is cut before the result reaches the
                # library or the cache.
                if self.config.trim_silence():
                    trim_leading_silence(path)
            if model_signature(prepared["settings"], self.batch.versions) != signature:
                raise VoiceError('BATCH_MODEL_CHANGED', '批量推理期间原始模型文件发生变化')
        metadata = {"backend": 'qwen3_batch', "batch_size": len(items), "batch_seconds": elapsed,
                    "model_signature": signature,
                    # 流水线留痕：这批是不是预取来的、交接花了多久。批间空隙有没有
                    # 真的压掉，看这两个字段就够，不用再去翻界面。
                    "pipelined": bool(prepared.get("prefetched")),
                    "handoff_seconds": prepared.get("handoff_seconds", 0.0),
                    **{k: answer[k] for k in ANSWER_FIELDS if k in answer}}
        cancelled = prepared["cancelled"]
        with self.lock:
            if cancelled.is_set() or self.stopping.is_set():
                return False
            for item, path, output, key in zip(items, paths, targets, keys):
                if not cached_all:
                    os.replace(path, output)
                    if item['audio_storage'] != 'temporary':
                        self.store.cache_put(key, output, file_digest(str(output)))
                details = validate_wave(output)
                self.store.finish(self._item_job(job, item), item['idx'], audio=output.name, cached=cached_all,
                    duration=details['duration'], generation_seconds=elapsed, inference=metadata)
            # Only real inference proves the pressure is gone; a fully cached
            # batch never touched the GPU and must not restore the size.
            if not cached_all:
                self.batch.adaptive.succeeded(job['id'])
            self.batch.last_result = dict(metadata, job_id=job['id'], indices=[i['idx'] for i in items])
            self.execution_finished(slot, 'done', cached=cached_all, inference=metadata)
            return True

    def _fail_batch(self, slot, prepared, exc):
        self.batch.process.interrupt()
        job, items = prepared["job"], prepared["items"]
        cancelled = prepared["cancelled"]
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

    def _release_slot(self, slot, prepared, written=()):
        for paths in written:
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        job, items, cancelled = prepared["job"], prepared["items"], prepared["cancelled"]
        with self.lock:
            if cancelled.is_set():
                # hard 暂停会把本机在跑的批 interrupt 掉；这些行还停在 running，
                # 必须放回队列（并保留 queue_paused），恢复后才能继续。真正取消时
                # store.cancel 已把行改成 cancelled，requeue 只认 running，不会
                # 把取消的任务复活。
                for item in items:
                    self.store.requeue(self._item_job(job, item), item['idx'])
                self.execution_finished(slot, 'cancelled')
            self.active.pop(slot, None)
            self.current = next(((a['job_id'], a['index']) for a in self.active.values()), None)
            self.wake.set()
