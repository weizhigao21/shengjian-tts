"""任务分发的线协议：版本、状态名、错误码、结果校验。

和 ``handoff/protocol.py`` 一样，这里只放常量与纯函数，不碰网络也不碰磁盘，
这样「同一份任务会不会被派两次」「回传的字节要不要验」这类契约可以在测试里
单独钉死，而不必起一个服务端。

## 版本历史

- v1：`items[].idx` 是「任务内第几条」。已废弃。
- v2：任务带 `job`（作品 id）与每条的真实段号 `idx`；回填按 idx 落行。
  端点：`claim` / `report` / `result/<task>/<idx>`。
- v3：在 v2 之上加**批次与租约凭据**。端点换成 `poll` / `run/<run>/start` /
  `run/<run>/item/<item>` / `run/<run>/commit` / `run/<run>/abort`，每条消息带
  `X-Epoch`。原因不是「想换个形状」，而是三件 v2 做不到的事：

  1. **迟到的写入必须被挡住**。v2 只看 `task["slave"] == slave`，任务重派给
     **同一台**机器时，上一次的结果仍会被收下——改过参数或参考音频之后，
     旧音频会静默覆盖新段。v3 给每次分配一个自增的 `epoch`，不匹配就 409。
  2. **要能分清单条成败**。v2 的 `report(done,total)` 只有一个计数，
     8 段里坏 1 段就得整单重来。v3 逐项 `item` + 一次 `commit` 清单，
     部分成功是合法结果。
  3. **身份要能续**。v2 的钥匙是每次开会话都会换的配对码；v3 增加 `enroll`
     换长期 token（可吊销），配对码只用于第一次登记。

v3 与 v2 的关系是**并存**而不是替换：`/dispatch/claim` 继续只讲 v2，
新从机走 `poll`。这样两端可以分批升级，旧从机不会在升级窗口里失去派活能力。
"""
from __future__ import annotations

import hashlib
from hmac import compare_digest

# 当前线协议版本。从机与主端各自演进，但任务形状一变就必须换号：旧从机会
# 把新字段当空气，结果是「收下了、跑了、结果对不上」，比直接拒绝更难查。
PROTOCOL = 3
# 还能对话的最低版本。2 是「带 job/idx 的回填版」，1 会在握手时被拒。
PROTOCOL_MIN = 2
# `/dispatch/claim` 这条老端点只讲这一版：它能返回的形状只有 v2 那种扁平任务。
# v3 从机不该调用它，调了要拿到一句「去用 poll」，而不是一个形状对不上的任务。
LEGACY_PROTOCOL = 2

# -- 任务（主端池子里的一格；v3 里它同时是一次 Run 的载体）----------------
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

# -- 单条（v3 才有；v2 的进度只有一个计数）--------------------------------
PENDING = "pending"          # 在池子里等人领
ASSIGNED = "assigned"        # 已被某个 run 领走
PRODUCING = "producing"      # 从机确认开始算
PRODUCED = "produced"        # 从机算完了，文件在本机
RECEIVED = "received"        # 主端收到并通过摘要校验
ADOPTED = "adopted"          # 装回了作品
SKIPPED = "skipped"          # 收到了但没装（本地已生成/已有音频）
LOST = "lost"                # 从机确认丢了，需要重算

# -- 一次执行（v3）--------------------------------------------------------
OFFERED = "offered"          # 已下发，从机还没确认
ACTIVE = "active"            # 从机已 start
UPLOADING = "uploading"      # 至少收到一条
COMMITTED = "committed"      # 已 commit，成败已定
ABANDONED = "abandoned"      # 租约到期且没有任何产出
ORPHANED = "orphaned"        # 租约到期但有产出，等补传

# -- 从机（v3）------------------------------------------------------------
ENROLLED = "enrolled"
IDLE = "idle"
BUSY = "busy"
NEEDS_ASSETS = "needs_assets"
UNSUPPORTED = "unsupported"
REVOKED = "revoked"
OFFLINE = "offline"

