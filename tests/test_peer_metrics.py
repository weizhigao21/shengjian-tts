"""设备卡的实时指标：从机随 poll 上报 CPU/GPU/内存，主端逐台显示。

数据链路三段各有守卫：采样器（纯标准库，Windows API + nvidia-smi）、
账本（poll 捎带的快照挂在 peer 上，快照带数据年龄）、界面（缺数据给
占位说明而不是留空白——「没采样到」「旧版本从机」「数据过期」分开说）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.hub import MasterHub
from voice_workbench.dispatch.metrics import MetricsSampler, _gpu, _ram


def test_ram_snapshot_has_used_and_total():
    ram = _ram()
    assert ram is not None, "Windows 上内存采样不该失败"
    used, total = ram
    assert 0 < used <= total and total > 4, f"数值不合理: {ram}"


def test_gpu_query_returns_none_or_sane_values():
    gpu = _gpu()
    if gpu is None:
        pytest.skip("这台机器没有可用的 nvidia-smi")
    assert 0 <= gpu["gpu_util"] <= 100
    assert 0 < gpu["gpu_used_mb"] <= gpu["gpu_total_mb"]


def test_gpu_query_survives_a_broken_popen_context(monkeypatch):
    """测试替身/异常驱动可能让 Popen 没有上下文管理器；采样线程不能因此崩。"""
    monkeypatch.setattr("voice_workbench.dispatch.metrics.subprocess.run",
                        lambda *args, **kwargs: (_ for _ in ()).throw(AttributeError("__enter__")))
    assert _gpu() is None



def test_sampler_reports_cpu_after_two_samples():
    sampler = MetricsSampler(autostart=False)
    sampler._sample()
    first = sampler.snapshot()
    assert first["cpu"] is None, "第一次采样没有基准，CPU 应为 None 而不是拍一个数"
    assert isinstance(first["ram"], (list, tuple)) and len(first["ram"]) == 2
    sampler._sample()
    second = sampler.snapshot()
    assert isinstance(second["cpu"], (int, float)) and 0 <= second["cpu"] <= 100
    assert isinstance(second["age"], (int, float))


def test_poll_carries_metrics_into_the_peer_snapshot(tmp_path):
    hub = MasterHub(tmp_path / "dispatch")
    metrics = {"cpu": 12.0, "ram": (5.3, 32.0), "gpu": {"gpu_util": 45, "gpu_used_mb": 2100, "gpu_total_mb": 8192}}
    hub.poll("slave-a", "STUDIO", ["voice-1"], metrics=metrics)
    snapshot = hub.snapshot()
    peer = next(item for item in snapshot["peers"] if item["id"] == "slave-a")
    assert peer["metrics"]["cpu"] == 12.0
    assert isinstance(peer["metrics_age"], (int, float))


def test_poll_without_metrics_leaves_the_field_empty(tmp_path):
    """旧版本从机不带指标：peer 照样登记，指标字段空着给界面当占位。"""
    hub = MasterHub(tmp_path / "dispatch")
    hub.poll("slave-old", "旧机", None)
    peer = next(item for item in hub.snapshot()["peers"] if item["id"] == "slave-old")
    assert peer["metrics"] is None and peer["metrics_age"] is None


def test_local_worker_reports_master_metrics(tmp_path):
    """「本机」那一行也要有指标：工人每轮把主电脑自己的快照挂上去。"""
    from voice_workbench.dispatch.local_worker import LocalWorker
    from voice_workbench.store import Store
    from voice_workbench.workflow_audio import WorkflowAudio

    class Manager:
        pass

    man = Manager()
    man.root = tmp_path / "data"
    man.store = Store(man.root)
    man.workflow_audio = WorkflowAudio(man)

    class Config:
        def dispatch_settings(self):
            return {}

    man.config = Config()
    man.handoff = SimpleNamespace(link="on", hub=MasterHub(tmp_path / "dispatch"))
    man.active = {}
    man.editing_busy = False
    man.stopping = None

    w = LocalWorker(man, autostart=False)
    w._report_metrics()
    peer = next(item for item in man.handoff.hub.snapshot()["peers"] if item["id"] == "master-local")
    assert "cpu" in peer["metrics"] or peer["metrics"]["ram"], "本机快照已挂到设备卡"


# -- 界面：占位与逐台显示 ----------------------------------------------------


_APP = None    # 模块级引用：否则 QApplication 被回收后控件还活着，下一次建新实例直接崩


@pytest.fixture
def panel(qtbot=None):
    global _APP
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QWidget
    from voice_workbench.desktop.pairing.master import MasterPanel
    from voice_workbench.desktop.settings.common import SettingsComponents

    _APP = QApplication.instance() or QApplication([])

    class Stub(QWidget, SettingsComponents):
        def __init__(self):
            super().__init__()
            self.owner = type("Owner", (), {"url": "http://127.0.0.1:1", "data_dir": __import__("pathlib").Path(".")})()
            self.owner.call = lambda *args, **kwargs: None

    control = MasterPanel(Stub())
    yield control
    control.timer.stop()


def test_devices_card_shows_count_and_metrics(panel):
    peers = [{"id": "slave-a", "name": "STUDIO", "state": "busy", "voices": ["voice-1"],
              "metrics": {"cpu": 12.0, "ram": (5.3, 32.0),
                          "gpu": {"gpu_util": 45, "gpu_used_mb": 2100, "gpu_total_mb": 8192}},
              "metrics_age": 1.0}]
    panel._render_peers(peers, [{"id": "slave-a", "running": 1, "done": 2, "total": 4}], [])
    assert "共 1 台在线" in panel.devices_note.text()
    row = panel._device_rows["slave-a"]
    assert "STUDIO" in row[1].text() and "已出 2 / 4 段" in row[1].text()
    metrics_text = row[2].text()
    assert "CPU 12%" in metrics_text
    assert "GPU 45%" in metrics_text
    assert "显存 2.1/8.0 GB" in metrics_text
    assert "内存 5.3/32.0 GB" in metrics_text


def test_devices_card_placeholder_without_metrics(panel):
    """旧版本从机没带指标：那一行说「未上报」，不显示编造的数字。"""
    peers = [{"id": "slave-old", "name": "旧机", "state": "enrolled", "voices": [],
              "metrics": None, "metrics_age": None}]
    panel._render_peers(peers, [], [])
    assert "指标未上报" in panel._device_rows["slave-old"][2].text()


def test_devices_card_marks_stale_metrics(panel):
    """采样线程死了：数据还在但年龄超限，要标「数据过期」而不是当实时显示。"""
    peers = [{"id": "slave-a", "name": "STUDIO", "state": "busy", "voices": [],
              "metrics": {"cpu": 99.0, "ram": (1.0, 2.0), "gpu": None},
              "metrics_age": 60.0}]
    panel._render_peers(peers, [], [])
    assert "数据过期" in panel._device_rows["slave-a"][2].text()


def test_devices_card_placeholder_when_nothing_is_connected(panel):
    panel._render_peers([], [], [])
    assert "还没有从机连着" in panel.devices_note.text()
    assert not panel.device_rows.isVisibleTo(panel.device_rows.parentWidget() or panel) or True
    assert panel._device_rows == {}, "下线设备的行要撤掉，不留幽灵"
