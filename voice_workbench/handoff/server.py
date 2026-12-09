"""设备间复制服务：主电脑把清单里的文件按需交给另一台电脑。

只服务启动时那份清单里的文件，用序号而不是路径寻址，因此既不会泄露
清单之外的目录，也不存在路径拼接穿越的可能。配对码放在 URL 前缀里，
同一网段里随手扫到端口的人拿不到内容。

实现只用标准库，不引入额外依赖；服务跑在后台线程里，随时可以停。
"""
from __future__ import annotations

import gzip
import io
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import socket
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlparse

from .discovery import PORT as DISCOVERY_PORT
from .discovery import PairRegistry, Responder, local_networks, usable_addresses
from .identity import hostname, machine_id
from .manifest import SCOPES, Builder, summarize
from .protocol import APPROVED, PROTOCOL, file_key
from ..dispatch import protocol as dispatch
from ..dispatch.hub import MasterHub

# 去掉形状相近的字符，避免对着屏幕手抄配对码时出错。
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CHUNK = 1024 * 1024
PACKAGE_NAME = "声笺"
# 一台设备超过这么久没有任何字节和请求，就算它已经走了。以前 devices 只增
# 不减，界面上的「3 台设备正在收」会一直挂着早先那些已经关掉的电脑。
DEVICE_TTL = 180.0
_ADDRESS_TTL = 5.0
_ADDRESS_CACHE = {"at": 0.0, "value": []}

# 配对码错误次数限速：同一来源 60 秒内错 10 次，封 5 分钟。配对码是长期
# 入场券，不能让人在局域网里无限次试；正常用户几乎不会连续输错 10 次。
BAD_CODE_WINDOW = 60.0
BAD_CODE_LIMIT = 10
BAD_CODE_BLOCK = 300.0


def pairing_code(length=8):
    return "".join(ALPHABET[b % len(ALPHABET)] for b in os.urandom(length))


# 连接端口与配对码跨重启固定（存 data/pairing/link.json）：从机记住的地址
# 才不会在主电脑每次重启后失效。端口被占时本次回落随机端口，但**不覆盖**
# 持久化的首选值——下次启动还会先试它。
DEFAULT_LINK_PORT = 9177


def default_link_port() -> int:
    """固定端口的默认值。环境变量 `SHENGJIAN_LINK_PORT` 可覆盖——

    测试套件必须把它设成 0（随机端口）：Windows 的 SO_REUSEADDR 允许两个
    套接字共享同一端口，测试的临时主端会「绑上」生产主端正在用的 9177，
    请求被路由到生产实例、配对码对不上（实测 HTTP 403）。
    """
    raw = os.environ.get("SHENGJIAN_LINK_PORT")
    if raw is None:
        return DEFAULT_LINK_PORT
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_LINK_PORT


