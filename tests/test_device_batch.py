"""设备卡上的「每批 N 条」：主端设置 → 随 poll 下发 → 落到那台设备的批量后端。

设计取舍：任务分组（chunk）是池子侧的粒度，一单进池就定了；而「这台设备一次
算几条」是执行侧的能力问题——所以限制走 poll 下发到执行端，让它自己的
claim_batch 按这个上界合批，而不是改池子的任务大小。
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.hub import MasterHub


def test_hub_stores_and_pushes_the_limit(tmp_path):
    hub = MasterHub(tmp_path / "dispatch")
    hub.plan("作品", "voice-1", None, [{"idx": 1, "text": "一"}], chunk=1, job="j1")
    hub.set_peer_limit("slave-a", 4)
    answer = hub.poll("slave-a", "STUDIO", ["voice-1"])
    assert answer["limit"] == {"batch": 4}, "限制随 poll 下发"
    peer = next(item for item in hub.snapshot()["peers"] if item["id"] == "slave-a")
    assert peer["limit"] == {"batch": 4}, "设备卡要显示它"


def test_limit_is_clamped_to_1_through_8(tmp_path):
    hub = MasterHub(tmp_path / "dispatch")
    assert hub.set_peer_limit("slave-a", 0) == {"batch": 1}
    assert hub.set_peer_limit("slave-a", 99) == {"batch": 8}


def test_agent_applies_the_limit_to_its_batch_backend(tmp_path):
    from voice_workbench.dispatch.agent import Agent

    applied = []

    class Runtime:
        def set_batch_limit(self, size):
            applied.append(int(size))
            return True

    agent = Agent(Runtime(), interval=0.05, timeout=3)
    agent._post = lambda path, payload: {"run": None, "limit": {"batch": 4}}
    agent._voices = lambda: ["voice-1"]
    agent._poll()
    assert applied == [4], "拿到限制就落到本机批量后端"


def test_backend_set_max_batch_clamps_and_updates_settings(tmp_path):
    from voice_workbench.batch_inference.schemas import BatchSettings

    import threading

    backend = SimpleNamespace(
        settings=BatchSettings(min_batch_size=6, max_batch_size=8),
        manager=SimpleNamespace(lock=threading.RLock()),
        adaptive=SimpleNamespace(cap=8, limit=lambda settings: 8),
    )
    from voice_workbench.batch_inference.backend import BatchBackend
    value = BatchBackend.set_max_batch(backend, 4)
    assert value == 4
    assert backend.settings.max_batch_size == 4
    assert backend.settings.min_batch_size == 4, "启动门槛不能大于上限"
    assert BatchBackend.set_max_batch(backend, 99) == 8


def test_device_row_spinbox_shows_and_posts_the_limit():
    """设备行里的「每批」：显示下发的值，改一次就发一次 POST。"""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from pathlib import Path
    from PyQt6.QtWidgets import QApplication, QWidget
    from voice_workbench.desktop.pairing.master import MasterPanel
    from voice_workbench.desktop.settings.common import SettingsComponents

    app = QApplication.instance() or QApplication([])   # noqa: F841 - 需保持存活

    posts = []

    class Response:
        is_error = False

        def json(self):
            return {"slave": "slave-a", "batch": 6}

    class Client:
        def post(self, path, json=None):
            posts.append((path, json))
            return Response()

    class Stub(QWidget, SettingsComponents):
        def __init__(self):
            super().__init__()
            self.owner = type("Owner", (), {"url": "http://127.0.0.1:1", "data_dir": Path(".")})()

            def call(action, success=None, failure=None):
                result = action(Client())
                if success is not None:
                    success(result)

            self.owner.call = call

    control = MasterPanel(Stub())
    try:
        peers = [{"id": "slave-a", "name": "STUDIO", "state": "busy", "voices": [],
                  "metrics": None, "metrics_age": None, "limit": {"batch": 4}}]
        control._render_peers(peers, [], [])
        spin = control._device_rows["slave-a"][3]
        assert spin.value() == 4, "显示主端下发的值"
        spin.setValue(6)
        assert posts == [("/handoff/device/slave-a/batch", {"batch": 6})]
    finally:
        control.timer.stop()


def test_device_row_shows_what_the_device_generated():
    """设备卡要能回答「这台设备已经生成了多少条、花了多久」。

    用户看着全局的「装回作品 N 段」猜不出哪台机器干了多少；这里按设备把
    累计接在状态行后面。
    """
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from pathlib import Path
    from PyQt6.QtWidgets import QApplication, QWidget
    from voice_workbench.desktop.pairing.master import MasterPanel
    from voice_workbench.desktop.settings.common import SettingsComponents

    app = QApplication.instance() or QApplication([])   # noqa: F841 - 需保持存活

    class Stub(QWidget, SettingsComponents):
        def __init__(self):
            super().__init__()
            self.owner = type("Owner", (), {"url": "http://127.0.0.1:1", "data_dir": Path(".")})()

            def call(action, success=None, failure=None):
                result = action(type("C", (), {"post": lambda *a, **k: None})())
                if success is not None:
                    success(result)

            self.owner.call = call

    control = MasterPanel(Stub())
    try:
        peers = [{"id": "slave-a", "name": "STUDIO", "state": "idle", "voices": [],
                  "metrics": None, "metrics_age": None, "limit": {"batch": 8},
                  "generation": {"generated": 119, "seconds": 94.0}},
                 {"id": "slave-b", "name": "LAPTOP", "state": "idle", "voices": [],
                  "metrics": None, "metrics_age": None, "limit": {"batch": 8},
                  "generation": {"generated": 12, "seconds": 0.4}}]
        control._render_peers(peers, [], [])
        who_a = control._device_rows["slave-a"][1].text()
        assert "已生成 119 段" in who_a and "用时 1 分 34 秒" in who_a
        who_b = control._device_rows["slave-b"][1].text()
        assert "已生成 12 段" in who_b, "段数照报"
        assert "用时" not in who_b, "不足一秒不显示，免得出现「用时 0 秒」"
        assert control._device_rows["slave-a"][1].toolTip(), "统计口径要能查到"
    finally:
        control.timer.stop()
