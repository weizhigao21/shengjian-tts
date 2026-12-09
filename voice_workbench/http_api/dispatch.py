"""主仆模式的两端在本机上的开关。

- 主端：`POST /handoff/dispatch` 把某个作品里还没生成的文本切进任务池。
- 从端：`POST /handoff/slave` 连上主电脑开始等活，`GET /handoff/slave` 给极简
  窗口轮询（状态 + 指令 + 运行库三项都在一次响应里）。

路径都挂在 `/handoff` 下面有两个原因：一是它们同属主仆模式，二是
`test_module_boundaries` 的冻结契约按这个前缀整体豁免——新增能力不该改动
已经发布出去的接口形状。
"""
from __future__ import annotations

from fastapi import APIRouter, Request

from ..config import voice_fingerprint
from ..errors import VoiceError
from .context import manager, get_job

router = APIRouter()


@router.get("/handoff/slave")
def slave_status(request: Request):
    m = manager(request)
    # 自测状态也塞进这一份响应：从机窗口每 1.2 秒只打这一个地址，
    # 多打一次接口就多一个「两个数字对不上」的机会。
    return {"agent": m.dispatch_agent.snapshot(), "runtime": m.runtime_report.report(),
            "selftest": m.dispatch_selftest.snapshot()}


@router.post("/handoff/slave", status_code=202)
def slave_start(body: dict, request: Request):
    m = manager(request)
    try:
        return {"agent": m.dispatch_agent.start(body.get("host"), body.get("port"),
                                                body.get("code"), body.get("name") or "")}
    except Exception as exc:      # AgentError 或端口不合法，都归到同一个码上
        raise VoiceError("DISPATCH_BAD_REQUEST", str(exc), stage="连接主电脑") from exc


@router.post("/handoff/slave/stop")
def slave_stop(request: Request):
    m = manager(request)
    m.dispatch_agent.stop()
    return {"agent": m.dispatch_agent.snapshot()}


@router.get("/handoff/dispatch")
def dispatch_status(request: Request):
    return manager(request).handoff.status()


@router.post("/handoff/dispatch", status_code=202)
def dispatch_plan(body: dict, request: Request):
    """把作品里还没生成的片段切成任务。每个任务几条文本由 `dispatch.chunk` 决定。

    以前这里写死 1 条「够小才好被多台分掉」——但批量后端只在同一个任务内合批，
    任务只有 1 条，从机的显卡就永远跑在最慢的那一档（实测比 8 条慢 4–5 倍）。
    多台分掉靠的是任务数量，不是把每个任务切到最小。

    带上 `idx` 和 `job_id`：从机算完要靠这两个把音频送回原片段，只给文本的话
    主端只能按「第几条」猜，一旦有段失败或被跳过，后面全部错位。
    """
    m = manager(request)
    job = get_job(m, str(body.get("job_id") or ""))
    voice = job.get("voice") or {}
    items = [{"idx": item["idx"], "text": item["text"]} for item in job["segments"]
             if item["text"].strip() and item["status"] in ("queued", "failed")]
    if not items:
        raise VoiceError("EMPTY_TEXT", "这个作品没有待生成的片段", stage="派发任务")
    # 参考音频/模型换了，音色 id 往往不变；只按 id 判重会把新参数派成旧任务。
    fingerprint = str(job.get("fingerprint") or next(
        (item.get("fingerprint") for item in job["segments"] if item.get("fingerprint")), ""))
    if not fingerprint:
        try:
            fingerprint = voice_fingerprint(voice) if voice else ""
        except Exception:              # noqa: BLE001 - 指纹算不出来不该挡住派发
            fingerprint = ""
    answer = m.handoff.hub.plan(job.get("display_title") or job.get("title") or "未命名",
                                voice.get("id") or job.get("model_name") or "",
                                job.get("overrides"), items,
                                chunk=int(body["chunk"]) if body.get("chunk") else None,
                                job=str(job.get("id") or ""), fingerprint=fingerprint,
                                retry_failed=bool(body.get("retry_failed", True)),
                                priority=int(body.get("priority") or 0),
                                pair_lengths=bool(body.get("pair_lengths")))
    # 手动派发也要暂停本地取活：否则本地队列和远端池子会同时算同一段，
    # 远端结果回来时本地正在 running，adopter 只能跳过，白跑一趟。
    paused = m.store.pause_segments(str(job.get("id") or ""),
                                    [int(item["idx"]) for item in items], paused=True)
    return {**answer, "paused": paused, "dispatch": m.handoff.hub.snapshot()}


