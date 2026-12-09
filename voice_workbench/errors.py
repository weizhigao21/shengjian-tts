from __future__ import annotations


class VoiceError(Exception):
    def __init__(self, code: str, message: str, hint: str = "", stage: str = "生成"):
        super().__init__(message)
        self.code, self.message, self.hint, self.stage = code, message, hint, stage

    def as_dict(self):
        return {"code": self.code, "message": self.message, "hint": self.hint, "stage": self.stage}


def describe_error(exc: Exception, stage: str = "生成") -> dict:
    if isinstance(exc, VoiceError):
        return exc.as_dict()
    message = str(exc) or type(exc).__name__
    lower = message.lower()
    if "windows speech voice not installed" in lower:
        return VoiceError("SYSTEM_VOICE_MISSING", "Windows 未安装所选语言的系统声音", "安装对应的 Windows 语音包，或选择已配置的统一引擎模型。", stage).as_dict()
    if "out of memory" in lower or "cuda error: memory" in lower:
        return VoiceError("GPU_OUT_OF_MEMORY", "GPU 显存不足", "关闭其他 GPU 任务，或减小文本长度后重试。", stage).as_dict()
    if _process_gone(message, lower, exc):
        # GPU 被驱动复位（事件日志 nvlddmkm 153）时，引擎子进程是先死的那一个；它写进度
        # 的管道断掉，服务侧只看到 `[Errno 22] Invalid argument`。归成 UNKNOWN 就等于
        # 「这一批丢了且不再尝试」，所以这里明确判成引擎退出，交给上层降批重试一次。
        return VoiceError("ENGINE_EXITED", f"推理引擎进程中断：{message}",
                          "打开 logs/qwen-batch.log 与 logs/audio-cpp.log 看引擎退出原因；若系统日志有 nvlddmkm 153，说明显存被复位，请先降低每批条数。", "引擎进程").as_dict()
    if "no module named" in lower or isinstance(exc, ImportError):
        return VoiceError("DEPENDENCY_MISSING", message, "检查所选模型的 Python 环境及依赖。", stage).as_dict()
    if isinstance(exc, FileNotFoundError):
        return VoiceError("FILE_MISSING", message, "检查提示中的文件路径。", stage).as_dict()
    return VoiceError("UNKNOWN", message, "原因尚未确定；打开该片段的完整日志查看原始异常。", stage).as_dict()


def _process_gone(message: str, lower: str, exc: Exception) -> bool:
    """管道断开 / 连接被重置 / 进程句柄已失效，都是「引擎不在了」的同一种表现。

    读超时不算：引擎卡住时进程还在，交给上层的推理超时逻辑，别在这里抢判成退出。
    """
    import errno as _errno
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
        return True
    if isinstance(exc, (OSError,)) and getattr(exc, "errno", None) in (_errno.EPIPE, _errno.ESHUTDOWN):
        # Linux/macOS 上写进已断开的管道是 EPIPE(32)；Windows 的等价表现是文本里的
        # `[Errno 22] Invalid argument`，交给下面的 marker 判断，避免把 os.replace 的
        # 偶发 EINVAL 也算成引擎退出。
        return True
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054, 10058, 109, 58):
        return True
    return any(marker in lower for marker in ("invalid argument", "broken pipe", "connection aborted",
                                              "connectionreset", "远程主机强迫关闭", "engine process has exited"))
