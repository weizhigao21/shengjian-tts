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
    answer = m.handoff.hub.plan(job.get("display_title") or job.get("title") or "未命名",
                                voice.get("id") or job.get("model_name") or "",
                                job.get("overrides"), items,
                                chunk=int(body["chunk"]) if body.get("chunk") else None,
                                job=str(job.get("id") or ""))
    return {**answer, "dispatch": m.handoff.hub.snapshot()}


@router.post("/handoff/dispatch/clear")
def dispatch_clear(request: Request):
    m = manager(request)
    # 清空前抓快照：清了就不知道哪些片段曾被池子占着（它们被暂停了本地取活）。
    mapping = m.handoff.hub.dispatched_items()
    m.handoff.hub.clear()
    resumed = m.resume_dispatched(mapping)
    return {"dispatch": m.handoff.hub.snapshot(), "resumed": resumed}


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
