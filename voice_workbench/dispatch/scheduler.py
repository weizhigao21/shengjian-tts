"""调度排序策略：纯函数，不碰锁、不碰账本、不碰网络。

`hub._take` 只负责「遍历候选、做硬约束、领取」；为什么某条任务排在另一条
前面，全部收在这里。这样优先级、aging、批量适配与显存压力可以脱离一个
运行中的 hub 单独测试，也避免主端状态机继续膨胀。
"""
from __future__ import annotations

from . import protocol as p


def remaining_items(task: dict) -> list:
    """这一批里还没交回的条目；与 hub 的 `_open_items` 同一语义。"""
    received = task.get("received") or {}
    return [item for item in task.get("items") or []
            if item.get("id") not in received]


def effective_priority(task: dict, now: float) -> int:
    """基础优先级 + 等待时长的 aging，封顶 100 级。

    aging 只解决「低优先级永久饿死」，不改变「高优先级先走」：一个刚入池的
    高优先级任务仍会排在等了一会儿的低优先级任务前面，直到后者等够足够多的
    个 `AGING_SECONDS`。
    """
    base = int(task.get("priority") or 0)
    created = float(task.get("created") or 0.0)
    aged = (int(max(0.0, now - created) // p.AGING_SECONDS)
            if p.AGING_SECONDS else 0)
    return base + min(100, aged)


def capacity_rank(task: dict, peer: dict, now: float) -> tuple:
    """同一有效优先级内的容量/显存次级排序，不改变 priority/aging 的主序。

    - 从机设备卡上的「每批 N 条」是它的安全批量。剩余条目超过 N 的任务
      排在「刚好放得下」的任务后面，少让批量后端再拆一次。
    - GPU 余量低于 10% 时，按剩余条目数从少到多挑，先给小批让显存缓过来。
      数据超过 `PEER_METRICS_TTL` 或没有 nvidia-smi 时完全不做判断。
    - 这只是排序偏好：池子里只剩大任务时仍然会派出去，不会把任务饿死。
    """
    count = len(remaining_items(task)) if task.get("items") else 1
    limit = peer.get("limit") or {}
    try:
        batch = max(0, int(limit.get("batch") or 0))
    except (TypeError, ValueError):
        batch = 0
    fit = 1 if batch and count > batch else 0

    pressure = 0
    metrics = peer.get("metrics") or {}
    if isinstance(metrics, dict):
        age = now - float(peer.get("metrics_at") or 0.0)
        gpu = metrics.get("gpu")
        if age <= p.PEER_METRICS_TTL and isinstance(gpu, dict):
            try:
                total = float(gpu.get("gpu_total_mb") or 0)
                used = float(gpu.get("gpu_used_mb") or 0)
                util = float(gpu.get("gpu_util") or 0)
            except (TypeError, ValueError):
                total = used = util = 0.0
            if total > 0:
                free_ratio = max(0.0, min(1.0, (total - used) / total))
                if free_ratio < p.GPU_LOW_FREE_RATIO:
                    pressure = 2
                elif free_ratio < p.GPU_TIGHT_FREE_RATIO:
                    pressure = 1
                if util >= 85:
                    pressure = max(pressure, 1)
    # 只有显存已经很紧才按条目数升序；偏紧仍保持 FIFO，避免频繁抖动。
    return (fit, count if pressure >= 2 else 0)


def rank_key(task: dict, peer: dict, now: float) -> tuple:
    """`_take` 的排序键：优先级/aging 是主序，容量是次级。"""
    return (-effective_priority(task, now), *capacity_rank(task, peer, now))


__all__ = ["remaining_items", "effective_priority", "capacity_rank", "rank_key"]