# 从机代理的对外状态（沿用 v2，界面按它画四盏灯）
OFF = "off"
CONNECTING = "connecting"
WAITING = "waiting"          # 连上了，池子是空的
AGENT_RUNNING = "running"    # 手上有任务
AGENT_ERROR = "error"

# 一次认领的有效期。v3 里心跳每 2 秒一次，默认 30 秒就够；v2 的 90 秒
# 是给「上报即心跳」那条耦合通道的余量，仍然保留给老从机。
LEASE_SECONDS = 90.0
DEFAULT_LEASE = 30.0
# 一批算完但还没传完时，保留多久等它回来补传（不重算）。
UPLOAD_GRACE = 600.0
# 单次 run 的总时限；0 表示不设。驱动卡死时靠它把任务放回池子。
DEFAULT_DEADLINE = 3600.0
# 每个任务带几条文本。这不是「越大越好」：从机把一个任务当成一个 job 提交，
# 批量后端只在同一个 job 内合批——任务只有 1 条，显卡就永远跑在最慢的那一档。
# 默认 4 是保守值；11 GB 的卡实测 8 条才吃满，可在 config.json 里调到 8。
# 每个任务装几条文本。它决定**任务粒度**，也隐式决定批量后端一次能看到
# 几条：批量只在同一个任务内合批，任务 4 条时「每批最多 8 条」永远用不满。
# 默认对齐到 8——主电脑的批量上限本来就是 8；弱卡（8GB 的 1070）拿到 8 条
# 任务时由自适应的微批裁剪兜底，慢一点但不会失败。
DEFAULT_CHUNK = 8

# 同一段文本最多被派几次。第三次还失败，说明不是网络抖动而是内容本身有问题，
# 继续派只会把池子搅乱。
MAX_ATTEMPTS = 3
# 同一台从机对同一条任务最多失败几次。没有这条时，一台驱动坏掉的机器可以
# 连续吃掉三次机会，把本来能由别的机器算出来的段判死。
MAX_ATTEMPTS_PER_PEER = 2
# 一台从机连续失败几次后冷却多久（秒）。冷却针对「设备」，不是「任务」：
# 坏机器不该在下一批活里继续撞墙。
PEER_COOLDOWN = 300.0
# 排队多久算一级「自然优先级」。高优先级任务仍先走，但低优先级任务等得足够久
# 后，其有效优先级会追上，避免持续的高优先级流量把它永久压在队尾。
AGING_SECONDS = 300.0
# 资源快照超过这个年龄就不再参与调度判断：一台从机把 nvidia-smi 采崩了，
# 主端不能拿几分钟前的「显存充足」继续往它身上塞大任务。
PEER_METRICS_TTL = 30.0
# 显存余量低于总量 10% 视为紧张，低于 25% 视为偏紧。调度只在同一有效优先级
# 内用这两个阈值做次级排序，不会让低优先级任务越过高优先级任务。
GPU_LOW_FREE_RATIO = 0.10
GPU_TIGHT_FREE_RATIO = 0.25
# 一台从机同时跑几批的上限。再多会让批量后端队列、显存与本地缓存互相争抢，
# 4 是「强卡并行几个小批」的保守上界；默认仍是 1。
MAX_RUNS_PER_PEER = 4

# 结果回传的校验头。主端不信任「文件大小差不多」这件事。
DIGEST_HEADER = "X-Digest"
# 从机标识走请求头：IP 会被 TUN 改写、会被 DHCP 换掉，只有 machine_id 稳定。
SLAVE_HEADER = "X-Slave"
# v3 的三件套：批次凭据、单条标识、协议版本。
EPOCH_HEADER = "X-Epoch"
ITEM_HEADER = "X-Item"
PROTOCOL_HEADER = "X-Protocol"
# 单条的 spec 摘要。主端用它挡住「旧 take / 旧音色」的迟到结果：item id 已经
# 绑定了 spec，但客户端仍可能拿着旧 run 的 item 回传，落盘前再核对一次。
SPEC_HEADER = "X-Spec"
# 长期身份。配对码只用于 enroll，之后每次请求都带这个。
TOKEN_HEADER = "Authorization"

