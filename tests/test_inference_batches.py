"""对外批量推理 API：其他程序不需要理解作品/代/任务池。"""
from __future__ import annotations

import time

from fastapi.testclient import TestClient

from test_service import ControlledRunner, wait_job
from voice_workbench.api import create_app


def test_batch_api_submits_waits_and_serves_audio(tmp_path):
    with TestClient(create_app(tmp_path / "data", ControlledRunner())) as client:
        response = client.post("/inference/batches", json={
            "voice_id": "default",
            "items": [{"id": "line-a", "text": "一"}, {"id": "line-b", "text": "二"}],
        })
        assert response.status_code == 202
        created = response.json()
        assert created["total"] == 2 and created["status"] in ("queued", "running")

        settled = client.post(f"/inference/batches/{created['batch_id']}/wait",
                              params={"timeout": 5})
        body = settled.json()
        assert body["status"] == "done" and body["timed_out"] is False
        assert [item["id"] for item in body["items"]] == ["line-a", "line-b"]
        assert all(item["audio_url"] for item in body["items"])

        audio = client.get(body["items"][0]["audio_url"])
        assert audio.status_code == 200 and audio.content[:4] == b"RIFF"

        # 临时执行任务不出现在「最近作品」。
        recent = client.get("/recent-works").json()
        assert all(item["id"] != created["batch_id"] for item in recent)


def test_batch_api_pause_cancel_and_resume(tmp_path):
    runner = ControlledRunner()
    runner.block.set()
    with TestClient(create_app(tmp_path / "data", runner)) as client:
        created = client.post("/inference/batches", json={
            "voice_id": "default",
            "items": [{"id": "a", "text": "一"}, {"id": "b", "text": "二"}],
        }).json()
        batch_id = created["batch_id"]
        manager = client.app.state.manager
        wait_job(manager.store.get, batch_id, ("running",))

        paused = client.post(f"/inference/batches/{batch_id}/pause").json()
        assert paused["paused"] is True

        runner.block.clear()
        wait_job(manager.store.get, batch_id, ("running", "queued"))
        time.sleep(0.2)
        still = client.get(f"/inference/batches/{batch_id}").json()
        assert still["status"] in ("running", "queued"), "暂停后不应整批跑完"
        assert any(item["state"] == "queued" for item in still["items"])

        resumed = client.post(f"/inference/batches/{batch_id}/resume").json()
        assert resumed["paused"] is False
        finished = client.post(f"/inference/batches/{batch_id}/wait",
                               params={"timeout": 5}).json()
        assert finished["status"] == "done"

        cancelled = client.post(f"/inference/batches/{batch_id}/cancel").json()
        assert cancelled["status"] in ("done", "cancelled")

        missing = client.get("/inference/batches/not-a-batch")
        assert missing.status_code != 200


def test_batch_api_rejects_blank_text(tmp_path):
    with TestClient(create_app(tmp_path / "data", ControlledRunner())) as client:
        response = client.post("/inference/batches", json={
            "voice_id": "default", "items": [{"text": "   "}],
        })
        assert response.status_code >= 400