"""同网段里找到主电脑：UDP 询问与应答，只用标准库。

这一层**只负责发现**：谁在分发、在哪、有多大。授权、进度、取消全部走 HTTP，
因为 UDP 无重传、无状态查询，出错只能靠超时，而「点了允许那边没反应」这种
问题恰恰需要可查询的对象。

应答里**不带配对码**。同网段任何人都能广播，码只在主电脑上点了「允许」之后
按令牌通过 HTTP 单发一次，用过即焚。
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import struct
import threading
import time

from .identity import machine_id
from .protocol import MAGIC, LEGACY_MAGIC, PENDING, APPROVED, DENIED, UDP_PORT

PORT = UDP_PORT
PAIR_TTL = 300.0          # 请求在主端排队的最长时间
MAX_PENDING = 20          # 同一时刻最多挂这么多条，防止被刷爆
_SIO_UDP_CONNRESET = 0x9800000C


# -- 网络信息 -------------------------------------------------------------

def _mute_reset(sock):
    """关掉 Windows 的 UDP 连接复位。

    对端探测套接字已经关掉时，我们回出去的那一包会引回一条 ICMP port
    unreachable，下一次 recvfrom 于是抛 ConnectionResetError。应答线程原来
    把它当成致命错误 break 了：端口还 bind 着、界面仍显示「已就绪」，但整个
    局域网再也找不到这台机器。这个 ioctl 是官方给的关掉方式。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        ws2_32 = ctypes.WinDLL("ws2_32", use_last_error=True)
        ws2_32.WSAIoctl.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
                                    ctypes.c_void_p]
        flag, returned = wintypes.DWORD(0), wintypes.DWORD(0)
        ws2_32.WSAIoctl(sock.fileno(), _SIO_UDP_CONNRESET,
                        ctypes.byref(flag), ctypes.sizeof(flag),
                        None, 0, ctypes.byref(returned), None, None)
    except Exception:          # noqa: BLE001 - 只是兼容处理，失败也不该拖垮收发
        pass


def _ip_rows():
    """Windows 的 (地址, 掩码, 接口索引)；其他系统返回空列表。

    以前这里只取地址和掩码，回环网卡上的 /32 别名（例如 UU 远程留下的
    62.106.75.243）就会混进「可用地址」。接口索引是区分它和真实网卡的
    唯一线索，所以单独留一份供 `loopback_addresses()` 使用。
    """
    rows = []
    if os.name != "nt":
        return rows
    try:
        import ctypes
        from ctypes import wintypes

        class Row(ctypes.Structure):
            _fields_ = [("addr", wintypes.DWORD), ("index", wintypes.DWORD),
                        ("mask", wintypes.DWORD), ("bcast", wintypes.DWORD),
                        ("reasm", wintypes.DWORD), ("unused1", ctypes.c_ushort),
                        ("unused2", ctypes.c_ushort)]

        class Table(ctypes.Structure):
            _fields_ = [("count", wintypes.DWORD), ("rows", Row * 32)]

        size = wintypes.ULONG(0)
        iphlpapi = ctypes.WinDLL("iphlpapi")
        iphlpapi.GetIpAddrTable(None, ctypes.byref(size), False)
        if size.value:
            buffer = ctypes.create_string_buffer(size.value)
            if iphlpapi.GetIpAddrTable(ctypes.byref(buffer), ctypes.byref(size), False) == 0:
                table = ctypes.cast(buffer, ctypes.POINTER(Table)).contents
                for i in range(min(table.count, 32)):
                    row = table.rows[i]
                    rows.append((socket.inet_ntoa(struct.pack("<I", row.addr)),
                                 socket.inet_ntoa(struct.pack("<I", row.mask)),
                                 int(row.index)))
    except Exception:          # noqa: BLE001 - 拿不到就退回猜
        return []
    return rows


