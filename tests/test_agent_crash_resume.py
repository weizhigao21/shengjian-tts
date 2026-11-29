"""P1-3：真实进程被 kill 后重启，不重算已产出段，只补传缺项。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from test_dispatch import master_server, until  # noqa: F401 - fixture 由 pytest 注入

from voice_workbench.dispatch import protocol as p


ROOT = Path(__file__).resolve().parents[1]
CHILD = Path(__file__).with_name("agent_child.py")


def _spawn(root, state, status):
    return subprocess.Popen(
        [sys.executable, str(CHILD), str(root), "127.0.0.1",
         str(status["port"]), str(status["code"])],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _kill(proc):
    if proc.poll() is None:
        proc.kill()
    try:
        proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def test_a_killed_agent_resumes_the_same_job_without_recomputing(master_server, tmp_path):
    state, status = master_server
    state.hub.plan("作品", "voice-1", None, ["第一段", "第二段"], chunk=2, job="job-1")
    root = tmp_path / "slave"
    jobs = root / "jobs.json"
    marker = root / "dispatch" / "agent-state.json"
    ready = root / "ready"

    first = _spawn(root, state, status)
    try:
        until(lambda: jobs.is_file() and marker.is_file(), limit=30)
        assert len(json.loads(jobs.read_text(encoding="utf-8"))) == 1
        # 第一个进程还没算出结果就被 kill；模拟「算完了但没来得及传」：
        # 产出已经在 jobs.json 里，重启后的 Runtime 看到 ready 才会报 done。
        _kill(first)
        ready.touch()
        second = _spawn(root, state, status)
        try:
            until(lambda: state.hub.snapshot()["counts"][p.DONE] == 1, limit=30)
            snapshot = state.hub.snapshot()
            assert snapshot["counts"][p.DONE] == 1
            assert len(json.loads(jobs.read_text(encoding="utf-8"))) == 1, "续跑不能重新 submit"
            task = next(iter(state.hub.tasks.values()))
            assert task["received"] and len(task["received"]) == 2
            assert sorted(path.name for path in (state.hub.inbox / task["id"]).iterdir()) == [
                "0000.wav", "0001.wav"]
        finally:
            _kill(second)
    finally:
        if first.poll() is None:
            _kill(first)
