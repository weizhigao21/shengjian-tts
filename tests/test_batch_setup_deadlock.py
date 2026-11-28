"""启动时「运行环境缺失」的死锁：探测线程与服务队列互相等待。

现场链路（0.18.7 真机）：应用启动 → 自动检测（detect）→ `_apply` 等「引擎
空闲再关联」；而队列里的派活任务因为「后端不可用」回退原生引擎、从机又
没有原生引擎 → 槽位一直在 generating → `active` 永不清空 → 检测永远等不到 →
界面永远「批量环境正在检测或安装」，任务失败回池子再失败。三条守卫：
检测与当前配置一致时直接收工、等待有空闲上限、就绪后不再反复检测。
外加两条防复发的结构性修复：显式 batch 允许 1 条成批、派活分组不留 1 条尾巴。
"""
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from voice_workbench.batch_inference import backend as backend_mod
from voice_workbench.batch_inference import provisioning
from voice_workbench.batch_inference.provisioning import BatchSetup
from voice_workbench.dispatch.hub import MasterHub


class Settings:
    def __init__(self, value):
        self.value = dict(value)

    def model_dump(self):
        return dict(self.value)

    def model_dump_json(self):
        import json as _json
        return _json.dumps(self.value, sort_keys=True)

    def __getattr__(self, name):
        try:
            return self.value[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class FakeBackend:
    def __init__(self, settings=None, busy=False):
        self.settings = Settings(settings or {"python": "p", "model_dir": "m"})
        self.manager = SimpleNamespace(lock=threading.RLock(),
                                       active={0: {"job_id": "x"}} if busy else {},
                                       editing_busy=False,
                                       stopping=threading.Event(),
                                       root=Path("."))
        self.reason = ""
        self.configured = 0

    def configure(self, candidate, from_setup=False):
        self.configured += 1
        self.settings = candidate


def test_detect_with_identical_settings_returns_even_while_the_engine_is_busy():
    """死锁主路径：配置一致时检测不该等「引擎空闲」——它本来什么都不改。"""
    backend = FakeBackend(busy=True)          # active 非空：以前会永远等下去
    setup = BatchSetup(backend)
    setup._apply(Settings(backend.settings.model_dump()), backend.settings.model_dump())
    assert backend.configured == 0, "配置一致时连 configure 都不需要"


def test_waiting_for_idle_gives_up_with_a_clear_reason(monkeypatch):
    """真有差异时也必须有上限：失败要带可操作的原因，不能永远「检测中」。"""
    backend = FakeBackend(busy=True)
    setup = BatchSetup(backend)

    class Event:
        def is_set(self):
            return False

        def wait(self, timeout):
            return False

    setup.event = Event()
    clock = [0.0]
    monkeypatch.setattr(provisioning.time, "monotonic", lambda: clock[0])
    original_monotonic = clock

    def tick():
        clock[0] += 100.0
        return clock[0]

    monkeypatch.setattr(provisioning.time, "monotonic", tick)
    with pytest.raises(TimeoutError, match="超时"):
        setup._apply(Settings({"python": "other", "model_dir": "m"}), backend.settings.model_dump())


def test_a_ready_backend_is_not_re_detected(monkeypatch):
    """就绪之后不再反复检测：以前 `all(...)` 让每次文件指纹变化都重跑一遍，
    和「等引擎空闲」叠成永动机。"""
    backend = FakeBackend()
    backend.reason = ""
    setup = BatchSetup(backend)
    monkeypatch.setattr(provisioning, "discover", lambda *a, **kw: (backend.settings, None, None))
    setup.ensure_scan()
    assert setup.thread is None and not setup.busy


def test_pinned_batch_accepts_a_single_trailing_row(monkeypatch):
    """显式 batch 时门槛降到 1：尾巴只剩一条也要能成批——纯批量从机没有
    原生引擎可回退，卡在「1 条不合批」上就永远出不来。"""
    monkeypatch.setattr(backend_mod, "unsupported", lambda *a: "")
    monkeypatch.setattr(backend_mod, "group_key", lambda voice: "k")
    monkeypatch.setattr(backend_mod, "model_signature", lambda *a: None)

    class Stub:
        reason = ""
        setup = SimpleNamespace(busy=False)
        failures = {}
        settings = SimpleNamespace(max_batch_chars=2400, min_batch_size=6, max_batch_size=8)
        versions = {}
        process = SimpleNamespace(key=None)
        adaptive = SimpleNamespace(limit=lambda settings: 8)

        def status(self, compact=False):
            return {"loaded": False}

        def fallback(self, job, item, message):
            pass

    seen = {}

    class Store:
        def claim_batch(self, job, item, compatible, limit, chars, minimum=1):
            seen["minimum"] = minimum
            return [item]

    item = {"voice": {}, "text": "一", "inference_mode": "batch", "generation": 1}
    backend_mod.BatchBackend.select(Stub(), Store(), {"id": "j"}, item)
    assert seen["minimum"] == 1, "指定 batch 的单条尾巴必须能成批"

    seen.clear()
    plain = {"voice": {}, "text": "一", "generation": 1}
    backend_mod.BatchBackend.select(Stub(), Store(), {"id": "j"}, plain)
    assert seen["minimum"] == 6, "普通路径仍按冷模型的启动门槛"


def test_plan_never_leaves_a_single_item_task(tmp_path):
    """421 段切成 4 条一组会剩 1 条尾巴——那条在纯批量从机上永远算不出来。"""
    hub = MasterHub(tmp_path / "dispatch")
    for total in (5, 9, 13):
        hub = MasterHub(tmp_path / f"d{total}")
        hub.plan("作品", "voice-1", None, [{"idx": i + 1, "text": f"第{i}句"} for i in range(total)],
                 chunk=4, job=f"job-{total}")
        sizes = sorted(len(task["items"]) for task in hub.tasks.values())
        assert all(size >= 2 for size in sizes), f"{total} 条切出了 1 条尾巴：{sizes}"
        assert sum(sizes) == total