def _interface_type(index):
    """网卡类型；`MIB_IF_TYPE_LOOPBACK` 为 24，读取失败返回 0。

    只查类型不查名字：名字会随系统语言变，24 是稳定的常量。
    """
    try:
        import ctypes
        from ctypes import wintypes

        class IfRow(ctypes.Structure):
            _fields_ = [
                ("wszName", wintypes.WCHAR * 256),
                ("dwIndex", wintypes.DWORD),
                ("dwType", wintypes.DWORD),
                ("dwMtu", wintypes.DWORD),
                ("dwSpeed", wintypes.DWORD),
                ("dwPhysAddrLen", wintypes.DWORD),
                ("bPhysAddr", ctypes.c_ubyte * 8),
                ("dwAdminStatus", wintypes.DWORD),
                ("dwOperStatus", wintypes.DWORD),
                ("dwLastChange", wintypes.DWORD),
                ("dwInOctets", wintypes.DWORD),
                ("dwInUcastPkts", wintypes.DWORD),
                ("dwInNUcastPkts", wintypes.DWORD),
                ("dwInDiscards", wintypes.DWORD),
                ("dwInErrors", wintypes.DWORD),
                ("dwInUnknownProtos", wintypes.DWORD),
                ("dwOutOctets", wintypes.DWORD),
                ("dwOutUcastPkts", wintypes.DWORD),
                ("dwOutNUcastPkts", wintypes.DWORD),
                ("dwOutDiscards", wintypes.DWORD),
                ("dwOutErrors", wintypes.DWORD),
                ("dwOutQLen", wintypes.DWORD),
                ("dwDescrLen", wintypes.DWORD),
                ("bDescr", ctypes.c_ubyte * 256),
            ]

        row = IfRow()
        row.dwIndex = int(index)
        if ctypes.WinDLL("iphlpapi").GetIfEntry(ctypes.byref(row)) != 0:
            return 0
        return int(row.dwType)
    except Exception:          # noqa: BLE001 - 查不到类型时按真实网卡处理
        return 0


def loopback_addresses():
    """绑定在 Loopback 网卡上的地址，含 127.0.0.1 与 /32 别名。"""
    return {address for address, _mask, index in _ip_rows()
            if index and _interface_type(index) == 24}


def local_networks():
    """本机每块网卡的 (地址, 掩码)，用来算定向广播、判断谁跟自己在同一网段。

    标准库只能查地址查不到掩码，所以要问一次 GetIpAddrTable；别的系统就不算了，
    退回按 /24 猜——反正下面还有全局广播兜底。
    """
    rows = _ip_rows()
    if rows:
        return [(address, mask) for address, mask, _index in rows]
    nets = []
    for address in _local_addresses():
        nets.append((address, "255.255.255.0"))
    return nets


