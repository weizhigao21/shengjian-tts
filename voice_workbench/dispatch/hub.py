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
import queue
import secrets
import threading
import time
import wave
from collections import deque
from pathlib import Path

from . import control
from . import legacy
from . import maintenance
from . import protocol as p
from . import scheduler
from .model import Task, open_items
from .store import DispatchStore

# 从机多久没来认领就算走了。v3 的心跳是 2 秒一次，30 秒足够容忍一次卡顿或
# 一次网络抖动，又不至于让关掉窗口的那台在界面上挂一整天。
PEER_TTL = 30.0
# 本机工人在池子里的固定身份。它不是「一台连上来的从机」：不占会话代数、
# 不参与「有没有从机在线」的判定，也不会因为忙几十秒没上报就被当成离线清掉。
MASTER_LOCAL = "master-local"
# 单条回传的上限。一段 3 秒的 wav 约 1.5 MB，64 MB 已经宽到不可能误伤。
MAX_ITEM_BYTES = 64 * 1024 * 1024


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
        self.max_runs = int(self.settings["max_runs_per_peer"])
        self.version = str(version or "")
        self.tasks: dict[str, dict] = {}
        self.order: list[str] = []
        self.events: deque = deque(maxlen=64)
        # 收回来的音频怎么装回作品，由主端注入（hub 自己只认 data_dir，没有 DB）。
        self.on_result = on_result
        # 回填（复制/校验/写作品库/写缓存）比从机上传慢得多。HTTP 上传如果
        # 同步等回填，从机就要在最后一个 8 条包上等 4～5 秒，GPU 只能空转。
        # 这里把回填放进有限队列：上传只落 inbox 并记账，马上回包；后台
        # worker 继续把音频装回作品。`start_returner()` 由 Manager 注入
        # `on_result` 后启动；测试直接设置 `on_result` 时仍走同步路径。
        self._return_queue: queue.Queue = queue.Queue(maxsize=256)
        self._return_pending = 0
        self._return_started = False
        self._return_workers: list[threading.Thread] = []
        # 丢弃整批任务后，由主端清理这些 job 的本地队列（隐藏批量任务直接
        # 删掉；用户作品只撤派活、保留作品数据）。
        self.on_discard = None
        # 回执作废时把那一小段还给本地队列：任务因为「换 epoch / 已取消」
        # 被丢掉时，音频不能装回作品，但片段如果继续停在「派活暂停」，
        # 本地不取、池子也不再派——谁都不会再算它。由 Manager 注入。
        self.on_release = None
        # 遗留段的数量来自作品库（`segments.pause_reason='stale'`），hub 够不到
        # 那一张表，所以由 Manager 注入一个只读回调，snapshot 里带出去给界面。
        self.stale_provider = None
        # `returned` 是界面读的旧形状，只放 adopted/skipped；v3 的计数单独记，
        # 免得为了多两个数字去改一个已经被界面与测试依赖的契约。
        self.stats = {"adopted": 0, "skipped": 0}
        self.counters = {"received": 0, "duplicate": 0}
        # 暂停是「不再发新活」，不是「把手上这一批撕掉」：
        # - paused=True 时 `_take` 不再发任务，正在跑的批继续跑完（最多一批）；
        # - hard=True 时把 RUNNING 放回 QUEUED 并换 epoch，从机下一次 poll
        #   拿到 lost，本地取消这一批；任务留在队列里等 resume。
        # 用内存标志而不是账本：主端重启后默认恢复派活，避免一个忘记恢复的
        # 暂停把池子永久冻住。`paused_jobs` 是作品级暂停，清空池子时一起清。
        self.paused = False
        self.paused_jobs: set[str] = set()
        # 下发给从机的短命令（cancel/pause）。任务状态仍是权威，命令只是让
        # 正在跑的本地批立刻停，不必等下一次 lost/租约到期。内存即可：主端
        # 重启后靠任务状态与租约恢复，命令丢失不会让任务永久卡住。
        self.commands: dict[str, list[dict]] = {}
        self._command_seq = 0
        # 连上来的从机。为什么单独记：手上没活的时候它也必须被看得见，
        # 否则主端只能从「running」猜有没有人连着，空池子时显示「没有从机」——
        # 而人刚在那台电脑上点了「连接」。
        self.peers: dict[str, dict] = {}
        # 从机会话代数。池子里的任务记下入池时的代数；所有从机都掉线后，
        # 新连上来的程序属于新会话，旧代数的排队任务直接丢弃——上一次的
        # 调用方已经走了，结果没人接，继续算只是白烧 GPU。
        self.session_seq = 0
        # 对账水位：上次从账本里看到的最大修订号。`_written` 记「这一条我自己
        # 写到第几号」——对账时用它认出自己刚写的那一行，跳过它，免得账本里
        # 较旧的租约盖掉内存里刚续的那个。
        self._rev = 0
        self._written: dict[str, int] = {}
        # 上次进程留下的任务。排队中的默认不再自动派：上一次连接的调用方
        # 已经不在了，结果也回不到它手里；继续算只会白烧 GPU。主端启动时
        # 由 Manager 调 `discard_restored()` 真正丢弃并清理账本。
        self._restored_ids: set[str] = set()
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
            self._restored_ids.add(task["id"])
        for peer in self.store.load_peers():
            # online=False / seen=0：设备表不显示幽灵设备，等它下一次 poll 自己上线。
            # token 必须留着，否则「主端重启」就等于「所有从机被吊销」。
            self.peers[peer["id"]] = peer
        # 水位直接抬到当前最大修订号：启动前发生的事都算「已经看到过」。
        self._rev = self.store.current_rev()

    def discard_restored(self):
        """丢弃上一次进程留下的排队任务，返回受影响的 job id。

        上一次连接的程序已经走了，它没有能力再取回结果；这些任务如果自动
        派出去，只会占着 GPU 生成一段没人接收的音频。已在跑且有新鲜租约的
        任务不在此列（它可能只是想在上次连接里续传）。
        """
        now = self.clock()
        discarded, jobs = 0, set()
        with self.lock:
            for ident in list(self._restored_ids):
                task = self.tasks.get(ident)
                if task is None:
                    self._restored_ids.discard(ident)
                    continue
                running = task.get("state") == p.RUNNING
                stale = task.get("state") == p.QUEUED
                if running:
                    lease = float(task.get("lease_until") or 0)
                    stale = not lease or maintenance.expired_at(task, now)
                if not stale:
                    self._restored_ids.discard(ident)
                    continue
                if running:
                    self.queue_command(task.get("slave"), "cancel", task["id"],
                                       task.get("epoch"), "上次连接未完成，已丢弃")
                task["state"] = p.CANCELLED
                task["run_state"] = p.ABANDONED
                task["slave"] = ""
                task["slave_name"] = ""
                task["slot"] = ""
                task["error"] = "上次连接未完成，已丢弃"
                task["updated"] = now
                self._save(task)
                if task.get("job"):
                    jobs.add(str(task["job"]))
                discarded += 1
                self._restored_ids.discard(ident)
            self.order = [ident for ident in self.order if ident not in self.tasks
                          or self.tasks[ident]["state"] in (p.QUEUED, p.RUNNING)]
        if discarded:
            self.note(f"已丢弃上次连接未完成的 {discarded} 个任务", "warn")
        return sorted(jobs)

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
    def _item_spec(self, task: Task, item: dict) -> str:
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
        task["session"] = int(self.session_seq)
        task["slave"] = ""
        task["slave_name"] = ""
        task["slot"] = ""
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

    def _return_to_queue(self, task: dict, now: float, reason: str = ""):
        """把正在跑的一批放回队列，但不记失败、不清已交回条目。

        暂停和失败是两种事：失败要消耗 attempts，暂停只是「先别算」。
        换 epoch 是为了让旧从机的迟到上传/commit 立刻失效；它下一次 poll
        会拿到 lost，本地取消这一批。
        """
        task["state"] = p.QUEUED
        task["slave"] = ""
        task["slave_name"] = ""
        task["slot"] = ""
        task["lease_until"] = 0.0
        task["deadline"] = 0.0
        task["run_state"] = ""
        task["phase"] = ""
        task["progress"] = 0
        task["done"] = len(task.get("received") or {})
        task["epoch"] = int(task.get("epoch") or 0) + 1
        task["updated"] = now
        if reason:
            task["error"] = reason
        self._save(task)

    def queue_command(self, slave: str, action: str, run: str = "", epoch=0, reason: str = "") -> dict:
        """给某台从机排一条短命令；同 run/epoch/action 去重，避免反复点暂停刷屏。"""
        slave, action = str(slave or ""), str(action or "").strip().lower()
        if not slave or action not in ("cancel", "pause"):
            return {}
        with self.lock:
            run, epoch = str(run or ""), int(epoch or 0)
            pending = self.commands.setdefault(slave, [])
            for item in pending:
                if (item.get("action") == action and str(item.get("run") or "") == run
                        and int(item.get("epoch") or 0) == epoch):
                    return dict(item)
            self._command_seq += 1
            command = {"id": self._command_seq, "action": action, "run": run,
                       "epoch": epoch, "reason": str(reason or ""), "created": self.clock()}
            pending.append(command)
            if len(pending) > 64:
                del pending[:-64]
            return dict(command)

    def _drain_commands(self, slave: str, run: str, epoch) -> list[dict]:
        """只交付匹配当前 run/epoch 的命令；其他 run 的命令继续留给下一次。"""
        slave, run = str(slave or ""), str(run or "")
        if not run:
            return []
        try:
            epoch = int(epoch or 0)
        except (TypeError, ValueError):
            epoch = 0
        with self.lock:
            pending = self.commands.get(slave) or []
            now = self.clock()
            selected, keep = [], []
            for item in pending:
                if now - float(item.get("created") or now) > 300.0:
                    continue
                if (str(item.get("run") or "") == run
                        and int(item.get("epoch") or 0) in (0, epoch)):
                    selected.append(dict(item))
                else:
                    keep.append(item)
            if keep:
                self.commands[slave] = keep
            else:
                self.commands.pop(slave, None)
            return selected

    def drain_worker_commands(self, slave: str) -> list[dict]:
        """本机工人取指令：它没有 v3 的 run/epoch 概念，一次把队列取空。

        从机靠 poll 带 `run`/`epoch` 领指令；本机工人走 v2（claim/report），
        从不 poll——`_drain_commands` 要求非空 run，对它永远返回空。结果是
        硬暂停/撤单/会话丢弃发给 `master-local` 的取消指令**永远不会被消费**：
        池子已经把任务收回去了，本机还在把整批算完。

        命令按任务号匹配，所以一次全取不会误伤：工人同一时刻只跑一单，
        取到不属于当前任务的命令本来就该丢（那条任务已经不在它手上了）。
        """
        slave = str(slave or "")
        with self.lock:
            pending = self.commands.pop(slave, None) or []
            now = self.clock()
            return [dict(item) for item in pending
                    if now - float(item.get("created") or now) <= 300.0]

    def pause(self, hard: bool = False) -> int:
        """暂停整个池子：不再发新活；hard 时把在跑的批放回队列。"""
        with self.lock:
            self._sync()
            self.paused = True
            requeued = 0
            if hard:
                now = self.clock()
                for task in list(self.tasks.values()):
                    if task["state"] == p.RUNNING:
                        self.queue_command(task.get("slave"), "pause", task["id"],
                                           task.get("epoch"), "任务池已暂停")
                        self._return_to_queue(task, now, "任务池已暂停")
                        requeued += 1
            self.note("任务池已暂停" + ("（在跑的批已撤回队列）" if hard else ""), "warn")
            return requeued

    def resume(self):
        with self.lock:
            self.paused = False
            self.note("任务池已恢复派发")

    def pause_job(self, job: str, hard: bool = False) -> int:
        """暂停一个作品的派活；hard 时撤回它正在跑的批。"""
        target = str(job or "")
        if not target:
            return 0
        with self.lock:
            self._sync()
            self.paused_jobs.add(target)
            requeued = 0
            if hard:
                now = self.clock()
                for task in list(self.tasks.values()):
                    if str(task.get("job") or "") == target and task["state"] == p.RUNNING:
                        self.queue_command(task.get("slave"), "pause", task["id"],
                                           task.get("epoch"), "作品已暂停")
                        self._return_to_queue(task, now, "作品已暂停")
                        requeued += 1
            self.note(f"作品 {target} 的派活已暂停" + ("（在跑的批已撤回队列）" if hard else ""), "warn")
            return requeued

    def resume_job(self, job: str):
        with self.lock:
            self.paused_jobs.discard(str(job or ""))
            self.note(f"作品 {job} 的派活已恢复")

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
            task["slot"] = ""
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
            # 有在线从机时，任务属于当前会话；没有时记为 0（手工积压），
            # 等第一台从机连上来仍可派，不当作上一会话的遗留任务。
            session = self.session_seq if self._online_peer_exists() else 0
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
                        "session": int(session),
                        "lease_until": 0.0, "done": 0, "progress": 0,
                        "total": len(alive), "error": "",
                        # v3：批次凭据、逐条回执、起止时间。v2 从机看不见它们。
                        "epoch": 0, "received": {}, "started_at": 0.0, "deadline": 0.0,
                        "run_state": "", "partial": False, "orphaned_at": 0.0,
                        "peers_tried": [], "failure_by": {}, "slot": "",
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

    # -- 租约/回收（实现拆到 maintenance.py）-------------------------------
    def _expire(self):
        maintenance.expire(self)

    def _can_do(self, task: Task, voices) -> bool:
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
        """池子里每个作品**曾经**占过哪些片段（含已完成/已取消的任务）。

        给「清空池子」用：清空前抓一份快照，清空中无论任务本来是什么状态，
        这些片段都要还给本地队列，所以这里不筛状态。
        """
        with self.lock:
            mapping = {}
            for task in self.tasks.values():
                job = str(task.get("job") or "")
                if not job:
                    continue        # 自测任务不挂在作品上，无可归还
                idxs = mapping.setdefault(job, set())
                idxs.update(int(item["idx"]) for item in task.get("items") or [])
            return {job: sorted(idxs) for job, idxs in mapping.items()}

    def active_items(self):
        """池子里**当前还在占着**哪些片段：只算排队中/正在跑的任务。

        和 `dispatched_items()` 的区别很关键。账本里留着历史任务（done /
        cancelled），它们已经不占任何东西了；拿全量去判断「这一条有没有人
        认领」，会把每个曾经派过的片段都算成有人管——于是启动核对永远释放
        不出东西，片段继续卡在「派活暂停」。
        """
        with self.lock:
            mapping = {}
            for task in self.tasks.values():
                if task["state"] not in (p.QUEUED, p.RUNNING):
                    continue
                job = str(task.get("job") or "")
                if not job:
                    continue
                idxs = mapping.setdefault(job, set())
                idxs.update(int(item["idx"]) for item in task.get("items") or [])
            return {job: sorted(idxs) for job, idxs in mapping.items()}

    def stranded_times(self):
        """账本里「派出去过、结果没回来」的证据：`{job: {idx: 撤销时间}}`。

        只算 cancelled / failed——这两种状态的任务没有把音频交回来（交回来的
        会是 done）。主端重启后 `active_items()` 是空的，光看池子无法区分
        「这段用户本来就想在本机算」与「这段是派给从机的、被上次会话丢掉」。
        0.19.13 之前 `pause_reason` 还不存在，0.19.14 的启动兜底又把标记清成了
        空——账本是唯一还能说清来路的记录，用它把遗留段重新按住。
        """
        with self.lock:
            mapping: dict[str, dict[int, float]] = {}
            for task in self.tasks.values():
                if task["state"] not in (p.CANCELLED, p.FAILED):
                    continue
                job = str(task.get("job") or "")
                if not job:
                    continue        # 自测任务不挂在作品上
                stamps = mapping.setdefault(job, {})
                stamp = float(task.get("updated") or 0)
                for item in task.get("items") or []:
                    idx = int(item["idx"])
                    if stamp >= stamps.get(idx, 0):
                        stamps[idx] = stamp
            return mapping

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
            self.paused_jobs.discard(target)
            cancelled = 0
            now = self.clock()
            for task in list(self.tasks.values()):
                if str(task.get("job") or "") != target:
                    continue
                if task["state"] not in (p.QUEUED, p.RUNNING):
                    continue
                if task["state"] == p.RUNNING:
                    self.queue_command(task.get("slave"), "cancel", task["id"],
                                       task.get("epoch"), "作品已取消")
                task["state"] = p.CANCELLED
                task["run_state"] = p.ABANDONED
                task["error"] = task.get("error") or "作品已取消"
                task["slave"] = ""
                task["slave_name"] = ""
                task["slot"] = ""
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
            if task["state"] == p.RUNNING:
                self.queue_command(task.get("slave"), "cancel", task["id"],
                                   task.get("epoch"), "任务已取消")
            task["state"] = p.CANCELLED
            task["run_state"] = p.ABANDONED
            task["error"] = task.get("error") or "任务已取消"
            task["slave"] = ""
            task["slave_name"] = ""
            task["slot"] = ""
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

    def _online_peer_exists(self) -> bool:
        """当前是否还有活着的**从机**。调用方已持锁。

        本机工人（`master-local`）不算：它本来就在这台机器上，把它算进来会
        让「从机全掉线」永远判不出来；反过来，它忙几十秒没上报时又会让这个
        判定瞬间变成 false，触发整批会话丢弃——这正是「算完就丢、再算一遍」
        的一个来源。
        """
        now = self.clock()
        return any(peer.get("online") and not peer.get("revoked")
                   and str(peer.get("id") or "") != MASTER_LOCAL
                   and not peer.get("local")
                   and now - float(peer.get("seen") or 0) <= PEER_TTL
                   for peer in self.peers.values())

    def _begin_peer_session(self) -> list[str]:
        """没有在线从机时来了第一台：开新会话，丢掉上一会话的任务。

        返回受影响的 job id，由 `on_discard` 清理本地队列。只在从「没有
        在线从机」变成「有从机」时递增，不会因为同一台机器正常心跳而误伤。
        """
        if self._online_peer_exists():
            return []
        self.session_seq += 1
        return self._discard_sessions_before(self.session_seq)

    def _discard_sessions_before(self, generation: int) -> list[str]:
        """取消旧会话留下的排队/在跑任务；session=0 的手工积压保留。"""
        now, jobs, dropped = self.clock(), set(), 0
        for task in self.tasks.values():
            session = int(task.get("session") or 0)
            if not session or session >= generation:
                continue
            if task["state"] not in (p.QUEUED, p.RUNNING):
                continue
            if task["state"] == p.RUNNING:
                self.queue_command(task.get("slave"), "cancel", task["id"],
                                   task.get("epoch"), "上一次连接已结束，任务已丢弃")
            task["state"] = p.CANCELLED
            task["run_state"] = p.ABANDONED
            task["slave"] = ""
            task["slave_name"] = ""
            task["slot"] = ""
            task["lease_until"] = 0.0
            task["deadline"] = 0.0
            task["error"] = "上一次连接已结束，任务已丢弃"
            task["updated"] = now
            self._save(task)
            if task.get("job"):
                jobs.add(str(task["job"]))
            dropped += 1
        if dropped:
            self.order = [ident for ident in self.order if ident not in self.tasks
                          or self.tasks[ident]["state"] in (p.QUEUED, p.RUNNING)]
            self.note(f"新连接开始，已丢弃上一次连接未完成的 {dropped} 个任务", "warn")
            if self.on_discard is not None:
                try:
                    self.on_discard(sorted(jobs))
                except Exception:             # noqa: BLE001 - 清理失败不能拦住新连接
                    pass
        return sorted(jobs)

    def _peer(self, slave: str, name: str = "", voices=None):
        """取出/建立 peer 记录并刷新存活。调用方已持锁。"""
        peer = self.peers.setdefault(slave, {"id": slave, "name": name or slave})
        peer["seen"] = self.clock()
        peer["online"] = True
        if slave == MASTER_LOCAL:
            peer["local"] = True        # 会话判定与僵尸清理都据此放过它
        if name:
            peer["name"] = name
        if voices is not None:
            peer["voices"] = sorted({str(voice) for voice in voices})
        return peer

    def _bump_generation(self, slave: str, count: int = 0, seconds: float = 0.0):
        """累计这台设备在本次派发里交回的段数与生成耗时。调用方已持锁。

        段数在收到回执那一刻加（界面要的是「已经出了多少」），耗时只在有
        真实数字时加：v3 的 commit 带每条的生成秒数，v2 的 report 没有它们，
        退回「领走 → 报完成」的墙钟时间。清空池子（`reset`）或丢弃会话
        （`clear(discard_queued=True)`）时归零——那之后就是下一次派发的账了。
        """
        peer = self.peers.get(str(slave or ""))
        if peer is None:
            return
        stats = peer.setdefault("generation", {"generated": 0, "seconds": 0.0, "since": self.clock()})
        stats["generated"] = int(stats.get("generated") or 0) + int(count or 0)
        try:
            stats["seconds"] = round(float(stats.get("seconds") or 0.0) + max(0.0, float(seconds or 0.0)), 1)
        except (TypeError, ValueError):
            pass
        stats["last_at"] = self.clock()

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

    def _take(self, slave: str, name: str, voices, now: float, lease: float,
              slot: str = "", max_runs=None, reuse_active: bool = True):
        """领走一个任务。调用方已持锁；返回 task 或 None。

        v2/v3 共用这一份挑选逻辑：幂等（同一槽位手上还有活就先还给它）、跳过
        硬约束（音色不匹配）、尝试次数到顶即判死。`slot` 是 v3 从机的执行槽：
        同一台机器开多个 Agent 子进程时，每个槽只能拿一批；`max_runs` 是这台
        机器自报、且被主端配置夹紧后的并行上限，默认 1 保持旧行为。
        """
        peer = self._peer(slave, name, voices)
        if self.paused:
            return None
        if float(peer.get("cooldown_until") or 0) > now:
            return None
        slot = "" if slot is None else str(slot)
        limit = max(1, min(int(self.max_runs), int(max_runs or 1)))
        if reuse_active:
            for task in self.tasks.values():
                if (task["state"] == p.RUNNING and task["slave"] == slave
                        and (not slot or str(task.get("slot") or "") == slot)):
                    task["slave_name"] = name or task["slave_name"]
                    self._renew(task, now, lease)
                    return task
        active = sum(1 for task in self.tasks.values()
                     if task["state"] == p.RUNNING and task["slave"] == slave)
        if active >= limit:
            return None
        # 优先级 + aging：每等满 AGING_SECONDS，有效优先级 +1。高优先级仍先走，
        # 但排队足够久的低优先级任务会追上来，不会被持续的新任务永久插队。
        def rank(key):
            queued = self.tasks.get(key) or {}
            return scheduler.rank_key(queued, peer, now)

        for ident in sorted(self.order, key=rank):
            task = self.tasks[ident]
            if task["state"] != p.QUEUED:
                continue
            session = int(task.get("session") or 0)
            if session and session != self.session_seq:
                continue
            if str(task.get("job") or "") in self.paused_jobs:
                continue
            if task["items"] and not open_items(task):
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
                    ident, lambda fresh: self._assign(fresh, slave, name, now, peer, lease, slot))
                if taken is None:
                    current = self.store.get(ident)
                    if current is not None:
                        self.tasks[ident] = current
                    continue
                task, rev = taken
                self._written[ident] = rev
                self.tasks[ident] = task
            else:
                self._assign(task, slave, name, now, peer, lease, slot)
            self.note(f"{name or slave} 领走了任务 {task['id']}（第 {task['attempts']} 次）")
            return task
        return None

    def _assign(self, task: Task, slave, name, now, peer, lease, slot: str = ""):
        """把一条任务交给这台从机。内存路径与账本路径共用同一份写法。

        `lease` 由调用方给：v2 是 90 秒（心跳就是上报），v3 是 30 秒（心跳独立）。
        领取那一刻写进账本的租约必须是这个数——先写 90 秒再在内存里改成 30 秒，
        两个进程对「这批什么时候过期」就会有两种答案。
        """
        task["state"] = p.RUNNING
        task["slave"] = slave
        task["slave_name"] = name
        task["slot"] = str(slot or "")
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
        return legacy.claim(self, slave, name, voices)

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
                    task["slot"] = ""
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

    def _run_view(self, task: Task) -> dict:
        """给 v3 从机的视图：批次 + 凭据 + 逐条身份。

        不含 attempts / slave / 租约内部值：从机不该按它们做决策，多给只会
        多一处需要两端同步的语义。
        """
        return {"id": task["id"], "epoch": int(task["epoch"]), "state": task["run_state"],
                "phase": task.get("phase") or "", "slot": str(task.get("slot") or ""),
                "job": task.get("job", ""), "title": task["title"], "voice": task["voice"],
                "overrides": task["overrides"],
                "items": [{"id": item["id"], "idx": int(item["idx"]), "text": item["text"],
                           "spec": self._item_spec(task, item)}
                          for item in open_items(task)],
                "total": len(open_items(task)), "batch": len(open_items(task)),
                "deadline": float(task.get("deadline") or 0.0)}

    def poll(self, slave: str, name: str = "", voices=None, run: str = "", epoch=0,
             progress=None, protocol: int = p.PROTOCOL, metrics=None,
             phase: str = "", loaded=None, slot: str = "", max_runs=None) -> dict:
        """v3 的唯一入口：心跳、领活、续租都在这一次请求里。

        `run`/`epoch` 指「我手上这一批」；带上它表示续租而不是领新活。
        `slot` 是同一台从机上的执行槽，`max_runs` 是它自报的并行批数；主端用
        配置 `dispatch.max_runs_per_peer` 再夹一次，默认 1 保持旧行为。
        """
        slave = str(slave or "")
        if not slave:
            raise ValueError("DISPATCH_BAD_REQUEST")
        slot = "" if slot is None else str(slot)
        with self.lock:
            self._sync()
            self._expire()
            self._begin_peer_session()
            now = self.clock()
            peer = self._peer(slave, name, voices)
            peer["protocol"] = int(protocol)
            try:
                reported = int(max_runs or 1)
            except (TypeError, ValueError):
                reported = 1
            peer["max_runs"] = max(1, min(self.max_runs, reported))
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
                        and task["state"] == p.RUNNING and int(epoch or 0) == int(task["epoch"])
                        and (not slot or str(task.get("slot") or "") == slot)):
                    task["updated"] = now
                    if progress is not None:
                        try:
                            fresh = max(0, min(len(open_items(task)), int(progress)))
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
                            "limit": limit, "paused": bool(self.paused),
                            "commands": self._drain_commands(slave, str(run), epoch),
                            "server_time": now, "protocol": p.PROTOCOL,
                            "hint": ""}
                # 这一批已经不是它的了（超时被回收/已 commit/被吊销）。不要
                # 顺手把另一批塞回去：从机还拿着旧批在算，收到新 run 只会两边
                # 都以为自己在干活。让它停掉旧批，下一轮再空手来领。
                peer["state"] = p.IDLE
                return {"run": None, "lost": True, "lease": self.lease_v3,
                        "limit": limit, "paused": bool(self.paused),
                        "commands": self._drain_commands(slave, str(run), epoch),
                        "server_time": now,
                        "protocol": p.PROTOCOL, "hint": ""}
            task = self._take(slave, name, voices, now, self.lease_v3,
                              slot=slot, max_runs=peer["max_runs"])
            if task is not None:
                peer["state"] = p.BUSY
                return {"run": self._run_view(task), "lease": self.lease_v3,
                        "limit": limit, "paused": bool(self.paused),
                        "commands": [], "server_time": now, "protocol": p.PROTOCOL, "hint": ""}
            active = any(item["state"] == p.RUNNING and item["slave"] == slave
                         for item in self.tasks.values())
            peer["state"] = p.BUSY if active else p.IDLE
            return {"run": None, "lease": self.lease_v3, "limit": limit,
                    "paused": bool(self.paused), "commands": [],
                    "server_time": now, "protocol": p.PROTOCOL,
                    "hint": "" if active else self.hint_for(voices)}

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
               spec: str = "", wait_adoption: bool = True) -> dict:
        """收一条。同一 sha256 重复上传直接回 duplicate，不再写盘、不再回填。

        两阶段：锁内只做身份/回执判定，写盘与 WAV 校验在锁外，最后再进锁
        复核 epoch 并落账本。慢速网络上传 60MB 时不会再卡住整个调度器。

        `wait_adoption=False` 是 HTTP 批量路径用的：回执落账后立即返回，
        回填交给 `start_returner()` 的后台队列。这样从机最后一条上传不必
        等主端复制、校验、写作品库和缓存，commit 后能马上领下一包。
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
            self._bump_generation(slave, 1)
            self.note(f"收回任务 {task['id']} 的第 {index} 段（{len(payload) / 1024:.0f} KB）")
            self._save(task)
            snapshot = dict(task)
        returned = (self._return(snapshot, index, target) if wait_adoption
                    else self._return_async(snapshot, index, target))
        adopted = returned.get("adopted")
        return {"ok": True, "item": item["id"], "index": index, "duplicate": False,
                "bytes": len(payload), "adopted": adopted,
                "queued": bool(returned.get("queued")),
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
                task["partial"] = bool(task["received"])
                control.mark_failed(self, task, slave, now, error or "从机报告失败")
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
            self._bump_generation(slave, seconds=total_seconds)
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

    # -- v2：上报与回传（实现拆到 legacy.py）------------------------------
    def _owned(self, slave: str, ident: str) -> dict:
        return legacy.owned(self, slave, ident)

    def report(self, slave: str, ident: str, state: str, done: int = 0, total: int = 0,
               error: str = "") -> dict:
        return legacy.report(self, slave, ident, state, done, total, error)

    def accept_result(self, slave: str, ident: str, index, data: bytes, digest: str,
                      wait_adoption: bool = True) -> dict:
        return legacy.accept_result(self, slave, ident, index, data, digest,
                                    wait_adoption=wait_adoption)

    def start_returner(self, workers: int = 2):
        """启动后台回填队列。重复调用安全；没有 `on_result` 时保持同步路径。"""
        with self.lock:
            if self._return_started or self.on_result is None:
                return self._return_started
            self._return_started = True
            for number in range(max(1, int(workers))):
                thread = threading.Thread(target=self._return_loop, daemon=True,
                                          name=f"dispatch-return-{number}")
                thread.start()
                self._return_workers.append(thread)
        self._resume_returns()
        return True

    def _resume_returns(self):
        """进程重启后补做 inbox 里已经有回执、但还没回填的音频。

        只处理仍属于当前 epoch 且未取消/未失败的任务；回执里已经带
        `adoption` 的说明上次已经处理过，不重复装回。
        """
        pending = []
        with self.lock:
            for task in self.tasks.values():
                if task.get("state") in (p.CANCELLED, p.FAILED):
                    continue
                for ident, receipt in (task.get("received") or {}).items():
                    if "adoption" in receipt:
                        continue
                    index = int(receipt.get("index", -1))
                    if index < 0:
                        continue
                    source = self.inbox / task["id"] / f"{index:04d}.wav"
                    if source.is_file():
                        pending.append((task["id"], int(task["epoch"]), index, source))
        for task_id, epoch, index, source in pending:
            self._enqueue_return(task_id, epoch, index, source)

    def _enqueue_return(self, task_id: str, epoch: int, index: int, path: Path) -> bool:
        with self.lock:
            self._return_pending += 1
        try:
            self._return_queue.put_nowait((str(task_id), int(epoch), int(index), Path(path)))
            return True
        except queue.Full:
            with self.lock:
                self._return_pending -= 1
            return False

    def _return_async(self, task: dict, index: int, path: Path) -> dict:
        """HTTP 上传用：只排队，不等复制/校验/入库。"""
        if not self._return_started or self.on_result is None:
            return self._return(task, index, path)
        task_id = str(task.get("id") or "")
        epoch = int(task.get("epoch") or 0)
        if not self._enqueue_return(task_id, epoch, index, path):
            # 队列满时退回同步：宁可这一条慢，也不能把已经收到的音频丢掉。
            return self._return(task, index, path)
        return {"adopted": None, "queued": True, "reason": ""}

    def _return_loop(self):
        while True:
            task_id, epoch, index, path = self._return_queue.get()
            try:
                with self.lock:
                    task = self.tasks.get(task_id)
                    # 排队期间任务可能被取消、失败或重派到新 epoch。旧结果
                    # 不能再装回作品，否则用户会看到上一轮的声音。
                    if (task is None or int(task.get("epoch") or 0) != epoch
                            or task.get("state") in (p.CANCELLED, p.FAILED)):
                        # 不能装回是一件事，让这一段永远卡在「派活暂停」
                        # 是另一件事：池子里已经没人认领它，还给本地队列。
                        if task is not None:
                            self._release_item(task, index, task.get("error") or "任务已失效")
                        continue
                    snapshot = dict(task)
                self._return(snapshot, index, path)
            except Exception as exc:                 # noqa: BLE001 - 后台线程不能死
                self.note(f"后台回填第 {index} 段失败：{exc.__class__.__name__}: {exc}", "warn")
            finally:
                self._return_queue.task_done()
                with self.lock:
                    self._return_pending = max(0, self._return_pending - 1)

    def _release_item(self, task: dict, index, reason: str = "") -> bool:
        """把一段因回执作废而搁浅的片段还给本地队列（池子里确实没人认领时）。"""
        job = str(task.get("job") or "")
        if not job:
            return False
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return False
        if self._covered_index(job, idx):
            return False            # 已经有新任务接住这一段，交给它
        release = getattr(self, "on_release", None)
        if release is None:
            return False
        try:
            done = bool(release(job, [idx]))
        except Exception as exc:                     # noqa: BLE001 - 释放失败不能拖垮回填
            self.note(f"第 {idx} 段还给本地队列失败：{exc}", "warn")
            return False
        if done:
            self.note(f"任务 {task.get('id')} 的第 {idx} 段回执已作废"
                      f"（{reason or '任务已失效'}），已还给本地队列", "warn")
        return done

    def _covered_index(self, job: str, index: int) -> bool:
        with self.lock:
            for task in self.tasks.values():
                if task["state"] not in (p.QUEUED, p.RUNNING):
                    continue
                if str(task.get("job") or "") != job:
                    continue
                if any(item.get("idx") is not None and int(item["idx"]) == index
                       for item in task.get("items") or []):
                    return True
        return False

    def _return(self, task: dict, index: int, path: Path) -> dict:
        """交给主端注入的回填器。它自己出错也不能让从机以为没交上（否则会重传）。

        幂等：同一份音频（回执里的 sha256 与这次的文件一致）已经采纳过就直接
        返回。重启后的 `_resume_returns`、两个回填线程、同一包的重复上传都会
        走到这里；以前每走一次都调一次回填器，第二次把账本里的「已装回」
        改写成「未采用」，竞态下还会删掉已经采纳的文件。
        """
        if self.on_result is None:
            return {"adopted": False, "reason": "no-returner"}
        with self.lock:
            fresh = self.tasks.get(str(task.get("id") or "")) or task
            item = next((entry for entry in (fresh.get("items") or [])
                         if int(entry.get("idx", -1)) == int(index)), None)
            receipt = (fresh.get("received") or {}).get(item.get("id")) if item else None
            if receipt is not None and receipt.get("adoption") == "adopted":
                known = str(receipt.get("sha256") or "")
                if known and self._file_digest(Path(path)) == known:
                    return {"adopted": True, "reason": "already-adopted", "duplicate": True}
            snapshot = dict(fresh)
        try:
            answer = self.on_result(snapshot, int(index), Path(path)) or {}
        except Exception as exc:                     # noqa: BLE001 - 回填失败不该丢音频
            answer = {"adopted": False, "reason": f"{exc.__class__.__name__}: {exc}"}
        with self.lock:
            task = self.tasks.get(str(snapshot.get("id") or "")) or snapshot
            item = next((entry for entry in (task.get("items") or [])
                         if int(entry.get("idx", -1)) == int(index)), None)
            receipt = (task.get("received") or {}).get(item.get("id")) if item else None
            previous = (receipt or {}).get("adoption")
            # 「已装回」不能被一次重复/迟到的回执降级成「未采用」。
            adopted = bool(answer.get("adopted")) or previous == "adopted"
            counted = bool(answer.get("changes_work", bool(answer.get("adopted"))))
            if receipt is not None:
                if adopted:
                    receipt["adoption"] = "adopted"
                    receipt.pop("adopt_reason", None)
                else:
                    receipt["adoption"] = "skipped"
                    receipt["adopt_reason"] = str(answer.get("reason") or "")[:500]
            if adopted and counted:
                task["adopted_count"] = int(task.get("adopted_count") or 0) + 1
                self.stats["adopted"] = self.stats.get("adopted", 0) + 1
            elif not adopted:
                task["skipped_count"] = int(task.get("skipped_count") or 0) + 1
                self.stats["skipped"] = self.stats.get("skipped", 0) + 1
                self.note(f"第 {index} 段没有装回作品：{answer.get('reason') or '未知原因'}", "warn")
            self._save(task)
        return {**answer, "adopted": adopted}

    @staticmethod
    def _file_digest(path: Path) -> str:
        try:
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            return digest.hexdigest()
        except OSError:
            return ""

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
            view = {"counts": counts, "total": len(tasks), "slaves": list(slaves.values()),
                    "paused": bool(self.paused),
                    "paused_jobs": sorted(self.paused_jobs),
                    # 连着的从机（含手上没活的）：主端界面据此区分「没人连」与
                    # 「连着但池子是空的」——这两种情况该做的下一步完全不同。
                    "peers": [{"id": peer["id"], "name": peer.get("name") or peer["id"],
                               "voices": list(peer.get("voices") or []),
                               "state": peer.get("state") or "",
                               "protocol": int(peer.get("protocol") or 0),
                               "idle": round(max(0.0, self.clock() - float(peer.get("seen") or 0)), 1),
                               "limit": peer.get("limit"),
                               "max_runs": int(peer.get("max_runs") or 1),
                               "warm": peer.get("warm"),
                               "metrics": peer.get("metrics"),
                               "generation": dict(peer.get("generation") or {}),
                               "metrics_age": (round(self.clock() - float(peer.get("metrics_at") or 0), 1)
                                               if peer.get("metrics_at") else None)}
                              for peer in self.peers.values() if peer.get("online", True)],
                    "inbox": str(self.inbox), "events": list(self.events)[-6:],
                    "protocol": self.protocol, "lease": self.lease_v3,
                    "chunk": self.settings["chunk"],
                    "store": self.store.status(),
                    "returned": returned,
                    "returner": {"started": self._return_started,
                                 "pending": self._return_pending,
                                 "workers": len(self._return_workers)},
                    # 只有两个键；不要为「每个计数都从哪来」再写一段。
                    # v3 的账：收了多少条、多少批只到一半、多少批过期等补传。
                    "receipts": dict(self.counters),
                    "throughput": throughput,
                    "orphaned": sum(1 for task in tasks if task.get("run_state") == p.ORPHANED),
                    "partial": sum(1 for task in tasks if task.get("partial")),
                    "failed": [{"id": task["id"], "error": task["error"]}
                               for task in tasks if task["state"] == p.FAILED][:5]}
        # 遗留段（派出去过、结果没回来、等你决定在本机算不算）的数量在作品库里，
        # hub 够不到那张表，所以由 Manager 注入只读回调。放在 hub 锁外取，避免
        # 「hub 锁 → store 锁」与其它入口的加锁顺序相反。
        view["stale"] = (self.stale_provider() if callable(self.stale_provider)
                         else {"count": 0, "works": 0, "jobs": []})
        return view

    def task_list(self, job: str = "", state: str = "") -> list:
        """按作品/状态筛任务（只读副本），给界面上的重派/取消入口用。"""
        with self.lock:
            self._sync()
            return [dict(task) for task in self.tasks.values()
                    if (not job or str(task.get("job") or "") == job)
                    and (not state or task.get("state") == state)]

    def clear(self, discard_queued: bool = False):
        """交接结束时调用。

        默认把在跑的任务放回队列，下次开启继续派（断线重连、短暂重启仍能
        续传）。`discard_queued=True` 是明确的「这次会话结束，旧活不要了」：
        排队和正在跑的都标成取消，交给 `on_discard` 清理本地队列。
        """
        discarded, jobs = 0, set()
        with self.lock:
            self.paused = False
            self.paused_jobs.clear()
            if not discard_queued:
                self.commands.clear()
                for task in self.tasks.values():
                    if task["state"] == p.RUNNING:
                        task["state"] = p.QUEUED
                        task["slave"] = ""
                        task["slave_name"] = ""
                        task["slot"] = ""
                        task["lease_until"] = 0.0
                        self._save(task)
                return []
            now = self.clock()
            self.commands.clear()
            for task in self.tasks.values():
                if task["state"] not in (p.QUEUED, p.RUNNING):
                    continue
                if task["state"] == p.RUNNING:
                    self.queue_command(task.get("slave"), "cancel", task["id"],
                                       task.get("epoch"), "连接已结束，旧任务已丢弃")
                task["state"] = p.CANCELLED
                task["run_state"] = p.ABANDONED
                task["slave"] = ""
                task["slave_name"] = ""
                task["slot"] = ""
                task["lease_until"] = 0.0
                task["deadline"] = 0.0
                task["error"] = "连接已结束，旧任务已丢弃"
                task["updated"] = now
                self._save(task)
                if task.get("job"):
                    jobs.add(str(task["job"]))
                discarded += 1
            self.order = [ident for ident in self.order if ident not in self.tasks
                          or self.tasks[ident]["state"] in (p.QUEUED, p.RUNNING)]
        if discarded:
            self.note(f"连接结束，已丢弃 {discarded} 个未完成任务", "warn")
            if self.on_discard is not None:
                try:
                    self.on_discard(sorted(jobs))
                except Exception:             # noqa: BLE001 - 清理失败不能拦住断开连接
                    pass
        return sorted(jobs)

    def reset(self):
        """用户点的「清空池子」：撤下没算完的活，并把任务记录一起清掉。

        与 `clear(discard_queued=True)` 的区别：那个服务于「断开连接 / 换会话」，
        记录留着回溯与统计；这一条是用户主动收尾，池子和界面都该回到空状态。
        先撤下在跑的活并通知本地队列（`on_discard` 放开派活暂停），否则删掉
        任务记录之后，那些片段会永远停在「本地不取、池子也没有」的状态。
        """
        jobs = self.clear(discard_queued=True)
        with self.lock:
            if self.store.enabled:
                for ident in list(self.tasks):
                    self.store.delete_task(ident)
            self.tasks.clear()
            self.order.clear()
            self._written.clear()
            self._restored_ids.clear()
            self.stats = {"adopted": 0, "skipped": 0}
            self.counters = {"received": 0, "duplicate": 0}
            # 设备卡上的「已生成 / 用时」也归零：池子清空 = 下一次派发的账。
            for peer in self.peers.values():
                peer.pop("generation", None)
            self.events.clear()
            self.note("任务池已清空")
        return jobs


__all__ = ["MasterHub"]
