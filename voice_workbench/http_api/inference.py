"""Discover/configure optional batch backends and preview routing without queuing."""
import hashlib
import json
import time
from sqlite3 import IntegrityError

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

from ..batch_inference.schemas import (BatchCreateRequest, BatchSettings, PlanRequest,
                                       SetupRequest, BenchmarkRequest)
from ..errors import VoiceError
from .context import manager

router = APIRouter()


@router.get('/inference/backends')
def backends(request: Request):
    status = manager(request).batch.status()
    return {'default': 'auto', 'backends': [{'id': 'native', 'ready': True, 'batch': False},
            {'id': 'qwen3_batch', 'ready': status['ready'], 'batch': True, 'reason': status['reason'],
             'loaded': status['loaded'], 'family': 'qwen3_tts', 'mode': 'clone'}]}


@router.get('/settings/batch-inference')
def settings(request: Request):
    batch = manager(request).batch
    batch.setup.ensure_scan()
    return {**batch.status(), 'setup': batch.setup.options(), 'benchmark': manager(request).benchmark.options()}


@router.put('/settings/batch-inference')
def configure(body: BatchSettings, request: Request):
    return manager(request).batch.configure(body)


@router.post('/inference/setup', status_code=202)
def setup(body: SetupRequest, request: Request):
    return manager(request).batch.setup.start(**body.model_dump())


@router.post('/inference/setup/pause')
def pause_setup(request: Request):
    return manager(request).batch.setup.pause()


@router.get('/inference/benchmark')
def benchmark(request: Request):
    return manager(request).benchmark.options()


@router.post('/inference/benchmark', status_code=202)
def start_benchmark(body: BenchmarkRequest, request: Request):
    return manager(request).benchmark.start(**body.model_dump())


@router.post('/inference/benchmark/cancel')
def cancel_benchmark(request: Request):
    return manager(request).benchmark.cancel()


@router.post('/inference/plan')
def plan(body: PlanRequest, request: Request):
    if any(not text.strip() or len(text) > 5000 for text in body.texts):
        raise VoiceError('INVALID_TEXT', '每条文本需为 1–5000 字', stage='批量计划')
    m = manager(request)
    voice, _ = m.config.resolve(body.voice_id)
    # Resolve only. No seed materialization, reference copy, queued job or model load.
    return m.batch.plan(voice, body.texts)


# -- 对外批量推理 -----------------------------------------------------------
# 其他程序只需要这一组接口：提交一批文本，拿 batch_id，查状态/取音频/取消。
# 不要求调用方理解「作品 / generation / 任务池」；这些是内部实现。

def _batch_view(m, batch_id: str, include_items=True) -> dict:
    job = m.store.get(batch_id)
    if job is None:
        raise VoiceError('BATCH_NOT_FOUND', '批量任务不存在', stage='批量推理')
    segments = job.get('segments') or []
    hub = getattr(getattr(m, 'handoff', None), 'hub', None)
    dispatched = bool(hub and hub.dispatched_items().get(batch_id))
    global_paused = bool(getattr(hub, 'paused', False)) if hub is not None else False
    if dispatched:
        paused = global_paused or batch_id in getattr(hub, 'paused_jobs', set())
    else:
        queued = [item for item in segments if item.get('status') == 'queued']
        paused = global_paused or (bool(queued) and all(item.get('queue_paused') for item in queued))
    items = []
    if include_items:
        for item in segments:
            audio = item.get('audio')
            if audio:
                prefix = '/workflow/audio' if item.get('audio_storage') == 'temporary' else '/audio'
                audio_url = f'{prefix}/{audio}'
            else:
                audio_url = None
            items.append({'id': str(item.get('source_id') or item['idx']),
                          'index': int(item['idx']), 'state': item['status'],
                          'audio_url': audio_url, 'error': item.get('error'),
                          'inference': item.get('inference'),
                          'seconds': item.get('generation_seconds')})
    status = str(job.get('status') or 'queued')
    if status == 'draft':
        status = 'queued'
    result = {'batch_id': batch_id, 'title': job.get('title') or '',
              'created': job.get('created'), 'status': status, 'paused': paused,
              'total': int(job.get('total') or len(segments)),
              'completed': int(job.get('completed') or 0),
              'failed': int(job.get('failed') or 0)}
    if include_items:
        result['items'] = items
    return result


def _batch_digest(body: BatchCreateRequest):
    payload = body.model_dump(exclude={'request_id'})
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     default=str).encode()).hexdigest()


def _existing_batch(m, body, digest):
    existing = m.store.find_by_request_id(body.request_id)
    if existing is None:
        return None
    stored = str(existing.get('request_digest') or '')
    if stored and stored != digest:
        raise VoiceError('BATCH_REQUEST_CONFLICT',
                         '同一个 request_id 对应了不同的请求内容', stage='批量推理')
    return existing


@router.get('/inference/control')
def batch_control_status(request: Request):
    m = manager(request)
    hub = getattr(getattr(m, 'handoff', None), 'hub', None)
    return {'paused': bool(getattr(hub, 'paused', False)) if hub is not None else False,
            'draining': bool(getattr(m, 'batches_draining', False)),
            'active_batches': len(m.store.hidden_job_ids())}


