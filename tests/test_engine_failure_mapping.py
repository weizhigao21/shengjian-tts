"""引擎进程断开时错误码要认得出来——它决定这一批是继续重试还是整批判死。

现场：`qwen-batch.log` 末尾是 `OSError: [Errno 22] Invalid argument`（worker 往已经
没人读的管道里写进度），库里失败段的原因是一句 `httpx.ReadError: [WinError 10054]
远程主机强迫关闭了一个现有的连接。`。这两句以前都落进 UNKNOWN，而 `manager._execute`
只对特定错误码降批重试一次，于是半批任务直接丢了。
"""
import errno

from voice_workbench.errors import VoiceError, describe_error


class TransportError(Exception):
    """httpx 的连接类异常不派生 OSError，只能靠文本认。"""


def code(exc):
    return describe_error(exc, "推理")["code"]


def test_connection_reset_text_from_httpx_is_engine_exited():
    assert code(TransportError("[WinError 10054] 远程主机强迫关闭了一个现有的连接。")) == "ENGINE_EXITED"


def test_worker_pipe_failure_is_engine_exited():
    assert code(OSError(errno.EINVAL, "Invalid argument")) == "ENGINE_EXITED"


def test_broken_pipe_and_reset_classes_are_engine_exited():
    assert code(BrokenPipeError(32, "Broken pipe")) == "ENGINE_EXITED"
    assert code(ConnectionResetError(10054, "远程主机强迫关闭")) == "ENGINE_EXITED"
    assert code(ConnectionAbortedError(10053, "软件导致连接中止")) == "ENGINE_EXITED"


def test_windows_error_numbers_on_an_oserror_count_as_engine_exited():
    failure = OSError(22, "Invalid argument")
    failure.winerror = 10053
    assert code(failure) == "ENGINE_EXITED"


def test_a_stuck_engine_is_not_reported_as_exited():
    """超时是「还活着但没动静」，留给推理超时那条路，不能在这里抢判。"""
    assert code(RuntimeError("timed out")) == "UNKNOWN"
    assert code(TimeoutError("读超时")) == "UNKNOWN"


def test_explicit_codes_keep_priority_over_the_generic_markers():
    assert code(RuntimeError("CUDA out of memory")) == "GPU_OUT_OF_MEMORY"
    assert code(VoiceError("ENGINE_PATH_STALE", "统一引擎找不到模型文件", "重新接收资产", "推理")) == "ENGINE_PATH_STALE"


def test_engine_exited_hint_points_at_the_two_logs():
    error = describe_error(ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。"), "推理")
    assert error["stage"] == "引擎进程"
    assert "qwen-batch.log" in error["hint"] and "nvlddmkm" in error["hint"]
