"""P2-1：同一台从机的多个执行槽各领一批，且不会互相顶掉。"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from test_dispatch import until, wav_bytes

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.agent import Agent
from voice_workbench.dispatch.hub import MasterHub
from voice_workbench.handoff import server as handoff_server


class HoldingRuntime:
    """生成后先停在 running，测试放行后才报告 done；用于观察两个槽同时在跑。"""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.release = threading.Event()
        self.jobs = {}
        self.counter = 0

    def submit(self, title, voice, overrides, texts):
        with self.lock:
            self.counter += 1
            job = f"hold-{self.counter}"
            paths = []
            for index, text in enumerate(texts):
                path = self.folder / f"{job}-{index}.wav"
                path.write_bytes(wav_bytes(str(text).encode("utf-8") or b"x"))
                paths.append(str(path))
            self.jobs[job] = {"title": title, "voice": voice, "texts": list(texts), "paths": paths}
            return job

    def progress(self, job_id):
        with self.lock:
            record = self.jobs.get(job_id)
        if record is None:
            return {}
        if not self.release.is_set():
            return {"status": "running", "completed": 0,
                    "total": len(record["paths"]), "segments": []}
        return {"status": "done", "completed": len(record["paths"]),
                "total": len(record["paths"]),
                "segments": [{"idx": index, "status": "done", "audio": path, "error": None}
                             for index, path in enumerate(record["paths"])]}

    def warm(self):
        return True

    def voices(self):
        return ["voice-1"]

    def set_batch_limit(self, value):
        pass

    def cancel(self, job_id):
        pass


def test_hub_gives_each_slot_its_own_run(tmp_path):
    hub = MasterHub(tmp_path, settings={"max_runs_per_peer": 2})
    hub.plan("作品", "voice-1", None, ["一", "二"], chunk=1, job="job-1")
    first = hub.poll("slave-a", "STUDIO", slot=0, max_runs=2)["run"]
    second = hub.poll("slave-a", "STUDIO", slot=1, max_runs=2)["run"]
    assert first and second and first["id"] != second["id"]
    assert first["slot"] == "0" and second["slot"] == "1"
    # 每个槽自己的幂等：再空手问一次，拿回同一批而不是第三批。
    again = hub.poll("slave-a", "STUDIO", slot=0, max_runs=2)["run"]
    assert again["id"] == first["id"] and again["epoch"] == first["epoch"]
    # 两个槽占满后，第三槽拿不到活。
    assert hub.poll("slave-a", "STUDIO", slot=2, max_runs=2)["run"] is None


@pytest.fixture
def multi_master(tmp_path):
    root = tmp_path / "master"
    root.mkdir(parents=True)
    (root / "config.json").write_text(json.dumps({
        "dispatch": {"max_runs_per_peer": 2},
    }), encoding="utf-8")
    state = handoff_server.HandoffState(root)
    state.start("batch")
    deadline = time.time() + 60
    while time.time() < deadline:
        status = state.status()
        if status["phase"] == "ready":
            break
        if status["phase"] == "error":
            raise AssertionError(status["error"])
        time.sleep(0.05)
    else:
        raise AssertionError("主端起不来")
    yield state, status
    state.stop()


def test_agent_pool_keeps_two_runs_in_flight(multi_master, tmp_path):
    state, status = multi_master
    state.hub.plan("作品", "voice-1", None, ["一", "二"], chunk=1, job="job-1")
    runtime = HoldingRuntime(tmp_path / "slave")
    agent = Agent(runtime, interval=0.05, timeout=5, max_runs=2)
    try:
        agent.start("127.0.0.1", status["port"], status["code"], "STUDIO")
        until(lambda: state.hub.snapshot()["counts"][p.RUNNING] == 2, limit=30)
        run_ids = {task["id"] for task in state.hub.tasks.values() if task["state"] == p.RUNNING}
        slots = {str(task.get("slot")) for task in state.hub.tasks.values()
                 if task["state"] == p.RUNNING}
        assert len(run_ids) == 2 and slots == {"0", "1"}
        snap = agent.snapshot()
        assert snap["max_runs"] == 2 and len(snap["runs"]) == 2
        runtime.release.set()
        until(lambda: state.hub.snapshot()["counts"][p.DONE] == 2, limit=30)
    finally:
        agent.stop()
