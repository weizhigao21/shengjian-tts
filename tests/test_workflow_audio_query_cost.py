"""临时音频台账的查询代价：一交付就整表扫，等于把调度锁按住。

现场：双语配音 119 段跑了 233 秒，而模型净用时只有 69 秒（每批 8 条 4.6 秒）。
py-spy 对运行中的服务采样 100 秒，`workflow_audio_records` 独占 95 秒；单条
`WHERE (? IS NULL OR s.audio=?)` 在 94k 行 / 356 MB 的库上实测 985 ms，因为它
让优化器放弃了 `segments_audio(audio, audio_storage)`。而它每交付一个片段要跑
两次（`lookup` + `delivered`），全程握着 `Store.lock`，于是批线程连 `cache_get`
都抢不到锁，GPU 利用率掉到 20%。

这两条测试守的就是「不许再退回全表扫」：
1. 实际执行的 SQL 里不许出现 `? IS NULL OR col=?` 这种「一条 SQL 兼顾所有参数」的写法；
2. 查询计划必须命中索引。
"""
import time

from voice_workbench.store import Store

FILLER = 5000


def _seed(store):
    """撑到优化器会认真挑索引的规模：几十行的空库上全表扫本来就更快。"""
    now = time.time()
    with store.db:
        store.db.executemany(
            "INSERT INTO jobs (id,title,voice,fingerprint,status,created,updated,record_only) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(f"fill{i}", "批量", "{}", "fp", "done", now, now, 1) for i in range(FILLER)])
        store.db.executemany(
            "INSERT INTO segments (job_id,idx,text,status,created,generation,audio_storage) "
            "VALUES (?,?,?,?,?,?,?)",
            [(f"fill{i}", 1, "一", "done", now, 1, "temporary") for i in range(FILLER)])


class _Tracing:
    """把 `Store.db` 换成会记下 SQL 的壳，问完之后照样能回放执行计划。"""

    def __init__(self, db):
        self.db, self.calls = db, []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        return self.db.execute(sql, params)


def _plan(store, sql, params):
    return " | ".join(" ".join(str(part) for part in row)
                      for row in store.db.execute("EXPLAIN QUERY PLAN " + sql, params))


def test_workflow_audio_lookup_never_falls_back_to_a_full_scan(tmp_path):
    store = Store(tmp_path)
    try:
        _seed(store)
        job = store.create("工作流", {"id": "v"}, "fp", [{"text": "一"}],
                           record_only=True, delivery_ack=True)
        name = "a" * 64 + ".wav"
        with store.db:
            store.db.execute("UPDATE segments SET audio=?, audio_storage='temporary' WHERE job_id=?",
                             (name, job))

        tracer = _Tracing(store.db)
        store.db = tracer
        try:
            records = store.workflow_audio_records(filename=name)
        finally:
            store.db = tracer.db

        assert [r["audio"] for r in records] == [name]
        # 交付路径要用的列都在：少了 delivery_ack，`lookup` 会以为还没确认、重复放行。
        assert {"job_id", "idx", "audio", "audio_storage", "delivery_ack", "audio_expires"} <= set(records[0])

        sql, params = tracer.calls[-1]
        assert "IS NULL OR" not in sql.upper(), "不许再用 `? IS NULL OR col=?` 兼顾所有参数组合"
        plan = _plan(store, sql, params)
        assert "segments_audio" in plan, plan
        assert "SCAN s" not in plan, plan
    finally:
        store.close()


def test_workflow_audio_expired_sweep_still_uses_the_expiry_index(tmp_path):
    store = Store(tmp_path)
    try:
        _seed(store)
        job = store.create("工作流", {"id": "v"}, "fp", [{"text": "一"}], record_only=True)
        name = "b" * 64 + ".wav"
        with store.db:
            store.db.execute("""UPDATE segments SET audio=?, audio_storage='temporary',
                                audio_expires=? WHERE job_id=?""", (name, time.time() - 60, job))

        tracer = _Tracing(store.db)
        store.db = tracer
        try:
            records = store.workflow_audio_records(expired=True)
        finally:
            store.db = tracer.db

        assert [r["audio"] for r in records] == [name]
        sql, params = tracer.calls[-1]
        assert "IS NULL OR" not in sql.upper()
        plan = _plan(store, sql, params)
        assert "workflow_audio_expiry" in plan, plan
    finally:
        store.close()


def test_workflow_record_list_walks_the_created_index(tmp_path):
    """`/workflow/records` 以前是 94k 行全表 + 临时排序（1.38 秒/次）。"""
    store = Store(tmp_path)
    try:
        _seed(store)
        tracer = _Tracing(store.db)
        store.db = tracer
        try:
            rows = store.workflow_records(200)
        finally:
            store.db = tracer.db
        assert len(rows) == 200
        sql, params = tracer.calls[-1]
        plan = _plan(store, sql, params)
        assert "workflow_segments_created" in plan, plan
    finally:
        store.close()
