"""这台电脑是谁：稳定标识、主机名、对外的设备名片。

身份**不靠 IP**。装 Clash 这类 TUN 之后，本机广播会从 198.18.0.1 绕回来，
源地址看起来像另一台机器；DHCP 也会换地址。所以用
``sha1(主机名|MAC)`` 前 12 位做标识——同一台机器上任何进程算出来都一样，
换一台机器几乎不可能撞上。
"""
from __future__ import annotations

import hashlib
import socket
import uuid

_CACHE = ""


def machine_id() -> str:
    """本机指纹。取不到就返回空串，调用方按「不认识的机器」处理。"""
    global _CACHE
    if _CACHE:
        return _CACHE
    try:
        seed = f"{socket.gethostname()}|{uuid.getnode()}"
        _CACHE = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
    except Exception:          # noqa: BLE001 - 取不到标识不该让交接挂掉
        _CACHE = ""
    return _CACHE


def hostname() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return ""


def self_label(address: str = "") -> str:
    """界面上怎么说「我」：有地址就带地址，没有就只说本机。"""
    name = hostname() or "这台电脑"
    return f"{address}（{name}）" if address else name


__all__ = ["machine_id", "hostname", "self_label"]
