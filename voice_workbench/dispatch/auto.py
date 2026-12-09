"""提交时自动分流（方案 A）：连接开着，就把从机能做的片段推进池子。

双语工作流走 `POST /jobs` → `manager.submit` → 本地推理队列，从来不经过派活
池——池子的唯一入口是「派发当前作品」按钮，而工作流的作品不在界面上。这个
模块把分流接进提交路径：从机能做的片段进池子（并暂停本地队列对它们的取活），
做不了的留在本地照常算。

调用点在 `manager._submit` 的创建片段之后、`wake.set()` 之前，全程持有
manager 锁——本地队列取活也走 manager 锁，所以不存在「刚入池就被本地顺带
算掉」的窗口。

为什么不用后台定时器扫池子：提交是原子的一步，提交完状态就确定了；定时器
反而要处理「扫描期间又提交了」「暂停和派发竞争」这类时序问题。
"""
from __future__ import annotations


def dispatch_submission(manager, job, priority: int = 0) -> int:
    """把这部作品里从机能做的排队片段推进池子。返回入池的片段数。

    `job` 是 `store.get(job_id)` 的完整形状。四道门槛，任何一道不过就整单
    回本地——自动派发是锦上添花，绝不能因为它改变「提交总能生成」这个保证：

    1. 配置 `dispatch.auto` 为 true（默认关：开连接不等于愿意把活交出去）；
    2. 连接开着（`handoff.link == "on"`）——关着时从机根本来不了；
    3. 有在线从机报过音色（`live_voices()` 非空）；
    4. 作品的音色从机有；片段用的是作品音色（指纹一致）。

    指纹一致这一条还要兜住多音色对白：片段带了 `prepared_voice`，指纹与作品
    不同，而派活任务只有一个音色——派过去就会被念错声音。这些段留在本地。
    """
    if not manager.config.dispatch_auto():
        return 0
    handoff = getattr(manager, "handoff", None)
    hub = getattr(handoff, "hub", None)
    if hub is None or getattr(handoff, "link", "") != "on":
        return 0
    voices = hub.live_voices()
    if not voices:
        return 0
    voice_id = str((job.get("voice") or {}).get("id") or "")
    if voice_id and voice_id not in voices:
        return 0
    job_id = str(job.get("id") or "")
    if not job_id:
        return 0
    items = [{"idx": int(s["idx"]), "text": str(s["text"])}
             for s in job.get("segments") or []
             if s.get("status") == "queued" and not s.get("queue_paused")
             and str(s.get("text") or "").strip()
             and (s.get("fingerprint") or job.get("fingerprint")) == job.get("fingerprint")]
    if not items:
        return 0
    # 重复提交同一 generation 时 plan 会认出已有的任务（reused）：池子仍然
    # 占着这些片段，暂停照做——本地不能又开始算它们。
    fingerprint = str(job.get("fingerprint") or next(
        (s.get("fingerprint") for s in job.get("segments") or [] if s.get("fingerprint")), ""))
    hub.plan(job.get("display_title") or job.get("title") or "未命名",
             voice_id, job.get("overrides"), items, job=job_id, fingerprint=fingerprint,
             priority=int(priority or 0))
    manager.store.pause_segments(job_id, [item["idx"] for item in items], paused=True)
    return len(items)


def resume_dispatched(manager, mapping) -> int:
    """池子清空了：被派走的片段取消暂停，本地队列把它们捡起来。

    `mapping` 来自 `hub.dispatched_items()`（清空前抓的快照）。只解除 `queued`
    段的暂停——已经算完的（done）不在 paused 之列，被用户单独暂停的整代
    （pause_generation）虽然会被一并放开，但那是「清空池子」语义的一部分：
    用户要的是这批活回本地，不是半途搁浅。
    """
    resumed = 0
    for job_id, idxs in (mapping or {}).items():
        resumed += manager.store.pause_segments(job_id, idxs, paused=False)
    if resumed:
        wake = getattr(manager, "wake", None)
        if wake is not None:
            wake.set()
    return resumed


__all__ = ["dispatch_submission", "resume_dispatched"]
