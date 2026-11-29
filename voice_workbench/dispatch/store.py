"""派活账本的落盘：一个文件管住连接、schema 与读写。

为什么单独一层：`hub` 要回答的是「谁该干哪一段」，不是「这一行在 SQL 里怎么存」。
把连接参数、建表、迁移、损坏兜底都收在这里，`hub` 只调 `save_task` / `load_tasks`
这几个方法——以后要换存储（比如多主时换 Postgres），只需要重写这一个文件。

为什么用「一列 payload」而不是给每个字段建列：任务的形状这两周改了三次
（`job`/`idx` → `epoch` → `received`），每改一次都得迁移列，迁移写错还会静默丢字段。
一列 JSON 不丢字段、不需要迁移；代价是不能用 SQL 按字段查——但派活的查询永远是
「按状态挑一条」，那一个 `state` 列加索引就够了。

为什么不做成通用 ORM：这里只有三张表、两种查询。多一层抽象换不来任何东西，
却会让「重启之后为什么这条任务回来了/没回来」变成一个要追三层的问题。

## 与 `voice_workbench/store.py` 的区别

那一个是**作品库**（`tasks.sqlite3`：作品、片段、缓存），是用户的数据，要备份；
这一个只是**派活账本**（`dispatch.sqlite3`：谁在算哪一段），删掉只会丢调度进度，
不会丢任何音频。两者刻意分开：账本要能被随意清空、重建、调 `keep_days` 清理，
而作品库不能。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = 2
DB_NAME = "dispatch.sqlite3"
# 任务被删掉之前留多久（天）。派活账本只用于「重启接着派」与「出了事回看」，
# 留一周足够；再长就只是让文件慢慢变大。
KEEP_DAYS = 7.0

# 老版本写下的 payload 缺这些键。读的时候补齐，而不是让 hub 到处写 `.get(...)`。
DEFAULTS = {
    "job": "", "overrides": None, "fingerprint": "", "take": 0,
    "state": "queued", "slave": "", "slave_name": "",
    "attempts": 0, "lease_until": 0.0, "done": 0, "progress": 0, "total": 0, "error": "",
    "epoch": 0, "received": {}, "started_at": 0.0, "deadline": 0.0,
    "run_state": "", "partial": False, "orphaned_at": 0.0,
    "peers_tried": [], "failure_by": {}, "adopted_count": 0, "skipped_count": 0,
    "priority": 0, "slot": "",
    "created": 0.0, "updated": 0.0,
}


def settings(raw=None) -> dict:
    """读 `dispatch.database` 段；缺省、越界、类型错都在这里收口。"""
    value = raw if isinstance(raw, dict) else {}
    enabled = value.get("enabled", True)
    path = str(value.get("path") or "")
    try:
        keep = float(value.get("keep_days", KEEP_DAYS))
    except (TypeError, ValueError):
        keep = KEEP_DAYS
    return {"enabled": enabled is not False, "path": path,
            "keep_days": keep if keep >= 0 else KEEP_DAYS}


class DispatchStore:
    """一个 SQLite 文件 + 一把锁。方法都短，事务都在方法内闭合。

    `enabled=False` 时所有方法退化成空操作，hub 就回到原来的纯内存行为——
    这是排障开关：怀疑账本本身有问题时，先关掉它看现象还在不在。
    """

    def __init__(self, root, config=None, clock=time.time):
        self.root = Path(root)
        self.clock = clock
        self.settings = settings(config)
        self.enabled = bool(self.settings["enabled"])
        target = self.settings["path"]
        self.path = Path(target) if target else (self.root / DB_NAME)
        self.error = ""
        self.quarantined = ""
        self.lock = threading.RLock()
        self.db: sqlite3.Connection | None = None
        if self.enabled:
            self._open()

    # -- 连接与 schema -----------------------------------------------------
    def _open(self, retries: int = 0):
        try:
            if str(self.path) != ":memory:":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            # isolation_level=None：自己管 BEGIN/COMMIT。写一律 BEGIN IMMEDIATE，
            # 「读出再改」才不会和另一个进程撞在一起（默认的延迟事务挡不住这个）。
            self.db = sqlite3.connect(str(self.path), timeout=5.0, check_same_thread=False,
                                     isolation_level=None)
            self.db.row_factory = sqlite3.Row
            # WAL：主端随时可能在写，界面随时可能在读。NORMAL 已经足够——
            # 丢一条派活记录最多重算一段，不值得为它付 FULL 的 fsync。
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute("PRAGMA busy_timeout=5000")
            self._create()
        except sqlite3.DatabaseError as exc:
            self._quarantine(exc, retries)

    def _create(self):
        with self.lock, self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS meta(
                key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS tasks(
                id TEXT PRIMARY KEY, state TEXT NOT NULL, job TEXT NOT NULL DEFAULT '',
                updated REAL NOT NULL, payload TEXT NOT NULL,
                rev INTEGER NOT NULL DEFAULT 0)""")
            self.db.execute("CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state, updated)")
            # 0.17 建的表没有 rev。按列名判断而不是按版本号：迁移只该做一次，
            # 做过之后再开也不该再执行一遍。
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(tasks)")}
            if "rev" not in columns:
                self.db.execute("ALTER TABLE tasks ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
            self.db.execute("CREATE INDEX IF NOT EXISTS tasks_rev ON tasks(rev)")
            self.db.execute("""CREATE TABLE IF NOT EXISTS peers(
                id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
                token TEXT NOT NULL DEFAULT '', protocol INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT '', extra TEXT NOT NULL DEFAULT '{}',
                updated REAL NOT NULL)""")
            self.db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema', ?)",
                            (str(SCHEMA),))

    def _quarantine(self, exc, retries: int = 0):
        """库打不开就把文件挪走重来，而不是让整个派活功能起不来。

        派活账本里没有用户数据；「坏掉的账本」比「没有账本」更麻烦——
        前者会让主端每次启动都失败，后者最多是多算一遍。
        只重试一次：第二次还失败说明不是文件坏了（磁盘满、没权限），
        继续改名只会把目录写满。
        """
        self.error = f"{exc.__class__.__name__}: {exc}"
        try:
            if self.db is not None:
                self.db.close()
        except sqlite3.Error:
            pass
        self.db = None
        if retries >= 1:
            self.enabled = False
            self.error = f"{self.error}；重试一次仍打不开，本次只在内存里记"
            return
        try:
            if str(self.path) != ":memory:" and self.path.exists():
                target = self.path.with_name(f"{self.path.name}.corrupt-{int(time.time())}")
                self.path.replace(target)
                self.quarantined = str(target)
                self._open(retries + 1)
        except OSError as move_error:
            self.enabled = False
            self.error = f"{self.error}；{move_error}"

    def close(self):
        with self.lock:
            if self.db is not None:
                try:
                    self.db.close()
                except sqlite3.Error:
                    pass
                self.db = None

    # -- 任务 --------------------------------------------------------------
    def save_task(self, task, expect_rev=None):
        """写一条，返回它在账本里的修订号；没写成返回 0。

        修订号是全局递增的：别的进程拿「比我上次看到的修订号更大」来对账，
        一次查询就能把自己不在场时发生的改动全部找回来。

        `expect_rev` 给跨进程写用：账本里的当前修订号不是预期的那个，说明
        另一进程已经改过这一行，本次写放弃而不是把对方的新租约/epoch 盖掉。
        """
        if self.db is None or not isinstance(task, dict) or not task.get("id"):
            return 0
        payload = json.dumps(task, ensure_ascii=False, default=str)
        # 别写成 `task.get("updated") or clock()`：0.0 是合法时间戳（测试里用它造
        # 「很旧的任务」），一律按 falsy 处理会让它变成「刚刚更新」。
        stamp = task.get("updated")
        updated = float(stamp) if stamp is not None else float(self.clock())
        with self.lock:
            if self.db is None:          # 别的线程刚把它隔离掉
                return 0
            try:
                self.db.execute("BEGIN IMMEDIATE")
                if expect_rev is not None:
                    row = self.db.execute("SELECT rev FROM tasks WHERE id=?",
                                          (str(task["id"]),)).fetchone()
                    if row is not None and int(row[0]) != int(expect_rev):
                        self.db.execute("ROLLBACK")
                        return 0
                rev = self._write(task, payload, updated)
                self.db.execute("COMMIT")
                return rev
            except sqlite3.Error as exc:
                self._rollback()
                self.error = f"{exc.__class__.__name__}: {exc}"
                return 0

    def _write(self, task, payload, updated):
        """调用方已在 IMMEDIATE 事务里。返回这一行新的修订号。"""
        rev = int(self.db.execute("SELECT IFNULL(MAX(rev), 0) + 1 FROM tasks").fetchone()[0])
        self.db.execute(
            "INSERT INTO tasks(id, state, job, updated, payload, rev) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET state=excluded.state, job=excluded.job, "
            "updated=excluded.updated, payload=excluded.payload, rev=excluded.rev",
            (str(task["id"]), str(task.get("state") or ""),
             str(task.get("job") or ""), updated, payload, rev))
        return rev

    def _rollback(self):
        try:
            self.db.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def save_tasks(self, tasks):
        """一次入池几十条时用批量版：一个事务写完，而不是几十个事务。"""
        pending = [task for task in (tasks or [])
                   if isinstance(task, dict) and task.get("id")]
        if not pending or self.db is None:
            return []
        revisions = []
        with self.lock:
            if self.db is None:
                return []
            try:
                self.db.execute("BEGIN IMMEDIATE")
                for task in pending:
                    payload = json.dumps(task, ensure_ascii=False, default=str)
                    stamp = task.get("updated")
                    updated = float(stamp) if stamp is not None else float(self.clock())
                    revisions.append(self._write(task, payload, updated))
                self.db.execute("COMMIT")
                return revisions
            except sqlite3.Error as exc:
                self._rollback()
                self.error = f"{exc.__class__.__name__}: {exc}"
                return []

    def load_tasks(self):
        if self.db is None:
            return []
        with self.lock:
            try:
                rows = self.db.execute("SELECT payload FROM tasks ORDER BY rowid").fetchall()
            except sqlite3.Error as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"
                return []
        tasks = []
        for row in rows:
            task = _decode(row["payload"])
            if task is not None:
                tasks.append(task)
        return tasks

    # -- 多进程：账本就是队列 ------------------------------------------------
    # 下面三个方法让「多个进程共用一个数据目录」不需要选出一个主：
    # 领活是一次原子更新，谁做完谁写，写完再回来领下一条。
    def current_rev(self):
        """账本此刻的最大修订号。启动时把对账水位抬到这里：之前的事不用重放。"""
        if self.db is None:
            return 0
        with self.lock:
            try:
                return int(self.db.execute("SELECT IFNULL(MAX(rev), 0) FROM tasks").fetchone()[0])
            except sqlite3.Error as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"
                return 0

    def get(self, ident):
        """读一条此刻的账本状态。别的进程改过的话，这里就是它的最新值。"""
        if self.db is None:
            return None
        with self.lock:
            try:
                row = self.db.execute("SELECT payload FROM tasks WHERE id=?",
                                      (str(ident),)).fetchone()
            except sqlite3.Error as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"
                return None
        return _decode(row["payload"]) if row else None

    def changed_since(self, rev):
        """修订号比 `rev` 大的全部任务。

        返回 `([(任务, 修订号), ...], 见到的最大修订号)`。带上每条的修订号，
        调用方才能认出「这条是我自己刚写的」并跳过——否则它会用账本里较旧的
        租约盖掉内存里刚续的那一个。单进程时这个列表永远是空的。
        """
        if self.db is None:
            return [], int(rev or 0)
        with self.lock:
            try:
                rows = self.db.execute(
                    "SELECT payload, rev FROM tasks WHERE rev > ? ORDER BY rev",
                    (int(rev or 0),)).fetchall()
            except sqlite3.Error as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"
                return [], int(rev or 0)
        changed, newest = [], int(rev or 0)
        for row in rows:
            task = _decode(row["payload"])
            if task is not None:
                changed.append((task, int(row["rev"] or 0)))
            newest = max(newest, int(row["rev"] or 0))
        return changed, newest

    def claim(self, ident, assign):
        """把一条排队中的任务原子地交给调用方；返回 (任务, 修订号)，抢不到回 None。

        `assign(task)` 就地修改（写上从机、epoch、次数）。整个「读—改—写」在
        一个 IMMEDIATE 事务里：两个进程同时想领同一条时，后到的那个会等前者
        提交，然后读到「已经不是排队中」，拿到 None 去看下一条。
        这就是「一个进程做完再回来领」唯一需要数据库保证的事。
        """
        ident = str(ident)
        if self.db is None:
            return None
        with self.lock:
            if self.db is None:
                return None
            try:
                self.db.execute("BEGIN IMMEDIATE")
                row = self.db.execute("SELECT payload FROM tasks WHERE id=?", (ident,)).fetchone()
                task = _decode(row["payload"]) if row else None
                if task is None or task.get("state") != "queued":
                    self.db.execute("ROLLBACK")
                    return None
                assign(task)
                stamp = task.get("updated")
                updated = float(stamp) if stamp is not None else float(self.clock())
                written = self._write(task, json.dumps(task, ensure_ascii=False, default=str), updated)
                self.db.execute("COMMIT")
                return task, written
            except sqlite3.Error as exc:
                self._rollback()
                self.error = f"{exc.__class__.__name__}: {exc}"
                return None

    def expire_task(self, ident, now, mutate):
        """条件回收：只有账本里仍然「在跑且确实过期」才允许写入。

        返回 `(任务, 修订号)`；不再是 running、或租约/截止时间又被别人续过，
        返回 None。这是跨进程下 `_expire` 不再覆盖新租约的唯一办法。
        """
        ident = str(ident)
        if self.db is None:
            return None
        with self.lock:
            if self.db is None:
                return None
            try:
                self.db.execute("BEGIN IMMEDIATE")
                row = self.db.execute("SELECT payload FROM tasks WHERE id=?", (ident,)).fetchone()
                task = _decode(row["payload"]) if row else None
                if task is None or task.get("state") != "running":
                    self.db.execute("ROLLBACK")
                    return None
                lease = float(task.get("lease_until") or 0)
                deadline = float(task.get("deadline") or 0)
                due = (lease and lease < now) or (deadline and deadline < now)
                if not due:
                    self.db.execute("ROLLBACK")
                    return None
                mutate(task)
                stamp = task.get("updated")
                updated = float(stamp) if stamp is not None else float(self.clock())
                written = self._write(task, json.dumps(task, ensure_ascii=False, default=str), updated)
                self.db.execute("COMMIT")
                return task, written
            except sqlite3.Error as exc:
                self._rollback()
                self.error = f"{exc.__class__.__name__}: {exc}"
                return None

    def delete_task(self, ident):
        if self.db is None:
            return
        with self.lock:
            try:
                with self.db:
                    self.db.execute("DELETE FROM tasks WHERE id=?", (str(ident),))
            except sqlite3.Error as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"

    def prune(self):
        """删掉早就结束、又过了保留期的任务。返回删掉几条，便于诊断里报出来。"""
        if self.db is None:
            return 0
        cutoff = self.clock() - float(self.settings["keep_days"]) * 86400.0
        with self.lock:
            try:
                with self.db:
                    cursor = self.db.execute(
                        "DELETE FROM tasks WHERE state IN ('done','failed','cancelled') "
                        "AND updated < ?", (cutoff,))
                    return int(cursor.rowcount or 0)
            except sqlite3.Error as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"
                return 0

    # -- 从机 --------------------------------------------------------------
    def save_peer(self, peer):
        """只存登记过的从机（有 token 的）。

        没 token 的是「只看不接活」的旧版从机，重启后自然会重新出现；
        把它们也写进去，只会让设备表越用越长。
        """
        if self.db is None or not isinstance(peer, dict) or not peer.get("id"):
            return
        token = str(peer.get("token_sha256") or "")
        if not token:
            return
        extra = {key: value for key, value in peer.items()
                 if key not in ("id", "name", "token_sha256", "protocol", "seen", "online")}
        with self.lock:
            if self.db is None:
                return
            try:
                with self.db:
                    self.db.execute(
                        "INSERT INTO peers(id, name, token, protocol, state, extra, updated) "
                        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                        "name=excluded.name, token=excluded.token, protocol=excluded.protocol, "
                        "state=excluded.state, extra=excluded.extra, updated=excluded.updated",
                        (str(peer["id"]), str(peer.get("name") or ""), token,
                         int(peer.get("protocol") or 0), str(peer.get("state") or ""),
                         json.dumps(extra, ensure_ascii=False, default=str),
                         float(peer.get("seen") or self.clock())))
            except sqlite3.Error as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"

    def load_peers(self):
        if self.db is None:
            return []
        with self.lock:
            try:
                rows = self.db.execute(
                    "SELECT id, name, token, protocol, state, extra FROM peers").fetchall()
            except sqlite3.Error as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"
                return []
        peers = []
        for row in rows:
            try:
                extra = json.loads(row["extra"] or "{}")
            except (ValueError, TypeError):
                extra = {}
            peer = {"id": row["id"], "name": row["name"] or row["id"],
                    "token_sha256": row["token"], "protocol": int(row["protocol"] or 0),
                    "state": row["state"] or "", "seen": 0.0, "online": False}
            if isinstance(extra, dict):
                peer.update({key: value for key, value in extra.items() if key not in peer})
            peers.append(peer)
        return peers

    def forget_peer(self, ident):
        if self.db is None:
            return
        with self.lock:
            try:
                with self.db:
                    self.db.execute("DELETE FROM peers WHERE id=?", (str(ident),))
            except sqlite3.Error as exc:
                self.error = f"{exc.__class__.__name__}: {exc}"

    # -- 诊断 --------------------------------------------------------------
    def status(self):
        return {"enabled": self.enabled, "path": "" if not self.enabled else str(self.path),
                "schema": SCHEMA, "keep_days": self.settings["keep_days"],
                "error": self.error, "quarantined": self.quarantined}


