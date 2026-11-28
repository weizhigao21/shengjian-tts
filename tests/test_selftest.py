"""自测：50 条文本真的走一遍「入池 → 领活 → 批量 → 回传」。

不碰 GPU：`Manager` 被压成一个只有四个面的替身（音色、批量设置、submit、
store.get），自测内部那套循环仍然是真的——它并不知道自己在跟替身说话。
真机跑 50 条留给 `artifacts/run-selftest.py`。
"""
from __future__ import annotations

import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

from voice_workbench.dispatch import protocol as p
from voice_workbench.dispatch.selftest import CORPUS, SelfTest, _corpus


def until(predicate, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("等待超时")


class FakeManager:
    """自测真正用到的那几个面。submit 同步完成，progress 一次就返回 done。"""

    def __init__(self, root, voices=None, max_batch=8, fail_submit="", slow=0.0):
        self.root = Path(root)
        self.audio = self.root / "audio"
        self.audio.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, list] = {}
        self.submitted: list[dict] = []
        self.fail_submit = fail_submit
        self.slow = float(slow)
        self.lock = threading.Lock()
        self.config = SimpleNamespace(voices=lambda: (
            [{"id": "v1", "name": "测试音色"}] if voices is None else voices))
        self.batch = SimpleNamespace(
            settings=SimpleNamespace(max_batch_size=max_batch),
            status=lambda compact=False: {"ready": True, "reason": ""})
        self.store = SimpleNamespace(get=self.get,
                                     cancel=lambda job_id, generation=None: None)

    def submit(self, title, voice, segments, overrides=None, inference_mode="auto", dispatch_hidden=False):
        # 派活与自测共用 ManagerRuntime：任务固定带 inference_mode="batch"，
        # 不然凑不满 min_batch_size 时会整条悄悄落回原生引擎。
        if self.slow:
            time.sleep(self.slow)
        if self.fail_submit:
            raise RuntimeError(self.fail_submit)
        with self.lock:
            jid = f"j{len(self.jobs) + 1}"
            # 每批的 batch_seconds 必须不同：自测靠「同一批的段共享同一个耗时」
            # 来把段归并成批，全都一样时 7 批会被算成 1 批。
            seconds = round(0.5 + len(self.jobs) * 0.01, 3)
            items = []
            for idx, segment in enumerate(segments):
                path = self.audio / f"{jid}-{idx}.wav"
                with wave.open(str(path), "wb") as audio:
                    audio.setnchannels(1)
                    audio.setsampwidth(2)
                    audio.setframerate(16000)
                    audio.writeframes(bytes([idx % 251]) * 64)
                items.append({"idx": idx, "status": "done", "audio": str(path), "error": None,
                              "inference": {"backend": "qwen3_batch",
                                            "batch_size": len(segments),
                                            "batch_seconds": seconds,
                                            "talker_mode": "graph",
                                            "predictor_mode": "fixed"}})
            self.jobs[jid] = items
            self.submitted.append({"title": title, "voice": voice, "count": len(segments),
                                   "inference_mode": inference_mode})
        return jid

    def get(self, job_id, **_):
        items = self.jobs.get(job_id) or []
        return {"segments": items,
                "completed": sum(item["status"] == "done" for item in items),
                "total": len(items)}