def _local_addresses():
    found = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.settimeout(0.2)
            probe.connect(("10.255.255.255", 1))
            found.add(probe.getsockname()[0])
    except OSError:
        pass
    try:
        found.update(info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
    except OSError:
        pass
    return found


def _is_virtual(address):
    """TUN、APIPA 与回环：这些地址广播出去只会在本机打转。"""
    return address.startswith(("127.", "0.", "169.254.", "198.18.", "198.19."))


def broadcast_targets():
    """每个真实网段的定向广播，最后再补一条全局广播兜底。

    只发 255.255.255.255 的时候由系统挑出口；装了 Clash 这类 TUN 之后广播会从
    198.18.0.1 出去，对端永远收不到。定向广播是按网卡算出来的，绕不开这个坑。
    """
    targets = []
    loopback = loopback_addresses()
    for address, mask in local_networks():
        if _is_virtual(address) or address in loopback:
            continue
        try:
            host = struct.unpack("<I", socket.inet_aton(address))[0]
            bits = struct.unpack("<I", socket.inet_aton(mask))[0]
        except OSError:
            continue
        if bits in (0, 0xFFFFFFFF):        # 未配置掩码或 /32，没有可广播的网段
            continue
        targets.append(socket.inet_ntoa(struct.pack("<I", (host & bits) | (~bits & 0xFFFFFFFF))))
    targets.append("255.255.255.255")
    return list(dict.fromkeys(targets))


def _same_network(host, nets):
    try:
        value = struct.unpack("<I", socket.inet_aton(host))[0]
    except OSError:
        return False
    for address, mask in nets:
        try:
            net = struct.unpack("<I", socket.inet_aton(address))[0] & struct.unpack("<I", socket.inet_aton(mask))[0]
            bits = struct.unpack("<I", socket.inet_aton(mask))[0]
        except OSError:
            continue
        if bits and (value & bits) == net:
            return True
    return False


def preference(host, nets=None):
    """挑主电脑时的排序：同网段优先，其次是私有网段，TUN 一律靠后。"""
    if _is_virtual(host):
        return 0
    if nets is None:
        nets = local_networks()
    if _same_network(host, nets):
        return 3
    return 2 if host.startswith(("192.168.", "10.")) else 1


def usable_addresses():
    """本机对外能用的地址（去掉 TUN、APIPA、回环与 Loopback 网卡别名）。"""
    loopback = loopback_addresses()
    return [address for address, _mask in local_networks()
            if not _is_virtual(address) and address not in loopback]


def local_addresses():
    """本机所有地址，含 TUN 与回环——判断「这是不是我自己」用。"""
    return {address for address, _mask in local_networks()} | _local_addresses()


def _reported(ask):
    """对方自报的、真能连上的地址；TUN 地址对方也连不到，一律不算。"""
    values = ask.get("ips")
    if not isinstance(values, list):
        return []
    return [ip for ip in values if isinstance(ip, str) and not _is_virtual(ip)]


def peer_of(ask, source):
    """这条询问是谁发的、该往哪回。

    TUN 会把源地址改成本机的 198.18.0.1，那个地址根本回不到对方，所以凡是
    对方自报了局域网地址，就用它来回、也用它做界面上的身份。只有纯 TUN/APIPA
    源、又没有自报地址时，才认定「回不去」——那种包只可能是本机自己绕回来的。
    """
    reported = _reported(ask)
    if reported:
        return reported[0], reported[0]
    if source.startswith(("198.18.", "198.19.", "169.254.")):
        return "", ""
    return source, source


def _label(address, ask):
    """界面上怎么称呼对方：地址，再带上它自己的机器名（有的话）。"""
    name = str(ask.get("name") or "").strip()
    if name and name != address:
        return f"{address}（{name}）"
    return address


# -- 报文 ---------------------------------------------------------------

def _payload(kind, **fields):
    return json.dumps({"magic": MAGIC, "kind": kind, **fields}, ensure_ascii=False).encode("utf-8")


def _parse(raw):
    """认自己这一版，也认上一版——升级期间两台机器可能一个新一个旧。"""
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    return value if value.get("magic") in (MAGIC, LEGACY_MAGIC) else None


def announce(timeout=2.5, tries=2, unicast=""):
    """广播询问，返回同网段里应答了的主电脑（含本次请求的令牌）。

    令牌由被控端生成：主电脑只登记「谁用哪个令牌问过」，批准之后凭令牌发码。
    这样不需要被控端先猜一个 ID，也不存在枚举他人令牌就把码骗走的路径。

    unicast 是「我知道它在哪个地址」的情况（手填 IP、或者上次记住的那台）：
    这时单发一份询问，主电脑照样能登记令牌，后面才有得批。
    """
    token = secrets.token_hex(8)
    found, seen = [], set()
    nets = local_networks()
    targets = broadcast_targets()
    me = machine_id()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        _mute_reset(probe)
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        probe.settimeout(0.2)
        message = _payload("who", token=token, host=me, name=socket.gethostname(),
                           ips=usable_addresses(), protocol=2)
        deadline = time.monotonic() + max(timeout, 0.5)
        for attempt in range(max(1, tries)):
            for target in targets:
                try:
                    probe.sendto(message, (target, PORT))
                except OSError:
                    continue
            if unicast:
                try:
                    probe.sendto(message, (unicast, PORT))
                except OSError:
                    pass
            while time.monotonic() < deadline:
                try:
                    raw, address = probe.recvfrom(4096)
                except (socket.timeout, OSError):
                    continue
                answer = _parse(raw)
                if not answer or answer.get("kind") != "here":
                    continue
                host = address[0]
                if host in seen:
                    continue
                seen.add(host)
                try:
                    port = int(answer.get("port") or 0)
                except (TypeError, ValueError):
                    continue
                if port <= 0:
                    continue
                found.append({"host": host, "port": port, "name": str(answer.get("name") or ""),
                              "files": int(answer.get("files") or 0), "bytes": int(answer.get("bytes") or 0),
                              "token": token, "self": bool(answer.get("self")),
                              "version": str(answer.get("version") or ""),
                              "protocol": int(answer.get("protocol") or 1)})
            if found or attempt + 1 >= tries:
                break
            # 主电脑可能刚点「开始分发」，清单还在算：再问一轮，别让人手点第二次。
            deadline = time.monotonic() + max(timeout, 0.5) / max(1, tries)
    found.sort(key=lambda item: -preference(item["host"], nets))
    return found


# -- 请求登记（主端） -----------------------------------------------------

class PairRegistry:
    """主电脑侧：谁在申请接入，以及批准之后把配对码交给谁一次。

    名字保留 ``Pair`` 是为了兼容旧调用点；语义上它就是「接入请求表」。
    """

    def __init__(self, ttl=PAIR_TTL, limit=MAX_PENDING):
        self.lock = threading.Lock()
        self.items = {}
        self.ttl = ttl
        self.limit = limit

    def _expire(self):
        cut = time.time() - self.ttl
        # 过期的、以及「已拒绝」但放了很久的记录都清掉：拒绝只是为了让对方
        # 立刻知道结果，之后留着没有意义。
        for key in [k for k, v in self.items.items()
                    if v["created"] < cut or (v["state"] == DENIED and v.get("decided", 0) < cut)]:
            self.items.pop(key, None)

    def register(self, token, address, label=""):
        """登记一条接入申请；同一个对方重复问只留最新那条。

        被控端找不到主电脑时每秒钟重问一次，每次都带新令牌；以前这些会堆成
        「还有 6 个请求在排队」，而真正在等的只有最后一个。
        """
        if not token:
            return
        with self.lock:
            self._expire()
            # 只清掉同一个对方还在排队的旧请求；已批准的那条不能动，
            # 否则对方刚被允许、下一轮询问就把自己的批准挤掉了。
            for key in [k for k, v in self.items.items()
                        if v["state"] == PENDING and _same_peer(v, address, label) and k != token]:
                self.items.pop(key, None)
            entry = self.items.setdefault(token, {"created": time.time(), "state": PENDING})
            entry["address"] = address
            entry["label"] = label or address
            self._trim()

    def _trim(self):
        while len(self.items) > self.limit:
            oldest = min(self.items, key=lambda key: self.items[key]["created"])
            self.items.pop(oldest, None)

    def approve(self, token):
        with self.lock:
            entry = self.items.get(token)
            if entry is None:
                return False
            if entry["state"] == PENDING:
                entry["state"] = APPROVED
            entry["decided"] = time.time()
            return True

    def deny(self, token):
        with self.lock:
            entry = self.items.get(token)
            if entry is None:
                return False
            # 保留一条 denied 记录：从端要能立刻知道「被拒绝了」，而不是等到超时。
            entry["state"] = DENIED
            entry["decided"] = time.time()
            return True

    def state(self, token):
        with self.lock:
            self._expire()
            entry = self.items.get(token)
            return entry["state"] if entry else ""

    def pending(self):
        with self.lock:
            self._expire()
            return [{"token": key, "address": value.get("address", ""),
                     "label": value.get("label") or value.get("address", ""),
                     "state": value["state"], "created": value["created"],
                     "age": round(time.time() - value["created"], 1)}
                    for key, value in self.items.items() if value["state"] == PENDING]

    def take(self, token, code):
        """批准过就用掉：配对码只交出去一次。"""
        with self.lock:
            entry = self.items.get(token)
            if entry is None or entry["state"] != APPROVED:
                return ""
            self.items.pop(token, None)
            return code

    def clear(self):
        with self.lock:
            self.items.clear()


def _same_peer(entry, address, label):
    return (entry.get("address") == address) or (label and entry.get("label") == label)


class Responder:
    """主电脑侧：只在分发就绪时应答，未就绪就当没听见。"""

    def __init__(self, beacon, registry, code):
        self.beacon, self.registry, self.code = beacon, registry, code
        self.socket = None
        self.thread = None
        self.running = False
        self.error = ""

    def start(self):
        if self.running and self.alive:
            return True
        if self.socket is not None:                 # 上一次的线程死了，先收拾干净
            self.stop()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            _mute_reset(sock)
            sock.bind(("", PORT))
            sock.settimeout(0.4)
        except OSError as exc:      # 端口被别的进程占了：发现不可用，但分发照旧
            self.error = str(exc)
            self.running = False
            return False
        self.socket, self.running, self.error = sock, True, ""
        self.thread = threading.Thread(target=self._serve, name="handoff-discovery", daemon=True)
        self.thread.start()
        return True

    @property
    def alive(self):
        return self.thread is not None and self.thread.is_alive()

    def _serve(self):
        while self.running:
            try:
                raw, address = self.socket.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                # 10054 之类：刚才回出去的包触发了 ICMP port unreachable。
                # 以前这里 break，线程悄悄死掉但端口还 bind 着——界面显示「已就绪」，
                # 同网段却再也找不到这台电脑。只要能继续，就必须继续。
                if not self.running:
                    break
                time.sleep(0.05)
                continue
            ask = _parse(raw)
            if not ask:
                continue
            kind = ask.get("kind")
            if kind == "pair":                      # 0.10.x 的老客户端：只读兼容，不再使用
                self._answer_pair(str(ask.get("token") or ""), address)
                continue
            if kind != "who":
                continue
            info = self.beacon()
            if not info:
                continue
            if machine_id() and str(ask.get("host") or "") == machine_id():
                # 本机自己发出去的询问从 TUN 绕回来了。登记它就会弹出一个
                # 「198.18.0.1 申请接入」，点「允许」也不可能有人接着往下走。
                try:
                    self.socket.sendto(_payload("here", **info, self=True), address)
                except OSError:
                    pass
                continue
            reply, address_text = peer_of(ask, address[0])
            if not reply:
                continue
            self.registry.register(str(ask.get("token") or ""), address_text, _label(address_text, ask))
            try:
                self.socket.sendto(_payload("here", **info), (reply, address[1]))
            except OSError:
                continue

    def _answer_pair(self, token, address):
        """老版本客户端在拿到配对码之前进不了任何 HTTP 路径，只能这么回。"""
        state = self.registry.state(token)
        code = self.registry.take(token, self.code()) if state == APPROVED else ""
        try:
            self.socket.sendto(_payload("pair", state=state or "unknown", code=code), address)
        except OSError:
            pass

    def stop(self):
        self.running = False
        if self.socket is not None:
            try:
                self.socket.close()
            except OSError:
                pass
        self.socket = None


def ask_pair(host, token, timeout=1.0):
    """向指定主电脑询问授权结果（老版本兼容路径；新版本走 HTTP）。"""
    message = _payload("pair", token=token)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        _mute_reset(probe)
        probe.settimeout(timeout)
        try:
            probe.sendto(message, (host, PORT))
            while True:
                raw, _address = probe.recvfrom(4096)
                answer = _parse(raw)
                if answer and answer.get("kind") == "pair":
                    return {"state": str(answer.get("state") or ""), "code": str(answer.get("code") or "")}
        except (socket.timeout, OSError):
            return {"state": "", "code": ""}


__all__ = ["PORT", "PAIR_TTL", "machine_id", "local_networks", "broadcast_targets", "preference",
           "usable_addresses", "local_addresses", "peer_of", "announce", "PairRegistry",
           "Responder", "ask_pair", "_payload", "_parse", "_is_virtual", "_label", "_mute_reset"]