def _decode(payload):
    """账本里的一行 → 任务；坏行回 None（宁可少一条，不要让一行坏数据拖垮整个池子）。"""
    try:
        value = json.loads(payload)
    except (ValueError, TypeError):
        return None
    return _normalize(value) if isinstance(value, dict) and value.get("id") else None


def _normalize(task: dict) -> dict:
    """补齐老版本缺的键，并纠正几处会让 hub 当场抛错的值。"""
    value = dict(DEFAULTS)
    value.update(task)
    if not isinstance(value.get("received"), dict):
        value["received"] = {}
    if not isinstance(value.get("items"), list):
        value["items"] = []
    cleaned = []
    for item in value["items"]:
        if not isinstance(item, dict):
            continue
        cleaned.append({"id": str(item.get("id") or ""),
                        "idx": int(item.get("idx") or 0),
                        "text": str(item.get("text") or ""),
                        "spec": str(item.get("spec") or "")})
    value["items"] = cleaned
    value["total"] = int(value.get("total") or len(cleaned))
    value["attempts"] = int(value.get("attempts") or 0)
    value["epoch"] = int(value.get("epoch") or 0)
    value["done"] = int(value.get("done") or 0)
    value["progress"] = int(value.get("progress") or 0)
    value["take"] = int(value.get("take") or 0)
    value["priority"] = int(value.get("priority") or 0)
    value["adopted_count"] = int(value.get("adopted_count") or 0)
    value["skipped_count"] = int(value.get("skipped_count") or 0)
    if not isinstance(value.get("peers_tried"), list):
        value["peers_tried"] = []
    if not isinstance(value.get("failure_by"), dict):
        value["failure_by"] = {}
    return value


__all__ = ["DispatchStore", "SCHEMA", "DB_NAME", "KEEP_DAYS", "settings"]
