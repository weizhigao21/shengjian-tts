"""租约/时限回收、任务 FIFO 裁剪与收件箱 GC。

这些动作只维护 `hub` 的内存任务表和账本，不参与派活排序；拆出来后
`hub.py` 只保留「领取/上传/收尾」的主路径，回收逻辑可以单独测。
"""
from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

from . import protocol as p
from .model import open_items

if TYPE_CHECKING:                         # pragma: no cover
    from .hub import MasterHub


def expired_at(task: dict, now: float) -> bool:
    lease = float(task.get("lease_until") or 0)
    deadline = float(task.get("deadline") or 0)
    return bool((lease and lease < now) or (deadline and deadline < now))


def apply_expired(task: dict, now: float, mode: str, reason: str = ""):
    """租约/时限到期的三种归宿：关单、等补传、回池子。"""
    task["updated"] = now
    task["progress"] = 0
    task["expire_reason"] = str(reason or "")
    if mode == "close":
        task["state"] = p.DONE
        task["run_state"] = p.COMMITTED
        task["partial"] = False
        task["done"] = int(task.get("total") or 0)
        task["lease_until"] = 0.0
        task["deadline"] = 0.0
        task["error"] = ""
        return
    if mode == "orphan":
        # 故意保留 lease_until（已过期）与 slave：原从机回来时还能用同一
        # epoch 续租；宽限期结束后由下一次 expire 放回池子。
        task["run_state"] = p.ORPHANED
        task["orphaned_at"] = now
        return
    task["run_state"] = p.ORPHANED if task.get("received") else p.ABANDONED
    task["state"] = p.QUEUED
    task["slave"] = ""
    task["slave_name"] = ""
    task["slot"] = ""
    task["lease_until"] = 0.0
    task["deadline"] = 0.0
    task["orphaned_at"] = now


def transition_expired(hub: "MasterHub", task: dict, now: float, mode: str,
                       reason: str = ""):
    """按账本里的最新状态做条件回收；别的进程刚续过租约就放弃写入。"""
    ident = task["id"]

    def mutate(fresh):
        apply_expired(fresh, now, mode, reason)

    if hub.store.enabled:
        got = hub.store.expire_task(ident, now, mutate)
        if got is None:
            fresh = hub.store.get(ident)
            if fresh is not None:
                hub.tasks[ident] = fresh
            return None
        fresh, rev = got
        hub._written[ident] = rev
        hub.tasks[ident] = fresh
        return fresh
    apply_expired(task, now, mode, reason)
    hub._save(task)
    return task


def expire(hub: "MasterHub"):
    now = hub.clock()
    # 「领走很久却没有一点进度」：冷启动占绝大多数（真机 40–70 秒），
    # 但也可能是引擎卡死。给一条可见的事件，用户不必靠猜。
    for task in hub.tasks.values():
        if task["state"] != p.RUNNING or task.get("stall_noted"):
            continue
        lease = float(task.get("lease_until") or 0)
        if lease and lease < now:
            continue                  # 租约已过期：下面的收回流程会说明情况
        base = float(task.get("progress_at") or task.get("assigned")
                     or task.get("updated") or 0)
        if not base or now - base < 45 or int(task.get("done") or 0) > 0:
            continue
        task["stall_noted"] = True
        who = task.get("slave_name") or task.get("slave") or "从机"
        phase = task.get("phase") or ""
        text = (f"{who} 领走的任务已 {int(now - base)} 秒没有进度（正在加载模型）"
                if phase == "loading" else
                f"{who} 领走的任务已 {int(now - base)} 秒没有进度，可能卡住了")
        hub.note(text, "warn")

    for task in list(hub.tasks.values()):
        if task["state"] != p.RUNNING or not expired_at(task, now):
            continue
        # 条目全都交回了，只是收尾那句话没送到：直接关单。
        if task["items"] and not open_items(task):
            changed = transition_expired(hub, task, now, "close")
            if changed:
                hub.note(f"任务 {task['id']} 的条目已全部交回，直接关单")
            continue
        deadline = float(task.get("deadline") or 0)
        if deadline and deadline < now:
            changed = transition_expired(hub, task, now, "release", "超过单批时限")
            if changed:
                hub.note(f"任务 {task['id']} 超过单批时限，已放回队列", "warn")
            continue
        if task.get("received") and hub.upload_grace:
            orphaned_at = float(task.get("orphaned_at") or 0)
            if not orphaned_at:
                changed = transition_expired(hub, task, now, "orphan", "租约到期，等待补传")
                if changed:
                    hub.note(f"任务 {task['id']} 的租约到期，保留 "
                             f"{int(hub.upload_grace)} 秒等待补传", "warn")
                continue
            if now - orphaned_at < hub.upload_grace:
                continue
        changed = transition_expired(hub, task, now, "release", "租约到期")
        if changed:
            hub.note(f"任务 {task['id']} 的租约到期，已放回队列", "warn")
    # 终态任务不再需要按 FIFO 参与挑选；长期运行时 order 不能只增不减。
    hub.order = [ident for ident in hub.order
                 if ident in hub.tasks and hub.tasks[ident]["state"] in (p.QUEUED, p.RUNNING)]
    if now - hub._gc_at > 3600:
        hub._gc_at = now
        hub.store.prune()
        gc_inbox(hub, now)
    # 从机关掉窗口后不再来认领。留着它的记录会让主端一直显示「1 台在等」，
    # 而那边其实早就关掉了。
    #
    # 但**登记过的从机不能删**：token 就存在这条记录里，删掉等于每次空闲
    # 一分钟后都要重新登记。改成标成离线，界面只读在线的（snapshot 过滤）。
    from .hub import PEER_TTL, MASTER_LOCAL     # 延迟导入，避免 hub 加载时循环依赖
    gone = [key for key, peer in hub.peers.items()
            if now - float(peer.get("seen") or 0) > PEER_TTL
            and str(peer.get("id") or "") != MASTER_LOCAL
            and not peer.get("local")]
    for key in gone:
        peer = hub.peers[key]
        if peer.get("token_sha256"):
            peer["online"] = False
        else:
            hub.peers.pop(key, None)


def gc_inbox(hub: "MasterHub", now: float) -> None:
    """终态任务超过保留期：收件箱、内存任务与账本行一起回收。

    只删文件不删内存，长跑一周后 `tasks` 仍会按每次派活增长；账本同理。
    `order` 在调用前已经裁成 queued/running，所以这里删任务不会留下悬空 id。
    """
    keep = 7 * 24 * 3600
    for ident, task in list(hub.tasks.items()):
        if task["state"] not in (p.DONE, p.FAILED, p.CANCELLED):
            continue
        stamp = float(task.get("updated") or 0)
        if not stamp or now - stamp < keep:
            continue
        shutil.rmtree(hub.inbox / ident, ignore_errors=True)
        hub.tasks.pop(ident, None)
        hub._written.pop(ident, None)
