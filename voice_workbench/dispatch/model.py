"""主从任务/设备的最小类型模型与只读视图。

这些 TypedDict 不参与运行时校验（任务来自 SQLite，旧记录可能缺字段），只给
IDE 和后续拆分一个共同词汇；真正的默认值仍以 `store.DEFAULTS` 为准。
"""
from __future__ import annotations

from typing import TypedDict


class Item(TypedDict, total=False):
    id: str
    idx: int
    text: str
    spec: str
    digest: str


class Task(TypedDict, total=False):
    id: str
    job: str
    title: str
    voice: str
    overrides: dict
    fingerprint: str
    batch: str
    priority: int
    state: str
    run_state: str
    phase: str
    slave: str
    slave_name: str
    slot: str
    epoch: int
    attempts: int
    items: list[Item]
    total: int
    done: int
    progress: int
    received: dict[str, dict]
    lease_until: float
    deadline: float
    updated: float
    assigned: float
    progress_at: float
    started_at: float
    orphaned_at: float
    partial: bool
    peers_tried: list[str]
    failure_by: dict[str, int]
    adopted_count: int
    skipped_count: int
    metrics: dict


class Peer(TypedDict, total=False):
    id: str
    name: str
    voices: list[str]
    state: str
    protocol: int
    token_sha256: str
    revoked: bool
    online: bool
    seen: float
    max_runs: int
    limit: dict
    metrics: dict
    metrics_age: float
    warm: bool


def open_items(task: Task) -> list[Item]:
    """这一批里还没交回的条目。

    已经有回执的不再下发：任务重排时从机只算缺的那一条，不是把 4 条全部重来。
    任务记录本身仍然记着全部条目——回填与 commit 要靠它核对「到齐了没有」。
    """
    received = task.get("received") or {}
    return [item for item in task["items"] if item.get("id") not in received]


def public_view(task: Task) -> dict:
    """给 v2 从机的视图：不含主端才关心的记账字段（租约、尝试次数）。

    `items[].idx` 是主端 segments 表的真实序号，不是「任务内第几条」：回传要用它
    找回原片段，用任务内序号会让音频落到同一作品的另一行上。
    """
    return {"id": task["id"], "job": task.get("job", ""), "title": task["title"],
            "voice": task["voice"], "overrides": task["overrides"],
            "items": [{"idx": item["idx"], "text": item["text"]} for item in open_items(task)],
            "total": len(open_items(task))}