def test_fifty_items_go_through_the_pool_and_come_back(tmp_path):
    m = FakeManager(tmp_path)
    test = SelfTest(m)
    test.start(count=50, chunk=8)
    until(lambda: test.snapshot()["state"] in ("done", "failed"))
    snap = test.snapshot()
    assert snap["state"] == "done", snap["error"]
    assert all(item["inference_mode"] == "batch" for item in m.submitted), \
        "派活与自测的任务必须固定走批量后端，否则凑不满门槛就落回原生引擎"
    summary = snap["summary"]
    assert summary["ok"] == 50 and summary["failed"] == 0
    # 50 条按 8 条一单切成 7 单（6×8 + 1×2），全部交回。
    assert summary["tasks"] == 7 and summary["finished"] == 7
    assert [item["count"] for item in m.submitted] == [8] * 6 + [2]
    # 回传的 50 段都过了 sha256 校验并落在池子的 inbox 里。
    assert summary["files"] == 50
    assert len(list((tmp_path / "dispatch" / "selftest" / "inbox").rglob("*.wav"))) == 50
    # 结论里必须能看出「走的是批量、图加速开着」——只看总耗时会漏掉退回原生引擎。
    assert summary["backend"] == "qwen3_batch"
    assert summary["talker"] == "graph"
    assert summary["predictor"] == "fixed"
    assert summary["batches"] == 7
    assert summary["batch_avg"] == 7.1
    assert snap["done"] == 50 and snap["percent"] == 100


def test_texts_are_unique_so_the_batch_cache_does_not_fake_the_timing():
    """重复文本会命中批量缓存，第二轮几乎瞬完，量出来的耗时就不是推理的。"""
    texts = _corpus(50)
    assert len(texts) == 50
    assert len(set(texts)) == 50
    assert len(set(CORPUS)) == len(CORPUS)
    # 超过语料长度时也要保持唯一，否则自测跑 100 条会有一半是缓存。
    assert len(set(_corpus(100))) == 100


def test_chunk_follows_the_configured_batch_size(tmp_path):
    m = FakeManager(tmp_path, max_batch=2)
    test = SelfTest(m)
    test.start(count=10)
    until(lambda: test.snapshot()["state"] in ("done", "failed"))
    snap = test.snapshot()
    assert snap["chunk"] == 2
    assert snap["summary"]["tasks"] == 5
    assert [item["count"] for item in m.submitted] == [2] * 5


def test_a_failing_submit_stops_after_the_first_task(tmp_path):
    """第一单就失败时继续跑只是白白占用显卡——池子里剩下的不该被动。"""
    m = FakeManager(tmp_path, fail_submit="这台电脑还没有这个音色")
    test = SelfTest(m)
    test.start(count=50, chunk=8)
    until(lambda: test.snapshot()["state"] in ("failed", "blocked"))
    snap = test.snapshot()
    assert snap["state"] == "failed"
    assert "提交失败" in snap["error"] and "音色" in snap["error"]
    assert snap["finished"] == 0
    assert m.jobs == {}, "第一单都没交出去，后面的 6 单不该被提交"
    # 失败的那单会因为「重派上限未到」回到队列，所以池子里仍是 7 单，一条都没完成。
    assert snap["counts"][p.DONE] == 0


def test_without_any_voice_it_says_how_to_get_one(tmp_path):
    m = FakeManager(tmp_path, voices=[])
    test = SelfTest(m)
    test.start(count=10)
    until(lambda: test.snapshot()["state"] in ("blocked", "failed"))
    snap = test.snapshot()
    assert snap["state"] == "blocked"
    assert "设备间复制" in snap["error"]
    assert snap["summary"] is None and snap["counts"][p.QUEUED] == 0


def test_stop_leaves_the_run_in_a_stopped_state(tmp_path):
    m = FakeManager(tmp_path, slow=0.4)
    test = SelfTest(m)
    test.start(count=50, chunk=8)
    until(lambda: test.snapshot()["state"] == "running")
    test.stop(wait=5.0)
    snap = test.snapshot()
    assert snap["state"] == "stopped"
    assert snap["finished"] == 0


def test_local_api_reports_an_idle_selftest(tmp_path):
    """入口只需要「还没跑过」这一个答案；真跑 50 条不能由 GET 触发。"""
    from fastapi.testclient import TestClient
    from voice_workbench.api import create_app

    with TestClient(create_app(tmp_path)) as client:
        answer = client.get("/handoff/selftest").json()
        assert answer["state"] == "idle"
        assert answer["count"] == 0 and answer["done"] == 0
        assert answer["counts"][p.QUEUED] == 0