@router.post('/inference/control')
def batch_control(body: dict, request: Request):
    """全局批量控制：pause / resume / drain / abort，只作用于对外批量任务。"""
    m = manager(request)
    action = str(body.get('action') or '').strip().lower()
    hard = bool(body.get('hard', True))
    if action == 'pause':
        m.pause_batches(True, hard=hard)
    elif action == 'resume':
        m.pause_batches(False)
    elif action == 'drain':
        m.set_batch_draining(bool(body.get('enabled', True)))
    elif action == 'abort':
        m.abort_batches()
    else:
        raise VoiceError('BATCH_BAD_ACTION', 'action 只支持 pause / resume / drain / abort',
                         stage='批量控制')
    hub = getattr(getattr(m, 'handoff', None), 'hub', None)
    return {'paused': bool(getattr(hub, 'paused', False)) if hub is not None else False,
            'draining': bool(getattr(m, 'batches_draining', False)),
            'active_batches': len(m.store.hidden_job_ids())}


@router.post('/inference/batches', status_code=202)
def create_batch(body: BatchCreateRequest, request: Request):
    m = manager(request)
    digest = _batch_digest(body) if body.request_id else None
    # 重试幂等：同一个 request_id 直接拿回原来的 batch，不重复建任务。
    if body.request_id:
        existing = _existing_batch(m, body, digest)
        if existing is not None:
            return _batch_view(m, existing['id'])
    if getattr(m, 'batches_draining', False):
        raise VoiceError('BATCH_DRAINING', '批量推理正在排空，暂不接受新批次', stage='批量推理')
    segments = []
    for item in body.items:
        segment = {'text': item.text}
        if item.id:
            segment['source_id'] = item.id
        segments.append(segment)
    try:
        job_id = m.submit(body.title, body.voice_id, segments, overrides=body.overrides,
                          inference_mode='batch', dispatch_hidden=True, request_id=body.request_id,
                          request_digest=digest)
    except IntegrityError:
        # 两个并发请求同时到达时，唯一索引只会让一个写入；另一个回到已有批次。
        existing = _existing_batch(m, body, digest)
        if existing is None:
            raise
        return _batch_view(m, existing['id'])
    m.dispatch_job(job_id, priority=body.priority)
    return _batch_view(m, job_id)


@router.get('/inference/batches')
def list_batches(request: Request, limit: int = 50, active_only: bool = False):
    m = manager(request)
    return {'batches': [_batch_view(m, batch_id, include_items=False)
                        for batch_id in m.store.hidden_batches(limit=limit, active_only=active_only)]}


@router.get('/inference/batches/{batch_id}')
def batch_status(batch_id: str, request: Request):
    return _batch_view(manager(request), batch_id)


@router.post('/inference/batches/{batch_id}/cancel')
def cancel_batch(batch_id: str, request: Request):
    m = manager(request)
    _batch_view(m, batch_id)
    m.cancel(batch_id)
    return _batch_view(m, batch_id)


@router.delete('/inference/batches/{batch_id}')
def delete_batch(batch_id: str, request: Request):
    """删掉一个已完成/已取消的对外批量 job；音频缓存保留。"""
    m = manager(request)
    job = m.store.get(batch_id)
    if job is None or not job.get('dispatch_hidden'):
        raise VoiceError('JOB_NOT_FOUND', '批量任务不存在', stage='批量推理')
    if job.get('status') in ('queued', 'running'):
        m.cancel(batch_id)
    if not m.store.purge_hidden(batch_id):
        raise VoiceError('JOB_NOT_FOUND', '批量任务不存在', stage='批量推理')
    return {'deleted': True, 'batch_id': batch_id}


def _pause_batch(batch_id: str, request: Request, paused: bool, hard: bool = False):
    m = manager(request)
    job = m.store.get(batch_id)
    if job is None:
        raise VoiceError('BATCH_NOT_FOUND', '批量任务不存在', stage='批量推理')
    generations = [int(item.get('generation') or 1) for item in job.get('segments') or []]
    generation = max(generations or [1])
    m.pause(batch_id, generation, paused, hard=hard)
    return _batch_view(m, batch_id)


@router.post('/inference/batches/{batch_id}/pause')
def pause_batch(batch_id: str, request: Request, hard: bool = True):
    return _pause_batch(batch_id, request, True, hard=hard)


@router.post('/inference/batches/{batch_id}/resume')
def resume_batch(batch_id: str, request: Request):
    return _pause_batch(batch_id, request, False)


@router.post('/inference/batches/{batch_id}/wait')
def wait_batch(batch_id: str, request: Request, timeout: float = 30.0, interval: float = 0.25):
    """等这一批到终态；超时返回当前状态和 timed_out=true。

    这是给不方便写轮询的调用方的便捷入口，不改变后台执行方式。
    """
    m = manager(request)
    deadline = time.monotonic() + max(0.0, min(float(timeout or 0), 300.0))
    while True:
        view = _batch_view(m, batch_id)
        if view['status'] in ('done', 'failed', 'cancelled'):
            return {**view, 'timed_out': False}
        if time.monotonic() >= deadline:
            return {**view, 'timed_out': True}
        time.sleep(max(0.05, min(float(interval or 0.25), 2.0)))


@router.get('/inference/batches/{batch_id}/items/{index}/audio')
def batch_audio(batch_id: str, index: int, request: Request):
    m = manager(request)
    job = m.store.get(batch_id)
    if job is None:
        raise VoiceError('BATCH_NOT_FOUND', '批量任务不存在', stage='批量推理')
    item = next((entry for entry in job.get('segments') or []
                 if int(entry['idx']) == int(index)), None)
    if item is None or not item.get('audio'):
        raise VoiceError('AUDIO_NOT_FOUND', '这一条还没有音频', stage='批量推理')
    folder = m.workflow_audio.root if item.get('audio_storage') == 'temporary' else m.root / 'audio'
    path = folder / str(item['audio'])
    if not path.is_file():
        raise VoiceError('AUDIO_NOT_FOUND', '音频文件不在磁盘上', stage='批量推理')
    return FileResponse(path, media_type='audio/wav')
