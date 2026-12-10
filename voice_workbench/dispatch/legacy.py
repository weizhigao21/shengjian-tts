"""v2 协议（claim/report/accept_result）的实现。

v2 从机还在用「领活—上报—回传」三步；这里把这三步从 `hub.py` 拿出来，v3 的
路径不再和它们挤在同一个类里。函数只操作 `hub` 已经维护的锁、账本与回填器，
不复制任何调度规则。
"""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

from . import control
from . import protocol as p
from .model import public_view

if TYPE_CHECKING:                         # pragma: no cover - 只给类型检查
    from .hub import MasterHub


def claim(hub: "MasterHub", slave: str, name: str = "", voices=None) -> dict | None:
    slave = str(slave or "")
    if not slave:
        return None
    with hub.lock:
        hub._sync()
        hub._expire()
        hub._begin_peer_session()
        task = hub._take(slave, name, voices, hub.clock(), hub.lease)
        return public_view(task) if task else None


def owned(hub: "MasterHub", slave: str, ident: str) -> dict:
    task = hub.tasks.get(ident)
    if task is None:
        raise LookupError("DISPATCH_UNKNOWN_TASK")
    if task["slave"] != slave:
        raise PermissionError("DISPATCH_NOT_OWNER")
    return task


def report(hub: "MasterHub", slave: str, ident: str, state: str,
           done: int = 0, total: int = 0, error: str = "") -> dict:
    with hub.lock:
        task = hub._current(str(slave or ""), str(ident or ""), "DISPATCH_UNKNOWN_TASK")
        if task["state"] in (p.DONE, p.CANCELLED):
            return {"ok": True, "state": task["state"]}   # 迟到的上报不该翻案
        task["done"] = max(0, int(done or 0))
        if total:
            task["total"] = int(total)
        now = hub.clock()
        task["updated"] = now
        hub._renew(task, now, hub.lease)
        if state == p.DONE:
            task["state"] = p.DONE
            task["run_state"] = p.COMMITTED
            task["partial"] = False
            task["done"] = task["total"]
            # v2 没有 commit，拿不到每条的生成秒数；用「领走 → 报完成」的墙钟
            # 时间顶上，设备卡上的「用时」才不会永远停在 0。同一批的重试各自
            # 从新的 assigned 起算，不会把上一次的失败时间也算进来。
            assigned = float(task.get("assigned") or 0.0)
            if assigned:
                hub._bump_generation(slave, seconds=max(0.0, now - assigned))
            hub.note(f"任务 {ident} 完成")
        elif state == p.FAILED:
            control.mark_failed(hub, task, slave, now, error or "从机报告失败")
        else:
            task["state"] = p.RUNNING
            task["run_state"] = p.ACTIVE
        hub._save(task)
        return {"ok": True, "state": task["state"]}


def accept_result(hub: "MasterHub", slave: str, ident: str, index, data: bytes,
                  digest: str, wait_adoption: bool = True) -> dict:
    """收一段回传的音频。校验不过就拒收——损坏的 wav 进库比缺一段更难查。

    收下只是第一步：还要交回作品。回填放在锁外做，因为它要读 DB、读 wav 头、
    写目标目录，在池子的锁里做会把别人的认领一起堵住。

    `wait_adoption=False` 给本机工人用：和 HTTP v3 一样先把回执落账，作品
    采纳交给 `start_returner()` 的后台队列。否则本机 8 条回传会串行等 8 次
    复制/校验，任务包尾部会凭空多出十几秒。
    """
    payload = bytes(data or b"")
    actual = hashlib.sha256(payload).hexdigest()
    if not payload or str(digest or "").lower() != actual:
        raise ValueError("DISPATCH_DIGEST")
    with hub.lock:
        task = owned(hub, str(slave or ""), ident)
        try:
            index = int(index)
        except (TypeError, ValueError):
            raise ValueError("DISPATCH_BAD_REQUEST") from None
        item = next((entry for entry in task["items"] if int(entry["idx"]) == index), None)
        if item is None:
            raise ValueError("DISPATCH_BAD_REQUEST")
        known = task["received"].get(item["id"])
        if known and known.get("sha256") == actual:
            hub.counters["duplicate"] = hub.counters.get("duplicate", 0) + 1
            return {"ok": True, "index": index, "bytes": known.get("bytes", len(payload)),
                    "adopted": False, "reason": "", "duplicate": True}
        folder = hub.inbox / ident
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{index:04d}.wav"
        temporary = folder / f".{index:04d}.{os.getpid()}.{time.time_ns()}.part"
        frames = hub._wav_frames(payload)
        if frames <= 0:
            raise ValueError("DISPATCH_BAD_AUDIO")
        temporary.write_bytes(payload)
        os.replace(temporary, target)
        task["updated"] = hub.clock()
        task["lease_until"] = hub.clock() + hub.lease
        # v2 没有 commit，收到就算数；回执照样记上，v3 的 commit 可以接着用。
        task["received"][item["id"]] = {"sha256": actual, "bytes": len(payload),
                                        "at": hub.clock(), "index": index}
        task["done"] = len(task["received"])
        hub.counters["received"] = hub.counters.get("received", 0) + 1
        hub._bump_generation(slave, 1)
        # 异步回填也必须先把回执落盘：后台采纳可能比 report DONE 晚，不能
        # 让任务已经关单、账本里却没有 received。
        hub._save(task)
        hub.note(f"收回任务 {ident} 的第 {index} 段（{len(payload) / 1024:.0f} KB）")
        snapshot = dict(task)
        epoch = int(task["epoch"])
    queued = False
    if not wait_adoption and getattr(hub, "_return_started", False):
        queued = hub._enqueue_return(ident, epoch, index, target)
    returned = ({"adopted": False, "reason": "queued"}
                if queued else hub._return(snapshot, index, target))
    return {"ok": True, "index": index, "bytes": len(payload),
            "adopted": bool(returned.get("adopted")),
            "reason": str(returned.get("reason") or ""),
            "queued": queued,
            "duplicate": False}
