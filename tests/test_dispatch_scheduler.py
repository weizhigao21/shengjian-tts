"""调度排序纯函数测试：优先级、aging、容量与显存压力。"""
from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch import scheduler


def task(items=1, priority=0, created=1000.0, received=()):
    return {"items": [{"id": f"i{i}"} for i in range(items)],
            "received": {ident: "digest" for ident in received},
            "priority": priority, "created": created}


def test_remaining_items_skips_received():
    row = task(items=3, received=("i1",))
    assert [item["id"] for item in scheduler.remaining_items(row)] == ["i0", "i2"]


def test_priority_is_primary_over_capacity():
    # 高优先级但放不进设备批量；低优先级刚好放得下。高优先级仍应先走。
    high = task(items=4, priority=5)
    low = task(items=2)
    peer = {"limit": {"batch": 2}}
    assert scheduler.rank_key(high, peer, 1000.0) < scheduler.rank_key(low, peer, 1000.0)


def test_capacity_fit_breaks_priority_ties():
    big = task(items=4)
    small = task(items=2)
    peer = {"limit": {"batch": 2}}
    assert scheduler.rank_key(small, peer, 1000.0) < scheduler.rank_key(big, peer, 1000.0)


def test_aging_is_capped_at_one_hundred():
    old = task(priority=0, created=0.0)
    assert scheduler.effective_priority(old, 100000.0) == 100
    fresh_high = task(priority=120, created=100000.0)
    assert scheduler.effective_priority(fresh_high, 100000.0) == 120


def test_gpu_pressure_prefers_smaller_batch_but_stale_data_does_not():
    big = task(items=4)
    small = task(items=2)
    peer = {"limit": {"batch": 8}, "metrics_at": 1000.0,
            "metrics": {"gpu": {"gpu_util": 99, "gpu_used_mb": 8000,
                               "gpu_total_mb": 8192}}}
    assert scheduler.rank_key(small, peer, 1000.0) < scheduler.rank_key(big, peer, 1000.0)
    stale = 1000.0 + p.PEER_METRICS_TTL + 1.0
    assert scheduler.rank_key(big, peer, stale) == scheduler.rank_key(small, peer, stale)