ERRORS = {
    "DISPATCH_BAD_REQUEST": (400, "任务格式无法识别"),
    "DISPATCH_NOT_READY": (503, "主电脑还没有开启连接"),
    "DISPATCH_BAD_CODE": (403, "配对码不正确，或主电脑已经关闭了连接"),
    "DISPATCH_BAD_TOKEN": (401, "这台电脑还没有登记，请先完成一次接入"),
    "DISPATCH_REVOKED": (403, "主电脑已经取消了这台电脑的接入资格"),
    "DISPATCH_UNKNOWN_TASK": (404, "这个任务不在主电脑的池子里"),
    "DISPATCH_UNKNOWN_RUN": (404, "这一批已经不在主电脑的池子里"),
    "DISPATCH_NOT_OWNER": (409, "这个任务已经派给了另一台电脑"),
    "DISPATCH_STALE_EPOCH": (409, "这一批已经被重新派过，当前结果不再有效"),
    "DISPATCH_STALE_SPEC": (409, "这一条的文本、音色或参数已经变过，结果作废"),
    "DISPATCH_ITEM_UNKNOWN": (404, "这一条不属于当前批次"),
    "DISPATCH_DIGEST": (422, "回传的文件校验不通过，已丢弃"),
    "DISPATCH_BAD_AUDIO": (422, "回传的音频长度不合理，已丢弃"),
    "DISPATCH_PARTIAL": (409, "这一批还有条目没有交回"),
    "DISPATCH_VERSION": (409, "两端声笺版本不兼容：任务格式已升到第 3 版，请把从电脑上的声笺也升到同一版"),
    "DISPATCH_VOICE_MISMATCH": (409, "这台电脑没有主电脑用的那个音色，请先完成一次资产交接"),
    "DISPATCH_PAUSED": (503, "主电脑暂停了派活"),
    "DISPATCH_DISK_LOW": (507, "主电脑磁盘空间不足，暂时不接收结果"),
    "DISPATCH_TOO_LARGE": (413, "回传的文件超过单条上限"),
    "DISPATCH_RATE_LIMIT": (429, "配对码错误次数过多，请稍后再试"),
    "DISPATCH_NOT_IMPLEMENTED": (501, "这一步还没有在这个版本里实现"),
}


def task_id(seed: str) -> str:
    """任务标识。由内容摘要推出，同样的文本重复入池会得到同一个 id。"""
    return "t-" + hashlib.sha1(str(seed).encode("utf-8")).hexdigest()[:12]


def item_key(task: str, index: int) -> str:
    """回传路径上的键：和 handoff 的 file_key 同构，不靠数组下标碰运气。"""
    return hashlib.sha1(f"{task}:{index}".encode("utf-8")).hexdigest()[:16]


