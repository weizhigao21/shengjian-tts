"""测试用持久化 Runtime：产出落盘，但只有 `ready` 标记出现才报告完成。

崩溃续跑用例需要把「算完了、还没传」这个瞬间拉长：`submit` 立刻写出
wav 与 jobs.json，`progress` 在看到 `ready` 之前一直报 running。测试在
kill 之后创建 `ready`，重启的代理就能从 `agent-state.json` 找到同一个
job，只补传、不重算。
"""
from __future__ import annotations

import io
import json
import wave
from pathlib import Path
from types import SimpleNamespace


def wav_bytes(seed: bytes = b"x") -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        payload = seed * 200
        stream.writeframes(payload[: len(payload) - (len(payload) % 2)])
    return buffer.getvalue()


class DurableRuntime:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.manager = SimpleNamespace(root=self.root)
        self.jobs_path = self.root / "jobs.json"
        self.ready_path = self.root / "ready"
        self.counter_file = self.root / "counter.json"

    def _jobs(self):
        try:
            return json.loads(self.jobs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    def _next(self):
        try:
            value = json.loads(self.counter_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            value = {"n": 0}
        value["n"] = int(value.get("n") or 0) + 1
        self.counter_file.write_text(json.dumps(value), encoding="utf-8")
        return f"job-{value['n']}"

    def submit(self, title, voice, overrides, texts):
        job = self._next()
        folder = self.root / job
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for index, text in enumerate(texts):
            path = folder / f"{index}.wav"
            path.write_bytes(wav_bytes(str(text).encode("utf-8") or b"x"))
            paths.append(str(path))
        jobs = self._jobs()
        jobs.append({"job": job, "title": title, "voice": voice, "texts": list(texts),
                     "paths": paths})
        self.jobs_path.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
        return job

    def progress(self, job_id):
        record = next((item for item in self._jobs() if item["job"] == job_id), None)
        if record is None:
            return {}
        if not self.ready_path.exists():
            return {"status": "running", "completed": 0,
                    "total": len(record["paths"]), "segments": []}
        return {"status": "done", "completed": len(record["paths"]),
                "total": len(record["paths"]),
                "segments": [{"idx": index, "status": "done", "audio": path,
                              "error": None}
                             for index, path in enumerate(record["paths"])]}

    def warm(self):
        return True

    def voices(self):
        return ["voice-1"]

    def set_batch_limit(self, value):
        pass

    def cancel(self, job_id):
        pass
