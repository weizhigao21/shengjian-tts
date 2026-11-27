"""局域网交接的线协议：版本、消息、错误码、文件键。

只放常量与纯函数，不碰网络、不碰磁盘——这样协议契约可以在测试里单独钉死，
而不必起一个服务端才能知道「应答里会不会漏出配对码」。
"""
from __future__ import annotations

import hashlib

PROTOCOL = 2
MAGIC = "shengjian-handoff/2"
LEGACY_MAGIC = "shengjian-handoff/1"
UDP_PORT = 47831

# 主端的请求（Request）状态
PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"
EXPIRED = "expired"

# 主端的会话状态
IDLE = "idle"
PREPARING = "preparing"
READY = "ready"
ERROR = "error"

# 从端的接收状态
DISCOVERING = "discovering"
WAITING = "waiting"
# 核对本机已有文件：要把每个已存在文件整份读一遍算 sha256（生产库 9.7 GB /
# 4.8 万个文件，机械盘要一分钟以上）。这一段不属于「正在接收」——沿用
# transferring 会让界面停在 0% 不动，两边都以为卡死了。
CHECKING = "checking"
TRANSFERRING = "transferring"
VERIFYING = "verifying"
APPLYING = "applying"
DONE = "done"

ERRORS = {
    "HANDOFF_NOT_READY": (503, "主电脑还在整理清单"),
    "HANDOFF_BAD_CODE": (403, "配对码不正确，或主电脑已结束分发"),
    "HANDOFF_DENIED": (403, "主电脑拒绝了这次接收"),
    "HANDOFF_EXPIRED": (410, "这次申请已经过期"),
    "HANDOFF_GONE": (404, "文件已经在主电脑上过期"),
    "HANDOFF_RANGE": (416, "断点位置超出文件长度"),
    "HANDOFF_BUSY": (409, "这个文件正被另一台电脑占用"),
    "HANDOFF_VERSION": (409, "两端声笺版本不兼容"),
}


def file_key(entry_id: str) -> str:
    """清单条目的稳定键：清单重排也不会让断点归错人。"""
    return hashlib.sha1(str(entry_id).encode("utf-8")).hexdigest()[:16]


def message(kind, **fields):
    """一条 UDP 报文。magic 决定对方认不认，kind 决定它要做什么。"""
    import json
    return json.dumps({"magic": MAGIC, "kind": kind, **fields}, ensure_ascii=False).encode("utf-8")


def error_body(code: str) -> dict:
    status, text = ERRORS.get(code, (400, "请求无法完成"))
    return {"error": code, "status": status, "message": text}


__all__ = ["PROTOCOL", "MAGIC", "LEGACY_MAGIC", "UDP_PORT", "ERRORS", "file_key", "message",
           "error_body", "PENDING", "APPROVED", "DENIED", "EXPIRED", "IDLE", "PREPARING",
           "READY", "ERROR", "DISCOVERING", "WAITING", "CHECKING", "TRANSFERRING",
           "VERIFYING", "APPLYING", "DONE"]
