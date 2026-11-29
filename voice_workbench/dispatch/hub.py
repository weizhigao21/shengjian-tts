"""主端任务池：把待生成的文本排成队，租给从机，收回结果。

这里的每一条规则都来自一个具体的失效场景，而不是「看起来更整齐」：

1. **租约有期限**。从机拔网线、关机、进程被杀，主端都不会收到任何消息。
   没有期限的话那段文本会被永远标成「已派出」，界面显示 100% 却永远差两段。
2. **认领幂等**。从机把 `claim` 发出去，回包在路上丢了，它重发——这时候必须
   拿到**同一个**任务，而不是把一个新任务领走、把原来那段文本饿死。
3. **`plan` 幂等**。用户连点两次「派发」不该产生两份一模一样的任务。任务 id
   由内容摘要推出，重复入池直接命中已有记录。
4. **重派有上限**。同一段文本失败三次之后继续派，只会把池子反复搅乱；主端
   把它标成 `failed` 并写出原因，让人去看那一段文本本身。
5. **结果要验**。回传的是局域网里的裸字节，长度对不代表内容对。sha256 不符
   一律丢弃，宁可重派也不要让一段损坏的音频进库。

## v3（协议 3）加了什么

- **epoch**：每次分配自增。所有写入带 `X-Epoch`，不匹配 409。v2 只看
  `task["slave"]`，任务重派给同一台机器时旧结果仍会被收下——这是修不掉、
  只能加凭据的那类错误。
- **逐条回执**：`received` 记下每条的 sha256，`commit` 用它判断「这一批到齐了
  没有」，于是 8 段里坏 1 段不必整单重来。
- **token**：`enroll` 之后身份是长期 token，配对码只用于第一次登记。
- **心跳与租约分离**：`poll` 每 2 秒来一次，不论手上有没有活；认领只是它的
  副作用之一。v2 把「上报」当心跳，上报线程一卡，任务就被当成死了。

v2 的方法（`claim` / `report` / `accept_result`）保持原语义与返回形状，
v3 是并列的另一组方法，两者共用同一个任务池与同一套回填。
"""
from __future__ import annotations

import hashlib
import io
import os
import secrets
import shutil
import threading
import time
import wave
from collections import deque
from pathlib import Path

from . import protocol as p
from .store import DispatchStore

# 从机多久没来认领就算走了。v3 的心跳是 2 秒一次，30 秒足够容忍一次卡顿或
# 一次网络抖动，又不至于让关掉窗口的那台在界面上挂一整天。
PEER_TTL = 30.0
# 单条回传的上限。一段 3 秒的 wav 约 1.5 MB，64 MB 已经宽到不可能误伤。
MAX_ITEM_BYTES = 64 * 1024 * 1024


def _public(task: dict) -> dict:
    """给 v2 从机的视图：不含主端才关心的记账字段（租约、尝试次数）。

    `items[].idx` 是主端 segments 表的真实序号，不是「任务内第几条」：回传要用它
    找回原片段，用任务内序号会让音频落到同一作品的另一行上。
    """
    return {"id": task["id"], "job": task.get("job", ""), "title": task["title"],
            "voice": task["voice"], "overrides": task["overrides"],
            "items": [{"idx": item["idx"], "text": item["text"]} for item in _open_items(task)],
            "total": len(_open_items(task))}


def _open_items(task: dict) -> list:
    """这一批里还没交回的条目。

    已经有回执的不再下发：任务重排时从机只算缺的那一条，不是把 4 条全部重来。
    任务记录本身仍然记着全部条目——回填与 commit 要靠它核对「到齐了没有」。
    """
    received = task.get("received") or {}
    return [item for item in task["items"] if item.get("id") not in received]


