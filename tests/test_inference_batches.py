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


def test_batch_api_request_id_is_idempotent(tmp_path):
    with TestClient(create_app(tmp_path / "data", ControlledRunner())) as client:
        payload = {
            "voice_id": "default",
            "request_id": "program-a-batch-001",
            "items": [{"id": "line-a", "text": "一"}, {"id": "line-b", "text": "二"}],
        }
        first = client.post("/inference/batches", json=payload)
        second = client.post("/inference/batches", json=payload)
        assert first.status_code == second.status_code == 202
        assert second.json()["batch_id"] == first.json()["batch_id"]

        other = client.post("/inference/batches", json={**payload, "request_id": "program-a-batch-002"})
        assert other.json()["batch_id"] != first.json()["batch_id"]

        conflict = client.post("/inference/batches", json={
            **payload, "items": [{"id": "line-a", "text": "换了一段"}]})
        assert conflict.status_code == 400
        assert conflict.json()["error"]["code"] == "BATCH_REQUEST_CONFLICT"

        bad = client.post("/inference/batches", json={**payload, "request_id": "含 空格"})
        assert bad.status_code == 422


def test_batch_api_global_control_pause_drain_and_abort(tmp_path):
    runner = ControlledRunner()
    runner.block.set()
    with TestClient(create_app(tmp_path / "data", runner)) as client:
        created = client.post("/inference/batches", json={
            "voice_id": "default", "request_id": "global-control-1",
            "items": [{"id": "a", "text": "一"}, {"id": "b", "text": "二"}],
        }).json()
        batch_id = created["batch_id"]
        manager = client.app.state.manager
        wait_job(manager.store.get, batch_id, ("running",))

        paused = client.post("/inference/control", json={"action": "pause", "hard": False}).json()
        assert paused["paused"] is True
        assert client.get(f"/inference/batches/{batch_id}").json()["paused"] is True

        # 暂停期间新提交的批次也必须按住，不能从快照外面插队跑。
        held = client.post("/inference/batches", json={
            "voice_id": "default", "items": [{"text": "暂停期间的新批次"}],
        }).json()
        assert held["paused"] is True and held["status"] == "queued"
        assert all(item["queue_paused"] for item in manager.store.get(held["batch_id"])["segments"])

        client.post("/inference/control", json={"action": "drain"})
        rejected = client.post("/inference/batches", json={
            "voice_id": "default", "items": [{"text": "新批次"}],
        })
        assert rejected.status_code == 400
        # 同一个幂等键仍可取回原批次，排空不惩罚重试。
        replay = client.post("/inference/batches", json={
            "voice_id": "default", "request_id": "global-control-1",
            "items": [{"id": "a", "text": "一"}, {"id": "b", "text": "二"}],
        })
        assert replay.status_code == 202 and replay.json()["batch_id"] == batch_id

        resumed = client.post("/inference/control", json={"action": "resume"}).json()
        assert resumed["paused"] is False
        client.post("/inference/control", json={"action": "abort"})
        assert wait_job(manager.store.get, batch_id, ("cancelled",))["status"] == "cancelled"


def test_batch_api_lists_hidden_batches(tmp_path):
    runner = ControlledRunner()
    runner.block.set()
    with TestClient(create_app(tmp_path / "data", runner)) as client:
        a = client.post("/inference/batches", json={
            "voice_id": "default", "request_id": "list-a",
            "items": [{"text": "一"}, {"text": "二"}],
        }).json()["batch_id"]
        b = client.post("/inference/batches", json={
            "voice_id": "default", "request_id": "list-b",
            "items": [{"text": "三"}],
        }).json()["batch_id"]
        listed = client.get("/inference/batches").json()["batches"]
        assert {row["batch_id"] for row in listed} == {a, b}
        assert all("items" not in row for row in listed)
        assert client.get("/inference/batches?limit=1").json()["batches"]
        assert client.get("/inference/batches?active_only=true").json()["batches"]


def test_batch_api_delete_removes_hidden_job_but_not_user_work(tmp_path):
    runner = ControlledRunner()
    runner.block.set()
    with TestClient(create_app(tmp_path / "data", runner)) as client:
        created = client.post("/inference/batches", json={
            "voice_id": "default", "items": [{"text": "一"}, {"text": "二"}],
        }).json()
        batch_id = created["batch_id"]
        manager = client.app.state.manager
        wait_job(manager.store.get, batch_id, ("running",))

        deleted = client.delete(f"/inference/batches/{batch_id}")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert client.get(f"/inference/batches/{batch_id}").status_code == 404
        assert client.delete(f"/inference/batches/{batch_id}").status_code == 404

        user_job = manager.store.create("用户作品", {"id": "default"}, "fp", [{"text": "保留"}])
        assert client.delete(f"/inference/batches/{user_job}").status_code == 404


def test_batch_api_rejects_blank_text(tmp_path):
    with TestClient(create_app(tmp_path / "data", ControlledRunner())) as client:
        response = client.post("/inference/batches", json={
            "voice_id": "default", "items": [{"text": "   "}],
        })
        assert response.status_code >= 400