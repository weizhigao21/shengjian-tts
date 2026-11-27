"""被控端：在声笺界面里直接向主电脑拉取，不再需要浏览器和批处理。

一次接收就是一个会话，阶段明确：发现 → 等待允许 → 传输 → 校验/改写 → 完成。
每个阶段都能被界面问到「到哪了、还要多久、为什么停下」，也能被用户中途取消
（已收的字节保留在断点里）。
"""
from __future__ import annotations

from pathlib import Path
from collections import deque
import secrets
import threading
import time

from .client import (HandoffError, access_state, find_target, receive, request_access,
                     wait_pair)
from .discovery import PairRegistry
from .identity import hostname
from .protocol import (APPLYING, CHECKING, DENIED, DISCOVERING, DONE, EXPIRED, TRANSFERRING,
                       VERIFYING, WAITING)


class PullState:
    """一台被控电脑的接收任务；同一时刻只允许一个。"""

    def __init__(self, data_dir, install_dir, log=None):
        self.data_dir = Path(data_dir)
        if install_dir:
            self.install_dir = Path(install_dir)
        else:
            from ..runtime import frozen, project_root
            self.install_dir = project_root() if frozen() else Path.cwd()
        self.log = log or (lambda text: None)
        self.lock = threading.Lock()
        self.thread = None
        self.cancel = threading.Event()
        self._reset()

    def _reset(self):
        self.phase = "idle"
        self.error = ""
        self.error_code = ""
        self.host = ""
        self.port = 0
        self.name = ""
        self.files = 0
        self.bytes = 0
        self.done_bytes = 0
        self.files_total = 0
        self.files_done = 0
        self.current = ""
        self.waited = 0.0
        self.started = 0.0
        self.transfer_started = 0.0
        self.result = {}
        self.steps = []
        # 速度不能拿「总字节 ÷ 总耗时」算：总耗时里还包含发现和等允许的时间，
        # 刚开始时会显示成几百 KB/s，ETA 也就跟着离谱。只认最近几秒。
        self.samples = deque(maxlen=24)

    def status(self):
        with self.lock:
            elapsed = (time.time() - self.started) if self.started else 0.0
            speed, file_speed = self._rates()
            remain = max(self.bytes - self.done_bytes, 0)
            eta = (remain / speed) if speed > 1024 else 0.0     # 速度太低就别报了，纯属乱猜
            return {"phase": self.phase, "error": self.error, "error_code": self.error_code,
                    "host": self.host, "port": self.port, "name": self.name,
                    "files": self.files, "bytes": self.bytes, "done_bytes": self.done_bytes,
                    "files_total": self.files_total, "files_done": self.files_done,
                    "current": self.current, "speed": speed, "eta": eta,
                    "file_speed": file_speed,
                    "waited": self.waited, "elapsed": elapsed, "result": self.result,
                    "steps": list(self.steps)}

    def _rates(self):
        """最近几秒的字节速度与文件速度（调用方已持锁）。"""
        if len(self.samples) < 2:
            return 0.0, 0.0
        first, last = self.samples[0], self.samples[-1]
        span = last[0] - first[0]
        if span < 0.3:
            return 0.0, 0.0
        return max(last[1] - first[1], 0) / span, max(last[2] - first[2], 0) / span

    def _step(self, phase):
        with self.lock:
            if self.phase != phase:
                self.phase = phase
                if phase == TRANSFERRING:
                    self.transfer_started = time.time()
                    self.samples.append((self.transfer_started, 0, 0))
            self.steps.append({"at": round(time.time() - self.started, 1), "phase": phase})

    def start(self, host="", port=0, code="", wait=300):
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                return self.status()
            self._reset()
            self.phase = DISCOVERING
            self.started = time.time()
        self.cancel.clear()
        self.thread = threading.Thread(target=self._run, args=(host, port, code, wait),
                                       name="handoff-pull", daemon=True)
        self.thread.start()
        return self.status()

    # -- 主流程 -----------------------------------------------------------
    def _run(self, host, port, code, wait):
        try:
            target = None
            if host and port:
                # 手填了地址就不再碰 UDP：装在公共网络、或者被防火墙挡住广播的
                # 机器上，UDP 收不到，而 HTTP 往往还是通的。令牌由本机生成，
                # 主端收到 POST /request 会直接登记，不需要先听见广播。
                target = {"host": host, "port": int(port), "name": "", "files": 0,
                          "bytes": 0, "token": secrets.token_hex(8), "protocol": 2}
                self.log(f"按手填地址直连 {host}:{port}，跳过同网段广播。")
            else:
                self.log("正在同网段寻找正在分发的主电脑…")
                # 主电脑可能刚点「开始分发」、清单还在算：多等一会儿，别让人再点一次。
                target = find_target(host, deadline_seconds=max(20, min(wait, 60)),
                                     cancelled=self.cancel)
            if target is None:
                raise HandoffError("同网段没有找到正在分发的主电脑。请确认那台电脑的「设备间复制」"
                                   "已经就绪，并且两台电脑连在同一个路由器下。", "HANDOFF_NOT_FOUND")
            with self.lock:
                self.host, self.port = target["host"], int(target["port"])
                self.name = target.get("name") or target["host"]
                self.files, self.bytes = int(target.get("files") or 0), int(target.get("bytes") or 0)
            same_machine = self._is_self(self.host)
            if same_machine:
                self.log("注意：找到的就是这台电脑自己。同一份数据会再收一遍，"
                         "被占用的文件先存为 .incoming，重启后生效。")
            self.log(f"找到 {self.name}（{self.host}）：{self.files} 个文件 / {self.bytes / 1024 ** 3:.1f} GB")

            if not code:
                code = self._request(target, wait, retry_unreachable=not host)
            # 拿到授权之后还有一段没有进度可报的时间：核对本机已有文件要读一遍
            # 全部字节。先切到 checking，界面才不会显示成「正在接收 0%」。
            self._step(CHECKING)
            base = f"http://{self.host}:{self.port}/{code}"

            def progress(done, total, name):
                with self.lock:
                    self.done_bytes, self.bytes, self.current = done, total, name
                    self.samples.append((time.time(), done, self.files_done))

            def on_file(done, total, name):
                with self.lock:
                    self.files_done, self.files_total = done, total
                    self.samples.append((time.time(), self.done_bytes, done))

            result = receive(base, self.data_dir, self.install_dir, log=self.log,
                             overall=progress, cancelled=self.cancel,
                             # 收自己时路径本来就是对的，改写只会把本机配置改坏。
                             rewrite=not same_machine,
                             on_file=on_file, protocol=int(target.get("protocol") or 1),
                             on_phase=self._step)
            with self.lock:
                self.done_bytes = self.bytes = result.get("bytes", self.bytes)
                self.files_done = result.get("files_done", self.files_done)
                self.files_total = result.get("files_total", self.files_total)
                self.result = result
            self._step(DONE)
            self.log(f"完成：接收 {result['downloaded']} 个，跳过 {result['skipped']} 个。")
            if result.get("parked"):
                self.log("有文件正被这台电脑的声笺占用，已收为 .incoming，下次启动时自动换上。")
        except HandoffError as exc:
            with self.lock:
                self.phase, self.error = "error", str(exc)
                self.error_code = getattr(exc, "code", "") or "HANDOFF_FAILED"
            self.log(f"接收失败：{exc}")
        except Exception as exc:                       # noqa: BLE001 - 报给界面
            with self.lock:
                self.phase, self.error = "error", f"{type(exc).__name__}: {exc}"
                self.error_code = "HANDOFF_FAILED"
            self.log(f"接收失败：{exc}")

    def _request(self, target, wait, retry_unreachable=True):
        """登记请求并等主电脑点「允许」；被拒绝立刻返回，不拖到超时。

        ``retry_unreachable`` 只在自动发现这条路为真：主端可能刚点「开始分发」、
        HTTP 还没起来，多等一会儿是对的。手填地址时连不上就是填错了，等五分钟
        只会让人更困惑，所以那边直接报错。
        """
        self._step(WAITING)
        token = target.get("token") or ""
        label = f"{self._address()}（{hostname()}）" if self._address() else hostname()
        deadline = time.time() + wait
        registered = False
        code = ""
        while time.time() < deadline:
            if self.cancel.is_set():
                raise HandoffError("已取消这次接收。", "HANDOFF_CANCELLED")
            if not registered:
                try:
                    answer = request_access(self.host, self.port, token, label)
                except HandoffError as exc:
                    if getattr(exc, "code", "") != "HANDOFF_UNREACHABLE" or not retry_unreachable:
                        raise
                    # 主端还没监听：继续等，别让用户以为失败。
                    answer = {"state": "not-ready"}
                registered = answer.get("state") in ("pending", "approved")
                if answer.get("state") == "approved":
                    registered = True
                if answer.get("state") == "no-assets":
                    # 对方只开了连接、没整理资产。清单不会自己出现，等下去是白等。
                    raise HandoffError("主电脑已经开了连接，但这次没有准备程序与模型。"
                                       "请在那台电脑的「主仆模式 → 主电脑」里点「开始交接资产」，"
                                       "等它显示清单就绪后再来接收。", "HANDOFF_NO_ASSETS")
            answer = access_state(self.host, self.port, token) if registered else {}
            if not answer:
                answer = {}
            state = str(answer.get("state") or "")
            if answer.get("code"):
                code = answer["code"]
                break
            if state == DENIED:
                raise HandoffError("主电脑拒绝了这次接收。如果这是误操作，请在那边重新点「允许」。",
                                   "HANDOFF_DENIED")
            if state == EXPIRED:
                raise HandoffError("这次申请已经过期，请重新点「查找主电脑并接收」。", "HANDOFF_EXPIRED")
            with self.lock:
                self.waited = round(wait - (deadline - time.time()), 1)
            time.sleep(0.8)
        if not code:
            raise HandoffError("主电脑没有在规定时间内允许接入。请确认那台电脑的界面上点过「允许」。",
                               "HANDOFF_TIMEOUT")
        return code

    def _address(self):
        try:
            from .discovery import usable_addresses
            return (usable_addresses() or [""])[0]
        except Exception:            # noqa: BLE001 - 只是给主端看的标签
            return ""

    def stop(self):
        """只在阶段之间生效：正在传的文件会传完，避免留下半个文件。"""
        self.cancel.set()
        self.log("已请求停止；当前文件传完后结束。")

    @staticmethod
    def _is_self(host):
        """同一台电脑上点「接收」会发现自己：说清楚，别让人以为卡住了。

        不能只看 hostname 解析出来的地址——装了 Clash 之后自己的 TUN 地址
        （198.18.0.1）也算「我」，而那一个 hostname 里根本查不到。
        """
        if host.startswith(("127.", "198.18.", "198.19.")):
            return True
        from .discovery import local_addresses
        return host in local_addresses()

    def close(self):
        self.stop()
