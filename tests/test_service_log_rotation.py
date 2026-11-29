"""服务日志按大小轮转：只在启动服务时收一次，封住无限增长。"""
from pathlib import Path

from voice_workbench.desktop.controllers import service as service_module
from voice_workbench.desktop.controllers.service import (ServiceController,
                                                         rotate_service_log)


def make(data_dir, name="service.log", size=1024):
    path = Path(data_dir) / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_a_small_log_is_left_alone(tmp_path):
    path = make(tmp_path, size=1024)
    rotate_service_log(tmp_path, limit=10 * 1024 * 1024)
    assert path.is_file() and not (tmp_path / "logs" / "service-1.log").exists()


def test_an_oversized_log_is_rotated(tmp_path):
    path = make(tmp_path, size=11 * 1024 * 1024)
    rotate_service_log(tmp_path, limit=10 * 1024 * 1024, keep=3)
    assert not path.exists(), "超限的日志要挪走，让新文件从头开始"
    assert (tmp_path / "logs" / "service-1.log").stat().st_size == 11 * 1024 * 1024


def test_rotation_keeps_only_the_newest_backups(tmp_path):
    logs = tmp_path / "logs"
    make(tmp_path, size=11 * 1024 * 1024)
    (logs / "service-1.log").write_bytes(b"one")
    (logs / "service-2.log").write_bytes(b"two")
    (logs / "service-3.log").write_bytes(b"three")
    rotate_service_log(tmp_path, limit=10 * 1024 * 1024, keep=3)
    assert (logs / "service-1.log").stat().st_size == 11 * 1024 * 1024
    assert (logs / "service-2.log").read_bytes() == b"one"
    assert (logs / "service-3.log").read_bytes() == b"two"
    assert not (logs / "service-4.log").exists(), "keep=3 就是只留三份，旧的直接丢弃"


def test_rotation_failure_does_not_raise(tmp_path):
    make(tmp_path, size=11 * 1024 * 1024)
    (tmp_path / "logs" / "service-1.log").mkdir()        # 占住目标名，rename 必失败
    rotate_service_log(tmp_path, limit=10 * 1024 * 1024, keep=3)
    # 不抛异常即可：大不了这份日志继续长，下次启动再收。


def test_controller_rotation_keeps_the_same_order(tmp_path, monkeypatch):
    """控制器以前自己复制了一份轮转，方向写反，keep=3 实际只剩一份。

    现在它必须和模块级函数走同一条路径；这里用小阈值验证顺序，不写 11 MB。
    """
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / "service.log").write_bytes(b"current")
    (logs / "service-1.log").write_bytes(b"one")
    (logs / "service-2.log").write_bytes(b"two")
    (logs / "service-3.log").write_bytes(b"three")
    monkeypatch.setattr(service_module, "SERVICE_LOG_LIMIT", 4)
    monkeypatch.setattr(service_module, "SERVICE_LOG_KEEP", 3)

    class Fake:
        data_dir = tmp_path

    ServiceController._rotate_service_log(Fake())

    assert (logs / "service-1.log").read_bytes() == b"current"
    assert (logs / "service-2.log").read_bytes() == b"one"
    assert (logs / "service-3.log").read_bytes() == b"two"
    assert not (logs / "service-4.log").exists()
