"""ServiceController responsibilities, composed by the owning Qt widget."""
from __future__ import annotations
import os
import subprocess
import time
from pathlib import Path
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QMenu
from ...config import PROJECT_ROOT
from ...runtime import service_command, service_executable
from ...service_status import port_conflict, startup_failure
from ...services.port_guard import release
from ..api_client import checked


SERVICE_LOG_LIMIT = 10 * 1024 * 1024
SERVICE_LOG_KEEP = 3
# 冷启动时服务要一两秒才监听端口；这段窗口内的 10061 是正常的，不写进日志。
SERVICE_STARTUP_GRACE = 30.0


def rotate_service_log(data_dir, limit: int = SERVICE_LOG_LIMIT, keep: int = SERVICE_LOG_KEEP):
    """服务日志只在**启动服务**时轮转一次，按大小封顶。

    为什么不用 RotatingFileHandler：写这个文件的是子进程 stdout 的重定向，
    不是 Python logging——轮转只能发生在「打开文件之前」。为什么够用：
    一次会话内日志最多涨几十 MB（实测 5 小时 117 MB），启动时轮转一轮就
    封住了无限增长。保留 `keep` 份旧日志，排查跨天问题仍有得看。
    """
    path = Path(data_dir) / "logs" / "service.log"
    try:
        if not path.exists() or path.stat().st_size < limit:
            return
        for index in range(keep - 1, 0, -1):
            older = path.with_name(f"service-{index}.log")
            newer = path.with_name(f"service-{index + 1}.log")
            if older.exists():
                older.replace(newer)      # service-1 → service-2：从新往旧腾位置
        path.rename(path.with_name("service-1.log"))
    except OSError:
        # 轮转失败不拦启动：大不了这份日志继续长，下次再收。
        pass