@router.post("/handoff/dispatch/pause")
def dispatch_pause(request: Request, body: dict | None = None):
    """暂停任务池：不再发新活；hard=true 时把在跑的批撤回队列。"""
    m = manager(request)
    hard = bool((body or {}).get("hard"))
    requeued = m.handoff.hub.pause(hard=hard)
    return {"paused": True, "requeued": requeued, "dispatch": m.handoff.hub.snapshot()}


@router.post("/handoff/dispatch/resume")
def dispatch_resume(request: Request):
    m = manager(request)
    m.handoff.hub.resume()
    return {"paused": False, "dispatch": m.handoff.hub.snapshot()}


@router.post("/handoff/dispatch/retry")
def dispatch_retry(body: dict, request: Request):
    """手动重派失败的批次。带 `task_ids` 指定；否则重派该作品所有失败任务。"""
    m = manager(request)
    hub = m.handoff.hub
    ids = body.get("task_ids")
    if ids is None and body.get("job_id"):
        job = str(body.get("job_id"))
        ids = [task["id"] for task in hub.task_list(job=job, state="failed")]
    retried = hub.retry(ids or [])
    return {"retried": retried, "dispatch": hub.snapshot()}


@router.post("/handoff/dispatch/cancel")
def dispatch_cancel(body: dict, request: Request):
    """撤下一条派发任务；运行中的从机会在下一次 poll 停手。"""
    m = manager(request)
    task_id = str(body.get("task_id") or "")
    if not task_id:
        raise VoiceError("DISPATCH_BAD_REQUEST", "缺少 task_id", stage="取消任务")
    done = m.handoff.hub.cancel_task(task_id)
    return {"ok": done, "dispatch": m.handoff.hub.snapshot()}


@router.post("/handoff/dispatch/clear")
def dispatch_clear(request: Request):
    m = manager(request)
    # 清空前抓快照：清了就不知道哪些片段曾被池子占着（它们被暂停了本地取活）。
    mapping = m.handoff.hub.dispatched_items()
    m.handoff.hub.reset()
    resumed = m.resume_dispatched(mapping)
    # 快照外的漏网片段（历史遗留、清空前就已被取消的任务）也一并放开：
    # 池子已空，任何「派活暂停」都没有存在理由。这里是用户显式点的「清空池子」，
    # 语义就是「活回到本机」，所以 hold=False——启动核对那条路才按配置按住。
    # 已经标成遗留（stale）的行不动：那些要等用户在界面上选。
    released = m.reconcile_paused(hold=False)
    return {"dispatch": m.handoff.hub.snapshot(), "resumed": resumed,
            "released": released}


@router.post("/handoff/dispatch/stale")
def dispatch_stale(body: dict, request: Request):
    """处理派活遗留段：`action=release` 在本机生成，`action=cancel` 取消这些段。

    遗留段是「派给从机、结果没回来、现在谁都不管」的片段。0.19.14 把它们的
    兜底做法写成了「解除暂停 = 本机开算」，于是重启后程序会在没人点生成的
    情况下自己算几千段。现在它们停在这里等一次明确的选择。
    """
    m = manager(request)
    action = str(body.get("action") or "").strip().lower()
    jobs = [str(job) for job in (body.get("jobs") or []) if job] or None
    if action == "release":
        count = m.release_stale(jobs)
    elif action == "cancel":
        count = m.cancel_stale(jobs)
    else:
        raise VoiceError("DISPATCH_BAD_REQUEST", "action 只能是 release 或 cancel",
                         stage="遗留片段")
    return {"action": action, "count": count, "stale": m.stale_segments(),
            "dispatch": m.handoff.hub.snapshot()}


# -- 自测 -------------------------------------------------------------------
# 和上面几个入口的区别：那些是「别人派活」，这个是「自己给自己派 50 条」，
# 用来在交付前确认这台机器真的能跑批量、池子真的走得通。

@router.get("/handoff/selftest")
def selftest_status(request: Request):
    return manager(request).dispatch_selftest.snapshot()


@router.post("/handoff/selftest", status_code=202)
def selftest_start(body: dict, request: Request):
    m = manager(request)
    try:
        return {"selftest": m.dispatch_selftest.start(body.get("count") or 50,
                                                      body.get("chunk"),
                                                      body.get("voice") or "")}
    except Exception as exc:      # 已经在跑、缺音色，都归到「现在不能开始」
        raise VoiceError("DISPATCH_BAD_REQUEST", str(exc), stage="自测") from exc


@router.post("/handoff/selftest/stop")
def selftest_stop(request: Request):
    m = manager(request)
    m.dispatch_selftest.stop()
    return {"selftest": m.dispatch_selftest.snapshot()}