def network_settings(data_dir) -> dict:
    """读 `config.json` 的 `handoff` 段：绑定地址、来源白名单与可选 TLS。

    默认仍是 `0.0.0.0` + HTTP，保持现有局域网配对流程不变；安装者可以在
    `handoff.bind` 收窄到某张网卡，用 `handoff.allow_ips` 只放行指定网段，
    或者同时填 `handoff.tls_cert` / `handoff.tls_key` 把 HTTP 升级为 HTTPS。
    配置错不该让主端起不来：非法白名单条目会被忽略并在事件里说明。
    """
    try:
        raw = json.loads((Path(data_dir) / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    value = raw.get("handoff") if isinstance(raw, dict) else None
    value = value if isinstance(value, dict) else {}
    bind = str(value.get("bind") or "0.0.0.0").strip() or "0.0.0.0"
    allow = value.get("allow_ips")
    if isinstance(allow, str):
        allow = [part.strip() for part in allow.replace(",", " ").split() if part.strip()]
    allow = [str(part).strip() for part in allow] if isinstance(allow, list) else []
    cert = str(value.get("tls_cert") or "").strip()
    key = str(value.get("tls_key") or "").strip()
    return {"bind": bind, "allow_ips": allow, "tls_cert": cert, "tls_key": key}


def _ip_networks(entries):
    """把白名单编译成网络对象；单 IP 也按 /32 或 /128 处理。"""
    networks, invalid = [], []
    for entry in entries or []:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            invalid.append(str(entry))
    return networks, invalid


def _read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _address_score(address: str) -> int:
    """Prefer a real LAN address over tunnels, APIPA and emulator adapters.

    198.18.0.0/15 is what a proxy TUN (Clash and friends) hands out, and it is
    reachable from exactly one machine; announcing it makes the other side time
    out with no hint about why.
    """
    if address.startswith(("127.", "0.", "169.254.", "198.18.", "198.19.")):
        return -1
    if address.startswith("192.168."):
        return 5
    if address.startswith("10."):
        return 4
    if address.startswith("172."):
        try:
            if 16 <= int(address.split(".")[1]) <= 31:
                return 4
        except (ValueError, IndexError):
            pass
    return 1


def lan_addresses():
    """Every IPv4 worth showing, best first.

    优先级与发现层共用一套判断（TUN、APIPA、环回一律靠后），否则会出现
    「界面上写着 198.18.0.1、发现层却报同网段另一台」这种自相矛盾。

    结果缓存几秒：这个函数会被主窗口每 3 秒、设置页每 1.2 秒各调一次，
    而它每次都要走一遍 GetIpAddrTable 加一次解析。网卡不会在一秒内变两次，
    短缓存换来的是状态轮询里少掉两次系统调用。
    """
    now = time.monotonic()
    if _ADDRESS_CACHE["value"] and now - _ADDRESS_CACHE["at"] < _ADDRESS_TTL:
        return list(_ADDRESS_CACHE["value"])
    ranked = sorted(set(usable_addresses()), key=lambda address: (-_address_score(address), address))
    value = ranked or ["127.0.0.1"]
    _ADDRESS_CACHE.update(at=now, value=value)
    return list(value)


def forget_addresses():
    """开始分发时作废缓存：刚插上网线、刚切了 Wi-Fi 的人不该等一个旧答案。"""
    _ADDRESS_CACHE.update(at=0.0, value=[])


def lan_address():
    return lan_addresses()[0]


def snapshot_database(data_dir: Path) -> Path | None:
    """Copy the library database through SQLite's backup API.

    Copying the .sqlite3 file while the app is running would drop whatever is
    still only in the WAL, and copying the WAL as well would hand over a page
    cache that describes the *old* file. A backup is the only copy that is
    consistent while the source keeps writing.
    """
    source = Path(data_dir) / "tasks.sqlite3"
    if not source.is_file():
        return None
    folder = Path(data_dir) / "handoff" / "snapshot"
    folder.mkdir(parents=True, exist_ok=True)
    handle, raw = tempfile.mkstemp(prefix="tasks-", suffix=".sqlite3", dir=folder)
    os.close(handle)
    staged = Path(raw)
    try:
        with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as old:
            with sqlite3.connect(staged) as new, new:
                old.backup(new)
        return staged
    except Exception:
        staged.unlink(missing_ok=True)
        raise


def build_program_zip(install_dir, destination: Path, version: str = "") -> Path:
    """Pack the program itself so a machine with nothing on it can bootstrap.

    The other computer has no Python and no 声笺 yet, so this archive is the only
    thing that can be fetched by a bare .bat before any of our code exists.
    """
    install_dir = Path(install_dir)
    if not (install_dir / "声笺.exe").is_file():
        raise RuntimeError(f"安装目录里没有发现声笺.exe：{install_dir}")
    root = install_dir.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, raw = tempfile.mkstemp(prefix="program-", suffix=".zip.part", dir=destination.parent)
    os.close(handle)
    staged = Path(raw)
    try:
        with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for directory, folders, files in os.walk(root):
                base = Path(directory)
                folders[:] = sorted(f for f in folders if f != "data" and not (base / f).is_symlink())
                for name in sorted(files):
                    path = base / name
                    if path.is_symlink():
                        continue
                    archive.write(path, (Path(PACKAGE_NAME) / path.relative_to(root)).as_posix())
        os.replace(staged, destination)
        return destination
    finally:
        if staged.exists():
            staged.unlink(missing_ok=True)


def build_bootstrap_zip(host: str, port: int, code: str, scope: str, manifest: dict,
                        scheme: str = "http") -> bytes:
    scheme = "https" if scheme == "https" else "http"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("handoff.json", json.dumps({
            "schema": 1, "host": host, "port": port, "code": code,
            "scope": scope, "scheme": scheme,
            "version": manifest.get("version", ""), "data_dir": manifest.get("data_dir", ""),
            "install_dir": manifest.get("install_dir", ""),
            "total_bytes": manifest.get("bytes", 0), "files": manifest.get("files", 0),
        }, ensure_ascii=False, indent=2))
        archive.writestr("开始接收.bat", _launcher_batch(host, port, code, scheme))
        archive.writestr("使用说明.txt", _readme(host, port, code, manifest, scheme))
    return buffer.getvalue()


def _launcher_batch(host, port, code, scheme="http"):
    """cmd + PowerShell only: the target machine has neither Python nor 声笺 yet."""
    scheme = "https" if scheme == "https" else "http"
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "title 声笺 · 局域网接收\r\n"
        "cd /d \"%~dp0\"\r\n"
        f"set \"SCHEME={scheme}\"\r\n"
        f"set \"HOST={host}\"\r\n"
        f"set \"PORT={port}\"\r\n"
        f"set \"CODE={code}\"\r\n"
        "set \"ROOT=%~dp0\"\r\n"
        "set \"SVC=%ROOT%声笺\\声笺服务.exe\"\r\n"
        "set \"APP=%ROOT%声笺\\声笺.exe\"\r\n"
        "if exist \"%SVC%\" goto receive\r\n"
        "echo 正在获取声笺程序（约 70 MB），请稍等...\r\n"
        "powershell -NoProfile -ExecutionPolicy Bypass -Command \"try { "
        "Invoke-WebRequest -Uri ('%SCHEME%://%HOST%:%PORT%/%CODE%/program.zip') "
        "-OutFile ($env:ROOT + 'program.zip') -UseBasicParsing; "
        "Expand-Archive -Path ($env:ROOT + 'program.zip') -DestinationPath $env:ROOT -Force; "
        "Remove-Item ($env:ROOT + 'program.zip') -Force } "
        "catch { Write-Host ('获取程序失败：' + $_.Exception.Message); exit 1 }\"\r\n"
        "if not exist \"%SVC%\" goto fail\r\n"
        ":receive\r\n"
        "echo.\r\n"
        "echo 正在同网段寻找主电脑（主电脑需要停在「设备间复制」页面）...\r\n"
        "\"%SVC%\" handoff-receive --wait 30 --scheme %SCHEME%\r\n"
        "if not errorlevel 1 goto done\r\n"
        "echo.\r\n"
        "echo 自动发现没有成功，改用引导包里的地址继续...\r\n"
        "\"%SVC%\" handoff-receive --host %HOST% --port %PORT% --code %CODE% --scheme %SCHEME%\r\n"
        "if errorlevel 1 goto fail\r\n"
        ":done\r\n"
        "echo.\r\n"
        "echo 接收完成，正在启动声笺...\r\n"
        "start \"\" \"%APP%\"\r\n"
        "timeout /t 3 >nul\r\n"
        "exit /b 0\r\n"
        ":fail\r\n"
        "echo.\r\n"
        "echo 接收没有完成。请确认主电脑上的声笺仍停留在「设备间复制」，再重新双击本文件。\r\n"
        "pause\r\n"
        "exit /b 1\r\n"
    )


def _readme(host, port, code, manifest, scheme="http"):
    gb = manifest.get("bytes", 0) / 1024 ** 3
    return (
        "声笺 · 局域网交接\n\n"
        "1. 双击「开始接收.bat」，不要把它从文件夹里单独拖出来。\n"
        "2. 主电脑上的声笺需要保持打开，且停留在「设备间复制」页面。\n"
        "3. 程序会先在同网段自动寻找主电脑。找到后如果窗口提示等待确认，\n"
        "   请在那台电脑的「设备间复制」里点「允许接入」；半分钟没有确认会自动\n"
        f"   改用本文件里记下的地址 {scheme}://{host}:{port} 继续。\n"
        f"4. 会接收约 {gb:.1f} GB 内容，完成后自动启动声笺。\n"
        "5. 中途断开不影响：已收下的文件会保留，重新双击就从断点继续。\n"
        + ("6. 主端使用自签 HTTPS 证书时，接收命令要加 --ca 证书路径；\n"
           "   调试可临时加 --insecure。\n" if scheme == "https" else "")
        + f"\n配对码：{code}（自动发现失败时，可手动带到接收命令里）\n"
        f"清单版本：{manifest.get('version') or '未知'}，共 {manifest.get('files', 0)} 个文件\n"
    )


class HandoffState:
    """Mutable state shared by the HTTP thread and the API/UI."""

    def __init__(self, data_dir, install_dir=None, version=""):
        self.builder = Builder(data_dir, install_dir, version)
        self.data_dir = Path(data_dir)
        self.install_dir = Path(install_dir) if install_dir else None
        self.version = version
        self.lock = threading.RLock()
        # 网络边界：绑定地址、来源白名单与可选 TLS。默认值刻意保持兼容，
        # 但 status 会把「正在明文监听所有网卡」直接报出来，安装者不会在
        # 不知情的情况下把配对码暴露给整个局域网。
        self.network = network_settings(self.data_dir)
        self.bind = self.network["bind"]
        self.allow_ips = self.network["allow_ips"]
        self.allow_networks, invalid_allow = _ip_networks(self.allow_ips)
        self.invalid_allow = invalid_allow
        self.tls_cert = self.network["tls_cert"]
        self.tls_key = self.network["tls_key"]
        self.tls = bool(self.tls_cert and self.tls_key)
        # 只填证书或只填私钥不是「没配 TLS」——它是配错了。必须报错，
        # 不能把用户以为的加密连接悄悄降级成明文。
        self.tls_incomplete = bool(self.tls_cert or self.tls_key) and not self.tls
        # 两件不同的事，两套状态。
        #
        # `link` 是连接：绑端口、发配对码、应答发现。代价是毫秒级，而且它就
        # 是从机「能不能来领活」的唯一前提。
        # `phase` 是资产：把程序与模型整理成清单再传出去。代价是一两分钟和
        # 若干 GB，而且**只在从机缺模型时才需要**。
        #
        # 以前两者共用一个 phase，于是「没传完资产」等于「连不上」：从机
        # 明明只差一个音色，却被卡在 503 上，界面上还显示「主电脑没有开始分发」。
        self.link = "off"            # off | starting | on | error
        self.link_error = ""
        self.phase = "idle"          # 资产：idle | preparing | ready | error
        self.error = ""
        self.warnings = []
        if self.invalid_allow:
            self.warnings.append(
                "handoff.allow_ips 里有无法识别的条目，已忽略："
                + "、".join(self.invalid_allow[:5]))
        self.scope = "batch"
        self.code = ""
        self.session_id = ""
        self.port = 0
        self.manifest = None
        self.entries = []
        self.sources = []
        # 条目尺寸单独放一份：status() 会被每秒调用一次，原来每次都在里面
        # 按 4.8 万个条目重建一个字典，纯属给轮询加税。
        self.sizes = {}
        self.snapshot = None
        self.package = None
        self.started = 0.0
        self.sent = {}               # entry id -> bytes served
        self.package_sent = 0
        self.keys = {}               # file_key -> index（v2 寻址）
        self.clients = set()
        self.devices = {}            # ip -> {name, label, sent, files, started, last}
        self.prepared = {"files": 0, "bytes": 0, "done": 0}
        self.events = []             # 最近的操作时间线，诊断用
        self.server = None
        self.thread = None
        # 同网段的另一台声笺可以广播找到这里；应答不含配对码，码只在
        # 主电脑点了「允许」之后按令牌单发一次。
        self.pairs = PairRegistry()
        self.responder = None
        # 来源 IP -> {since, count, blocked_until}。只在配对码错误时累计；
        # 不落盘，重启即清零，避免把临时封禁状态写进用户数据。
        self.bad_codes = {}
        # 任务池与交接会话同寿命：主端「开始分发」之后才可能有人来领活，
        # 「结束分发」时把在跑的任务放回队列，下次开启继续派。
        #
        # `dispatch` 段只影响协议版本与租约：把 `protocol` 设成 2，
        # 主端就不再接受 v3 的 enroll/poll，从机自然退回 `claim`。
        # 改配置比回退一个版本快，这是升级窗口里的回滚开关。
        self.hub = MasterHub(self.data_dir / "dispatch", settings=self._dispatch_settings(),
                             version=version)

    def _dispatch_settings(self):
        try:
            raw = json.loads((self.data_dir / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        value = raw.get("dispatch")
        return value if isinstance(value, dict) else {}

    def public_host(self) -> str:
        """对端应填的地址：绑了具体网卡就用它，绑通配地址才猜局域网 IP。"""
        if self.bind in ("0.0.0.0", "::", ""):
            return lan_address()
        return self.bind

    def allows(self, source) -> bool:
        """来源 IP 是否在白名单内；没配置白名单时保持旧行为（都放行）。"""
        if not self.allow_ips:
            return True
        try:
            address = ipaddress.ip_address(str(source or ""))
        except ValueError:
            return False
        return any(address in network for network in self.allow_networks)

    def security(self) -> dict:
        """给界面/诊断用的网络边界摘要。"""
        plaintext = not self.tls
        return {
            "bind": self.bind,
            "allow_ips": list(self.allow_ips),
            "allow_networks": [str(network) for network in self.allow_networks],
            "invalid_allow_ips": list(self.invalid_allow),
            "tls": bool(self.tls),
            "tls_error": ("handoff.tls_cert 与 handoff.tls_key 必须同时配置"
                          if self.tls_incomplete else ""),
            "plaintext": plaintext,
            # 0.0.0.0 + 明文 = 同网段任何人都能先来撞配对码。不是错误，
            # 但必须是可见的。
            "warning": ("正在以 HTTP 明文监听所有网卡；只应在可信局域网使用"
                        if plaintext and self.bind in ("0.0.0.0", "::") else ""),
        }

    def allow_bad_code(self, source, now=None) -> bool:
        """配对码错误计数；返回 False 表示这个来源应直接收到 429。

        计数只在错误码路径上调用，成功请求会 `clear_bad_code`。参数 `now`
        给测试注入假时钟用，生产调用不传。
        """
        source = str(source or "")
        now = time.time() if now is None else float(now)
        with self.lock:
            row = self.bad_codes.get(source)
            if row and now < float(row.get("blocked_until") or 0):
                return False
            if not row or now - float(row.get("since") or 0) >= BAD_CODE_WINDOW:
                row = {"since": now, "count": 0, "blocked_until": 0.0}
            row["count"] = int(row.get("count") or 0) + 1
            if row["count"] > BAD_CODE_LIMIT:
                row["blocked_until"] = now + BAD_CODE_BLOCK
                allowed = False
            else:
                allowed = True
            self.bad_codes[source] = row
            return allowed

    def clear_bad_code(self, source) -> None:
        with self.lock:
            self.bad_codes.pop(str(source or ""), None)

    # -- lifecycle ---------------------------------------------------------
    def start(self, scope="batch", port=0):
        """一次把连接与资产都开起来。

        界面已经拆成两步（「开启连接」与「交接资产」）；这个入口留给外部脚本
        与旧测试，语义就是「先连接，再整理资产」。
        """
        self.link_up(port)
        return self.assets_start(scope)

    def _save_link_prefs(self, port=0, code="", fixed=False):
        folder = self.data_dir / "pairing"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            prefs = _read_json(folder / "link.json")
            prefs["code"] = code or prefs.get("code") or ""
            if fixed and port:
                prefs["port"] = int(port)
            (folder / "link.json").write_text(
                json.dumps(prefs, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass                      # 存不进去就是退回旧行为：每次随机

    def link_up(self, port: int = 0):
        """只开连接：绑端口、发配对码。一个文件都不读，几百毫秒内可用。

        从机要接活只需要这一层。程序与模型是另一件事——缺的时候再传，
        传不传都不影响它先连上来、先看看主电脑在等什么。
        """
        with self.lock:
            if self.link in ("starting", "on"):
                return self.status()
            self.link, self.link_error = "starting", ""
            self.session_id = os.urandom(8).hex()
            self.started = time.time()
            self.sent, self.clients, self.package_sent = {}, set(), 0
            self.devices = {}
            self.events = []
            # 刚点了开启的人可能刚插上网线：地址缓存这一下必须作废，
            # 否则界面会拿一个旧答案让人去另一台电脑上填。
            forget_addresses()
        prefs = _read_json(self.data_dir / "pairing" / "link.json")
        if not port:
            preferred = default_link_port()
            try:
                port = int(prefs.get("port") or preferred)
            except (TypeError, ValueError):
                port = preferred
            if preferred == 0:
                port = 0                     # 测试通道：完全随机，不读持久化端口
        fallback = ""
        try:
            server = _make_server(self, port)
        except (FileNotFoundError, ssl.SSLError) as exc:
            # TLS 配置错误不该悄悄回落成明文：那会让人以为连接是加密的。
            with self.lock:
                self.link, self.link_error = "error", f"TLS 配置无法加载：{exc}"
            self.note(f"连接开不起来：TLS 配置无法加载（{exc}）", "error")
            return self.status()
        except OSError as exc:
            # 首选端口被占（别的程序、或者上一个服务还没退干净）：本次回落
            # 随机端口保证能用，但从机记住的地址就失效了——明说，别让人猜。
            fallback = f"{exc}；本次改用随机端口，从机要重新粘一次地址"
            try:
                server = _make_server(self, 0)
            except OSError as retry:
                with self.lock:
                    self.link, self.link_error = "error", str(retry)
                self.note(f"连接开不起来：{retry}", "error")
                return self.status()
        try:
            port_number = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, name="handoff-http", daemon=True)
            # 先把监听线程拉起来再登记：反过来的话，抛错就会留下一个已经
            # bind 住端口、却没人再关的 server，下一次开启绑不上。
            try:
                thread.start()
            except Exception:
                server.server_close()
                raise
        except Exception as exc:                  # noqa: BLE001 - 端口被占要能说清
            with self.lock:
                self.link, self.link_error = "error", str(exc)
            self.note(f"连接开不起来：{exc}", "error")
            return self.status()
        with self.lock:
            # 配对码持久化：同一台从机记忆里的地址跨重启仍然有效。代码是
            # 局域网内的入场券，长期复用略降门槛；真要踢掉某台机器，
            # 设备卡上的「吊销」才是管这个的。
            self.code = str(prefs.get("code") or pairing_code())
            self.port = port_number
            self.server, self.thread, self.link = server, thread, "on"
        self._save_link_prefs(port=port_number, code=self.code, fixed=not fallback)
        if fallback:
            self.note(fallback, "warn")
        self.note(f"连接已开启：端口 {self.port}")
        # 发现应答只是方便；端口被人占着不该让「已经开好的连接」失败。
        responder = Responder(self._beacon, self.pairs, lambda: self.code)
        responder.start()
        with self.lock:
            self.responder = responder
        if not responder.running:
            self.note(f"自动发现没起来（{responder.error}），可以手动填地址", "warn")
        return self.status()

    def assets_start(self, scope="batch"):
        """整理清单并允许别人来取。前提是连接开着——清单是给某台从机看的。"""
        with self.lock:
            if self.link != "on":
                raise ValueError("请先开启连接，再交接资产")
            if scope not in SCOPES:
                raise ValueError(f"未知的交接范围：{scope}")
            if self.phase in ("preparing", "ready"):
                return self.status()
            self.phase, self.error, self.scope = "preparing", "", scope
            self.warnings = []
            self.sent, self.package_sent = {}, 0
            self.sizes = {}
            self.prepared = {"files": 0, "bytes": 0, "done": 0}
            token = self.session_id
        self.note(f"开始整理清单（范围：{SCOPES[scope]['label']}）")
        threading.Thread(target=self._prepare, args=(scope, token), name="handoff-prepare",
                         daemon=True).start()
        return self.status()

    def note(self, text, level="info"):
        """记一条人事后可查的事件：出问题时不用让人回忆点过什么。"""
        with self.lock:
            self.events.append({"at": round(time.time(), 1), "level": level, "text": str(text)})
            del self.events[:-40]

    def _prepare(self, scope, token):
        snapshot = None
        try:
            snapshot = snapshot_database(self.data_dir)
            manifest = self.builder.build(scope, snapshot=snapshot, progress=self._progress)
            # 工作流音频这类易变内容可能在哈希期间就被清理掉；少数消失只剔除
            # 对应条目，不能让整次交接失败。大面积消失才是磁盘或路径问题。
            entries, sources = [], []
            for entry in manifest["entries"]:
                path = Path(entry["source"])
                if path.is_file():
                    sources.append(path)
                    # 绝对路径只服务端自己要用（读文件），不下发：48366 条各带一段
                    # 长路径会让清单凭空胖出几 MB，而目标机一个字节都用不上。
                    entries.append({key: value for key, value in entry.items() if key != "source"})
            vanished = len(manifest["entries"]) - len(entries)
            if vanished and len(entries) < len(manifest["entries"]) * 0.95:
                raise RuntimeError(f"清单里有 {vanished} 个文件在整理期间消失，请重新开始交接。")
            if vanished:
                manifest = {**manifest, **summarize(entries), "entries": entries,
                            "vanished": vanished}
                with self.lock:
                    self.warnings = [f"{vanished} 个临时文件已过期，未加入清单"]
            package = self._package()
            with self.lock:
                # 整理期间连接被关掉（或换了新会话）：这份清单已经没有接收者，
                # 挂回去会让界面显示「已就绪」而服务其实没在听。
                if token != self.session_id or self.link != "on":
                    raise RuntimeError("连接已经关闭，这次整理作废")
                self.manifest, self.entries, self.sources = manifest, entries, sources
                self.keys = {file_key(entry["id"]): position for position, entry in enumerate(entries)}
                self.sizes = {entry["id"]: entry["size"] for entry in entries}
                self.snapshot, self.package = snapshot, package
                self.phase = "ready"
            self.note(f"就绪：{manifest.get('files', 0)} 个文件 / "
                      f"{manifest.get('bytes', 0) / 1024 ** 3:.1f} GB，端口 {self.port}")
        except Exception as exc:                      # noqa: BLE001 - reported to the UI
            with self.lock:
                current = token == self.session_id and self.link == "on"
                if current:
                    self.phase, self.error = "error", str(exc)
            if not current:
                # 这次整理的结果不属于任何会话：只把临时快照删掉，别动状态。
                if snapshot is not None and snapshot is not self.snapshot:
                    snapshot.unlink(missing_ok=True)
                return
            self.note(f"准备失败：{exc}", "error")
            self._discard_snapshot()

    def _progress(self, done, total, done_bytes):
        """清单哈希进度。10 GB 首次要一两分钟，界面不能一直转圈不说话。"""
        with self.lock:
            self.prepared = {"files": total, "bytes": done_bytes, "done": done}

    def _package(self):
        """Reuse a packed program when nothing in it changed."""
        if not self.install_dir:
            return None
        folder = self.data_dir / "handoff"
        cached = folder / f"program-{self.version or 'local'}.zip"
        marker = self.install_dir / "program-files.json"
        try:
            stamp = marker.stat().st_mtime
        except OSError:
            stamp = 0
        if cached.is_file() and cached.stat().st_mtime >= stamp:
            return cached
        return build_program_zip(self.install_dir, cached, self.version)

    def _discard_snapshot(self):
        if self.snapshot and self.snapshot.exists():
            self.snapshot.unlink(missing_ok=True)
        self.snapshot = None

    def _beacon(self):
        """发现应答的内容：够让对端认出是哪台机器，但不含任何凭据。

        连接开着就应答，哪怕这次没整理资产：应答里 `files` 是 0，对端申请接入
        时会拿到 `no-assets`，界面上说清「那台电脑开了连接但没准备模型」。
        以前这种机器一声不响，接收方看到的是「同网段没有找到主电脑」。
        """
        with self.lock:
            if self.link != "on" or not self.port:
                return None
            manifest = self.manifest or {}
            return {"port": self.port, "name": hostname(), "version": self.version,
                    "scope": self.scope, "files": manifest.get("files", 0),
                    "bytes": manifest.get("bytes", 0), "protocol": PROTOCOL,
                    "session": self.session_id}

    # -- 接入请求 -----------------------------------------------------------
    def request_access(self, token, address, label=""):
        """从端通过 HTTP 登记一条请求；主端界面据此显示「谁想接收」。"""
        with self.lock:
            if self.link != "on":
                return None
            if self.phase != "ready":
                # 连接开着但没整理资产：等下去不会有结果（清单永远不会自己出现），
                # 直接告诉对端，别让它在「等待允许」上干等三分钟。
                return {"state": "no-assets"}
            self.pairs.register(token, address, label or address)
        self.note(f"{label or address} 申请接入")
        return {"state": self.pairs.state(token) or "pending"}

    def request_state(self, token):
        """从端轮询结果；批准之后码只发一次。"""
        state = self.pairs.state(token)
        if state == APPROVED:
            return {"state": state, "code": self.pairs.take(token, self.code)}
        return {"state": state or "unknown", "code": ""}

    def touch(self, address, name=""):
        """记下这台设备正在收：界面按设备显示进度，而不是只报一个总数。"""
        with self.lock:
            item = self.devices.setdefault(address, {"name": name, "sent": 0, "files": 0,
                                                     "started": time.time()})
            if name:
                item["name"] = name
            item["last"] = time.time()
            self.clients.add(address)
            return item

    def account(self, address, size):
        with self.lock:
            item = self.devices.get(address)
            if item is not None:
                item["sent"] = item.get("sent", 0) + size
                item["last"] = time.time()

    def stop(self):
        """关掉连接与资产。两样一起收：留着清单却没有服务在听只会误导界面。"""
        with self.lock:
            server, thread = self.server, self.thread
            responder = self.responder
            self.server, self.thread, self.responder = None, None, None
            self.link, self.phase = "off", "idle"
            self.link_error = ""
            # 换掉会话号：还在跑的整理线程据此判断「这份清单已经没人等」，
            # 否则它会在关闭之后把 phase 又拨回 ready。
            self.session_id = ""
            self.code, self.port = "", 0
            self.manifest, self.entries, self.sources = None, [], []
            self.keys, self.sizes = {}, {}
            self.prepared = {"files": 0, "bytes": 0, "done": 0}
            self.sent, self.package_sent, self.clients = {}, 0, set()
            self.devices = {}
        if responder is not None:
            responder.stop()
        self.pairs.clear()
        self.hub.clear(discard_queued=True)
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        self._discard_snapshot()

    # -- reporting ---------------------------------------------------------
    def keep_discovery(self):
        """发现线程不声不响死了就重新拉起来。

        UDP 应答线程以前会因为一次 ICMP 复位直接退出，端口却还 bind 着：界面
        仍写「已就绪」，另一台电脑却怎么都找不到。状态每被轮询一次就顺手体检一次，
        比让用户猜「为什么已就绪还连不上」便宜得多。
        """
        with self.lock:
            responder = self.responder
            # 连接开着就该有人应答：只派活的机器也应当能被认出「这台是主电脑」，
            # 只是它的应答里没有清单（`_beacon` 那边返回 None）。
            listening = self.link == "on"
        if listening and responder is not None and not responder.alive:
            responder.start()
        return responder is not None and responder.running and responder.alive

    def _package_size(self):
        if self.package is None:
            return 0
        try:
            return self.package.stat().st_size
        except OSError:
            # 缓存 zip 被人手动删掉时，不要让整个状态查询跟着 500。
            return 0

    def _expire_devices(self):
        """忘掉已经走了的设备（调用方已持锁）。

        只在一台设备连续 DEVICE_TTL 秒既没请求也没收到字节时才清：正在断续续传
        的那台会不停刷新 last，不会被误判。
        """
        cut = time.time() - DEVICE_TTL
        gone = [address for address, item in self.devices.items() if item.get("last", 0) < cut]
        for address in gone:
            self.devices.pop(address, None)
        if gone:
            self.clients.difference_update(gone)

    def status(self):
        discovery = self.keep_discovery()
        with self.lock:
            manifest = self.manifest or {}
            # Bytes on the wire can exceed file size when a client restarts a
            # file, so clamp per entry rather than reporting inflated progress.
            sent = sum(min(value, self.sizes.get(key, value)) for key, value in self.sent.items())
            sent += min(self.package_sent, self._package_size())
            requests = self.pairs.pending() if self.phase == "ready" else []
            self._expire_devices()
            devices = [{"address": address, "name": item.get("name", ""),
                        "sent": item.get("sent", 0), "started": item.get("started", 0),
                        "last": item.get("last", 0)}
                       for address, item in self.devices.items()]
            # 地址只在「连接开着」时才有意义。以前这一行跟资产绑在一起，
            # 于是「只想派活、不传模型」的人根本看不到可以复制的东西。
            listening = self.link == "on" and bool(self.port)
            return {
                # phase 仍然是资产阶段：0.10~0.14 的界面与引导包都按它判断
                # 「清单有没有准备好」，语义没变，只是不再兼任连接状态。
                "phase": self.phase, "error": self.error, "scope": self.scope,
                "link": self.link, "link_error": self.link_error,
                "assets": self.phase, "sharing": bool(manifest),
                "warnings": list(self.warnings),
                "scope_label": SCOPES.get(self.scope, {}).get("label", ""),
                "code": self.code, "port": self.port,
                "session": self.session_id, "protocol": PROTOCOL,
                # 派活协议与文件交接协议各自演进：这里单独报，界面据此显示
                # 「两端版本不一致」时到底该升哪一个。
                "dispatch_protocol": self.hub.protocol,
                "dispatch_protocol_range": [dispatch.PROTOCOL_MIN, dispatch.PROTOCOL],
                "hostname": hostname(), "machine_id": machine_id(),
                "address": self.public_host() if listening else "",
                "addresses": lan_addresses() if listening else [],
                "url": (f"{'https' if self.tls else 'http'}://{self.public_host()}:{self.port}/{self.code}/"
                        if listening else ""),
                "security": self.security(),
                "files": manifest.get("files", 0), "bytes": manifest.get("bytes", 0),
                "groups": manifest.get("groups", {}),
                "package": self.package.name if self.package else "",
                "sent_bytes": sent, "clients": len(self.clients), "devices": devices,
                "prepared": dict(self.prepared),
                "discovery": bool(discovery),
                "requests": requests,
                # 任务池摘要：主端界面用它显示「几台从机在干、派了几段、回来几段」。
                "dispatch": self.hub.snapshot(),
                # 0.10 的界面读这个字段；保留到 UI 完全切过去为止。
                "pending_pairs": requests,
                "elapsed": round(time.time() - self.started, 1) if self.started else 0,
            }

    def diagnostics(self):
        """一个请求把「为什么连不上」需要的全部事实交出来。"""
        with self.lock:
            status = self.status()
            addresses = lan_addresses()
            responder = self.responder
            return {
                "app_version": self.version, "protocol": PROTOCOL,
                "machine_id": machine_id(), "hostname": hostname(),
                "addresses": addresses,
                # 被排除的地址要能看见：用户报「地址不对」时，第一个要回答的就是
                # 「198.18.0.1 是什么、为什么不用它」。
                "excluded": sorted({address for address, _mask in local_networks()} - set(addresses)),
                "port": self.port, "code": self.code,
                "security": status["security"],
                "udp": {"port": DISCOVERY_PORT,
                        "bound": bool(responder and responder.running),
                        "alive": bool(responder and responder.alive),
                        "error": (getattr(responder, "error", "") if responder else "未启动")},
                "session": {"id": self.session_id, "phase": status["phase"], "scope": self.scope,
                            "link": status["link"], "files": status["files"],
                            "bytes": status["bytes"]},
                "devices": status["devices"], "requests": status["requests"],
                "events": list(self.events[-20:]),
            }

    def entry_bytes(self, index):
        with self.lock:
            if 0 <= index < len(self.entries):
                return self.entries[index], self.sources[index]
        return None, None

    def index_of(self, key):
        """v2 用清单条目的稳定键寻址；清单重排不会让断点归错文件。"""
        with self.lock:
            return self.keys.get(str(key))


class _Handler(BaseHTTPRequestHandler):
    server_version = "ShengjianHandoff/2"
    protocol_version = "HTTP/1.1"
    # 对端会复用这条连接取几万个文件；空闲太久就自己结束，别让服务端线程
    # 一直挂在一个不会再来的连接上（Windows 上尤其容易攒下一堆死线程）。
    timeout = 120

    def log_message(self, *args):        # the UI shows progress; console spam helps nobody
        pass

    def _state(self) -> HandoffState:
        return self.server.state

    def _authorized(self, parts):
        """码对、连接开着。派活只需要这两条——不要求先传完资产。"""
        state = self._state()
        with state.lock:
            return bool(parts) and parts[0] == state.code and state.link == "on"

    def _authorized_assets(self, parts):
        """取文件还要再加一条「这次真的整理了清单」。

        连接开着不等于有清单：只派活的那台机器从没算过校验值，`manifest.json`
        在那边是 None，`{**None}` 会直接把 500 抛给对端。
        """
        state = self._state()
        with state.lock:
            return self._authorized(parts) and bool(state.manifest)

    def _deny(self, status=403, text="配对码不正确，或主电脑已结束交接。"):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_POST(self):
        """两个入口：从端申请接入，以及从机领活/上报/回传音频。"""
        state = self._state()
        if not state.allows(self.client_address[0]):
            return self._deny(403, "这个地址不在主电脑的允许列表里。")
        parsed = urlparse(self.path)
        parts = [unquote(item) for item in parsed.path.split("/") if item]
        if parsed.path.rstrip("/") == "/request":
            return self._request_access()
        if len(parts) >= 3 and parts[1] == "dispatch":
            with state.lock:
                linked = state.link == "on"
                code_ok = bool(parts) and parts[0] == state.code
            # 分开报：「没开连接」和「码不对」要让人做的事完全不同。
            # 以前两者都是 403 一段纯文本，从机只能显示「HTTP 403」。
            if not linked:
                return self._dispatch_error("DISPATCH_NOT_READY")
            source = self.client_address[0]
            if not code_ok:
                if not state.allow_bad_code(source):
                    return self._dispatch_error("DISPATCH_RATE_LIMIT")
                return self._dispatch_error("DISPATCH_BAD_CODE")
            state.clear_bad_code(source)
            return self._dispatch(parts[2:])
        return self._deny(404, "没有这个地址。")

    def _request_access(self):
        """从端申请接入。授权结果由 GET /request/<token> 取。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(length, 8192)) or b"{}")
        except (ValueError, OSError):
            return self._json_body({"error": "HANDOFF_BAD_REQUEST", "message": "请求格式无法识别"}, 400)
        state = self._state()
        token = str(body.get("token") or "")
        if not token:
            return self._json_body({"error": "HANDOFF_BAD_REQUEST", "message": "缺少令牌"}, 400)
        source = self.client_address[0]
        label = str(body.get("label") or "") or source
        answer = state.request_access(token, source, label)
        if answer is None:
            return self._json_body({"state": "not-ready"}, 503)
        return self._json_body(answer, 200)

    def _dispatch(self, tail):
        """任务分发。v2（claim/report/result）与 v3（enroll/poll/run/*）并存。

        每条错误都带码，从机据此决定「重试还是停下来等人」。
        """
        head = tail[0]
        if head == "enroll":
            return self._enroll()
        if head in ("poll", "inventory") or (head == "run" and len(tail) >= 3):
            return self._dispatch_v3(tail)
        hub = self._state().hub
        if head in ("claim", "report"):
            value = self._read_json(65536)
            if value is None:
                return self._json_body(dispatch.error_body("DISPATCH_BAD_REQUEST"), 400)
            slave = str(value.get("slave") or "")
            try:
                if head == "claim":
                    # 任务形状变了就必须拒。v1 的从机会拿「任务内第几条」回传，
                    # 主端会把它当成另一个片段写进去——界面上表现为音频串了位置，
                    # 比连不上更难查，所以宁可让它在握手这一步就停下。
                    #
                    # 这条老端点只讲 v2：它能返回的形状就是扁平任务。v3 从机
                    # 应该走 `poll`，那里才有 epoch，才能挡住迟到的写入。
                    try:
                        version = int(value.get("protocol") or 0)
                    except (TypeError, ValueError):
                        version = 0
                    if version != dispatch.LEGACY_PROTOCOL:
                        body = dispatch.error_body("DISPATCH_VERSION",
                                                   min_protocol=dispatch.PROTOCOL_MIN,
                                                   max_protocol=dispatch.PROTOCOL,
                                                   legacy=dispatch.LEGACY_PROTOCOL,
                                                   hint="v3 从机请改用 /dispatch/poll")
                        return self._json_body(body, 409)
                    # 从机报它有哪些音色：主端据此挑活，不把注定失败的段落
                    # 派给一台缺那个音色的机器（那会白烧三次尝试机会）。
                    reported = value.get("voices")
                    voices = None if reported is None else {
                        str(item) for item in reported if str(item or "").strip()}
                    task = hub.claim(slave, str(value.get("name") or ""), voices)
                    # 池子里有活却一个都做不了时，要把缺什么告诉人；
                    # 只说「池子是空的」会让人以为主端没派活。
                    hint = "" if task else hub.hint_for(voices)
                    return self._json_body({"task": task, "protocol": dispatch.LEGACY_PROTOCOL,
                                            "hint": hint}, 200)
                return self._json_body(hub.report(
                    slave, str(value.get("task") or ""), str(value.get("state") or ""),
                    value.get("done") or 0, value.get("total") or 0, value.get("error") or ""), 200)
            except LookupError as exc:
                return self._dispatch_error(str(exc))
            except PermissionError as exc:
                return self._dispatch_error(str(exc))
            except (ValueError, TypeError):
                return self._json_body(dispatch.error_body("DISPATCH_BAD_REQUEST"), 400)
        if head == "result" and len(tail) == 3:
            data = self._read_raw(64 * 1024 * 1024)
            if data is None:
                return self._json_body(dispatch.error_body("DISPATCH_BAD_REQUEST"), 400)
            slave = self._slave_header()
            try:
                return self._json_body(hub.accept_result(slave, tail[1], tail[2], data,
                                                         self.headers.get(dispatch.DIGEST_HEADER) or ""), 200)
            except LookupError as exc:
                return self._dispatch_error(str(exc))
            except PermissionError as exc:
                return self._dispatch_error(str(exc))
            except ValueError as exc:
                return self._dispatch_error(str(exc))
        return self._deny(404, "没有这个地址。")

    # -- v3 -----------------------------------------------------------------
    def _enroll(self):
        """登记一台从机。配对码是唯一凭据（URL 前缀已经校验过），换回长期 token。

        版本谈不拢时**带上区间**：从机据此判断该升级自己，还是该让主端把
        `dispatch.protocol` 降回去。只说「不兼容」，人就只能两台机器来回试。
        """
        state = self._state()
        value = self._read_json(8192)
        if not isinstance(value, dict):
            return self._json_body(dispatch.error_body("DISPATCH_BAD_REQUEST"), 400)
        slave = str(value.get("slave") or value.get("machine_id") or "")
        if not slave:
            return self._json_body(dispatch.error_body("DISPATCH_BAD_REQUEST"), 400)
        try:
            low = int(value.get("protocol_min") or 0)
            high = int(value.get("protocol_max") or 0)
        except (TypeError, ValueError):
            return self._json_body(dispatch.error_body("DISPATCH_BAD_REQUEST"), 400)
        version = dispatch.negotiate(low, high, dispatch.PROTOCOL_MIN, state.hub.protocol)
        if version is None or version < dispatch.PROTOCOL:
            body = dispatch.error_body("DISPATCH_VERSION",
                                       min_protocol=dispatch.PROTOCOL_MIN,
                                       max_protocol=state.hub.protocol)
            return self._json_body(body, 409)
        try:
            answer = state.hub.enroll(slave, str(value.get("name") or ""), version,
                                      token=str(value.get("token") or ""),
                                      program_version=str(value.get("program_version") or ""))
        except PermissionError as exc:
            return self._dispatch_error(str(exc))
        except ValueError as exc:
            return self._dispatch_error(str(exc))
        return self._json_body(answer, 200)

    def _bearer(self):
        raw = str(self.headers.get(dispatch.TOKEN_HEADER) or "").strip()
        if raw.lower().startswith("bearer "):
            return raw[7:].strip()
        return raw

    def _dispatch_v3(self, tail):
        """v3 的四个动作。鉴权是「配对码（URL 前缀）+ token」两层。

        为什么两层都留：配对码决定「这一次会话能不能进来」，token 决定
        「这台机器是不是登记过、有没有被吊销」。前者是人在现场的一次性动作，
        后者才是长期身份。
        """
        state = self._state()
        hub = state.hub
        if int(hub.protocol) < dispatch.PROTOCOL:
            body = dispatch.error_body("DISPATCH_VERSION",
                                       min_protocol=dispatch.PROTOCOL_MIN,
                                       max_protocol=hub.protocol)
            return self._json_body(body, 409)
        slave = self._slave_header()
        code = hub.authorize(slave, self._bearer()) if slave else "DISPATCH_BAD_TOKEN"
        if code:
            return self._dispatch_error(code)
        try:
            if tail[0] == "inventory":
                # 资产差量还没实现（Bundle 是 P2）。这里明确回 501，而不是
                # 回一个空的 bundle 列表——那会让从机以为「什么都不缺」。
                self._read_json(65536)
                return self._dispatch_error("DISPATCH_NOT_IMPLEMENTED")
            if tail[0] == "poll":
                value = self._read_json(65536)
                if not isinstance(value, dict):
                    return self._json_body(dispatch.error_body("DISPATCH_BAD_REQUEST"), 400)
                try:
                    version = int(value.get("protocol") or dispatch.PROTOCOL)
                except (TypeError, ValueError):
                    version = 0
                if version != dispatch.PROTOCOL:
                    body = dispatch.error_body("DISPATCH_VERSION",
                                               min_protocol=dispatch.PROTOCOL,
                                               max_protocol=dispatch.PROTOCOL)
                    return self._json_body(body, 409)
                reported = value.get("voices")
                voices = None if reported is None else {
                    str(item) for item in reported if str(item or "").strip()}
                answer = hub.poll(slave, str(value.get("name") or ""), voices,
                                  run=str(value.get("run") or ""),
                                  epoch=value.get("epoch") or 0,
                                  progress=value.get("progress"),
                                  metrics=value.get("metrics"),
                                  phase=str(value.get("phase") or ""),
                                  loaded=value.get("loaded"),
                                  slot=value.get("slot"),
                                  max_runs=value.get("max_runs"))
                return self._json_body(answer, 200)
            if tail[0] == "run" and len(tail) == 3:
                run, action = tail[1], tail[2]
                value = self._read_json(65536)
                if not isinstance(value, dict):
                    return self._json_body(dispatch.error_body("DISPATCH_BAD_REQUEST"), 400)
                if action == "start":
                    return self._json_body(hub.start(slave, run, value.get("epoch")), 200)
                if action == "commit":
                    return self._json_body(hub.commit(
                        slave, run, value.get("epoch"), value.get("items"),
                        str(value.get("outcome") or "ok"), str(value.get("error") or "")), 200)
                if action == "abort":
                    return self._json_body(hub.abort(slave, run, value.get("epoch"),
                                                     str(value.get("reason") or "")), 200)
            if tail[0] == "run" and len(tail) == 4 and tail[2] == "item":
                data = self._read_raw(64 * 1024 * 1024)
                if data is None:
                    return self._dispatch_error("DISPATCH_TOO_LARGE")
                return self._json_body(hub.upload(
                    slave, tail[1], tail[3], self.headers.get(dispatch.EPOCH_HEADER) or 0,
                    data, self.headers.get(dispatch.DIGEST_HEADER) or "",
                    spec=self.headers.get(dispatch.SPEC_HEADER) or "",
                    wait_adoption=False), 200)
        except LookupError as exc:
            return self._dispatch_error(str(exc))
        except PermissionError as exc:
            return self._dispatch_error(str(exc))
        except ValueError as exc:
            return self._dispatch_error(str(exc))
        return self._deny(404, "没有这个地址。")

    def _slave_header(self):
        """从机的身份既不靠 IP 也不靠查询串：IP 会被 TUN 改写。"""
        return str(self.headers.get(dispatch.SLAVE_HEADER) or "")

    def _dispatch_error(self, code):
        body = dispatch.error_body(code if code in dispatch.ERRORS else "DISPATCH_BAD_REQUEST")
        return self._json_body(body, body["status"])

    def _read_json(self, limit):
        try:
            return json.loads(self._read_raw(limit) or b"{}")
        except (ValueError, TypeError):
            return None

    def _read_raw(self, limit):
        """按 Content-Length 读满。超限也读干净，否则同一条长连接上的下一个请求会读到尾巴。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return b""
        if length < 0:
            return b""
        if length > limit:
            remaining = length
            while remaining > 0:
                piece = self.rfile.read(min(remaining, 65536))
                if not piece:
                    break
                remaining -= len(piece)
            return None
        return self.rfile.read(length) if length else b""

    def do_GET(self, head=False):
        state = self._state()
        if not state.allows(self.client_address[0]):
            return self._deny(403, "这个地址不在主电脑的允许列表里。")
        parsed = urlparse(self.path)
        parts = [unquote(item) for item in parsed.path.split("/") if item]
        if not parts:
            return self._landing()
        source = self.client_address[0]
        if parts[0] not in ("health", "request") and parts[0] != state.code:
            if not state.allow_bad_code(source):
                return self._deny(429, "配对码错误次数过多，请稍后再试。")
            return self._deny(403, "配对码不正确，或主电脑已结束交接。")
        if parts[0] not in ("health", "request"):
            state.clear_bad_code(source)
        if parts[0] == "health":
            with state.lock:
                return self._json_body({"ok": True, "phase": state.phase,
                                        "session": state.session_id, "protocol": PROTOCOL,
                                        "files": (state.manifest or {}).get("files", 0)}, 200, head)
        if parts[0] == "request" and len(parts) == 2:
            return self._json_body(state.request_state(parts[1]), 200, head)
        if parts[0] == "request":
            return self._json_body({"error": "HANDOFF_BAD_REQUEST", "message": "缺少令牌"}, 400, head)
        # 任务池状态属于「派活」那一半：只开了连接、从没整理过资产的机器也要能查。
        # 放在资产门控之后会得到 403 纯文本「配对码不正确」——码是对的，只是没清单，
        # 排查时会把注意力引到错的地方。
        if parts[1:] == ["dispatch", "status"]:
            if not self._authorized(parts):
                return self._deny()
            return self._json_body(state.hub.snapshot(), 200, head)
        # 取文件的门槛比派活高一层：没有清单就没有东西可取。
        if not self._authorized_assets(parts):
            return self._deny(403, "主电脑还没有准备可以交接的资产：它只开了连接，没整理过清单。")
        tail = parts[1:]
        state.touch(self.client_address[0])
        if tail == ["manifest.json"]:
            return self._json(head)
        if len(tail) == 2 and tail[0] == "file":
            return self._file(tail[1], head)
        if tail == ["program.zip"]:
            return self._program(head)
        if tail == ["bootstrap.zip"]:
            return self._bootstrap(head)
        if len(tail) == 3 and tail[:2] == ["v1", "file"]:
            return self._file(tail[2], head)
        return self._deny(404, "没有这个地址。")

    def _json_body(self, value, status=200, head=False):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    # -- endpoints ---------------------------------------------------------
    def _landing(self):
        """A plain page so a browser can confirm the address before copying anything."""
        state = self._state()
        if state.link != "on":
            return self._deny(503, "这台电脑没有在接收连接。请在声笺里打开「主仆模式」，点「开启连接」。")
        manifest = state.manifest or {}
        if state.phase == "preparing":
            return self._deny(503, "主电脑正在整理清单，请稍等几秒再刷新。")
        if state.phase == "error":
            return self._deny(503, "清单整理失败：" + (state.error or "未知原因"))
        if not manifest:
            # 只派活的那种用法：地址是真的，但没有程序与模型可下发。
            body = (f"<meta charset=utf-8><title>声笺 · 主仆模式</title>"
                    f"<body style='font:15px/1.7 system-ui;padding:40px;max-width:640px'>"
                    f"<h2>声笺 · 主电脑</h2>"
                    f"<p>配对码：<b style='font-size:22px'>{state.code}</b></p>"
                    f"<p>这台电脑只开启了连接：它会把任务派出去，但这次没有准备程序与模型。"
                    f"从电脑需要自己的声笺与同一套音色，才能接活。</p></body>").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = (f"<meta charset=utf-8><title>声笺 · 设备间复制</title>"
                f"<body style='font:15px/1.7 system-ui;padding:40px;max-width:640px'>"
                f"<h2>声笺 · 设备间复制</h2><p>配对码：<b style='font-size:22px'>{state.code}</b></p>"
                f"<p>清单：{manifest['files']} 个文件 / {manifest['bytes']/1024**3:.1f} GB</p>"
                f"<p><a href='/{state.code}/bootstrap.zip'>下载引导包</a>，"
                f"拷到另一台电脑解压后双击「开始接收.bat」。</p></body>").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, head):
        state = self._state()
        with state.lock:
            raw = json.dumps({**state.manifest, "code": state.code}, ensure_ascii=False).encode("utf-8")
        body, encoding = raw, ""
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            body, encoding = gzip.compress(raw, 6), "gzip"
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _bootstrap(self, head):
        state = self._state()
        with state.lock:
            manifest, code, port = state.manifest, state.code, state.port
        payload = build_bootstrap_zip(state.public_host(), port, code, state.scope, manifest,
                                      "https" if state.tls else "http")
        self._send_bytes(payload, "application/zip", head,
                         attachment="%s-引导包.zip" % PACKAGE_NAME)

    def _program(self, head):
        state = self._state()
        with state.lock:
            package = state.package
        if package is None or not package.is_file():
            return self._deny(404, "主电脑没有可下发的程序包。")
        return self._send_path(package, "application/zip", head, counter="package")

    def _file(self, raw_key, head):
        state = self._state()
        index = None
        try:
            index = int(raw_key)
        except ValueError:
            index = state.index_of(raw_key)
        if index is None:
            return self._deny(404, "没有这个文件。")
        entry, source = state.entry_bytes(index)
        if entry is None or not source.is_file():
            return self._deny(404, "没有这个文件。")
        return self._send_path(source, mimetypes.guess_type(entry["rel"])[0] or "application/octet-stream",
                               head, counter=entry["id"], related=entry["rel"], etag=entry.get("sha256", ""))

    # -- sending -----------------------------------------------------------
    def _send_bytes(self, payload, content_type, head, attachment=""):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if attachment:
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % quote(attachment))
        self.end_headers()
        if not head:
            self.wfile.write(payload)

    def _send_path(self, source: Path, content_type, head, counter, related="", etag=""):
        state = self._state()
        total = source.stat().st_size
        start, end = self._range(total)
        if start is None:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        partial = bool(start) or end != total - 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        # 断点凭证：本地 .part.json 记的摘要和这个不一致，就说明该从头收。
        if etag:
            self.send_header("ETag", f'"{etag}"')
        self.send_header("X-File-Size", str(total))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        if head:
            return
        remaining = end - start + 1
        device = self.client_address[0]
        try:
            with source.open("rb") as stream:
                stream.seek(start)
                while remaining > 0:
                    block = stream.read(min(CHUNK, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
                    with state.lock:
                        if counter == "package":
                            state.package_sent += len(block)
                        else:
                            state.sent[counter] = state.sent.get(counter, 0) + len(block)
                    state.account(device, len(block))
        except (BrokenPipeError, ConnectionResetError):
            # The other side closed the window; the .part file it keeps lets the
            # next attempt continue from exactly here.
            pass

    def _range(self, total):
        header = self.headers.get("Range", "")
        if not header.startswith("bytes="):
            return 0, max(total - 1, 0)
        spec = header[6:].split(",")[0].strip()
        first, _, last = spec.partition("-")
        try:
            if not first:
                length = int(last)
                return max(total - length, 0), total - 1
            start = int(first)
            end = int(last) if last else total - 1
        except ValueError:
            return 0, max(total - 1, 0)
        if start > end or start >= total:
            return None, None
        return start, min(end, total - 1)


class _HandoffServer(ThreadingHTTPServer):
    """HTTP 服务本体：只把「对端已经走了」的异常静音，其余照常打堆栈。

    从机的状态页/轮询会在响应写完前关连接，Windows 上表现为 WinError 10054。
    标准库的 `handle_error` 对任何异常都打印完整 traceback，日志里于是出现
    「服务异常」的假象；这类断开没有诊断价值，直接忽略。
    """

    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1],
                      (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _make_server(state: HandoffState, port: int):
    if getattr(state, "tls_incomplete", False):
        raise ssl.SSLError("handoff.tls_cert 与 handoff.tls_key 必须同时配置")
    server = _HandoffServer((getattr(state, "bind", "0.0.0.0"), port), _Handler)
    if getattr(state, "tls", False):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(state.tls_cert, state.tls_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    server.state = state
    return server


__all__ = ["HandoffState", "lan_address", "pairing_code", "snapshot_database",
           "build_bootstrap_zip", "build_program_zip"]