class ServiceController:
    def _existing_service(self, value):
        self.connecting_service = False
        self.reconnect_button.setEnabled(True)
        if value.get("service") != "local-voice-workbench":
            self.show_error(f"端口 {self.port} 上运行的是其他程序，声笺不会结束它。请关闭后点击「重新连接」。")
            return
        if Path(value["data_dir"]).resolve() != self.data_dir:
            self.show_error("该端口上的服务使用另一个数据目录。请用对应 --data-dir 启动界面。")
            return
        if (not value.get('batch_setup_sources') or not {"reference_library", "generation_options", "work_generations", "asset_management", "voice_discovery", "engine_verification", "workflow_record_only", "engine_updates", "model_updates", "engine_download_sources"}.issubset(value.get("capabilities", []))):
            self.show_error("本地服务仍是旧版本。请关闭旧程序及独立运行的语音服务，再重新启动。")
            return
        self.ready = True
        self.poll()

    def service_banner_clicked(self):
        if self.ready:
            self.navigate(2)
            self.service_log.setFocus()
            self.statusBar().showMessage("已打开工作流联动与服务诊断。", 3500)
            return
        menu = QMenu(self)
        reconnect = menu.addAction("重新连接本地服务")
        logs = menu.addAction("查看服务日志")
        menu.setMinimumWidth(180)
        chosen = menu.exec(self.banner.mapToGlobal(self.banner.rect().bottomLeft()))
        if chosen == reconnect:
            self.reconnect_service()
        elif chosen == logs:
            self.navigate(2)
            self.service_log.setFocus()

    def reconnect_service(self):
        if self.connecting_service or self.closing:
            return
        if self.owns_service and self.process and self.process.poll() is None:
            self.poll()  # A running service must not be duplicated or interrupted.
            return
        if self.process and self.process.poll() is not None:
            self.process = None
            self.owns_service = False
        self.connecting_service = True
        self.service_launch_error = None
        self.service_blocked = False
        self.reconnect_button.setEnabled(False)
        self.set_service_state("正在连接…", "connecting")
        self.call(lambda c: checked(c.get("/health")), self._existing_service, self._start_service)

    def _start_service(self, message):
        """Clear a verified leftover on the port, then launch."""
        if self.process and self.process.poll() is None:
            return
        self.connecting_service = True
        self.service_launch_error = None
        self.service_blocked = False
        self.reconnect_button.setEnabled(False)
        self.set_service_state("正在检查端口…", "connecting")
        port, data_dir = self.port, self.data_dir
        # Notes are collected on the worker thread and appended on this one:
        # the log widget may only be written from the GUI thread.
        notes = []
        self.call_task(
            lambda: release(port, data_dir, service_executable(), log=notes.append),
            lambda result: self._after_port_check(result, notes), self._port_check_failed)

    def _port_check_failed(self, message):
        """A probe that crashed must not block the launch it was guarding."""
        self.connecting_service = False
        self.reconnect_button.setEnabled(True)
        self.service_log.append("端口检查失败，按空闲处理：" + str(message))
        self._launch_service()

    def _after_port_check(self, result, notes=()):
        self.connecting_service = False
        self.reconnect_button.setEnabled(True)
        for note in notes:
            self.service_log.append(note)
        if result.occupant is not None:
            title, detail = port_conflict(result.occupant, self.port)
            self.ready = False
            self.service_blocked = True
            self.service_launch_error = f"{title}\n{detail}"
            self.service_log.append(f"{title}：{result.occupant.exe or '无进程'}")
            self.set_service_state(title, "failed")
            self.banner.setToolTip(f"{title}\n{detail}\n{self.url}")
            return
        self._launch_service()

    def _launch_service(self):
        try:
            if self.process and self.process.poll() is None:
                return
            self.process = None
            self.owns_service = False
            self.data_dir.mkdir(parents=True, exist_ok=True)
            (self.data_dir / "logs").mkdir(exist_ok=True)
            if self.process_log:
                self.process_log.close()
            self._rotate_service_log()
            self.process_log = (self.data_dir / "logs" / "service.log").open("ab")
            self.process_log.seek(0, os.SEEK_END)
            self.log_offset = self.process_log.tell()
            self.service_output_text = ""
            environment = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYINSTALLER_RESET_ENVIRONMENT="1")
            self.process = subprocess.Popen(service_command(self.port, self.data_dir),
                cwd=PROJECT_ROOT, stdout=self.process_log, stderr=subprocess.STDOUT, env=environment,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.owns_service = True
            self.ready = False
            self.started_at = time.monotonic()
            self.last_connection_error = None
            self.set_service_state("服务启动中…", "connecting")
            QTimer.singleShot(200, self.poll)
        except Exception as exc:
            self.started_at = None
            self.service_launch_error = str(exc)
            self.service_log.append("启动进程失败：" + str(exc))
            self.set_service_state("服务启动失败", "failed")
            self.banner.setToolTip(str(exc) + "\n点击查看重新连接与服务日志")
            if self.process_log:
                self.process_log.close()
        finally:
            self.connecting_service = False
            self.reconnect_button.setEnabled(True)

    def _rotate_service_log(self):
        """启动服务前轮转一次；复用模块级实现，避免两份方向相反的代码。

        这里曾复制过一份轮转逻辑，移动方向写反（把 service-3 搬到 service-2），
        结果是旧备份被反向覆盖，`keep=3` 实际只剩一份。轮转规则只留一处。
        """
        rotate_service_log(self.data_dir, SERVICE_LOG_LIMIT, SERVICE_LOG_KEEP)

    def _service_output(self):
        path = self.data_dir / "logs" / "service.log"
        if self.owns_service and path.is_file():
            with path.open("rb") as stream:
                stream.seek(self.log_offset)
                content = stream.read(65536)
                self.log_offset = stream.tell()
            if content:
                output = content.decode("utf-8", errors="replace")
                self.service_output_text = (self.service_output_text + output)[-32768:]
                self.service_log.append(output.strip())

    def _service_failed(self):
        self.ready = False
        text, detail = startup_failure(self.service_output_text, self.port, self.process.returncode)
        self.set_service_state(text, "failed")
        self.banner.setToolTip(f"{text}\n{detail}\n{self.url}\n工作流联动 → 服务日志")

    def poll(self):
        if self.service_blocked:
            # The port belongs to someone else; polling would only rewrite the banner.
            return
        self._service_output()
        if self.service_launch_error and not self.connecting_service:
            self.ready = False
            self.set_service_state("服务启动失败", "failed")
            self.banner.setToolTip(f"{self.service_launch_error}\n点击查看重新连接与服务日志")
            return
        if self.owns_service and self.process and self.process.poll() is not None:
            self._service_failed()
            return
        if self.polling:
            return
        self.polling = True
        selected = self.selected_job
        def fetch(client):
            health = checked(client.get("/health"))
            if health.get("service") != "local-voice-workbench" or Path(health["data_dir"]).resolve() != self.data_dir:
                raise RuntimeError("端口上的服务与当前项目不匹配")
            if (not health.get('batch_setup_sources') or not {"generation_options", "work_generations", "asset_management", "dialogue_editor", "dialogue_audio_scope", "fixed_creation_type", "engine_download_sources"}.issubset(health.get("capabilities", []))):
                raise RuntimeError("语音服务版本过旧，请关闭旧窗口及独立运行的旧服务后重新启动。")
            response = client.get(f"/jobs/{selected}") if selected else None
            job = checked(response) if response and response.status_code != 404 else None
            recent = client.get("/recent-works")
            if recent.status_code == 404:
                recent = client.get("/jobs")
            return health, checked(client.get("/voices")), checked(recent), job, checked(client.get("/references"))
        def failed(message):
            self.polling = False
            if self.owns_service and self.process and self.process.poll() is not None:
                self._service_output()
                self._service_failed()
                return
            # 刚拉起的服务还在监听前（PyInstaller 冷启动约 1–3 秒），此时 10061
            # 是启动过程而不是故障：保持「服务启动中…」，日志里不写失败行。
            if (self.owns_service and not self.ready and self.started_at is not None
                    and time.monotonic() - self.started_at < SERVICE_STARTUP_GRACE):
                self.set_service_state("服务启动中…", "connecting")
                return
            self.ready = False
            self.set_service_state("未连接本地服务", "failed")
            self.banner.setToolTip(str(message) + "\n点击查看重新连接与服务日志")
            if getattr(self, "last_connection_error", None) != str(message):
                self.service_log.append("连接服务失败：" + str(message))
                self.last_connection_error = str(message)
        self.call(fetch, self.render, failed)

    def render(self, values):
        self.polling = False
        was_ready = self.ready
        self.ready = True
        self.last_connection_error = None
        health, voices, jobs, job = values[:4]
        self.inference_status.bind(health)
        self.references = values[4] if len(values) > 4 else [{"id": v["id"], "name": v["name"],
            "reference_audio": v["reference_audio"], "reference_text": v.get("reference_text", ""), "duration": 0}
            for v in voices if v.get("reference_audio")]
        # Work history must not wait for model/library widgets to bind.
        self.render_jobs(jobs)
        current = health.get("current")
        # 「队列 N」是未完成的**作品**数（jobs 里 queued/running 的条数），
        # 不是段数、也不是正在跑的个数——写清楚，免得看着像卡了 N 个任务。
        self.set_service_state("●  正在处理音频" if health.get("audio_editing") else f"●  生成第 {current['index']} 段" if current else
                               f"●  在线 · 队列 {health['queue']} 个作品" if health['queue'] else "●  本地服务在线", "ready")
        self.banner.setToolTip(f"{self.banner.text()}\n{self.url} · 未完成作品 {health['queue']} 个（排队中与在算的都算）\n点击查看重新连接与服务日志")
        voice_ids = [(v["id"], v["name"], v.get("model_name")) for v in voices]
        old_ids = [(v["id"], v["name"], v.get("model_name")) for v in self.voices]
        self.voices = voices
        self.sync_float_voices(voices)
        self.text_edit.set_voices(voices)
        self.dialogue_editor.set_voices(voices)
        if voice_ids != old_ids:
            preferred = getattr(self, "pending_voice_id", None)
            self.pending_voice_id = None
            self.refresh_generation_models(preferred)
            self.update_link_config()
        self.model_controls.set_references(self.references)
        self.model_controls.update_engine_download(health.get("engine", {}))
        self.library.bind()
        self.update_voice_summary()
        # The clip list may only follow the text that is on screen: filling it
        # from a poll that beat the editor load left the two showing different
        # tasks, which reads as the click never connecting.
        if job and job["id"] == self.selected_job and self.editor_job_id == job["id"]:
            self.render_job(job)
        if not was_ready:
            self.save_document()

    def set_service_state(self, text, state):
        if state != 'ready':
            self.inference_status.bind(None)
        self.banner.setText(text)
        self.banner.setToolTip(f"{text}\n{self.url}")
        self.banner.setProperty("state", state)
        self.banner.style().unpolish(self.banner)
        self.banner.style().polish(self.banner)
        self.update_generation_actions()
