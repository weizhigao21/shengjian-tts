"""从机/主机的实时资源采样：CPU、内存、GPU。纯标准库，冻结包直接携带。

为什么不用 psutil：打包要为它单独改 spec 并验证；而 Windows 自带的三个
API（GetSystemTimes、GlobalMemoryStatusEx、nvidia-smi 子进程）足够覆盖
这三项，且 nvidia-smi 在所有装了驱动的 N 卡上都在。

结构：常驻线程每 2 秒采一次 CPU/内存、每 5 秒采一次 GPU（子进程开销大，
频率减半再缓存），结果放进内存里的一份快照；`snapshot()` 返回最新值加
**数据年龄**——展示层用它区分「没采样到」与「采样线程死了」，绝不阻塞
调用线程。非 Windows 平台所有字段为 None，调用方按缺失展示。
"""
from __future__ import annotations

import ctypes
import subprocess
import threading
import time

IS_WINDOWS = ctypes.windll is not None if hasattr(ctypes, "windll") else False


def _ram():
    """内存：GlobalMemoryStatusEx。返回 (已用 GB, 总量 GB)；失败回 None。"""
    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    total = status.ullTotalPhys / (1024 ** 3)
    used = (status.ullTotalPhys - status.ullAvailPhys) / (1024 ** 3)
    return round(used, 1), round(total, 1)


def _cpu_times():
    """GetSystemTimes 的三个计数（空闲/内核/用户，单位 100ns）。失败回 None。"""
    class _FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

    def as_64(value):
        return (value.dwHighDateTime << 32) | value.dwLowDateTime

    idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    return as_64(idle), as_64(kernel), as_64(user)


def _gpu():
    """GPU：nvidia-smi 一次查询。没装驱动/没这命令回 None。"""
    try:
        raw = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, creationflags=0x08000000).stdout
    except (OSError, subprocess.SubprocessError, AttributeError):
        # AttributeError 通常来自测试里替换掉的 Popen 假对象没有上下文管理器；
        # 采样线程不能因为一次资源探测异常就把整个进程的 stderr 刷出堆栈。
        return None
    first = raw.strip().splitlines()
    if not first:
        return None
    parts = [item.strip() for item in first[0].split(",")]
    if len(parts) < 3 or not all(item.isdigit() for item in parts):
        return None
    util, used, total = (int(item) for item in parts[:3])
    return {"gpu_util": util, "gpu_used_mb": used, "gpu_total_mb": total}


class MetricsSampler:
    """常驻采样线程；snapshot() 永不阻塞，带数据年龄。"""

    INTERVAL = 2.0        # CPU/内存采样间隔
    GPU_EVERY = 5.0       # GPU 采样间隔（子进程开销大，单独放宽）
    STALE_AFTER = 12.0    # 超过这个年龄的数据由展示层标「过期」

    def __init__(self, clock=time.time, autostart=True):
        self.clock = clock
        self.lock = threading.Lock()
        self.cpu = None
        self.ram = None
        self.gpu = None
        self.updated = 0.0
        self._last_cpu_times = None
        self._last_gpu = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, args=(self._stop,), name="metrics-sampler",
                                        daemon=True)
        if autostart:
            self._thread.start()

    def start(self):
        """启动采样线程；重复调用不会叠加线程。"""
        if self._thread.is_alive() and not self._stop.is_set():
            return
        # 旧线程可能还在 GPU 查询里，不能复用它的事件；给新线程一份新事件，
        # 旧线程看到自己的停止位后自行退出。
        self._stop = threading.Event()
        event = self._stop
        self._thread = threading.Thread(target=self._loop, args=(event,), name="metrics-sampler",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.0):
        self._stop.set()
        thread = self._thread
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout)

    def _loop(self, stop):
        while not stop.is_set():
            try:
                self._sample()
            except Exception:              # noqa: BLE001 - 采样线程不能因一次探测异常退出
                pass
            stop.wait(self.INTERVAL)

    def _sample(self):
        cpu = ram = None
        if IS_WINDOWS:
            cpu, ram = self._sample_cpu(), _ram()
        with self.lock:
            if cpu is not None:
                self.cpu = cpu
            if ram is not None:
                self.ram = ram
            self.updated = self.clock()
        now = self.clock()
        if now - self._last_gpu >= self.GPU_EVERY:
            self._last_gpu = now
            gpu = _gpu() if IS_WINDOWS else None
            with self.lock:
                self.gpu = gpu

    def _sample_cpu(self):
        """CPU 占用 = 两次采样间「非空闲时间 / 总时间」。首采样没有基准，回 None。"""
        current = _cpu_times()
        if current is None:
            return None
        previous = self._last_cpu_times
        self._last_cpu_times = current
        if previous is None:
            return None
        idle = current[0] - previous[0]
        total = (current[1] + current[2]) - (previous[1] + previous[2])
        if total <= 0:
            return None
        return round(max(0.0, min(100.0, 100.0 * (1.0 - idle / total))), 1)

    def snapshot(self) -> dict:
        with self.lock:
            return {"cpu": self.cpu, "ram": self.ram, "gpu": dict(self.gpu) if self.gpu else None,
                    "at": self.updated, "age": round(self.clock() - self.updated, 1) if self.updated else None}


__all__ = ["MetricsSampler", "IS_WINDOWS"]
