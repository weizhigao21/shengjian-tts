"""把从机交回的音频装回作品。

为什么单独一层，而不写进 hub：hub 只认 `data/dispatch` 这一个目录，手里没有作品
库。而回填必须落到**和本地生成完全相同的文件名与 segments 行**上，否则播放、
导出、时间线都看不见这段音频——「传回来了，但界面上没有」就是这么来的。

文件名规则照抄 `Manager._execute`：

    key = sha256(fingerprint + "\\n" + text)
    工作流记录（audio_storage='temporary'）再套一层 sha256(f"{job_id}:{idx}:{key}")

三条准入规则都是为了不制造更难查的错：

1. 本机正在生成这一段（running）就不采纳——两个结果都在路上时，以本机为准；
2. 已经有音频（done）就不覆盖——用户可能刚刚手工重生成过；
3. 登记失败（状态在这一瞬间变了）就把刚写进去的文件撤掉，不留一份没人引用的孤儿。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import threading
import time
from collections import deque
from pathlib import Path

from ..config import file_digest
from ..runner import validate_wave
from . import protocol as p


class ResultAdopter:
    def __init__(self, manager):
        self.manager = manager
        self.lock = threading.RLock()
        self.adopted = 0
        self.skipped = 0
        self.events: deque = deque(maxlen=32)

    # -- 入口（hub 在锁外调用） ---------------------------------------------
    def adopt(self, task, index, path) -> dict:
        job_id = str((task or {}).get("job") or "")
        try:
            index = int(index)
        except (TypeError, ValueError):
            return self._skip("任务里的序号不是整数")
        if not job_id:
            # 自测的任务不挂在任何作品上，收进 inbox 就算完成。
            return self._skip("这个任务不挂在作品上")
        try:
            return self._adopt(task, job_id, index, Path(path))
        except Exception as exc:              # noqa: BLE001 - 回填失败不能丢掉已收到的音频
            return self._skip(f"{exc.__class__.__name__}: {exc}")

    # -- 实际动作 ----------------------------------------------------------
    def _adopt(self, task: dict, job_id: str, index: int, source: Path) -> dict:
        if not source.is_file():
            return self._skip("回传的文件不在磁盘上")
        if str(task.get("state") or "") == p.CANCELLED:
            return self._skip("这一批已经被取消")
        store = self.manager.store
        job = store.get(job_id)
        if job is None:
            return self._skip("作品已被删除")
        segment = next((item for item in job["segments"] if int(item["idx"]) == index), None)
        if segment is None:
            return self._skip("这个作品里没有这一段")
        status = str(segment.get("status") or "")
        if status == "running":
            return self._skip("本机正在生成这一段，以本机结果为准")
        if status == "done" and segment.get("audio"):
            return self._skip("这一段已经有音频了，不覆盖")
        text = str(segment.get("text") or "")
        if not text.strip():
            return self._skip("这一段没有文本")
        item = next((entry for entry in (task.get("items") or [])
                     if int(entry.get("idx", -1)) == index), None)
        stored = str((item or {}).get("spec") or "")
        if stored:
            current = p.spec_digest(
                text, str(task.get("fingerprint") or task.get("voice") or ""),
                task.get("overrides"), take=int(task.get("take") or 0))
            if current != stored:
                return self._skip("这一段已经按新的文本/音色/参数重新生成过，旧结果作废")

        fingerprint = str(segment.get("fingerprint") or job.get("fingerprint") or "")
        transient = segment.get("audio_storage") == "temporary"
        key = hashlib.sha256((fingerprint + "\n" + text).encode("utf-8")).hexdigest()
        if transient:
            key = hashlib.sha256(f"{job_id}:{index}:{key}".encode("ascii")).hexdigest()
        folder = self.manager.workflow_audio.root if transient else self.manager.root / "audio"
        target = folder / f"{key}.wav"
        partial = folder / f"{key}.wav.part"
        existed = target.exists()

        # 先落 .part 再 rename：界面和导出随时可能来读这个文件名，不能看到半个 wav。
        try:
            shutil.copyfile(source, partial)
            details = validate_wave(partial)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)

        if not store.adopt(job_id, index, audio=target.name, duration=details.get("duration")):
            # 这一瞬间状态变了（别的路径刚生成完），撤掉自己写的文件。
            if not existed:
                target.unlink(missing_ok=True)
            return self._skip("这一段的状态刚刚变了，保留已有结果")
        if not transient:
            # 进缓存：之后本机重算同一段会直接命中，不必再算一遍。
            store.cache_put(key, target, file_digest(str(target)))

        with self.lock:
            self.adopted += 1
        self._note(f"第 {index} 段已装回作品「{job.get('display_title') or job.get('title') or ''}」")
        return {"adopted": True, "reason": "", "audio": target.name}

    # -- 记账 --------------------------------------------------------------
    def _skip(self, reason: str) -> dict:
        with self.lock:
            self.skipped += 1
        self._note(reason, "warn")
        return {"adopted": False, "reason": reason}

    def _note(self, text: str, level: str = "info"):
        self.events.append({"at": int(time.time()), "level": level, "text": str(text)})

    def snapshot(self) -> dict:
        with self.lock:
            return {"adopted": self.adopted, "skipped": self.skipped,
                    "events": list(self.events)[-4:]}


__all__ = ["ResultAdopter"]
