"""失败归因的共同写法。

v2 的 report(FAILED) 和 v3 的 commit(outcome != ok) 原来各写一份「尝试次数、
按机器失败计数、冷却、清空槽位、epoch+1」；两边的细节一旦漂移，同一批失败
在 v2 和 v3 里就会得到不同的重派结果。这里只留一份。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from . import protocol as p

if TYPE_CHECKING:                         # pragma: no cover
    from .hub import MasterHub


def mark_failed(hub: "MasterHub", task: dict, slave: str, now: float, reason: str):
    task["run_state"] = p.COMMITTED
    task["error"] = str(reason or "从机报告失败")
    task["progress"] = 0
    task["deadline"] = 0.0
    task["lease_until"] = 0.0
    task["updated"] = now
    key = str(slave or "")
    by_peer = task.setdefault("failure_by", {})
    by_peer[key] = int(by_peer.get(key) or 0) + 1
    peer = hub.peers.get(key)
    if peer is not None:
        failures = int(peer.get("failures") or 0) + 1
        if failures >= 3:
            peer["failures"] = 0
            peer["cooldown_until"] = now + p.PEER_COOLDOWN
            hub.note(f"{peer.get('name') or key} 连续 {failures} 次失败，"
                     f"冷却 {int(p.PEER_COOLDOWN)} 秒", "warn")
        else:
            peer["failures"] = failures
    tried = len(set(task.get("peers_tried") or []))
    if task["attempts"] >= p.MAX_ATTEMPTS or tried >= p.MAX_ATTEMPTS:
        task["state"] = p.FAILED
    else:
        task["state"] = p.QUEUED
        task["slave"] = ""
        task["slave_name"] = ""
        task["slot"] = ""
        task["epoch"] = int(task.get("epoch") or 0) + 1
    hub.note(f"任务 {task['id']} 失败：{task['error']}", "warn")