class MasterHub:
    def __init__(self, root: Path, clock=time.time, lease: float = p.LEASE_SECONDS,
                 on_result=None, settings=None, version: str = ""):
        self.root = Path(root)
        self.inbox = self.root / "inbox"
        self.lock = threading.RLock()
        self.clock = clock
        # v2 的租约仍是 90 秒：它的「心跳」就是 2 秒一次的上报，要留足加载模型的
        # 余量。v3 的心跳独立于进度，所以可以短（默认 30 秒）。
        self.lease = float(lease)
        self.settings = p.settings(settings)
        self.protocol = int(self.settings["protocol"])
        self.lease_v3 = float(self.settings["lease_seconds"])
        self.deadline = float(self.settings["deadline"])
        self.upload_grace = float(self.settings["upload_grace"])
        self.version = str(version or "")
        self.tasks: dict[str, dict] = {}
        self.order: list[str] = []
        self.events: deque = deque(maxlen=64)
        # 收回来的音频怎么装回作品，由主端注入（hub 自己只认 data_dir，没有 DB）。
        self.on_result = on_result
        # `returned` 是界面读的旧形状，只放 adopted/skipped；v3 的计数单独记，
        # 免得为了多两个数字去改一个已经被界面与测试依赖的契约。
        self.stats = {"adopted": 0, "skipped": 0}
        self.counters = {"received": 0, "duplicate": 0}
        # 连上来的从机。为什么单独记：手上没活的时候它也必须被看得见，
        # 否则主端只能从「running」猜有没有人连着，空池子时显示「没有从机」——
        # 而人刚在那台电脑上点了「连接」。
        self.peers: dict[str, dict] = {}
        # 对账水位：上次从账本里看到的最大修订号。`_written` 记「这一条我自己
        # 写到第几号」——对账时用它认出自己刚写的那一行，跳过它，免得账本里
        # 较旧的租约盖掉内存里刚续的那个。
        self._rev = 0
        self._written: dict[str, int] = {}
        self._gc_at = 0.0
        # 账本：重启之后池子与登记都还在。连接参数、建表、损坏兜底都在 store.py，
        # 这里只负责「什么时候写」。
        raw = settings if isinstance(settings, dict) else {}
        self.store = DispatchStore(self.root, raw.get("database"), clock=clock)
        if self.store.error:
            self.note(f"派活账本没有打开，本次只在内存里记：{self.store.error}", "warn")
        else:
            # 先清过期再读：反过来的话已经读进内存的成品任务会被删掉文件却还留在池子里。
            removed = self.store.prune()
            self._restore()
            if removed:
                self.note(f"账本清理了 {removed} 条过期任务")

    def _restore(self):
        """把上次的任务与登记读回内存。调用方已持锁（或刚构造，无并发）。"""
        for task in self.store.load_tasks():
            # 重启前正在跑的：租约还新鲜就留给它续；过期了由 _expire 回收。
            self.tasks[task["id"]] = task
            self.order.append(task["id"])
        for peer in self.store.load_peers():
            # online=False / seen=0：设备表不显示幽灵设备，等它下一次 poll 自己上线。
            # token 必须留着，否则「主端重启」就等于「所有从机被吊销」。
            self.peers[peer["id"]] = peer
        # 水位直接抬到当前最大修订号：启动前发生的事都算「已经看到过」。
        self._rev = self.store.current_rev()

    def _save(self, task):
        """任务有任何结构性变化就落盘（状态、epoch、回执、尝试次数、错误）。

        每次心跳都续租不写盘（见 `_touch` 的节流）；写了的都记下修订号，
        对账时就不会把自己刚写的又读回来一遍。
        """
        if not self.store.enabled:
            return 0
        rev = self.store.save_task(task, expect_rev=self._written.get(task["id"]))
        if rev:
            self._written[task["id"]] = rev
        else:
            self.note(f"任务 {task['id']} 的账本写入被别的进程抢先，已放弃本次写入", "warn")
        return rev

    def _sync(self):
        """把别的进程改过的任务读回内存。调用方已持锁。

        账本就是队列：几个进程共用一个数据目录时，谁做完谁写、写完再回来领。
        没有也不需要「谁是主」——要保证的只有「两个进程不能领到同一条」，
        那一件事由 `store.claim` 的一次原子更新负责。这里只负责让本进程
        看得见别人做了什么：别人放回队列的、别人领走的、别人写完的。
        """
        if not self.store.enabled:
            return
        changed, self._rev = self.store.changed_since(self._rev)
        for task, rev in changed:
            ident = task["id"]
            if self._written.get(ident) == rev:
                continue          # 我自己刚写的那一行：内存里只会比它新，不会比它旧
            if ident not in self.tasks:
                self.order.append(ident)
            self.tasks[ident] = task
            self._written[ident] = rev

    def _touch(self, task, now):
        """续租：内存里每次都续；账本里每过 1/3 个租约落一次盘。

        为什么还要落盘：别的进程靠账本里的租约判断这台是不是死了。完全不写，
        别的进程就会按「领取时的那个旧租约」把还在干的活收走。
        为什么不全写：心跳 2 秒一次，全写会让账本以每秒几条的速度长大。
        1/3 个租约意味着账本里的租约永远还有 2/3 个租约的有效期。
        """
        task["lease_saved"] = now
        self._save(task)

    def _renew(self, task, now, lease):
        task["lease_until"] = now + lease
        if now - float(task.get("lease_saved") or 0) >= lease / 3.0:
            self._touch(task, now)

    # -- 记账 --------------------------------------------------------------
    def note(self, text: str, level: str = "info"):
        with self.lock:
            self.events.append({"at": int(self.clock()), "level": level, "text": str(text)})

    # -- 入池 --------------------------------------------------------------
    def _item_spec(self, task: dict, item: dict) -> str:
        """这一条的 spec。老账本没有存 spec 时按当时的字段重算。

        `take` / `fingerprint` 缺省时回退到任务上的值，保证旧记录也能参与查重，
        不会因为升级后字段缺失就把同一条又派一遍。
        """
        spec = str(item.get("spec") or "")
        if spec:
            return spec
        return p.spec_digest(str(item.get("text") or ""),
                             str(task.get("fingerprint") or task.get("voice") or ""),
                             task.get("overrides"), take=int(task.get("take") or 0))

    def _reset_for_retry(self, task: dict, now: float):
        """把一条失败任务放回可领状态；已交回的条目保留，只重算缺的。"""
        task["state"] = p.QUEUED
        task["slave"] = ""
        task["slave_name"] = ""
        task["attempts"] = 0
        task["lease_until"] = 0.0
        task["run_state"] = ""
        task["partial"] = False
        task["error"] = ""
        task["progress"] = 0
        task["done"] = len(task.get("received") or {})
        task["deadline"] = 0.0
        task["started_at"] = 0.0
        task["orphaned_at"] = 0.0
        task["stall_noted"] = False
        task["peers_tried"] = []
        task["failure_by"] = {}
        task["epoch"] = int(task.get("epoch") or 0) + 1
        task["updated"] = now

    def _covered(self, job: str, part: dict) -> bool:
        """这一条是否已经被池子里另一条活动任务占着（同作品、同段、同 spec）。"""
        if not job:
            return False
        if part.get("idx") is None:
            return False
        idx, spec = int(part["idx"]), str(part["spec"])
        for task in self.tasks.values():
            if task["state"] not in (p.QUEUED, p.RUNNING):
                continue
            if str(task.get("job") or "") != job:
                continue
            for item in task["items"]:
                if item.get("idx") is not None and int(item["idx"]) == idx and self._item_spec(task, item) == spec:
                    return True
        return False

    def _supersede(self, job: str, parts) -> int:
        """同一段出现新的 spec（换音色/参数/文本）时，旧的活动任务作废。

        只动 QUEUED/RUNNING 且同作品的整条任务：一个任务里的文本共享同一份
        音色与参数，旧的版本继续跑只会白烧显存；结果即使回来，adopter 也会
        按 spec 拒收。`epoch += 1` 让在跑的那台机器的迟到写入立即失效。
        """
        if not job:
            return 0
        wanted = {}
        for part in parts:
            if part.get("idx") is None:
                continue
            wanted.setdefault(int(part["idx"]), set()).add(str(part["spec"]))
        cancelled = 0
        now = self.clock()
        for task in list(self.tasks.values()):
            if task["state"] not in (p.QUEUED, p.RUNNING):
                continue
            if str(task.get("job") or "") != job:
                continue
            conflict = any(item.get("idx") is not None and int(item["idx"]) in wanted
                           and self._item_spec(task, item) not in wanted[int(item["idx"])]
                           for item in task["items"])
            if not conflict:
                continue
            task["state"] = p.CANCELLED
            task["run_state"] = p.ABANDONED
            task["error"] = task.get("error") or "这一条已经按新的参数重新派发"
            task["slave"] = ""
            task["slave_name"] = ""
            task["lease_until"] = 0.0
            task["epoch"] = int(task.get("epoch") or 0) + 1
            task["updated"] = now
            self._save(task)
            cancelled += 1
        if cancelled:
            self.note(f"{cancelled} 个旧任务被新的音色/参数取代", "warn")
        return cancelled

    def plan(self, title: str, voice: str, overrides: dict | None, texts, chunk: int | None = None,
             job: str = "", take: int = 0, fingerprint: str = "",
             retry_failed: bool = False, priority: int = 0,
             pair_lengths: bool = False) -> dict:
        """把若干条文本切成任务放进池子；已存在的内容不会被重复入池。

        `texts` 两种形状都收：纯字符串（自测、无作品的场景）与
        `{"idx", "text"}`（带主端 segments 表的真实序号，回填靠它）。

        `fingerprint` 是参考音频+模型的指纹，不是音色 id：id 不变而参考音频换了
        时必须产生新的 item / task，否则旧任务会被判成「已经派过」。
        `retry_failed=True` 只给用户手动重派用：自动分流不重试内容错误。
        `priority` 越大越先派；同优先级按入池顺序，`_take` 另按等待时长做 aging。
        `pair_lengths=True` 先把文本按长度排序再切块，让同一批的长短更接近，
        减少批量后端的 padding；默认关闭，保持原有顺序和任务 id。
        """
        # 不传就用配置里的每批条数；传了就按传的（界面、自测、外部脚本都可以指定）。
        chunk = self.settings["chunk"] if chunk is None else max(1, int(chunk))
        voice = str(voice or "")
        fingerprint = str(fingerprint or "")
        voice_key = fingerprint or voice
        items = []
        for position, item in enumerate(texts or []):
            if isinstance(item, dict):
                text = str(item.get("text") or "")
                index = item.get("idx")
                index = int(index) if index is not None else None
            else:
                text, index = str(item or ""), None
            if text.strip():
                items.append({"idx": index, "text": text,
                              "spec": p.spec_digest(text, voice_key, overrides, take=take)})
        if pair_lengths:
            # 稳定排序：同长度的文本仍保持原顺序；idx 不参与排序，回填照旧按 idx。
            items.sort(key=lambda part: len(part["text"]))
        created, reused, retried, fresh = [], 0, 0, []
        # 尾巴只有 1 条时并回上一组：1 条的一组在批量后端里凑不成批，纯批量
        # 从机（没有原生引擎）会卡在它上面。但不能把组撑过 8 条——批量上限
        # 就是 8，9 条会被拆成 8+1，尾巴还是 1 条。这时改成 7+2。
        if len(items) > chunk and len(items) % chunk == 1:
            chunk = chunk - 1 if chunk >= 8 else chunk + 1
        with self.lock:
            self._sync()
            # 先作废旧版本：同一段换了音色/参数后，旧任务不能继续占着。
            self._supersede(str(job or ""), items)
            for start in range(0, len(items), chunk):
                piece = [dict(part) for part in items[start:start + chunk]]
                # 没给 idx 的（自测、无作品）按组内序号编：任务之间不会撞号，
                # 也不会因为前面丢了几条就整体错位。
                for offset, part in enumerate(piece):
                    if part["idx"] is None:
                        part["idx"] = offset
                # 同一 (作品, 段, spec) 已经被另一条活动任务占着：不再入池。
                alive = [part for part in piece if not self._covered(str(job or ""), part)]
                if not alive:
                    reused += 1
                    continue
                seed = "|".join([str(job or ""), voice, fingerprint,
                                 repr(sorted((overrides or {}).items())), str(int(take or 0)),
                                 str(start),
                                 ",".join(str(part["idx"]) for part in alive),
                                 "\n".join(part["text"] for part in alive)])
                ident = p.task_id(seed)
                if ident in self.tasks:
                    existing = self.tasks[ident]
                    if existing["state"] == p.FAILED and retry_failed:
                        self._reset_for_retry(existing, self.clock())
                        self._save(existing)
                        retried += 1
                        continue
                    if existing["state"] != p.CANCELLED:
                        reused += 1
                        continue
                if self.store.enabled:
                    # 内存里没有不等于账本里没有：另一个进程可能已经派出去在跑了。
                    # 照「新建」覆盖它，就等于把正在算的那条重置回排队中、再派一次。
                    existing = self.store.get(ident)
                    if existing is not None:
                        if ident not in self.tasks:
                            self.tasks[ident] = existing
                            self.order.append(ident)
                        if existing.get("state") == p.FAILED and retry_failed:
                            self._reset_for_retry(existing, self.clock())
                            self._save(existing)
                            retried += 1
                            continue
                        if existing.get("state") != p.CANCELLED:
                            reused += 1
                            continue
                task = {"id": ident, "job": str(job or ""), "title": title, "voice": voice,
                        "overrides": overrides or None, "fingerprint": fingerprint,
                        "take": int(take or 0),
                        "items": [{"id": p.item_id(job, part["idx"], part["spec"]),
                                   "idx": part["idx"], "text": part["text"],
                                   "spec": part["spec"]}
                                  for part in alive],
                        "state": p.QUEUED, "slave": "", "slave_name": "", "attempts": 0,
                        "lease_until": 0.0, "done": 0, "progress": 0,
                        "total": len(alive), "error": "",
                        # v3：批次凭据、逐条回执、起止时间。v2 从机看不见它们。
                        "epoch": 0, "received": {}, "started_at": 0.0, "deadline": 0.0,
                        "run_state": "", "partial": False, "orphaned_at": 0.0,
                        "peers_tried": [], "failure_by": {},
                        "adopted_count": 0, "skipped_count": 0, "priority": int(priority or 0),
                        "created": self.clock(), "updated": self.clock()}
                self.tasks[ident] = task
                self.order.append(ident)
                created.append(ident)
                fresh.append(task)
        if fresh:
            self.store.save_tasks(fresh)
        if created:
            self.note(f"派发 {len(created)} 个任务（每段 {chunk} 条文本）")
        return {"created": created, "reused": reused, "retried": retried}

    # -- 租约 --------------------------------------------------------------
    @staticmethod
    def _expired_at(task: dict, now: float) -> bool:
        lease = float(task.get("lease_until") or 0)
        deadline = float(task.get("deadline") or 0)
        return bool((lease and lease < now) or (deadline and deadline < now))

    def _apply_expired(self, task: dict, now: float, mode: str, reason: str = ""):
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
            # epoch 续租；宽限期结束后由下一次 _expire 放回池子。
            task["run_state"] = p.ORPHANED
            task["orphaned_at"] = now
            return
        task["run_state"] = p.ORPHANED if task.get("received") else p.ABANDONED
        task["state"] = p.QUEUED
        task["slave"] = ""
        task["slave_name"] = ""
        task["lease_until"] = 0.0
        task["deadline"] = 0.0
        task["orphaned_at"] = now

    def _transition_expired(self, task: dict, now: float, mode: str, reason: str = ""):
        """按账本里的最新状态做条件回收；别的进程刚续过租约就放弃写入。"""
        ident = task["id"]

        def mutate(fresh):
            self._apply_expired(fresh, now, mode, reason)

        if self.store.enabled:
            got = self.store.expire_task(ident, now, mutate)
            if got is None:
                fresh = self.store.get(ident)
                if fresh is not None:
                    self.tasks[ident] = fresh
                return None
            fresh, rev = got
            self._written[ident] = rev
            self.tasks[ident] = fresh
            return fresh
        self._apply_expired(task, now, mode, reason)
        self._save(task)
        return task

    def _expire(self):
        now = self.clock()
        # 「领走很久却没有一点进度」：冷启动占绝大多数（真机 40–70 秒），
        # 但也可能是引擎卡死。给一条可见的事件，用户不必靠猜。
        for task in self.tasks.values():
            if task["state"] != p.RUNNING or task.get("stall_noted"):
                continue
            lease = float(task.get("lease_until") or 0)
            if lease and lease < now:
                continue                  # 租约已过期：下面的收回流程会说明情况
            base = float(task.get("progress_at") or task.get("assigned") or task.get("updated") or 0)
            if not base or now - base < 45 or int(task.get("done") or 0) > 0:
                continue
            task["stall_noted"] = True
            who = task.get("slave_name") or task.get("slave") or "从机"
            phase = task.get("phase") or ""
            text = (f"{who} 领走的任务已 {int(now - base)} 秒没有进度（正在加载模型）"
                    if phase == "loading" else
                    f"{who} 领走的任务已 {int(now - base)} 秒没有进度，可能卡住了")
            self.note(text, "warn")

        for task in list(self.tasks.values()):
            if task["state"] != p.RUNNING or not self._expired_at(task, now):
                continue
            # 条目全都交回了，只是收尾那句话没送到：直接关单。
            if task["items"] and not _open_items(task):
                changed = self._transition_expired(task, now, "close")
                if changed:
                    self.note(f"任务 {task['id']} 的条目已全部交回，直接关单")
                continue
            deadline = float(task.get("deadline") or 0)
            if deadline and deadline < now:
                changed = self._transition_expired(task, now, "release", "超过单批时限")
                if changed:
                    self.note(f"任务 {task['id']} 超过单批时限，已放回队列", "warn")
                continue
            if task.get("received") and self.upload_grace:
                orphaned_at = float(task.get("orphaned_at") or 0)
                if not orphaned_at:
                    changed = self._transition_expired(task, now, "orphan", "租约到期，等待补传")
                    if changed:
                        self.note(f"任务 {task['id']} 的租约到期，保留 {int(self.upload_grace)} 秒等待补传", "warn")
                    continue
                if now - orphaned_at < self.upload_grace:
                    continue
            changed = self._transition_expired(task, now, "release", "租约到期")
            if changed:
                self.note(f"任务 {task['id']} 的租约到期，已放回队列", "warn")
        # 终态任务不再需要按 FIFO 参与挑选；长期运行时 order 不能只增不减。
        self.order = [ident for ident in self.order
                      if ident in self.tasks and self.tasks[ident]["state"] in (p.QUEUED, p.RUNNING)]
        if now - self._gc_at > 3600:
            self._gc_at = now
            self.store.prune()
            self._gc_inbox(now)
        # 从机关掉窗口后不再来认领。留着它的记录会让主端一直显示「1 台在等」，
        # 而那边其实早就关掉了。
        #
        # 但**登记过的从机不能删**：token 就存在这条记录里，删掉等于每次空闲
        # 一分钟后都要重新登记。改成标成离线，界面只读在线的（snapshot 过滤）。
        gone = [key for key, peer in self.peers.items()
                if now - float(peer.get("seen") or 0) > PEER_TTL]
        for key in gone:
            peer = self.peers[key]
            if peer.get("token_sha256"):
                peer["online"] = False
            else:
                self.peers.pop(key, None)

    def _gc_inbox(self, now: float) -> None:
        """终态任务超过保留期：收件箱、内存任务与账本行一起回收。

        只删文件不删内存，长跑一周后 `tasks` 仍会按每次派活增长；账本同理。
        `order` 在调用前已经裁成 queued/running，所以这里删任务不会留下悬空 id。
        """
        keep = 7 * 24 * 3600
        for ident, task in list(self.tasks.items()):
            if task["state"] not in (p.DONE, p.FAILED, p.CANCELLED):
                continue
            stamp = float(task.get("updated") or 0)
            if not stamp or now - stamp < keep:
                continue
            shutil.rmtree(self.inbox / ident, ignore_errors=True)
            self.tasks.pop(ident, None)
            self._written.pop(ident, None)

    def _can_do(self, task: dict, voices) -> bool:
        """这台从机能不能做这个任务。

        `voices is None` 表示对端是旧版、没有报音色——按老规矩放行，让它自己
        去撞 `VOICE_NOT_FOUND`。报了的就按报的挑：把活派给一台注定失败的机器，
        只会白烧三次尝试机会，然后那一段被标成 failed。
        """
        if voices is None:
            return True
        voice = str(task.get("voice") or "")
        return not voice or voice in voices

    def hint_for(self, voices) -> str:
        """池子里有活、但一个都做不了时，说清缺什么。空串表示没什么好说的。"""
        if voices is None:
            return ""
        with self.lock:
            waiting = [task for task in self.tasks.values() if task["state"] == p.QUEUED]
            if not waiting:
                return ""
            missing = []
            for task in waiting:
                voice = str(task.get("voice") or "")
                if voice and voice not in voices and voice not in missing:
                    missing.append(voice)
        if not missing:
            return ""
        sample = "、".join(missing[:3]) + ("…" if len(missing) > 3 else "")
        return (f"主电脑还有 {len(waiting)} 段在等，但它们用的音色这台电脑上没有：{sample}。"
                "在那台电脑上做一次「资产交接」把音色传过来，就会开始派活。")

    def live_voices(self):
        """在线从机上报的音色并集；空集合表示现在没有能干活的从机。

        自动派发用它做**提交时**的分流：从机没有的音色不进池子（进了也只是
        排队等人），留在本地照常算。认领时还有一道 `_can_do` 兜底，两道各管
        一半——这里管「要不要派」，那里管「派给谁」。
        """
        with self.lock:
            self._expire()
            union = set()
            for peer in self.peers.values():
                if peer.get("revoked") or not peer.get("online"):
                    continue
                reported = peer.get("voices")
                if reported:
                    union.update(str(v) for v in reported)
            return union

    def dispatched_items(self):
        """池子里每个作品占着哪些片段：清空池子时按它把片段还给本地队列。"""
        with self.lock:
            mapping = {}
            for task in self.tasks.values():
                job = str(task.get("job") or "")
                if not job:
                    continue        # 自测任务不挂在作品上，无可归还
                idxs = mapping.setdefault(job, set())
                idxs.update(int(item["idx"]) for item in task.get("items") or [])
            return {job: sorted(idxs) for job, idxs in mapping.items()}

    def cancel_job(self, job: str) -> int:
        """作品取消了：池子里它的任务全部撤下，包括正在远端跑的那一批。

        旧实现只撤 queued，运行中的任务继续算完并回填——用户取消作品后，
        音频仍会被写进已取消的片段。现在把 RUNNING 也置为 CANCELLED 并换
        epoch：从机下一次 poll 会拿到 lost，本地停止生成。
        """
        target = str(job or "")
        if not target:
            return 0
        with self.lock:
            self._sync()
            cancelled = 0
            now = self.clock()
            for task in list(self.tasks.values()):
                if str(task.get("job") or "") != target:
                    continue
                if task["state"] not in (p.QUEUED, p.RUNNING):
                    continue
                task["state"] = p.CANCELLED
                task["run_state"] = p.ABANDONED
                task["error"] = task.get("error") or "作品已取消"
                task["slave"] = ""
                task["slave_name"] = ""
                task["lease_until"] = 0.0
                task["deadline"] = 0.0
                task["epoch"] = int(task.get("epoch") or 0) + 1
                task["updated"] = now
                self._save(task)
                cancelled += 1
            if cancelled:
                self.note(f"作品取消，池子里撤下 {cancelled} 个任务", "warn")
            return cancelled

    def cancel_task(self, ident: str) -> bool:
        """撤下一条任务（界面上的单批取消）。运行中的从机会在下一次 poll 停。"""
        with self.lock:
            self._sync()
            task = self.tasks.get(str(ident or ""))
            if task is None or task["state"] in (p.DONE, p.FAILED, p.CANCELLED):
                return False
            task["state"] = p.CANCELLED
            task["run_state"] = p.ABANDONED
            task["error"] = task.get("error") or "任务已取消"
            task["slave"] = ""
            task["slave_name"] = ""
            task["lease_until"] = 0.0
            task["deadline"] = 0.0
            task["epoch"] = int(task.get("epoch") or 0) + 1
            task["updated"] = self.clock()
            self._save(task)
            self.note(f"任务 {task['id']} 已取消", "warn")
            return True

    def retry(self, task_ids) -> int:
        """把失败/取消的任务放回池子；已交回的条目不重算。"""
        if isinstance(task_ids, str):
            task_ids = [task_ids]
        with self.lock:
            self._sync()
            retried = 0
            for ident in task_ids or []:
                task = self.tasks.get(str(ident or ""))
                if task is None or task["state"] not in (p.FAILED, p.CANCELLED):
                    continue
                self._reset_for_retry(task, self.clock())
                self._save(task)
                retried += 1
            if retried:
                self.note(f"重派 {retried} 个失败任务")
            return retried


    def set_peer_limit(self, slave: str, batch) -> dict:
        """设备卡上的「每批 N 条」：存在 peer 上，随 poll 下发给那台机器。"""
        value = max(1, min(8, int(batch or 0) or 1))
        with self.lock:
            peer = self.peers.setdefault(str(slave or ""), {"id": str(slave or "")})
            peer["seen"] = self.clock()      # 没有 seen 的 peer 会被 _expire 当僵尸清掉
            peer["limit"] = {"batch": value}
            peer["limit_at"] = self.clock()
            return dict(peer["limit"])

    def peer_limit(self, slave: str):
        with self.lock:
            peer = self.peers.get(str(slave or ""))
            return dict(peer.get("limit") or {}) if peer else {}

    def set_peer_metrics(self, slave: str, metrics) -> None:
        """把一台设备的资源快照挂到 peer 上（本机工人用它上报主电脑自己的指标）。

        与 poll 携带的指标同一个去处：设备卡只认 peer["metrics"] + metrics_at。
        """
        if not isinstance(metrics, dict):
            return
        with self.lock:
            peer = self._peer(str(slave or ""), "")
            peer["metrics"] = metrics
            peer["metrics_at"] = self.clock()

    def _peer(self, slave: str, name: str = "", voices=None):
        """取出/建立 peer 记录并刷新存活。调用方已持锁。"""
        peer = self.peers.setdefault(slave, {"id": slave, "name": name or slave})
        peer["seen"] = self.clock()
        peer["online"] = True
        if name:
            peer["name"] = name
        if voices is not None:
            peer["voices"] = sorted({str(voice) for voice in voices})
        return peer

    def _has_other_worker(self, task: dict, exclude: str) -> bool:
        """除当前从机之外，是否还有在线且没被这条任务吃光次数的机器。"""
        for peer in self.peers.values():
            ident = str(peer.get("id") or "")
            if ident == exclude or peer.get("revoked") or not peer.get("online"):
                continue
            if int((task.get("failure_by") or {}).get(ident) or 0) >= p.MAX_ATTEMPTS_PER_PEER:
                continue
            reported = peer.get("voices")
            if reported is not None and not self._can_do(task, {str(v) for v in reported}):
                continue
            return True
        return False

    def _capacity_rank(self, task: dict, peer: dict, now: float) -> tuple:
        """同一有效优先级内的容量/显存次级排序，不改变 priority/aging 的主序。

        两个软约束：
        - 从机设备卡上的「每批 N 条」是它的安全批量。剩余条目超过 N 的任务
          排在同优先级的「刚好放得下」任务后面，少让批量后端再拆一次。
        - GPU 余量低于 10% 时，按剩余条目数从少到多挑，先给小批让显存缓过来；
          数据过期或没有 nvidia-smi 时完全不做判断。
        这只是排序偏好，池子里只剩大任务时仍然会派出去，不会把任务饿死。
        """
        items = task.get("items") or []
        count = len(_open_items(task)) if items else 1
        limit = peer.get("limit") or {}
        try:
            batch = max(0, int(limit.get("batch") or 0))
        except (TypeError, ValueError):
            batch = 0
        fit = 1 if batch and count > batch else 0
        pressure = 0
        metrics = peer.get("metrics") or {}
        if isinstance(metrics, dict):
            age = now - float(peer.get("metrics_at") or 0)
            gpu = metrics.get("gpu")
            if age <= p.PEER_METRICS_TTL and isinstance(gpu, dict):
                try:
                    total = float(gpu.get("gpu_total_mb") or 0)
                    used = float(gpu.get("gpu_used_mb") or 0)
                    util = float(gpu.get("gpu_util") or 0)
                except (TypeError, ValueError):
                    total = used = util = 0
                if total > 0:
                    free_ratio = max(0.0, min(1.0, (total - used) / total))
                    if free_ratio < p.GPU_LOW_FREE_RATIO:
                        pressure = 2
                    elif free_ratio < p.GPU_TIGHT_FREE_RATIO:
                        pressure = 1
                    if util >= 85:
                        pressure = max(pressure, 1)
        # 只有「显存已经很紧」才按条目数升序；偏紧仍保持 FIFO，避免频繁抖动。
        return (fit, count if pressure >= 2 else 0)

    def _take(self, slave: str, name: str, voices, now: float, lease: float):
        """领走一个任务。调用方已持锁；返回 task 或 None。

        v2/v3 共用这一份挑选逻辑：幂等（手上还有活就先还给它）、跳过硬约束
        （音色不匹配）、尝试次数到顶即判死。
        """
        peer = self._peer(slave, name, voices)
        if float(peer.get("cooldown_until") or 0) > now:
            return None
        for task in self.tasks.values():
            if task["state"] == p.RUNNING and task["slave"] == slave:
                task["slave_name"] = name or task["slave_name"]
                self._renew(task, now, lease)
                return task
        # 优先级 + aging：每等满 AGING_SECONDS，有效优先级 +1。高优先级仍先走，
        # 但排队足够久的低优先级任务会追上来，不会被持续的新任务永久插队。
        def rank(key):
            queued = self.tasks.get(key) or {}
            base = int(queued.get("priority") or 0)
            created = float(queued.get("created") or 0)
            aged = int(max(0.0, now - created) // p.AGING_SECONDS) if p.AGING_SECONDS else 0
            return (-(base + min(100, aged)), *self._capacity_rank(queued, peer, now))

        for ident in sorted(self.order, key=rank):
            task = self.tasks[ident]
            if task["state"] != p.QUEUED:
                continue
            if task["items"] and not _open_items(task):
                # 条目全都交回了，只是收尾的那句话没送到（断网、进程被杀）。
                # 直接关单；再派一次只会让从机重算已经交过的一切。
                task["state"] = p.DONE
                task["run_state"] = p.COMMITTED
                task["done"] = len(task["received"])
                task["partial"] = False
                task["updated"] = now
                self._save(task)
                self.note(f"任务 {task['id']} 的条目已全部交回，直接关单")
                continue
            if not self._can_do(task, voices):
                continue
            # 同一台机器在同一条任务上失败太多次：换一台，别让它把机会吃光。
            if int((task.get("failure_by") or {}).get(slave) or 0) >= p.MAX_ATTEMPTS_PER_PEER:
                if self._has_other_worker(task, slave):
                    continue
                # 没有别的机器能接：再挂着一个永远派不出去的段没有意义，
                # 直接判死并把最后一次的失败原因留在界面上。
                task["state"] = p.FAILED
                task["error"] = task.get("error") or "同一台机器连续失败，且没有其他机器能接"
                task["updated"] = now
                self._save(task)
                self.note(f"任务 {task['id']} 没有其他机器能接，已判失败", "warn")
                continue
            tried = len(set(task.get("peers_tried") or []))
            if task["attempts"] >= p.MAX_ATTEMPTS or tried >= p.MAX_ATTEMPTS:
                task["state"] = p.FAILED
                task["error"] = task["error"] or f"派出 {task['attempts']} 次、{tried} 台机器都没有结果"
                self._save(task)
                continue
            if self.store.enabled:
                # 以账本为准：在库里的那一份上做「排队中 → 已领走」，一次原子更新。
                # 另一个进程抢先领走了，这里就拿到 None，去看下一条。
                taken = self.store.claim(
                    ident, lambda fresh: self._assign(fresh, slave, name, now, peer, lease))
                if taken is None:
                    current = self.store.get(ident)
                    if current is not None:
                        self.tasks[ident] = current
                    continue
                task, rev = taken
                self._written[ident] = rev
                self.tasks[ident] = task
            else:
                self._assign(task, slave, name, now, peer, lease)
            self.note(f"{name or slave} 领走了任务 {task['id']}（第 {task['attempts']} 次）")
            return task
        return None

    def _assign(self, task, slave, name, now, peer, lease):
        """把一条任务交给这台从机。内存路径与账本路径共用同一份写法。

        `lease` 由调用方给：v2 是 90 秒（心跳就是上报），v3 是 30 秒（心跳独立）。
        领取那一刻写进账本的租约必须是这个数——先写 90 秒再在内存里改成 30 秒，
        两个进程对「这批什么时候过期」就会有两种答案。
        """
        task["state"] = p.RUNNING
        task["slave"] = slave
        task["slave_name"] = name
        task["attempts"] = int(task.get("attempts") or 0) + 1
        task["lease_until"] = now + lease
        task["updated"] = now
        task["lease_saved"] = now
        # v3：每次分配都是新的凭据。旧 epoch 的写入一律失效。
        task["epoch"] = int(task.get("epoch") or 0) + 1
        task["started_at"] = 0.0
        task["deadline"] = 0.0
        task["run_state"] = p.OFFERED
        task["assigned"] = now          # 「领走后多久没进度」的计时起点
        task["progress_at"] = now       # 最后一次「有进度」的时刻（done 变化即刷新）
        task["stall_noted"] = False
        task["phase"] = ""
        task["orphaned_at"] = 0.0
        task["progress"] = 0
        task["done"] = len(task.get("received") or {})
        tried = task.setdefault("peers_tried", [])
        if slave not in tried:
            tried.append(slave)
        task.setdefault("failure_by", {})
        peer["last_assigned"] = now
        peer["next_epoch"] = max(int(peer.get("next_epoch") or 1), task["epoch"] + 1)

    def claim(self, slave: str, name: str = "", voices=None) -> dict | None:
        slave = str(slave or "")
        if not slave:
            return None
        with self.lock:
            self._sync()
            self._expire()
            task = self._take(slave, name, voices, self.clock(), self.lease)
            return _public(task) if task else None

    # -- v3：登记与身份 -----------------------------------------------------
    def enroll(self, slave: str, name: str = "", protocol: int = p.PROTOCOL,
               token: str = "", program_version: str = "") -> dict:
        """登记一台从机，发一个长期 token；带旧 token 再来是幂等的。

        为什么要幂等：从机可能把回包丢了，也可能重装了程序但保留了
        `agent.json`。两种情况都该拿回同一个身份，而不是让主端多出一台
        「新设备」——那会让设备列表越用越长，而每一台都连不上。
        """
        slave = str(slave or "")
        if not slave:
            raise ValueError("DISPATCH_BAD_REQUEST")
        with self.lock:
            peer = self._peer(slave, name)
            if peer.get("revoked"):
                raise PermissionError("DISPATCH_REVOKED")
            known = str(peer.get("token_sha256") or "")
            if not (token and known and p.token_matches(token, known)):
                if token and known:
                    self.note(f"{name or slave} 提供了不匹配的 token，已轮换身份", "warn")
                token = secrets.token_hex(16)
                peer["token_sha256"] = p.token_hash(token)
            peer["protocol"] = int(protocol)
            peer["program_version"] = str(program_version or "")
            peer["enrolled_at"] = float(peer.get("enrolled_at") or self.clock())
            peer.setdefault("next_epoch", 1)
            peer["state"] = p.ENROLLED
            self.store.save_peer(peer)
        self.note(f"{name or slave} 已登记（协议 {protocol}）")
        return {"token": token, "slave": slave, "protocol": int(protocol),
                "lease": self.lease_v3, "server_time": self.clock(),
                "upload_grace": self.upload_grace, "master": self.version}

    def authorize(self, slave: str, token: str) -> str:
        """v3 请求的鉴权。返回空串表示通过，否则是错误码（由服务端映射状态码）。"""
        with self.lock:
            peer = self.peers.get(str(slave or ""))
            if peer is None or not peer.get("token_sha256"):
                return "DISPATCH_BAD_TOKEN"
            if peer.get("revoked"):
                return "DISPATCH_REVOKED"
            if not p.token_matches(token, peer["token_sha256"]):
                return "DISPATCH_BAD_TOKEN"
            peer["seen"] = self.clock()
            peer["online"] = True
            return ""

    def revoke(self, slave: str) -> bool:
        """吊销一台从机的接入资格。它下次请求会拿到 403，任务立刻回池子。"""
        with self.lock:
            peer = self.peers.get(str(slave or ""))
            if peer is None:
                return False
            peer["revoked"] = True
            peer["state"] = p.REVOKED
            self.store.save_peer(peer)
            for task in self.tasks.values():
                if task["state"] == p.RUNNING and task["slave"] == slave:
                    task["state"] = p.QUEUED
                    task["slave"] = ""
                    task["slave_name"] = ""
                    task["lease_until"] = 0.0
                    task["deadline"] = 0.0
                    task["progress"] = 0
                    task["epoch"] = int(task.get("epoch") or 0) + 1
                    task["run_state"] = p.ABANDONED
                    self._save(task)
        self.note(f"已取消 {slave} 的接入资格", "warn")
        return True

    # -- v3：心跳 / 领活 / 上传 / 收尾 --------------------------------------
    def _current(self, slave: str, ident: str, missing: str) -> dict:
        """写入前取账本里的最新一份。调用方已持锁。

        内存里的副本可能是几秒前的：另一个进程或许已经把这批收回、重派给了别人。
        凭旧副本放行，就等于让已经作废的结果落盘。
        """
        if self.store.enabled:
            fresh = self.store.get(ident)
            if fresh is None:
                raise LookupError(missing)
            self.tasks[ident] = fresh
        task = self.tasks.get(ident)
        if task is None:
            raise LookupError(missing)
        if task["slave"] != slave:
            raise PermissionError("DISPATCH_NOT_OWNER")
        return task

    def _owned_epoch(self, slave: str, run: str, epoch) -> dict:
        """找到这一批，并确认「是你、而且凭据还新」。三条失败各有各的错误码。"""
        ident = str(run or "")
        task = self._current(slave, ident, "DISPATCH_UNKNOWN_RUN")
        try:
            value = int(epoch)
        except (TypeError, ValueError):
            raise ValueError("DISPATCH_BAD_REQUEST") from None
        if value != int(task["epoch"]):
            raise ValueError("DISPATCH_STALE_EPOCH")
        return task

    def _run_view(self, task: dict) -> dict:
        """给 v3 从机的视图：批次 + 凭据 + 逐条身份。

        不含 attempts / slave / 租约内部值：从机不该按它们做决策，多给只会
        多一处需要两端同步的语义。
        """
        return {"id": task["id"], "epoch": int(task["epoch"]), "state": task["run_state"],
                "phase": task.get("phase") or "",
                "job": task.get("job", ""), "title": task["title"], "voice": task["voice"],
                "overrides": task["overrides"],
                "items": [{"id": item["id"], "idx": int(item["idx"]), "text": item["text"],
                           "spec": self._item_spec(task, item)}
                          for item in _open_items(task)],
                "total": len(_open_items(task)), "batch": len(_open_items(task)),
                "deadline": float(task.get("deadline") or 0.0)}

    def poll(self, slave: str, name: str = "", voices=None, run: str = "", epoch=0,
             progress=None, protocol: int = p.PROTOCOL, metrics=None,
             phase: str = "", loaded=None) -> dict:
        """v3 的唯一入口：心跳、领活、续租都在这一次请求里。

        `run`/`epoch` 指「我手上这一批」；带上它表示续租而不是领新活。
        `progress` 只用于界面显示（已出几条），不参与任何判定——判定看回执。
        """
        slave = str(slave or "")
        if not slave:
            raise ValueError("DISPATCH_BAD_REQUEST")
        with self.lock:
            self._sync()
            self._expire()
            now = self.clock()
            peer = self._peer(slave, name, voices)
            peer["protocol"] = int(protocol)
            limit = dict(peer.get("limit") or {})
            # 从机随 poll 捎来的资源快照：设备卡显示每台的 CPU/GPU/内存。
            if isinstance(metrics, dict):
                peer["metrics"] = metrics
                peer["metrics_at"] = now
            # 冷暖：批量模型是否已加载。冷机领到活要几十秒才出第一段，
            # 界面必须说清楚，不然看起来就是「不动」。
            if isinstance(loaded, bool):
                peer["warm"] = loaded
            if peer.get("revoked"):
                raise PermissionError("DISPATCH_REVOKED")
            if run:
                task = self.tasks.get(str(run))
                if (task is not None and task["slave"] == slave
                        and task["state"] == p.RUNNING and int(epoch or 0) == int(task["epoch"])):
                    task["updated"] = now
                    if progress is not None:
                        try:
                            fresh = max(0, min(len(_open_items(task)), int(progress)))
                        except (TypeError, ValueError):
                            fresh = int(task.get("progress") or 0)
                        if fresh != int(task.get("progress") or 0):
                            task["progress_at"] = now
                        task["progress"] = fresh
                        # 进度是「这一批正在算的第几条」，不是「已交回几条」：
                        # 不能把上一轮已经收到的回执数抹掉。
                        task["done"] = min(int(task["total"]),
                                           len(task.get("received") or {}) + fresh)
                    if phase:
                        task["phase"] = str(phase)
                    self._renew(task, now, self.lease_v3)
                    peer["state"] = p.BUSY
                    return {"run": self._run_view(task), "lease": self.lease_v3,
                            "limit": limit,
                            "commands": [], "server_time": now, "protocol": p.PROTOCOL,
                            "hint": ""}
                # 这一批已经不是它的了（超时被回收/已 commit/被吊销）。不要
                # 顺手把另一批塞回去：从机还拿着旧批在算，收到新 run 只会两边
                # 都以为自己在干活。让它停掉旧批，下一轮再空手来领。
                peer["state"] = p.IDLE
                return {"run": None, "lost": True, "lease": self.lease_v3,
                        "limit": limit, "commands": [], "server_time": now,
                        "protocol": p.PROTOCOL, "hint": ""}
            task = self._take(slave, name, voices, now, self.lease_v3)
            if task is not None:
                peer["state"] = p.BUSY
                return {"run": self._run_view(task), "lease": self.lease_v3,
                        "limit": limit,
                        "commands": [], "server_time": now, "protocol": p.PROTOCOL, "hint": ""}
            peer["state"] = p.IDLE
            return {"run": None, "lease": self.lease_v3, "limit": limit, "commands": [],
                    "server_time": now, "protocol": p.PROTOCOL, "hint": self.hint_for(voices)}

    def start(self, slave: str, run: str, epoch) -> dict:
        with self.lock:
            task = self._owned_epoch(str(slave or ""), run, epoch)
            now = self.clock()
            task["started_at"] = now
            task["deadline"] = (now + self.deadline) if self.deadline else 0.0
            task["run_state"] = p.ACTIVE
            task["lease_until"] = now + self.lease_v3
            task["updated"] = now
            self._save(task)
            return {"ok": True, "deadline": task["deadline"], "lease": self.lease_v3,
                    "server_time": now}

    def _item_ref(self, task: dict, ref) -> dict:
        text = str(ref or "")
        for item in task["items"]:
            if text and text == str(item.get("id")):
                return item
        try:
            index = int(text)
        except (TypeError, ValueError):
            raise ValueError("DISPATCH_ITEM_UNKNOWN") from None
        for item in task["items"]:
            if int(item["idx"]) == index:
                return item
        raise ValueError("DISPATCH_ITEM_UNKNOWN")

    @staticmethod
    def _wav_frames(payload: bytes) -> int:
        """落盘前先确认这是能播的 WAV：坏字节不该等 adopt 时才炸。"""
        try:
            with wave.open(io.BytesIO(payload), "rb") as stream:
                frames = int(stream.getnframes())
                if frames <= 0:
                    return 0
                if not stream.readframes(min(frames, 256)):
                    return 0
                return frames
        except (wave.Error, EOFError, OSError, ValueError):
            return 0

    def upload(self, slave: str, run: str, ref, epoch, data: bytes, digest: str,
               spec: str = "") -> dict:
        """收一条。同一 sha256 重复上传直接回 duplicate，不再写盘、不再回填。

        两阶段：锁内只做身份/回执判定，写盘与 WAV 校验在锁外，最后再进锁
        复核 epoch 并落账本。慢速网络上传 60MB 时不会再卡住整个调度器。
        """
        payload = bytes(data or b"")
        if not payload:
            raise ValueError("DISPATCH_BAD_REQUEST")
        if len(payload) > MAX_ITEM_BYTES:
            raise ValueError("DISPATCH_TOO_LARGE")
        actual = hashlib.sha256(payload).hexdigest()
        if str(digest or "").lower() != actual:
            raise ValueError("DISPATCH_DIGEST")
        with self.lock:
            task = self._owned_epoch(str(slave or ""), run, epoch)
            item = self._item_ref(task, ref)
            index = int(item["idx"])
            expected = self._item_spec(task, item)
            if spec and str(spec) != expected:
                raise ValueError("DISPATCH_STALE_SPEC")
            known = task["received"].get(item["id"])
            if known and known.get("sha256") == actual:
                self.counters["duplicate"] = self.counters.get("duplicate", 0) + 1
                return {"ok": True, "item": item["id"], "index": index, "duplicate": True,
                        "bytes": known.get("bytes", len(payload)), "adopted": False, "reason": ""}
            folder = self.inbox / task["id"]
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"{index:04d}.wav"
            # 唯一临时名：同一个 idx 被两台机器同时上传时，不会互相踩掉 .part。
            temporary = folder / f".{index:04d}.{os.getpid()}.{time.time_ns()}.part"
            stamp = int(task["epoch"])
        frames = self._wav_frames(payload)
        if frames <= 0:
            raise ValueError("DISPATCH_BAD_AUDIO")
        try:
            temporary.write_bytes(payload)
            os.replace(temporary, target)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise
        with self.lock:
            # 写盘期间任务可能已经被回收/重派：旧 epoch 的结果不能落账。
            task = self._owned_epoch(str(slave or ""), run, epoch)
            if int(task["epoch"]) != stamp:
                target.unlink(missing_ok=True)
                raise ValueError("DISPATCH_STALE_EPOCH")
            item = self._item_ref(task, ref)
            index = int(item["idx"])
            now = self.clock()
            known = task["received"].get(item["id"])
            if known and known.get("sha256") == actual:
                self.counters["duplicate"] = self.counters.get("duplicate", 0) + 1
                return {"ok": True, "item": item["id"], "index": index, "duplicate": True,
                        "bytes": known.get("bytes", len(payload)), "adopted": False, "reason": ""}
            # 回执只记「这一条是谁、内容是什么」，不记路径：落盘位置是主端的
            # 内部安排，写进账本只会在数据目录搬家后变成一条骗人的旧路径。
            task["received"][item["id"]] = {"sha256": actual, "bytes": len(payload),
                                            "at": now, "index": index}
            task["done"] = min(int(task["total"]),
                               len(task["received"]) + int(task.get("progress") or 0))
            task["run_state"] = p.UPLOADING
            task["updated"] = now
            task["lease_until"] = now + self.lease_v3
            self.counters["received"] = self.counters.get("received", 0) + 1
            self.note(f"收回任务 {task['id']} 的第 {index} 段（{len(payload) / 1024:.0f} KB）")
            self._save(task)
            snapshot = dict(task)
        returned = self._return(snapshot, index, target)
        return {"ok": True, "item": item["id"], "index": index, "duplicate": False,
                "bytes": len(payload), "adopted": bool(returned.get("adopted")),
                "reason": str(returned.get("reason") or "")}

    def commit(self, slave: str, run: str, epoch, items=None, outcome: str = "ok",
               error: str = "") -> dict:
        """一批的收尾。`ok` 要求每条都有回执；否则保留已收到的，把缺的放回池子。

        为什么不让缺项也判成功：主端只有回执这一种证据。相信从机自报的
        「都传完了」，就等于把「文件到齐」交给网络去保证。
        """
        with self.lock:
            task = self._owned_epoch(str(slave or ""), run, epoch)
            wanted = {str(item["id"]): item for item in task["items"]}
            reported = []
            for entry in (items or []):
                if isinstance(entry, str):
                    reported.append((entry, {}))
                elif isinstance(entry, dict) and entry.get("id"):
                    reported.append((str(entry["id"]), entry))
            accepted, rejected = [], []
            for ident, meta in reported:
                if ident not in wanted:
                    rejected.append({"id": ident, "error": "DISPATCH_ITEM_UNKNOWN"})
                elif ident not in task["received"]:
                    rejected.append({"id": ident, "error": "DISPATCH_PARTIAL"})
                else:
                    # 从机随 commit 带回的耗时与后端：没有它们，「跑没跑批量、
                    # 一条几秒」只能去从机的日志里翻。
                    receipt = task["received"][ident]
                    try:
                        if meta.get("seconds") is not None:
                            receipt["seconds"] = round(float(meta["seconds"]), 3)
                    except (TypeError, ValueError):
                        pass
                    if meta.get("backend"):
                        receipt["backend"] = str(meta["backend"])
                    accepted.append(ident)
            missing = [ident for ident in wanted if ident not in task["received"]]
            now = self.clock()
            if outcome == "ok" and missing:
                # 不判失败：它可能只是还没传完。续租让它接着补，而不是重算。
                task["lease_until"] = now + self.lease_v3
                task["run_state"] = p.UPLOADING
                self.note(f"任务 {task['id']} 还缺 {len(missing)} 条没有交回", "warn")
                raise ValueError("DISPATCH_PARTIAL")
            if outcome == "ok":
                task["state"] = p.DONE
                task["run_state"] = p.COMMITTED
                task["partial"] = False
                task["done"] = task["total"]
                task["lease_until"] = 0.0
                task["deadline"] = 0.0
                task["error"] = ""
                self.note(f"任务 {task['id']} 完成")
                peer = self.peers.get(str(slave or ""))
                if peer is not None:
                    peer["failures"] = 0
            else:
                task["run_state"] = p.COMMITTED
                task["partial"] = bool(task["received"])
                task["error"] = str(error or "从机报告失败")
                task["lease_until"] = 0.0
                task["deadline"] = 0.0
                task["progress"] = 0
                by_peer = task.setdefault("failure_by", {})
                by_peer[str(slave or "")] = int(by_peer.get(str(slave or "")) or 0) + 1
                peer = self.peers.get(str(slave or ""))
                if peer is not None:
                    failures = int(peer.get("failures") or 0) + 1
                    if failures >= 3:
                        peer["failures"] = 0
                        peer["cooldown_until"] = now + p.PEER_COOLDOWN
                        self.note(f"{peer.get('name') or slave} 连续 {failures} 次失败，"
                                  f"冷却 {int(p.PEER_COOLDOWN)} 秒", "warn")
                    else:
                        peer["failures"] = failures
                if task["attempts"] >= p.MAX_ATTEMPTS or len(task.get("peers_tried") or []) >= p.MAX_ATTEMPTS:
                    task["state"] = p.FAILED
                else:
                    task["state"] = p.QUEUED
                    task["slave"] = ""
                    task["slave_name"] = ""
                    task["epoch"] = int(task.get("epoch") or 0) + 1
                self.note(f"任务 {task['id']} 失败：{task['error']}", "warn")
            produced = [task["received"][ident] for ident in wanted if ident in task["received"]
                        and task["received"][ident].get("seconds") is not None]
            total_seconds = sum(entry["seconds"] for entry in produced)
            backends = sorted({entry["backend"] for entry in produced if entry.get("backend")})
            task["metrics"] = {
                "items": len(produced),
                "seconds": round(total_seconds, 3),
                "per_item": round(total_seconds / len(produced), 3) if produced else None,
                "backend": "/".join(backends),
                "committed": now,
            }
            task["updated"] = now
            self._save(task)
            return {"ok": True, "state": task["state"], "run": task["run_state"],
                    "metrics": task["metrics"],
                    "accepted": accepted, "rejected": rejected,
                    "received": len(task["received"]), "total": task["total"],
                    "partial": bool(task["partial"])}

    def abort(self, slave: str, run: str, epoch, reason: str = "") -> dict:
        """从机主动放弃这一批：按失败重派，已收到的条目保留。"""
        with self.lock:
            task = self._owned_epoch(str(slave or ""), run, epoch)
            received, total = len(task["received"]), task["total"]
        answer = self.report(slave, task["id"], p.FAILED, done=received, total=total, error=reason)
        return {"ok": True, "state": answer.get("state", task["state"]),
                "received": received, "total": total}

    # -- v2：上报与回传 ----------------------------------------------------
    def _owned(self, slave: str, ident: str) -> dict:
        task = self.tasks.get(ident)
        if task is None:
            raise LookupError("DISPATCH_UNKNOWN_TASK")
        if task["slave"] != slave:
            raise PermissionError("DISPATCH_NOT_OWNER")
        return task

    def report(self, slave: str, ident: str, state: str, done: int = 0, total: int = 0, error: str = "") -> dict:
        with self.lock:
            task = self._current(str(slave or ""), str(ident or ""), "DISPATCH_UNKNOWN_TASK")
            if task["state"] in (p.DONE, p.CANCELLED):
                return {"ok": True, "state": task["state"]}   # 迟到的上报不该翻案
            task["done"] = max(0, int(done or 0))
            if total:
                task["total"] = int(total)
            now = self.clock()
            task["updated"] = now
            self._renew(task, now, self.lease)
            if state == p.DONE:
                task["state"] = p.DONE
                task["run_state"] = p.COMMITTED
                task["partial"] = False
                task["done"] = task["total"]
                self.note(f"任务 {ident} 完成")
            elif state == p.FAILED:
                task["state"] = p.FAILED if task["attempts"] >= p.MAX_ATTEMPTS else p.QUEUED
                task["run_state"] = p.COMMITTED
                task["error"] = str(error or "从机报告失败")
                task["progress"] = 0
                task["deadline"] = 0.0
                by_peer = task.setdefault("failure_by", {})
                by_peer[str(slave or "")] = int(by_peer.get(str(slave or "")) or 0) + 1
                if task["state"] == p.QUEUED:
                    task["slave"] = ""
                    task["slave_name"] = ""
                    task["epoch"] = int(task.get("epoch") or 0) + 1
                task["lease_until"] = 0.0
                self.note(f"任务 {ident} 失败：{task['error']}", "warn")
            else:
                task["state"] = p.RUNNING
                task["run_state"] = p.ACTIVE
            self._save(task)
            return {"ok": True, "state": task["state"]}

    def accept_result(self, slave: str, ident: str, index, data: bytes, digest: str) -> dict:
        """收一段回传的音频。校验不过就拒收——损坏的 wav 进库比缺一段更难查。

        收下只是第一步：还要交回作品。回填放在锁外做，因为它要读 DB、读 wav 头、
        写目标目录，在池子的锁里做会把别人的认领一起堵住。
        """
        payload = bytes(data or b"")
        actual = hashlib.sha256(payload).hexdigest()
        if not payload or str(digest or "").lower() != actual:
            raise ValueError("DISPATCH_DIGEST")
        with self.lock:
            task = self._owned(str(slave or ""), ident)
            try:
                index = int(index)
            except (TypeError, ValueError):
                raise ValueError("DISPATCH_BAD_REQUEST") from None
            item = next((entry for entry in task["items"] if int(entry["idx"]) == index), None)
            if item is None:
                raise ValueError("DISPATCH_BAD_REQUEST")
            known = task["received"].get(item["id"])
            if known and known.get("sha256") == actual:
                self.counters["duplicate"] = self.counters.get("duplicate", 0) + 1
                return {"ok": True, "index": index, "bytes": known.get("bytes", len(payload)),
                        "adopted": False, "reason": "", "duplicate": True}
            folder = self.inbox / ident
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"{index:04d}.wav"
            temporary = folder / f".{index:04d}.{os.getpid()}.{time.time_ns()}.part"
            frames = self._wav_frames(payload)
            if frames <= 0:
                raise ValueError("DISPATCH_BAD_AUDIO")
            temporary.write_bytes(payload)
            os.replace(temporary, target)
            task["updated"] = self.clock()
            task["lease_until"] = self.clock() + self.lease
            # v2 没有 commit，收到就算数；回执照样记上，v3 的 commit 可以接着用。
            task["received"][item["id"]] = {"sha256": actual, "bytes": len(payload),
                                            "at": self.clock(), "index": index}
            task["done"] = len(task["received"])
            self.counters["received"] = self.counters.get("received", 0) + 1
            self.note(f"收回任务 {ident} 的第 {index} 段（{len(payload) / 1024:.0f} KB）")
            snapshot = dict(task)
        returned = self._return(snapshot, index, target)
        return {"ok": True, "index": index, "bytes": len(payload),
                "adopted": bool(returned.get("adopted")), "reason": str(returned.get("reason") or ""),
                "duplicate": False}

    def _return(self, task: dict, index: int, path: Path) -> dict:
        """交给主端注入的回填器。它自己出错也不能让从机以为没交上（否则会重传）。"""
        if self.on_result is None:
            return {"adopted": False, "reason": "no-returner"}
        try:
            answer = self.on_result(dict(task), int(index), Path(path)) or {}
        except Exception as exc:                     # noqa: BLE001 - 回填失败不该丢音频
            answer = {"adopted": False, "reason": f"{exc.__class__.__name__}: {exc}"}
        with self.lock:
            key = "adopted" if answer.get("adopted") else "skipped"
            self.stats[key] = self.stats.get(key, 0) + 1
            task = self.tasks.get(str(task.get("id") or "")) or task
            if answer.get("adopted"):
                task["adopted_count"] = int(task.get("adopted_count") or 0) + 1
            else:
                task["skipped_count"] = int(task.get("skipped_count") or 0) + 1
                self.note(f"第 {index} 段没有装回作品：{answer.get('reason') or '未知原因'}", "warn")
            self._save(task)
        return answer

    # -- 对外快照 ----------------------------------------------------------
    def snapshot(self) -> dict:
        with self.lock:
            self._sync()
            self._expire()
            tasks = list(self.tasks.values())
            counts = {state: sum(1 for task in tasks if task["state"] == state)
                      for state in (p.QUEUED, p.RUNNING, p.DONE, p.FAILED)}
            slaves: dict[str, dict] = {}
            for task in tasks:
                if task["state"] != p.RUNNING or not task["slave"]:
                    continue
                entry = slaves.setdefault(task["slave"], {"id": task["slave"],
                                                          "name": task["slave_name"] or task["slave"],
                                                          "running": 0, "done": 0, "total": 0,
                                                          "phase": ""})
                if task.get("phase"):
                    entry["phase"] = task["phase"]
                entry["running"] += 1
                entry["done"] += task["done"]
                entry["total"] += task["total"]
            # 回填计数以账本为准：进程重启后 self.stats 会归零，但已装回作品的
            # 段不会因此从「本次交接」的统计里消失。
            returned = {"adopted": sum(int(t.get("adopted_count") or 0) for t in tasks),
                        "skipped": sum(int(t.get("skipped_count") or 0) for t in tasks)}
            for key in ("adopted", "skipped"):
                returned[key] = max(returned[key], int(self.stats.get(key) or 0))
            throughput = max((task.get("metrics") or {} for task in tasks
                              if task.get("metrics")), key=lambda m: float(m.get("committed") or 0),
                             default=None)
            return {"counts": counts, "total": len(tasks), "slaves": list(slaves.values()),
                    # 连着的从机（含手上没活的）：主端界面据此区分「没人连」与
                    # 「连着但池子是空的」——这两种情况该做的下一步完全不同。
                    "peers": [{"id": peer["id"], "name": peer.get("name") or peer["id"],
                               "voices": list(peer.get("voices") or []),
                               "state": peer.get("state") or "",
                               "protocol": int(peer.get("protocol") or 0),
                               "idle": round(max(0.0, self.clock() - float(peer.get("seen") or 0)), 1),
                               "limit": peer.get("limit"),
                               "warm": peer.get("warm"),
                               "metrics": peer.get("metrics"),
                               "metrics_age": (round(self.clock() - float(peer.get("metrics_at") or 0), 1)
                                               if peer.get("metrics_at") else None)}
                              for peer in self.peers.values() if peer.get("online", True)],
                    "inbox": str(self.inbox), "events": list(self.events)[-6:],
                    "protocol": self.protocol, "lease": self.lease_v3,
                    "chunk": self.settings["chunk"],
                    "store": self.store.status(),
                    "returned": returned,
                    # 只有两个键；不要为「每个计数都从哪来」再写一段。
                    # v3 的账：收了多少条、多少批只到一半、多少批过期等补传。
                    "receipts": dict(self.counters),
                    "throughput": throughput,
                    "orphaned": sum(1 for task in tasks if task.get("run_state") == p.ORPHANED),
                    "partial": sum(1 for task in tasks if task.get("partial")),
                    "failed": [{"id": task["id"], "error": task["error"]}
                               for task in tasks if task["state"] == p.FAILED][:5]}

    def task_list(self, job: str = "", state: str = "") -> list:
        """按作品/状态筛任务（只读副本），给界面上的重派/取消入口用。"""
        with self.lock:
            self._sync()
            return [dict(task) for task in self.tasks.values()
                    if (not job or str(task.get("job") or "") == job)
                    and (not state or task.get("state") == state)]

    def clear(self):
        """交接结束时调用：把在跑的任务放回队列，下次开启继续派。"""
        with self.lock:
            for task in self.tasks.values():
                if task["state"] == p.RUNNING:
                    task["state"] = p.QUEUED
                    task["slave"] = ""
                    task["slave_name"] = ""
                    task["lease_until"] = 0.0
                    self._save(task)


__all__ = ["MasterHub"]
