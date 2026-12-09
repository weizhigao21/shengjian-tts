"""把 `Manager` 接到代理需要的两个动作上：交活、看进度。

代理不需要知道推理怎么跑，只需要「给我一个 job_id」和「这个 job 到哪了」。
这两件事在 `Manager` 里都已经有，这里只做形状适配，不复制任何逻辑——
一旦这里开始自己判断状态，就等于给队列加了第二份真相。
"""
from __future__ import annotations

import time
from pathlib import Path


class ManagerRuntime:
    def __init__(self, manager, prefix: str = "[主电脑] "):
        self.manager = manager
        # 前缀是给人看的来源标记：从机库里应该一眼看出这条是别人派来的。
        # 自测用空前缀，否则标题会变成「[主电脑] [自测] …」，两次前缀等于没说。
        self.prefix = prefix
        self._batch_limit = 0          # 主端下发的每批条数（0 = 没下发过）
        self._voices: list[str] | None = None
        self._voices_at = 0.0

    def voices(self):
        """这台电脑真正能接的音色 id；读不到配置时返回 None（＝不知道）。

        为什么要报给主端：缺音色的从机如果照旧领活，会在提交那一刻抛
        `VOICE_NOT_FOUND`，主端白扣三次尝试再把那一段标成 failed。先报清单，
        主端就只把做得了的活派过来。

        缓存 30 秒：认领每 2 秒一次，而 `config.voices()` 要读一遍 config.json
        再跑模板推导。交接完资产本来就要重启程序，不怕缓存过期。
        """
        now = time.monotonic()
        if now - self._voices_at < 30.0:
            return self._voices
        try:
            # 模板（is_template）没有参考音频，提交时会被判 VOICE_NOT_FOUND，
            # 报成「能做」等于把必然失败的任务领回来。
            self._voices = sorted({str(item.get("id")) for item in self.manager.config.voices()
                                   if item.get("id") and not item.get("is_template")})
        except Exception:                      # noqa: BLE001 - 配置读不出来不该让认领挂掉
            self._voices = None
        self._voices_at = now
        return self._voices

    def submit(self, title: str, voice: str, overrides: dict | None, texts) -> str:
        segments = [{"text": str(text)} for text in texts]
        # 固定走批量后端（不可用时自动回退原生）。为什么不能是 auto：
        # 批量的启动门槛是 `min_batch_size`（生产配置里是 6），而派活任务默认只有
        # 4 条——`claim_batch` 凑不满 6 条就返回空，整条悄悄落到原生引擎逐条生成，
        # 慢 5–10 倍且没有任何报错。指定 batch 后门槛降为 2，4 条也能成批。
        # dispatch_hidden：这类临时计算任务不是作品，执行端的「最近作品」
        # 列表不显示——派一批 100 段会把列表刷满一屏（用户报过这个 bug）。
        # 生成、缓存、回填全部照旧；音频照旧进内容寻址缓存供重派时复用。
        return self.manager.submit(f"{self.prefix}{title}", voice, segments,
                                   overrides=overrides or None, inference_mode="batch",
                                   dispatch_hidden=True)

    def progress(self, job_id: str) -> dict:
        job = self.manager.store.get(job_id)
        if job is None:
            return {"status": "failed", "completed": 0, "total": 0, "segments": [],
                    "error": {"message": "任务在这台电脑上找不到了"}}
        segments = job.get("segments") or []
        states = {item["status"] for item in segments}
        if segments and states == {"done"}:
            status = "done"
        elif "cancelled" in states:
            status = "cancelled"
        elif "failed" in states and states <= {"failed", "cancelled", "done"}:
            status = "failed"
        else:
            status = "running" if "running" in states else "queued"
        # `inference`（用了哪个后端）与 `generation_seconds` 随回执带给主端：
        # 没有它们，「从机到底跑没跑批量、一条几秒」就只能去从机的日志里翻。
        #
        # `audio` 必须是**能打开的完整路径**：账本里存的是裸文件名（音频放在
        # `data\audio` 或临时目录），而消费方（自测、从机代理回传）拿到的是
        # `Path(audio).is_file()`——裸名相对进程工作目录解析，永远 False，
        # 于是「生成成功却交不回去」，界面上只有一句「音频文件不在磁盘上」。
        # 单测的 FakeRuntime 给的是全路径，正好把这个坑盖到真机才炸。
        root = self.manager.root
        # 阶段：从本机槽位里取（loading/generating）。主端靠它区分「在加载模型」
        # 与「在生成」——否则冷启动的几十秒只会显示成 0/N 的静止画面。
        phases = {}
        active = getattr(self.manager, "active", None) or {}
        for slot in active.values():
            if slot.get("job_id") == job.get("id"):
                phases[(slot["job_id"], slot["index"])] = str(slot.get("phase") or "")
        rank = {"loading": 0, "generating": 1}
        boss = max((p for p in phases.values() if p in rank), key=lambda v: rank[v], default="")
        resolved = []
        for item in segments:
            audio = item.get("audio")
            if audio and not Path(str(audio)).is_absolute():
                folder = (self.manager.workflow_audio.root
                          if item.get("audio_storage") == "temporary" else root / "audio")
                audio = str(folder / audio)
            resolved.append({"idx": item["idx"], "status": item["status"],
                             "audio": audio, "error": item.get("error"),
                             "inference": item.get("inference"),
                             "phase": phases.get((job.get("id"), item["idx"]), ""),
                             "seconds": item.get("generation_seconds")})
        return {"status": status, "completed": job.get("completed", 0), "total": job.get("total", 0),
                "phase": boss, "segments": resolved}

    def warm(self) -> bool:
        """本机批量模型是否已经加载（主端设备卡上的暖机/冷启动标记）。"""
        try:
            return bool(self.manager.batch.status(compact=True).get("loaded"))
        except Exception:                  # noqa: BLE001 - 读不到就当冷
            return False

    def set_batch_limit(self, size) -> bool:
        """主端在设备卡上设的「每批 N 条」：写入本机批量后端。返回是否真的变了。"""
        try:
            value = int(size or 0)
        except (TypeError, ValueError):
            return False
        if not 1 <= value <= 8 or value == self._batch_limit:
            return False
        apply = getattr(getattr(self.manager, "batch", None), "set_max_batch", None)
        if apply is None:
            return False
        apply(value)
        self._batch_limit = value
        return True

    def cancel(self, job_id: str):
        # 这里必须走 Manager.cancel，而不是只改 store 状态：
        # Manager.cancel 会 set 当前批的 cancelled 事件并 interrupt 批处理进程。
        # 只调 store.cancel 的话，从机账本上的行变成 cancelled，但 GPU 上的
        # 这一批仍会算完；跑完 finish 更新 0 行，音频变成无引用的缓存文件。
        cancel = getattr(self.manager, "cancel", None)
        if callable(cancel):
            cancel(job_id)
            return
        # 轻量宿主（自测/旧测试替身）只实现了账本：退回到原路径，别让停止
        # 自测因为宿主没有完整 Manager 而直接 failed。
        self.manager.store.cancel(job_id)


__all__ = ["ManagerRuntime"]
