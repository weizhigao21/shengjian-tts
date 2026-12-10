"""批与批之间的流水线：显卡在算第 N 批时，把第 N+1 批先领好、备齐。

单独一个线程只做「备货」：领活、核对载荷、查结果缓存，**从不碰管道**。写请求和
收结果都留在批线程里，所以同一根管道上永远只挂着一条未回请求，worker 吐结果的
顺序就是请求的顺序，不需要给协议加序号，也不会出现两个线程抢同一批答案。
"""
import os
import threading
import time


DISABLED = ("0", "false", "off", "no")


def pipeline_enabled():
    """总开关：SHENGJIAN_BATCH_PIPELINE=0 退回一步一批的老节奏。"""
    return os.environ.get("SHENGJIAN_BATCH_PIPELINE", "1").strip().lower() not in DISABLED


class BatchPipeline:
    def __init__(self, manager):
        self.manager = manager
        self.item = None                    # 已经备好的下一批
        self.guard = threading.Lock()       # 只管 item/need 这几个字段，不含 IO
        self.need = threading.Event()       # 批线程：显卡忙起来了，去备下一批
        self.halt = threading.Event()
        self.thread = None
        self.reason = ""                    # 最近一次为什么没备成
        self.ready_at = 0.0
        self.prepared = 0                   # 成功备好的批次数
        self.dropped = 0                    # 备好了但没用上的批次数

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._loop, name="batch-prefetch", daemon=True)
        self.thread.start()

    def stop(self):
        """收摊：线程退出，手里备着的批退回队列，别把行卡在 running。"""
        self.halt.set()
        self.need.set()

    def request(self):
        """批线程每交出去一批就叫一次；手里还有货就不重复领。"""
        if not pipeline_enabled() or self.halt.is_set():
            return
        with self.guard:
            if self.item is not None:
                return
        self.need.set()

    def peek(self):
        """看一眼有没有备好的批（不取走）。队列线程空闲时用它在开算前接手。"""
        with self.guard:
            return self.item

    def take(self):
        """批线程取货。取走即空出位置，立刻让它去备再下一批。"""
        with self.guard:
            item, self.item = self.item, None
            self.ready_at = 0.0
            if item is None:
                return None
        self.need.set()
        return item

    def discard(self, prepared, reason=""):
        """预取批没用上：放回队列，并从手里摘掉。

        「摘掉」这步不能省：调用方可能是取走之后才发现不能用（交接复查失败），
        也可能是手里还压着就直接作废（空闲接手、停机收尾）。后者如果不摘，
        队列线程会一遍一遍看到同一批，反复 requeue 打转。
        """
        with self.guard:
            if self.item is prepared:
                self.item = None
                self.ready_at = 0.0
        self.manager.requeue_batch(prepared)
        self.dropped += 1
        self.reason = f"未用上（{reason}）"

    def drain(self):
        """停机收尾：手里备着的批不会被任何线程取走，必须自己归还。"""
        with self.guard:
            item, self.item = self.item, None
        if item is not None:
            self.discard(item, 'shutdown')

    def snapshot(self):
        with self.guard:
            item = self.item
            return {"enabled": pipeline_enabled(),
                    "ready": bool(item),
                    "job_id": item["job"]["id"] if item else "",
                    "indices": [int(i["idx"]) for i in item["items"]] if item else [],
                    "age_seconds": round(time.time() - self.ready_at, 2) if (item and self.ready_at) else None,
                    "prepared": self.prepared, "dropped": self.dropped, "reason": self.reason}

    def _loop(self):
        while not self.halt.is_set():
            self.need.wait(1.0)
            self.need.clear()
            if self.halt.is_set():
                break
            with self.guard:
                if self.item is not None:
                    continue
            if not pipeline_enabled():
                self.reason = "已关闭（SHENGJIAN_BATCH_PIPELINE）"
                continue
            try:
                prepared = self.manager.prefetch_batch()
            except Exception as exc:              # 预取失败绝不能影响正在跑的那批
                prepared = None
                self.reason = f"{type(exc).__name__}: {exc}"[:160]
            if prepared is None:
                time.sleep(0.2)                   # 没货可备：别空转把 CPU 抬起来
                continue
            with self.guard:
                self.item = prepared
                self.ready_at = time.time()
                self.prepared += 1
                self.reason = ""