def spec_digest(text: str, voice: str, overrides=None, model: str = "", take: int = 0) -> str:
    """一条文本「长什么样」的摘要：文本 + 音色指纹 + 覆盖参数 + 模型 + 第几遍。

    `voice` 要传 fingerprint 而不是音色 id：参考音频换了、模型换了，id 可以不变。
    `take` 让「强制重生成」得到一条新的 identity——否则旧结果会被当成这一条的
    结果装回去（v2 靠 adopter 的 `status == done` 挡，属于事后补救）。
    """
    payload = "\n".join([
        str(text or ""),
        str(voice or ""),
        repr(sorted((overrides or {}).items())),
        str(model or ""),
        str(int(take or 0)),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def item_id(job: str, index, spec: str) -> str:
    """单条的身份：作品 + 段号 + spec。换参数就是另一条，不会被误认。"""
    return "it-" + hashlib.sha1(f"{job}|{index}|{spec}".encode("utf-8")).hexdigest()[:12]


def token_hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def token_matches(token: str, digest: str) -> bool:
    """定长时间比较：token 泄露一次就够，别再从响应时间里猜前缀。"""
    return bool(digest) and compare_digest(token_hash(token), str(digest))


def negotiate(client_min, client_max, server_min: int = PROTOCOL_MIN,
              server_max: int = PROTOCOL):
    """两端都认的最高版本；没有交集时返回 None（调用方回 409 并带上区间）。"""
    try:
        low = max(int(client_min or 0), int(server_min))
        high = min(int(client_max or 0), int(server_max))
    except (TypeError, ValueError):
        return None
    return high if high >= low else None


def settings(raw=None) -> dict:
    """读 `config.json` 的 `dispatch` 段；缺省值与越界都在这里收口。

    这一层存在的意义是**回滚**：把 `dispatch.protocol` 设成 2，主端就不再接受
    v3 的 enroll/poll，从机自然退回 `claim`。改配置比回退一个版本快得多。
    """
    value = raw if isinstance(raw, dict) else {}
    try:
        protocol = int(value.get("protocol") or PROTOCOL)
    except (TypeError, ValueError):
        protocol = PROTOCOL
    protocol = max(LEGACY_PROTOCOL, min(PROTOCOL, protocol))
    return {
        "protocol": protocol,
        "lease_seconds": _positive(value.get("lease_seconds"), DEFAULT_LEASE),
        "upload_grace": _positive(value.get("upload_grace"), UPLOAD_GRACE),
        "deadline": _non_negative(value.get("deadline"), DEFAULT_DEADLINE),
        "max_batch": int(_positive(value.get("max_batch"), 8)),
        # 上限 8：批量后端的 max_batch_size 到 8 为止，任务再大也只会被拆成多个微批，
        # 却让「一条失败、整批重排」的代价变大。
        "chunk": max(1, min(8, int(_positive(value.get("chunk"), DEFAULT_CHUNK)))),
        # 一台从机可同时跑几批。默认 1 保持旧行为；同一台强机要并行多个小批时，
        # 主端与从机都把它调到 2–4，调度器才会按槽位各发一批。
        "max_runs_per_peer": max(1, min(MAX_RUNS_PER_PEER,
                                        int(_positive(value.get("max_runs_per_peer"), 1)))),
    }


def _positive(value, default):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    return number if number > 0 else float(default)


def _non_negative(value, default):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    return number if number >= 0 else float(default)


def error_body(code: str, **extra) -> dict:
    status, text = ERRORS.get(code, (400, "任务无法完成"))
    return {"error": code, "status": status, "message": text, **extra}


__all__ = [
    "PROTOCOL", "PROTOCOL_MIN", "LEGACY_PROTOCOL", "QUEUED", "RUNNING", "DONE", "FAILED",
    "CANCELLED", "PENDING", "ASSIGNED", "PRODUCING", "PRODUCED", "RECEIVED", "ADOPTED",
    "SKIPPED", "LOST", "OFFERED", "ACTIVE", "UPLOADING", "COMMITTED", "ABANDONED",
    "ORPHANED", "ENROLLED", "IDLE", "BUSY", "NEEDS_ASSETS", "UNSUPPORTED", "REVOKED",
    "OFFLINE", "OFF", "CONNECTING", "WAITING", "AGENT_RUNNING", "AGENT_ERROR",
    "LEASE_SECONDS", "DEFAULT_LEASE", "UPLOAD_GRACE", "DEFAULT_DEADLINE", "MAX_ATTEMPTS",
    "MAX_ATTEMPTS_PER_PEER", "PEER_COOLDOWN", "AGING_SECONDS",
    "PEER_METRICS_TTL", "GPU_LOW_FREE_RATIO", "GPU_TIGHT_FREE_RATIO",
    "MAX_RUNS_PER_PEER",
    "DIGEST_HEADER", "SLAVE_HEADER", "EPOCH_HEADER", "ITEM_HEADER", "PROTOCOL_HEADER",
    "SPEC_HEADER", "TOKEN_HEADER", "ERRORS", "task_id", "item_key", "spec_digest", "item_id",
    "token_hash", "token_matches", "negotiate", "settings", "error_body",
]
