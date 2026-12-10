from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from .naming import UNNAMED, work_title, work_type, display_title
from .services.dialogue import role_names

WORKFLOW_TITLES = ("双语工作流配音", "工作流兼容请求")
WORKFLOW_AUDIO_TTL = 3600


class Store:
    @staticmethod
    def read_recent(root: Path, limit=100):
        """Read saved works before the service boots, without migration or writes."""
        path = Path(root).resolve() / "tasks.sqlite3"
        if not path.is_file():
            return []
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.2) as db:
            db.row_factory = sqlite3.Row
            columns = {r[1] for r in db.execute("PRAGMA table_info(jobs)")}
            segment_columns = {r[1] for r in db.execute("PRAGMA table_info(segments)")}
            segment_filter = " AND s.audio_deleted=0" if "audio_deleted" in segment_columns else ""
            filters = ["j.deleted=0"] if "deleted" in columns else []
            if "record_only" in columns:
                filters.append("j.record_only=0")
            else:
                # Hide old adapter records even before the service performs its migration.
                filters.append("j.title NOT IN ('双语工作流配音','工作流兼容请求')")
                if "workflow_key" in columns:
                    filters.append("j.workflow_key IS NULL")
            # Dispatch/local-worker jobs are execution records, not works. The
            # filter must sit in SQL, before LIMIT: otherwise a long dispatch run
            # fills the 100-row window and pushes real works out of the sidebar.
            if "dispatch_hidden" in columns:
                filters.append("j.dispatch_hidden=0")
            visible = "WHERE " + " AND ".join(filters)
            rows = db.execute(f"""SELECT j.*,count(s.idx) AS total,
                COALESCE(SUM(CASE WHEN s.status='done' THEN 1 ELSE 0 END),0) AS completed,
                COALESCE(SUM(CASE WHEN s.status='failed' THEN 1 ELSE 0 END),0) AS failed
                FROM jobs j LEFT JOIN segments s ON s.job_id=j.id {segment_filter} {visible} GROUP BY j.id
                ORDER BY j.created DESC LIMIT ?""", (limit,))
            jobs = [dict(row) for row in rows]
            for job in jobs:
                job["voice"] = json.loads(job["voice"])
                job["script_mentions"] = json.loads(job.get("script_mentions") or "[]")
                job["editor_state"] = json.loads(job.get("editor_state") or "null")
                job["work_type"], job["display_title"] = work_type(job), display_title(job)
            return jobs

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._reference_paths_cache = set()
        self._reference_paths_ready = False
        self._reference_version = 0
        path = self.root / "tasks.sqlite3"
        if path.is_file():
            with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as existing:
                columns = {r[1] for r in existing.execute("PRAGMA table_info(jobs)")}
                segment_columns = {r[1] for r in existing.execute("PRAGMA table_info(segments)")}
            if columns and ("script_mentions" not in columns or "editor_state" not in columns or "content_type" not in segment_columns):
                from .data_paths import snapshot_database
                prefix = ("before-voice-mentions-" if "script_mentions" not in columns else
                          "before-dialogue-editor-" if "editor_state" not in columns else "before-dialogue-scope-")
                backup = self.root / "backups" / (prefix + str(time.time_ns()) + ".sqlite3")
                backup.parent.mkdir(parents=True, exist_ok=True)
                snapshot_database(path.resolve(), backup)
        self.db = sqlite3.connect(self.root / "tasks.sqlite3", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        migrate_types = "content_type" not in {r[1] for r in self.db.execute("PRAGMA table_info(segments)")}
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, title TEXT, voice TEXT, fingerprint TEXT,
            status TEXT, created REAL, updated REAL);
          CREATE TABLE IF NOT EXISTS segments (
            job_id TEXT, idx INTEGER, text TEXT, timestamp TEXT, status TEXT,
            audio TEXT, error TEXT, attempts INTEGER DEFAULT 0, cached INTEGER DEFAULT 0,
            PRIMARY KEY(job_id, idx));
          CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, path TEXT, checksum TEXT);
        """)
        for table, fields in {
            "jobs": {"deleted": "INTEGER NOT NULL DEFAULT 0", "script": "TEXT", "script_mentions": "TEXT", "editor_state": "TEXT", "auto_named": "INTEGER NOT NULL DEFAULT 0", "workflow_key": "TEXT", "workflow_closed": "INTEGER NOT NULL DEFAULT 0", "record_only": "INTEGER NOT NULL DEFAULT 0", "dispatch_hidden": "INTEGER NOT NULL DEFAULT 0", "request_id": "TEXT", "request_digest": "TEXT", "last_dispatched": "REAL"},
            "segments": {"voice": "TEXT", "fingerprint": "TEXT", "batch_title": "TEXT",
                         "created": "REAL", "generation": "INTEGER NOT NULL DEFAULT 1",
                         "provenance": "TEXT", "source_id": "TEXT", "source_revision": "TEXT", "force_generate": "INTEGER NOT NULL DEFAULT 0",
                         "content_type": "TEXT NOT NULL DEFAULT 'article'",
                         "duration": "REAL", "generation_seconds": "REAL", "audio_deleted": "INTEGER NOT NULL DEFAULT 0", "workflow": "INTEGER NOT NULL DEFAULT 0",
                         "audio_storage": "TEXT NOT NULL DEFAULT 'permanent'", "delivery_ack": "INTEGER NOT NULL DEFAULT 0",
                         "audio_expires": "REAL", "audio_released": "REAL", "audio_release_reason": "TEXT",
                         "inference_mode": "TEXT NOT NULL DEFAULT 'auto'", "inference": "TEXT",
                         "queue_paused": "INTEGER NOT NULL DEFAULT 0",
                         # 谁按下的暂停：dispatch=派活池占着、manual=用户按的、
                         # hidden=对外批量全局暂停、stale=派出去过但结果没回来、
                         # 等用户在任务池里选「在本机生成」还是「取消」。
                         # dispatch 可以被兜底接管；stale 只能由用户明确放行；
                         # 用户按下的暂停（manual）必须活过重启。
                         "pause_reason": "TEXT",
                         # 最近一次「用户在本地要过这一段」的时间：重试、恢复某一代、
                         # 清空池子归还、放行遗留段。启动核对靠它判断一段遗留的派活
                         # 是不是已经被用户接管过，接管过的不再按住。
                         "local_request": "REAL"},
        }.items():
            existing = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for name, declaration in fields.items():
                if name not in existing:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
        self.db.execute("""UPDATE jobs SET record_only=1 WHERE workflow_key IS NOT NULL
            OR title IN ('双语工作流配音','工作流兼容请求')""")
        # Freeze old segment snapshots before a later generation changes the work's voice.
        self.db.execute("""UPDATE segments SET
            voice=COALESCE(voice,(SELECT voice FROM jobs WHERE id=job_id)),
            fingerprint=COALESCE(fingerprint,(SELECT fingerprint FROM jobs WHERE id=job_id)),
            batch_title=COALESCE(batch_title,(SELECT title FROM jobs WHERE id=job_id)),
            created=COALESCE(created,(SELECT created FROM jobs WHERE id=job_id))""")
        self.db.commit()
        if migrate_types:
            with self.db:
                self.db.execute("UPDATE segments SET content_type='dialogue' WHERE source_id IS NOT NULL")
        self.db.executescript("""
            CREATE INDEX IF NOT EXISTS dialogue_audio_history ON segments(job_id,source_id,idx);
            CREATE VIEW IF NOT EXISTS article_audio_records AS SELECT * FROM segments WHERE content_type='article';
            CREATE VIEW IF NOT EXISTS dialogue_audio_records AS SELECT * FROM segments WHERE content_type='dialogue';
            CREATE INDEX IF NOT EXISTS workflow_jobs ON jobs(workflow_key);
            CREATE INDEX IF NOT EXISTS queued_segments ON segments(status,job_id,idx);
            CREATE INDEX IF NOT EXISTS generation_segments ON segments(job_id,generation);
            CREATE INDEX IF NOT EXISTS workflow_audio_expiry ON segments(audio_expires);
            -- 音频归属反查（谁还在引用这个 wav）以前每问一次扫一遍全表：93k 行
            -- 实测 0.7 秒，一轮过期清理要问几千次。这条索引把它变成一次索引查找。
            CREATE INDEX IF NOT EXISTS segments_audio ON segments(audio, audio_storage);
            -- 作品列表（/workflow/records）按 created 倒序取 200 条，以前是
            -- 94k 行全表 + 临时排序，实测 1.38 秒，开着工作流时每次刷新都按一次
            -- 库锁。有了这条索引，SQLite 从最新一条倒着走，命中 200 条就停：9.8 ms。
            CREATE INDEX IF NOT EXISTS workflow_segments_created ON segments(created);
            CREATE UNIQUE INDEX IF NOT EXISTS jobs_request_id ON jobs(request_id) WHERE request_id IS NOT NULL;
        """)

    def recover(self):
        with self.lock, self.db:
            self.db.execute("UPDATE segments SET status='queued' WHERE status='running'")
            self.db.execute("UPDATE jobs SET status='queued' WHERE status='running'")

    def create(self, title, voice, fingerprint, segments, script=None, provenance=None, workflow_key=None,
               record_only=False, delivery_ack=False, script_mentions=None, editor_state=None,
               dispatch_hidden=False, request_id=None, request_digest=None):
        """`dispatch_hidden`：派活/本机工人/自测的临时计算任务。

        它们是工作记录不是作品——列表一律不显示（派一批 100 段会把从机的
        「最近作品」刷满一屏），但生成、缓存、回填全部照旧。音频照旧进缓存：
        内容寻址，同一段文字重派时直接命中，不必重算。

        `request_id` 是外部调用方的幂等键：同一个键只建一个 batch，重试拿回
        原来的 job 句柄，不会因为网络超时重复烧 GPU。空值不参与唯一索引。
        """
        job_id = uuid.uuid4().hex
        now = time.time()
        automatic = int(title.strip() in UNNAMED)
        title = work_title(title, script, now, segments)
        with self.lock, self.db:
            self.db.execute("INSERT INTO jobs(id,title,voice,fingerprint,status,created,updated,script,script_mentions,editor_state,auto_named,workflow_key,record_only,dispatch_hidden,request_id,request_digest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (job_id, title, json.dumps(voice, ensure_ascii=False), fingerprint, "draft", now, now, script,
                             json.dumps(script_mentions or [], ensure_ascii=False), json.dumps(editor_state, ensure_ascii=False),
                             automatic, workflow_key, int(record_only or bool(workflow_key)), int(dispatch_hidden),
                             request_id or None, request_digest or None))
            if segments:
                self.append(job_id, title, voice, fingerprint, segments, script, provenance,
                            workflow=bool(workflow_key) or record_only, delivery_ack=delivery_ack, script_mentions=script_mentions,
                            editor_state=editor_state)
        return job_id

    def workflow_job(self, key):
        with self.lock:
            row = self.db.execute("SELECT id,deleted,workflow_closed FROM jobs WHERE workflow_key=? ORDER BY created DESC LIMIT 1", (key,)).fetchone()
            if row and row["deleted"]:
                raise ValueError("工作流任务已删除，请重新启动这一轮配音")
            if row and row["workflow_closed"]:
                raise ValueError("工作流任务已取消，请重新启动这一轮配音")
            return row["id"] if row else None

    def submission(self, job_id):
        with self.lock:
            title = self.db.execute("SELECT title FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
            generation = self.db.execute("SELECT MAX(generation) FROM segments WHERE job_id=?", (job_id,)).fetchone()[0]
            indices = [r[0] for r in self.db.execute("SELECT idx FROM segments WHERE job_id=? AND generation=? ORDER BY idx", (job_id, generation))]
            job = self.get(job_id)
            return {"job_id": job_id, "title": title, "display_title": job["display_title"], "generation": generation, "segment_indices": indices,
                    "status_url": f"/jobs/{job_id}?generation={generation}"}

    def append(self, job_id, title, voice, fingerprint, segments, script=None, provenance=None, workflow=False, delivery_ack=False, script_mentions=None, editor_state=None):
        now = time.time()
        snapshot = json.dumps(voice, ensure_ascii=False)
        with self.lock, self.db:
            self._remember_voice(voice)
            for segment in segments:
                prepared = segment.get("prepared_voice")
                self._remember_voice(prepared.voice if prepared else voice)
            editor_state = self.fixed_editor_state(job_id, editor_state)
            title, automatic = self.document_title(job_id, title, script, segments)
            record_only = self.db.execute("SELECT record_only FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
            last, generation = self.db.execute("SELECT COALESCE(MAX(idx),0),COALESCE(MAX(generation),0) FROM segments WHERE job_id=?", (job_id,)).fetchone()
            self.db.executemany("""INSERT INTO segments
                (job_id,idx,text,timestamp,status,voice,fingerprint,batch_title,created,generation,provenance,workflow,audio_storage,delivery_ack,source_id,source_revision,force_generate,content_type,inference_mode)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", [(job_id, last+i, s["text"], s.get("timestamp", ""),
                "queued", json.dumps(s["prepared_voice"].voice, ensure_ascii=False) if s.get("prepared_voice") else snapshot,
                s["prepared_voice"].fingerprint if s.get("prepared_voice") else fingerprint, title, now, generation+1,
                (json.dumps(s["prepared_voice"].provenance if s.get("prepared_voice") else provenance, ensure_ascii=False)
                 if s.get("prepared_voice") or provenance is not None else None), int(workflow),
                "temporary" if record_only else "permanent", int(delivery_ack and record_only),
                s.get("source_id"), s.get("source_revision"), int(s.get("force_generate", False)),
                "dialogue" if s.get("source_id") else "article", s.get("inference_mode", "auto")) for i, s in enumerate(segments, 1)])
            self.db.execute("UPDATE jobs SET title=?,voice=?,fingerprint=?,script=?,script_mentions=?,editor_state=?,updated=?,auto_named=? WHERE id=?",
                            (title, snapshot, fingerprint, script, json.dumps(script_mentions or [], ensure_ascii=False),
                             json.dumps(editor_state, ensure_ascii=False), now, automatic, job_id))
            self._refresh(job_id)

    def document_title(self, job_id, title, script, segments=()):
        row = self.db.execute("SELECT title,created,auto_named FROM jobs WHERE id=?", (job_id,)).fetchone()
        automatic = title.strip() in UNNAMED or (row["auto_named"] and title.strip() == row["title"])
        result = work_title("" if automatic else title, script, row["created"], segments)
        if automatic and result == "未命名配音" and row["auto_named"]:
            result = row["title"]
        return result, int(automatic)

    def save_document(self, job_id, title, script, script_mentions=None, editor_state=None):
        with self.lock, self.db:
            editor_state = self.fixed_editor_state(job_id, editor_state)
            title, automatic = self.document_title(job_id, title, script)
            self.db.execute("UPDATE jobs SET title=?,script=?,script_mentions=?,editor_state=?,updated=?,auto_named=? WHERE id=? AND deleted=0",
                            (title, script, json.dumps(script_mentions or [], ensure_ascii=False), json.dumps(editor_state, ensure_ascii=False),
                             time.time(), automatic, job_id))
        return title

    def fixed_editor_state(self, job_id, editor_state):
        """Preserve a work's creation type across saves and appended generations."""
        with self.lock:
            row = self.db.execute("SELECT editor_state FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                from .errors import VoiceError
                raise VoiceError("JOB_NOT_FOUND", "任务不存在", stage="文稿保存")
            existing = json.loads(row["editor_state"] or "null")
            if editor_state is None:
                return existing
            if work_type({"editor_state": editor_state}) != work_type({"editor_state": existing}):
                from .errors import VoiceError
                raise VoiceError("TASK_TYPE_LOCKED", "任务创建后不能切换文章或对话类型", "请返回创作入口，新建另一种类型的任务。", "任务类型")
            return editor_state

    def get(self, job_id, include_deleted=False, generation=None):
        with self.lock:
            row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or (row["deleted"] and not include_deleted):
                return None
            job = dict(row)
            job["voice"] = json.loads(job["voice"])
            job["script_mentions"] = json.loads(job.get("script_mentions") or "[]")
            job["editor_state"] = json.loads(job.get("editor_state") or "null")
            job["work_type"], job["display_title"] = work_type(job), display_title(job)
            items = [dict(s) for s in self.db.execute("SELECT * FROM segments WHERE job_id=? AND audio_deleted=0 AND (? IS NULL OR generation=?) ORDER BY idx", (job_id, generation, generation))]
            names = role_names(job["editor_state"])
            for item in items:
                item["error"] = json.loads(item["error"]) if item["error"] else None
                item["voice"] = json.loads(item["voice"]) if item["voice"] else job["voice"]
                item["fingerprint"] = item["fingerprint"] or job["fingerprint"]
                item["provenance"] = json.loads(item["provenance"]) if item["provenance"] else None
                item["inference"] = json.loads(item["inference"]) if item["inference"] else None
                if item.get("source_id") in names:
                    item["source_name"] = names[item["source_id"]]
            job["segments"] = items
            job["total"] = len(items)
            job["completed"] = sum(s["status"] == "done" for s in items)
            job["failed"] = sum(s["status"] == "failed" for s in items)
            if generation is not None and items:
                states = {s["status"] for s in items}
                job["status"] = next(s for s in ("running", "queued", "failed", "cancelled", "done") if s in states)
            return job

    def find_by_request_id(self, request_id):
        """按外部幂等键找回已提交的批次；没提交过返回 None。"""
        key = str(request_id or "").strip()
        if not key:
            return None
        with self.lock:
            row = self.db.execute("SELECT id FROM jobs WHERE request_id=? AND deleted=0",
                                  (key,)).fetchone()
        return self.get(row["id"]) if row else None

    def hidden_job_ids(self, active_only=True):
        """对外批量推理建的隐藏执行 job。"""
        sql = "SELECT id FROM jobs WHERE dispatch_hidden=1 AND deleted=0"
        if active_only:
            sql += " AND status IN ('queued','running')"
        with self.lock:
            return [row[0] for row in self.db.execute(sql)]

    def hidden_batches(self, limit=50, active_only=False):
        sql = "SELECT id FROM jobs WHERE dispatch_hidden=1 AND deleted=0"
        if active_only:
            sql += " AND status IN ('queued','running')"
        sql += " ORDER BY created DESC LIMIT ?"
        with self.lock:
            return [row[0] for row in self.db.execute(sql, (max(1, min(200, int(limit))),))]

    def purge_hidden(self, job_id):
        """彻底删掉一个对外批量 job 及其片段；音频缓存保留。

        隐藏 job 不显示在作品列表，但长期运行仍会积累行。外部调用方拿到结果
        后可以显式清理；缓存按内容寻址，后续重复文本仍能命中。
        """
        with self.lock, self.db:
            row = self.db.execute("SELECT dispatch_hidden FROM jobs WHERE id=?",
                                  (str(job_id),)).fetchone()
            if row is None or not row[0]:
                return False
            self.db.execute("DELETE FROM segments WHERE job_id=?", (str(job_id),))
            self.db.execute("DELETE FROM jobs WHERE id=? AND dispatch_hidden=1", (str(job_id),))
            return True

    def pause_hidden(self, paused, keep_paused=None, keep_jobs=None):
        """全局暂停/恢复对外批量任务，不动用户作品。

        `keep_paused` 是 `{job: [idx]}`：恢复时这些条目还在派活池里，本机
        继续按住它们，避免恢复瞬间本地和远端各算一遍。`keep_jobs` 是仍然
        被单独暂停的作品，全局恢复不能把它们一起放开。
        """
        with self.lock, self.db:
            cursor = self.db.execute(
                """UPDATE segments SET queue_paused=?, pause_reason=?
                   WHERE job_id IN (SELECT id FROM jobs WHERE dispatch_hidden=1 AND deleted=0
                                    AND status IN ('queued','running'))""",
                (1 if paused else 0, "hidden" if paused else None))
            changed = bool(cursor.rowcount)
            if not paused:
                jobs = sorted({str(job) for job in (keep_jobs or []) if job})
                for start in range(0, len(jobs), 900):
                    chunk = jobs[start:start + 900]
                    marks = ",".join("?" for _ in chunk)
                    self.db.execute(
                        f"""UPDATE segments SET queue_paused=1, pause_reason='hidden'
                            WHERE job_id IN ({marks})
                              AND job_id IN (SELECT id FROM jobs
                                             WHERE dispatch_hidden=1 AND deleted=0)""",
                        chunk)
                for job_id, idxs in (keep_paused or {}).items():
                    values = sorted({int(idx) for idx in (idxs or [])})
                    for start in range(0, len(values), 900):
                        chunk = values[start:start + 900]
                        marks = ",".join("?" for _ in chunk)
                        self.db.execute(
                            f"""UPDATE segments SET queue_paused=1, pause_reason='hidden'
                                WHERE job_id=? AND idx IN ({marks})
                                  AND job_id IN (SELECT id FROM jobs
                                                 WHERE dispatch_hidden=1 AND deleted=0)""",
                            [str(job_id), *chunk])
            return changed

    def queued_job_count(self, include_hidden=False):
        """队列里还有多少 job。UI 默认不算隐藏批量任务，免得数字虚高。"""
        sql = "SELECT COUNT(*) FROM jobs WHERE deleted=0 AND status IN ('queued','running')"
        if not include_hidden:
            sql += " AND dispatch_hidden=0"
        with self.lock:
            return self.db.execute(sql).fetchone()[0]

    def list(self, limit=100, include_workflow=False):
        with self.lock:
            jobs = [dict(row) for row in self.db.execute("""SELECT j.*,count(s.idx) AS total,
                COALESCE(SUM(CASE WHEN s.status='done' THEN 1 ELSE 0 END),0) AS completed,
                COALESCE(SUM(CASE WHEN s.status='failed' THEN 1 ELSE 0 END),0) AS failed
                FROM jobs j LEFT JOIN segments s ON s.job_id=j.id AND s.audio_deleted=0
                WHERE j.deleted=0 AND (j.record_only=0 OR ?) AND j.dispatch_hidden=0 GROUP BY j.id
                ORDER BY j.created DESC LIMIT ?""", (int(include_workflow), limit))]
            for job in jobs:
                job["voice"] = json.loads(job["voice"])
                job["script_mentions"] = json.loads(job.get("script_mentions") or "[]")
                job["editor_state"] = json.loads(job.get("editor_state") or "null")
                job["work_type"], job["display_title"] = work_type(job), display_title(job)
            return jobs

    def pending(self):
        """Anything still waiting for the queue, batched or native."""
        with self.lock, self.db:
            return self.db.execute("""SELECT 1 FROM segments s JOIN jobs j ON j.id=s.job_id
                WHERE s.status IN ('queued','running') AND s.queue_paused=0 AND j.deleted=0
                AND j.status IN ('queued','running') LIMIT 1""").fetchone() is not None

    def next(self, job_id=None, admitted=None):
        with self.lock, self.db:
            row = self.db.execute("""SELECT s.job_id,s.idx FROM segments s JOIN jobs j ON j.id=s.job_id
                WHERE s.status='queued' AND s.queue_paused=0 AND j.deleted=0 AND j.status IN ('queued','running')
                AND (? IS NULL OR s.job_id=?)
                ORDER BY COALESCE(j.last_dispatched,j.created), s.idx LIMIT 1""", (job_id, job_id)).fetchone()
            if row is None:
                return None
            job = dict(self.db.execute("SELECT * FROM jobs WHERE id=?", (row[0],)).fetchone())
            job["voice"] = json.loads(job["voice"])
            item = dict(self.db.execute("SELECT * FROM segments WHERE job_id=? AND idx=?", tuple(row)).fetchone())
            item["voice"] = json.loads(item["voice"]) if item["voice"] else job["voice"]
            item["fingerprint"] = item["fingerprint"] or job["fingerprint"]
            if admitted and not admitted(job, item):
                return None
            now = time.time()
            self.db.execute("UPDATE segments SET status='running',attempts=attempts+1,error=NULL,generation_seconds=NULL,inference=NULL WHERE job_id=? AND idx=?", tuple(row))
            self.db.execute("UPDATE jobs SET status='running',updated=? WHERE id=?", (now, row[0]))
            # Round-robin every work, not only hidden batches. A long visible
            # workflow job (150 segments) must not keep a freshly claimed
            # dispatch task queued for minutes.
            self.db.execute("UPDATE jobs SET last_dispatched=? WHERE id=?", (now, row[0]))
            job["status"] = item["status"] = "running"
            item["attempts"] += 1
            item["error"] = None
            item["generation_seconds"] = None
            item["provenance"] = json.loads(item["provenance"]) if item["provenance"] else None
            return job, item

    def claim_batch(self, job, first, compatible, limit, max_chars, minimum=2):
        """Atomically reserve compatible rows from this generation, with bounded lookahead.

        对外批量任务（`dispatch_hidden`）允许跨 job 合批：每个 API 请求仍是一
        个独立 job，但同一音色/参数的相邻请求可以装进同一次 GPU batch，避
        免 3 条、5 条的小请求各起一次模型。用户作品仍只在本 job 内合批。
        """
        with self.lock, self.db:
            selected, chars = [first], len(first["text"])
            if job.get("dispatch_hidden"):
                rows = self.db.execute("""SELECT s.*,j.voice AS job_voice,j.fingerprint AS job_fingerprint
                    FROM segments s JOIN jobs j ON j.id=s.job_id
                    WHERE s.status='queued' AND s.queue_paused=0 AND s.audio_deleted=0
                    AND s.generation=? AND j.dispatch_hidden=1 AND j.deleted=0
                    AND j.status IN ('queued','running')
                    ORDER BY COALESCE(j.last_dispatched,j.created),j.created,s.idx LIMIT 64""",
                    (first["generation"],)).fetchall()
                candidates = []
                for row in rows:
                    item = dict(row)
                    item["voice"] = (json.loads(item["voice"]) if item["voice"]
                                     else json.loads(item.pop("job_voice") or "{}"))
                    item["fingerprint"] = item["fingerprint"] or item.pop("job_fingerprint")
                    item.pop("job_voice", None)
                    item.pop("job_fingerprint", None)
                    if (item["fingerprint"] != first["fingerprint"]
                            or chars + len(item["text"]) > max_chars or not compatible(item)):
                        continue
                    item["provenance"] = json.loads(item["provenance"]) if item["provenance"] else None
                    candidates.append(item)
            else:
                rows = self.db.execute("""SELECT * FROM segments WHERE job_id=? AND generation=? AND status='queued' AND queue_paused=0
                    ORDER BY idx LIMIT 64""", (job["id"], first["generation"])).fetchall()
                candidates = []
                for row in rows:
                    item = dict(row)
                    item["voice"] = json.loads(item["voice"]) if item["voice"] else job["voice"]
                    item["fingerprint"] = item["fingerprint"] or job["fingerprint"]
                    if chars + len(item["text"]) > max_chars or not compatible(item):
                        continue
                    item["provenance"] = json.loads(item["provenance"]) if item["provenance"] else None
                    candidates.append(item)
            # Every row decodes until the longest one emits its end token -- the
            # SDK trims the surplus frames only afterwards -- so a batch mixing a
            # 20-character line with a 3-character one pays for the whole
            # difference. Gather lengths around the row that opened the batch
            # instead of taking the next seven in script order: on a 355-line job
            # that moved the idle share of the frame budget from 39.7% to 8.0%.
            anchor = len(first["text"])
            candidates.sort(key=lambda candidate: abs(len(candidate["text"]) - anchor))
            for item in candidates:
                if chars + len(item["text"]) > max_chars:
                    continue
                selected.append(item)
                chars += len(item["text"])
                if len(selected) >= limit:
                    break
            if len(selected) < minimum:
                return []
            for item in selected[1:]:
                self.db.execute("""UPDATE segments SET status='running',attempts=attempts+1,error=NULL,
                    generation_seconds=NULL,inference=NULL WHERE job_id=? AND idx=? AND status='queued'""",
                    (item.get("job_id") or job["id"], item["idx"]))
                item.update(status="running", attempts=item["attempts"]+1, error=None)
            now = time.time()
            for job_id in {item.get("job_id") or job["id"] for item in selected}:
                self.db.execute("UPDATE jobs SET last_dispatched=? WHERE id=? AND dispatch_hidden=1",
                                (now, job_id))
                self.db.execute("UPDATE jobs SET status='running',updated=? WHERE id=? AND status='queued'",
                                (now, job_id))
            return selected

    def finish(self, job_id, index, *, audio="", error=None, cached=False, duration=None, generation_seconds=None, inference=None):
        with self.lock, self.db:
            self.db.execute("""UPDATE segments SET status=?,audio=?,error=?,cached=?,duration=?,generation_seconds=?,inference=?
                WHERE job_id=? AND idx=? AND status='running'""",
                ("failed" if error else "done", audio, json.dumps(error, ensure_ascii=False) if error else None,
                 int(cached), duration, generation_seconds, json.dumps(inference) if inference else None, job_id, index))
            self._refresh(job_id)

    def adopt(self, job_id, index, *, audio="", duration=None, generation_seconds=None, inference=None):
        """把别处算好的音频登记成这一段的结果（主仆模式的回填）。

        和 finish() 只差准入条件：finish 认的是自己刚标成 running 的行，这里认
        queued / failed——远程回填时那段可能从没在本机跑过，也可能本地试过
        一次失败了。running 与 cancelled 一律不认：前者是本机正在生成，后者
        是用户已经取消，远程迟到的结果不该把作品重新拉回「完成」。
        """
        with self.lock, self.db:
            cursor = self.db.execute("""UPDATE segments SET status='done',audio=?,error=NULL,cached=0,
                queue_paused=0,pause_reason=NULL,
                duration=COALESCE(?,duration),generation_seconds=COALESCE(?,generation_seconds),
                inference=COALESCE(?,inference)
                WHERE job_id=? AND idx=? AND status IN ('queued','failed')""",
                (audio, duration, generation_seconds,
                 json.dumps(inference) if inference else None, job_id, index))
            self._refresh(job_id)
            return bool(cursor.rowcount)

    def unadopt(self, job_id, index, audio, reason=""):
        """把刚登记成 done 的一段退回 queued：文件没落地成功时的回滚。

        只在「这一行的音频仍是本次登记的那个名字」时回滚，避免把别人刚写好的
        结果又推回排队。回填顺序是「先认领这一行、再把文件放到目标位置」，
        移动失败时用它把账本恢复成可再算的状态，而不是留一条指向空文件的行。
        """
        with self.lock, self.db:
            cursor = self.db.execute(
                """UPDATE segments SET status='queued',audio=NULL,error=?,duration=NULL
                   WHERE job_id=? AND idx=? AND status='done' AND audio=?""",
                (str(reason or "音频落地失败，已放回队列"), job_id, index, str(audio)))
            self._refresh(job_id)
            return bool(cursor.rowcount)

    def _refresh(self, job_id):
        states = {r[0] for r in self.db.execute("SELECT status FROM segments WHERE job_id=? AND audio_deleted=0 GROUP BY status", (job_id,))}
        state = "draft" if not states else "running" if "running" in states else "queued" if "queued" in states else "failed" if "failed" in states else "cancelled" if "cancelled" in states else "done"
        self.db.execute("UPDATE jobs SET status=?,updated=? WHERE id=?", (state, time.time(), job_id))
        # A large batch can take hours. Start the download grace period only when
        # its own generation is terminal, rather than when the first clip finishes.
        self.db.execute("""UPDATE segments SET audio_expires=? WHERE job_id=?
            AND audio_storage='temporary' AND audio IS NOT NULL AND audio!='' AND audio_expires IS NULL
            AND generation NOT IN (SELECT generation FROM segments WHERE job_id=? AND status IN ('queued','running'))""",
            (time.time() + WORKFLOW_AUDIO_TTL, job_id, job_id))

    def requeue(self, job_id, index):
        with self.lock, self.db:
            self.db.execute("""UPDATE segments SET status='queued',error=NULL,local_request=?
                               WHERE job_id=? AND idx=? AND status='running'""",
                            (time.time(), job_id, index))
            self._refresh(job_id)

    def running_rows(self, pairs, generations=None):
        """预取批交给 GPU 之前的复查：返回这些行里仍然可以开算的部分。

        被取消（状态变了）、被暂停（queue_paused）、或者换了 Generation 的行都不
        算数。预取和真正开算之间隔着几秒，用户随时可能在这几秒里动手，所以宁可
        整批退回队列重领，也不让一段文本被算两遍或算在已经取消的作品上。
        """
        wanted = {(str(job), int(idx)) for job, idx in (pairs or ()) if str(job)}
        if not wanted:
            return set()
        allowed = {int(value or 0) for value in (generations or set())}
        found = set()
        with self.lock:
            jobs = sorted({job for job, _ in wanted})
            for start in range(0, len(jobs), 50):
                chunk = jobs[start:start + 50]
                marks = ",".join("?" * len(chunk))
                rows = self.db.execute(
                    f"""SELECT job_id, idx, generation FROM segments
                        WHERE status='running' AND queue_paused=0 AND job_id IN ({marks})""",
                    chunk).fetchall()
                for row in rows:
                    key = (str(row["job_id"]), int(row["idx"]))
                    if key in wanted and (not allowed or int(row["generation"] or 0) in allowed):
                        found.add(key)
        return found

    def pause_generation(self, job_id, generation, paused, keep_paused=None, reason="manual"):
        """暂停/恢复一整代。

        `resume` 时如果 `keep_paused` 非空，这些 idx 仍保持暂停：它们还在派活
        池里，本地队列一放开就会和远端重复计算。整个更新在同一个事务里完成，
        本地取活看到的要么是「全暂停」，要么是「只放开没派出去的那些」。

        `reason` 记下这一次暂停是谁按的：用户按的（manual）不能被池子清空时
        的自动放开收走，否则「我明明暂停了，它自己又跑起来」。
        """
        with self.lock, self.db:
            if paused:
                cursor = self.db.execute(
                    """UPDATE segments SET queue_paused=1, pause_reason=? WHERE job_id=? AND generation=?""",
                    (str(reason or "manual"), job_id, generation))
                return bool(cursor.rowcount)
            cursor = self.db.execute(
                """UPDATE segments SET queue_paused=0, pause_reason=NULL, local_request=?
                   WHERE job_id=? AND generation=?""",
                (time.time(), job_id, generation))
            changed = bool(cursor.rowcount)
            idxs = sorted({int(idx) for idx in (keep_paused or [])})
            for start in range(0, len(idxs), 900):
                chunk = idxs[start:start + 900]
                marks = ",".join("?" for _ in chunk)
                self.db.execute(
                    f"""UPDATE segments SET queue_paused=1, pause_reason='dispatch'
                        WHERE job_id=? AND generation=? AND idx IN ({marks})""",
                    [job_id, generation, *chunk])
            return changed

    def pause_segments(self, job_id, idxs, paused, reason="dispatch"):
        """只暂停指定片段（自动派发用）：本地队列按 queue_paused=0 取活，会跳过它们。

        为什么不复用 pause_generation：那个按整个 generation 暂停，会把留在本地的
        段（从机缺音色、多音色对白）一起停掉。这里精确到 idx，本地照常算自己那份。

        放开时同时清掉 `pause_reason`：只有派活占着的暂停能被这样放开，用户
        按下的暂停走 `pause_generation`，不在这里的范围里。
        """
        idxs = [int(idx) for idx in (idxs or [])]
        if not idxs:
            return 0
        with self.lock, self.db:
            # 归还本地（paused=False）就是一次本地请求：`COALESCE` 让「暂停」
            # 这一路不覆盖已有的时间戳。
            cursor = self.db.executemany(
                """UPDATE segments SET queue_paused=?, pause_reason=?,
                          local_request=COALESCE(?, local_request)
                   WHERE job_id=? AND idx=? AND status='queued'""",
                [(int(paused), (str(reason or "dispatch") if paused else None),
                  (None if paused else time.time()), job_id, idx) for idx in idxs])
            return cursor.rowcount

    def release_orphan_pauses(self, covered=None, jobs=None, hold=False, stranded=None):
        """把「池子里已经没人认领」的派活片段从死状态里救出来。

        **救出来**（不再是本地不取、池里不管的死状态）和**立刻在本机开算**是两件
        事，以前被写成了一件：0.19.14 启动兜底一次性把 5475 段解除暂停，等价于
        替用户下了 5475 条生成指令，程序自己烧了一下午显卡。

        - `hold=False`：原语义，解除暂停、本地队列接着算。「清空池子」这类用户
          显式动作走它。
        - `hold=True`：改写成 `pause_reason='stale'`（仍 `queue_paused=1`，本地不
          取），数量由界面/接口报出来，用户点「在本机生成」或「取消这些段」。
        - `stranded` 是 `{job: {idx: 撤销时间}}`（`hub.stranded_times()`）：账本
          证明「这一段派出去过、结果没回来」。hold 模式下用它兜住已经被上一版
          清掉暂停标记的遗留段——那些段现在正被本地当活干。用户在那之后又在
          本机要过（`local_request` 晚于撤销时间）的不按住，尊重用户的重试。

        `covered` 是活跃任务占着的 `{job_id: [idx]}`（不能动）；`jobs` 限定只处理
        这几个作品，不给就全库扫。用户自己按的暂停（`manual`）、对外批量的全局
        暂停（`hidden`）与已经标成 `stale` 的遗留段始终不在自动范围内——遗留段
        只有两个出口：用户点「在本机生成」（`release_stale`）或「取消这些段」
        （`cancel_stale`），或者用户恢复这一代生成（`pause_generation`）。
        """
        scope = {str(job) for job in (jobs or []) if job}
        keep = {str(job): {int(idx) for idx in (idx_list or [])}
                for job, idx_list in (covered or {}).items()}
        stranded_map = {str(job): {int(idx): float(ts or 0) for idx, ts in (mapping or {}).items()}
                        for job, mapping in (stranded or {}).items()}
        with self.lock, self.db:
            clause = ["status='queued'",
                      "(pause_reason IS NULL OR pause_reason='dispatch')"]
            params: list = []
            if scope:
                marks = ",".join("?" for _ in scope)
                clause.append(f"job_id IN ({marks})")
                params.extend(sorted(scope))
            rows = self.db.execute(
                "SELECT job_id, idx, queue_paused, pause_reason, local_request FROM segments WHERE "
                + " AND ".join(clause), params).fetchall()
            held, released = [], []
            for row in rows:
                job_id, idx = str(row["job_id"]), int(row["idx"])
                if idx in keep.get(job_id, ()):
                    continue                        # 池子里还有任务占着这一段
                if row["queue_paused"]:
                    (held if hold else released).append((job_id, idx))
                    continue
                if not hold:
                    continue                        # 旧语义只动「暂停着」的行
                revoked = stranded_map.get(job_id, {}).get(idx)
                if revoked is None:
                    continue                        # 没派活证据：这就是用户自己的排队
                stamp = row["local_request"]
                if stamp and float(stamp) > revoked:
                    continue                        # 用户后来在本机重试过
                held.append((job_id, idx))
            for job_id, idx in held:
                self.db.execute("""UPDATE segments SET queue_paused=1, pause_reason='stale'
                                   WHERE job_id=? AND idx=? AND status='queued'""", (job_id, idx))
            for job_id, idx in released:
                self.db.execute("""UPDATE segments SET queue_paused=0, pause_reason=NULL
                                   WHERE job_id=? AND idx=? AND status='queued'""", (job_id, idx))
            # 已经结束的段（done / cancelled）还挂着暂停标记是纯死状态：不会再被
            # 取活，却会和「还有多少段被按住」对不上账。顺手清掉。
            self.db.execute(
                """UPDATE segments SET queue_paused=0, pause_reason=NULL
                   WHERE queue_paused=1 AND status IN ('done','cancelled')""")
            return len(held) + len(released)

    def _stale_where(self, jobs):
        """遗留段的过滤条件；只算还没被删的作品。"""
        where = ["status='queued'", "pause_reason='stale'",
                 "job_id IN (SELECT id FROM jobs WHERE deleted=0)"]
        params: list = []
        scope = sorted({str(job) for job in (jobs or []) if job})
        if scope:
            where.insert(2, f"job_id IN ({','.join('?' for _ in scope)})")
            params.extend(scope)
        return " AND ".join(where), params

    def stale_summary(self, limit_jobs=8):
        """「派活遗留」段的总数与按作品分布，给任务池那一行与接口用。"""
        with self.lock:
            rows = self.db.execute(
                f"""SELECT job_id, COUNT(*) n FROM segments
                    WHERE {self._stale_where(None)[0]} GROUP BY job_id ORDER BY n DESC""").fetchall()
            wanted = {str(row["job_id"]) for row in rows[:max(0, int(limit_jobs))]}
            titles = {}
            if wanted:
                marks = ",".join("?" for _ in wanted)
                for row in self.db.execute(f"SELECT id, title FROM jobs WHERE id IN ({marks})",
                                           sorted(wanted)):
                    titles[row["id"]] = row["title"]
            return {"count": sum(int(row["n"]) for row in rows), "works": len(rows),
                    "jobs": [{"job_id": str(row["job_id"]), "count": int(row["n"]),
                              "title": titles.get(str(row["job_id"]), "")}
                             for row in rows[:max(0, int(limit_jobs))]]}

    def release_stale(self, jobs=None):
        """放行遗留段：改成「在本机生成」，并记下这是一次本地请求。"""
        where, params = self._stale_where(jobs)
        with self.lock, self.db:
            job_ids = [str(row["job_id"]) for row in self.db.execute(
                f"SELECT DISTINCT job_id FROM segments WHERE {where}", params)]
            count = self.db.execute(
                f"UPDATE segments SET queue_paused=0, pause_reason=NULL, local_request=? "
                f"WHERE {where}", (time.time(), *params)).rowcount
            for job_id in job_ids:
                self._refresh(job_id)
            return count

    def cancel_stale(self, jobs=None):
        """取消遗留段：这一段既不派从机也不算本机，作品状态跟着刷新。"""
        where, params = self._stale_where(jobs)
        with self.lock, self.db:
            job_ids = [str(row["job_id"]) for row in self.db.execute(
                f"SELECT DISTINCT job_id FROM segments WHERE {where}", params)]
            count = self.db.execute(
                f"UPDATE segments SET status='cancelled', queue_paused=0, pause_reason=NULL "
                f"WHERE {where}", params).rowcount
            for job_id in job_ids:
                self._refresh(job_id)
            return count

    def generation_progress(self, job_id, generation, pending=False):
        """Compact completion feed; never deserialize all voice/model snapshots.

        pending=True only returns rows the workflow still has to take: finished
        audio that was not released yet, plus failures/cancellations. This keeps
        long subtitle runs from re-sending every completed segment on each poll.
        """
        with self.lock:
            counts = self.db.execute("""SELECT s.status,COUNT(*) AS n,
                SUM(CASE WHEN s.queue_paused=1 AND s.status IN ('queued','running') THEN 1 ELSE 0 END) AS paused
                FROM segments s JOIN jobs j ON j.id=s.job_id
                WHERE s.job_id=? AND s.generation=? AND j.deleted=0 GROUP BY s.status""",
                (job_id, generation)).fetchall()
            if not counts:
                return None
            states = {r['status'] for r in counts}
            if pending:
                condition = ("(s.status='done' AND s.audio IS NOT NULL AND s.audio_deleted=0) "
                             "OR s.status IN ('failed','cancelled')")
            else:
                condition = "s.status IN ('done','failed','cancelled')"
            rows = self.db.execute(f"""SELECT s.idx,s.status,s.audio,s.error,s.audio_storage FROM segments s
                JOIN jobs j ON j.id=s.job_id
                WHERE s.job_id=? AND s.generation=? AND j.deleted=0 AND ({condition}) ORDER BY s.idx""",
                (job_id, generation)).fetchall()
            status = next(s for s in ('running','queued','failed','cancelled','done') if s in states)
            return {'job_id': job_id, 'generation': generation, 'status': status,
                    'total': sum(r['n'] for r in counts),
                    'paused': any(r['paused'] for r in counts),
                    'completed': sum(r['n'] for r in counts if r['status'] == 'done'),
                    'segments': [{'idx': r['idx'], 'status': r['status'], 'audio': r['audio'], 'audio_storage': r['audio_storage'],
                                  'error': json.loads(r['error']) if r['error'] else None}
                                 for r in rows]}

    def cancel(self, job_id, generation=None):
        with self.lock, self.db:
            self.db.execute("UPDATE segments SET status='cancelled',queue_paused=0 WHERE job_id=? AND status IN ('queued','running') AND (? IS NULL OR generation=?)", (job_id, generation, generation))
            if generation is None:
                self.db.execute("UPDATE jobs SET workflow_closed=1 WHERE id=? AND workflow_key IS NOT NULL", (job_id,))
            self._refresh(job_id)

    def retry(self, job_id):
        with self.lock, self.db:
            self.db.execute("UPDATE segments SET status='queued',queue_paused=0,error=NULL,generation_seconds=NULL WHERE job_id=? AND status IN ('failed','cancelled')", (job_id,))
            self._refresh(job_id)

    def delete(self, job_id):
        with self.lock, self.db:
            self.db.execute("UPDATE segments SET status='cancelled' WHERE job_id=? AND status IN ('queued','running')", (job_id,))
            self._refresh(job_id)
            self.db.execute("UPDATE jobs SET deleted=1 WHERE id=?", (job_id,))

    def restore(self, job_id):
        with self.lock, self.db:
            self.db.execute("UPDATE jobs SET deleted=0,updated=? WHERE id=?", (time.time(), job_id))

    def rename(self, job_id, title):
        with self.lock, self.db:
            self.db.execute("UPDATE jobs SET title=?,updated=?,auto_named=0 WHERE id=? AND deleted=0", (title, time.time(), job_id))

    def cache_get(self, key):
        with self.lock:
            row = self.db.execute("SELECT * FROM cache WHERE key=?", (key,)).fetchone()
            return dict(row) if row else None

    def cache_put(self, key, path, checksum):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)", (key, str(path), checksum))

    def generated_audio(self):
        with self.lock:
            rows = self.db.execute("""SELECT s.*,j.title AS work_title,j.deleted AS work_deleted,
                j.auto_named AS work_auto_named,j.editor_state AS work_editor_state
                FROM segments s JOIN jobs j ON j.id=s.job_id
                WHERE j.record_only=0 AND j.dispatch_hidden=0 AND s.audio_deleted=0
                AND s.status='done' AND s.audio IS NOT NULL AND s.audio!=''
                ORDER BY s.created DESC,s.job_id,s.idx DESC""")
            result = []
            documents = {}
            for row in rows:
                item = dict(row)
                item["id"] = f"{item['job_id']}:{item['idx']}"
                item["inference"] = json.loads(item["inference"]) if item["inference"] else None
                item["voice"] = json.loads(item["voice"] or "{}")
                item["provenance"] = json.loads(item["provenance"]) if item["provenance"] else None
                serialized = item.pop("work_editor_state")
                if item["job_id"] not in documents:
                    state = json.loads(serialized or "null")
                    documents[item["job_id"]] = state, role_names(state)
                state, names = documents[item["job_id"]]
                item["display_title"] = display_title({"title": item["work_title"], "auto_named": item.pop("work_auto_named"),
                    "editor_state": state})
                name = names.get(item.get("source_id"))
                if name:
                    item["source_name"] = name
                result.append(item)
            return result

    def erase_audio_records(self, ids):
        with self.lock, self.db:
            jobs = set()
            for identity in ids:
                job_id, index = identity.split(":")
                self.db.execute("UPDATE segments SET audio_deleted=1,audio=NULL WHERE job_id=? AND idx=? AND status='done'", (job_id, int(index)))
                jobs.add(job_id)
            for job_id in jobs:
                self._refresh(job_id)

    def forget_cache(self, filename):
        with self.lock, self.db:
            self.db.execute("DELETE FROM cache WHERE path=?", (str(self.root / "audio" / filename),))

    # 交付/查询临时音频只读这几列。`SELECT s.*` 会把每行的 voice/provenance/
    # inference 三个几 KB 的 JSON 一起搬出来——在本机 356 MB 的库里，光这一步
    # 就让「查一条」变成一次全表读。
    WORKFLOW_AUDIO_COLUMNS = ("s.job_id", "s.idx", "s.audio", "s.audio_storage",
                              "s.delivery_ack", "s.audio_expires")

    def workflow_audio_records(self, *, filename=None, job_id=None, generation=None, expired=False):
        """临时音频台账。WHERE 必须按实际传参拼，绝不能写成 `? IS NULL OR col=?`。

        每一段音频被交付时都会走这里两次（`lookup` 读、`delivered` 收尾），而它
        全程握着 `self.lock`。旧写法为了「一条 SQL 兼顾所有组合」用 `? IS NULL OR
        s.audio=?` 判空，SQLite 的优化器因此放弃 `segments_audio(audio,
        audio_storage)`，退化成 SCAN segments：本机 94k 行、356 MB 实测 **单次
        0.99 秒**。于是调度线程连 `cache_get` 都抢不到锁，一批 7 条要 14 秒
        （模型只占 4.6 秒），GPU 利用率 25%、功耗 70 W —— 批量引擎看起来慢了好几倍，
        实际是交付路径把库锁按住了。按传参直查后同一问题 0.2 ms，走索引。
        """
        columns = ", ".join(self.WORKFLOW_AUDIO_COLUMNS)
        where = ["j.record_only=1", "s.audio_deleted=0", "s.audio IS NOT NULL", "s.audio!=''"]
        params: list = []
        if expired:
            # 过期清扫只认「有到期时间且已到期」的行；索引 workflow_audio_expiry
            # 近乎唯一，这一支本来就快。
            where.append("s.audio_expires>0")
            where.append("s.audio_expires<=?")
            params.append(time.time())
        if filename is not None:
            where.append("s.audio=?")
            params.append(str(filename))
        if job_id is not None:
            where.append("s.job_id=?")
            params.append(str(job_id))
        if generation is not None:
            where.append("s.generation=?")
            params.append(int(generation))
        # 不给参数时（只有 history_cleanup 会这么问）仍是全表一遍，但那是用户
        # 主动点「清理」时才走的一次性动作，且清理前已经确认引擎空闲。
        sql = (f"SELECT {columns} FROM segments s JOIN jobs j ON j.id=s.job_id "
               f"WHERE {' AND '.join(where)}")
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, params)]

    def audio_references(self, filename, storage):
        with self.lock:
            return {f"{r[0]}:{r[1]}" for r in self.db.execute("""SELECT job_id,idx FROM segments
                WHERE audio=? AND audio_storage=? AND audio_deleted=0""", (filename, storage))}

    def audio_reference_groups(self, pairs):
        """一次问完一批音频各自还被哪些段引用：`{(audio, storage): {job:idx}}`。

        为什么要批量：过期清理是按组判断「最后一个持有者」的，逐条问就是每组
        一次全表扫描（本机 93k 行实测 0.7 秒/组，一轮 3540 组要把调度锁占住
        四十分钟，界面只剩「连接服务失败: timed out」）。按名字分组做 IN 查询，
        同样的问题一次问完。
        """
        wanted = {(str(audio), str(storage)) for audio, storage in (pairs or ()) if audio}
        found = {key: set() for key in wanted}
        names = sorted({audio for audio, _ in wanted})
        for start in range(0, len(names), 900):
            chunk = names[start:start + 900]
            marks = ",".join("?" * len(chunk))
            with self.lock:
                rows = self.db.execute(
                    f"""SELECT audio, audio_storage, job_id, idx FROM segments
                        WHERE audio IN ({marks}) AND audio_deleted=0""", chunk).fetchall()
            for row in rows:
                key = (str(row["audio"]), str(row["audio_storage"]))
                if key in found:
                    found[key].add(f"{row['job_id']}:{row['idx']}")
        return found

    def reference_stamp(self):
        """Cheap change stamp for `reference_audio_paths`'s voice scan.

        It only moves when a voice introduces a reference path that was not
        already cached. Creating another batch with the same voice must not
        invalidate the workflow release cache; under an active external
        workflow that would turn every delivered clip back into a full scan.
        """
        return self._reference_version

    def _remember_voice(self, voice):
        """Add a voice's reference paths without rescanning the segment table.

        Caller holds `self.lock`. The cache is seeded lazily by
        `reference_audio_paths`; adding here is safe before that seed because
        the seed unions with this set.
        """
        if not isinstance(voice, dict):
            return
        for field in ("reference_audio", "emotion_reference_audio"):
            value = voice.get(field)
            if not isinstance(value, str) or not value:
                continue
            path = Path(value).resolve()
            if path not in self._reference_paths_cache:
                self._reference_paths_cache.add(path)
                self._reference_version += 1

    def reference_audio_paths(self):
        with self.lock:
            if not self._reference_paths_ready:
                raw = {voice.get(field) for r in self.db.execute(
                    "SELECT DISTINCT voice FROM segments WHERE voice IS NOT NULL AND voice!=''")
                    for voice in [json.loads(r[0])] for field in ("reference_audio", "emotion_reference_audio")}
                self._reference_paths_cache.update(Path(value).resolve() for value in raw if value)
                self._reference_paths_ready = True
            return set(self._reference_paths_cache)

    def release_workflow_audio(self, records, reason, cache_filenames=()):
        with self.lock, self.db:
            self.db.executemany("""UPDATE segments SET audio=NULL,audio_storage='released',
                audio_expires=NULL,audio_released=?,audio_release_reason=? WHERE job_id=? AND idx=?
                AND job_id IN (SELECT id FROM jobs WHERE record_only=1)""",
                [(time.time(), reason, r["job_id"], r["idx"]) for r in records])
            self.db.executemany("DELETE FROM cache WHERE path=?",
                               [(str(self.root / "audio" / filename),) for filename in cache_filenames])

    def workflow_records(self, limit=200):
        with self.lock:
            rows = self.db.execute("""SELECT s.*,j.title AS work_title FROM segments s
                JOIN jobs j ON j.id=s.job_id WHERE j.record_only=1
                ORDER BY s.created DESC,s.job_id,s.idx DESC LIMIT ?""", (limit,))
            result = []
            for row in rows:
                item = dict(row)
                for name in ("voice", "provenance", "error", "inference"):
                    item[name] = json.loads(item[name]) if item[name] else None
                result.append(item)
            return result

    def close(self):
        with self.lock:
            self.db.close()
