"""设备间复制 HTTP 职责：开始/停止交接、查询进度、下发引导包。"""
from __future__ import annotations

from fastapi import APIRouter, Request, Response
from urllib.parse import quote

from ..errors import VoiceError
from ..schemas import HandoffPull, HandoffStart
from .context import manager

router = APIRouter()


@router.post("/handoff/device/{slave}/batch")
def handoff_device_batch(slave: str, body: dict, request: Request):
    """设备卡上「每批 N 条」：写进 hub（随 poll 下发）+ 落到配置，重启后还在。"""
    m = manager(request)
    try:
        value = max(1, min(8, int(body.get("batch") or 0)))
    except (TypeError, ValueError):
        raise VoiceError("DISPATCH_BAD_REQUEST", "每批条数必须是 1–8 的整数", stage="设备设置") from None
    m.handoff.hub.set_peer_limit(slave, value)
    limits = dict(m.config.dispatch_settings().get("limits") or {})
    limits[slave] = value
    m.config.save_dispatch({"limits": limits})
    return {"slave": slave, "batch": value}


@router.post("/handoff/peers/{slave}/revoke")
def handoff_peer_revoke(slave: str, request: Request):
    """把一台从机踢出派活池：token 立刻失效，它的 poll/enroll 都回 403。"""
    m = manager(request)
    revoked = m.handoff.hub.revoke(slave)
    return {"slave": slave, "revoked": bool(revoked),
            "dispatch": m.handoff.hub.snapshot()}


@router.get("/handoff")
def handoff_status(request: Request):
    m = manager(request)
    # 重启后把配置里的设备批量灌回 hub（peer 只活在内存里）。
    for slave, value in (m.config.dispatch_settings().get("limits") or {}).items():
        if slave in m.handoff.hub.peers:
            m.handoff.hub.set_peer_limit(slave, value)
    answer = m.handoff.status()
    dispatch = answer.get("dispatch")
    if isinstance(dispatch, dict):
        # 勾选状态跟着轮询走：主电脑页一秒一次的 poll 里就有，不用单独请求。
        dispatch["auto"] = m.config.dispatch_auto()
        dispatch["master_worker"] = m.config.dispatch_settings().get("master_worker") is not False
        dispatch["local_worker"] = m.local_worker.snapshot()
    return answer


# -- 被控端：从主电脑拉 ---------------------------------------------------

@router.post("/handoff/pull", status_code=202)
def handoff_pull(body: HandoffPull, request: Request):
    """这台电脑发起接收。地址留空就同网段自动找，主电脑上会弹窗要人点允许。"""
    state = manager(request).pull
    return state.start(host=body.host, port=body.port, code=body.code, wait=body.wait)


@router.get("/handoff/pull")
def handoff_pull_status(request: Request):
    return manager(request).pull.status()


@router.post("/handoff/pull/stop")
def handoff_pull_stop(request: Request):
    state = manager(request).pull
    state.stop()
    return state.status()


@router.post("/handoff/link", status_code=202)
def handoff_link(body: dict, request: Request):
    """只开连接：绑端口、发配对码。派活只需要这一层，不读任何文件。

    和 `/handoff/start` 的区别是本接口**不整理资产**——从机要连上来接活，
    不必等主端先传完几 GB 的模型。
    """
    try:
        return manager(request).handoff.link_up(int(body.get("port") or 0))
    except (TypeError, ValueError) as exc:
        raise VoiceError("HANDOFF_BAD_REQUEST", str(exc), stage="开启连接") from exc


@router.post("/handoff/assets", status_code=202)
def handoff_assets(body: dict, request: Request):
    """开始整理资产清单。要先开着连接：清单是给某台从机看的。"""
    try:
        return manager(request).handoff.assets_start(str(body.get("scope") or "batch"))
    except ValueError as exc:
        raise VoiceError("HANDOFF_NOT_READY", str(exc), "先点「开启连接」。", "主仆模式") from exc


@router.post("/handoff/start", status_code=202)
def handoff_start(body: HandoffStart, request: Request):
    """老入口：连接 + 资产一次开完。界面已经拆成两步，这里留给外部脚本。"""
    return manager(request).handoff.start(body.scope)


@router.post("/handoff/stop")
def handoff_stop(request: Request):
    state = manager(request).handoff
    state.stop()
    return state.status()


@router.post("/handoff/pair/{token}/approve")
def handoff_pair_approve(token: str, request: Request):
    """主电脑点「允许」：配对码随后按令牌单发一次，用完即焚。"""
    return {"approved": manager(request).handoff.pairs.approve(token)}


@router.post("/handoff/pair/{token}/deny")
def handoff_pair_deny(token: str, request: Request):
    return {"denied": manager(request).handoff.pairs.deny(token)}


# 语义更清楚的一组别名；界面已经切到这一组，旧路由留给 0.10 的外部调用。
@router.post("/handoff/requests/{token}/approve")
def handoff_request_approve(token: str, request: Request):
    state = manager(request).handoff
    approved = state.pairs.approve(token)
    if approved:
        state.note("已允许一次接入")
    return {"approved": approved}


@router.post("/handoff/requests/{token}/deny")
def handoff_request_deny(token: str, request: Request):
    state = manager(request).handoff
    denied = state.pairs.deny(token)
    if denied:
        state.note("已拒绝一次接入")
    return {"denied": denied}


@router.get("/handoff/diagnostics")
def handoff_diagnostics(request: Request):
    """自检：地址、端口、UDP 状态、当前设备、最近事件，一次拿全。"""
    return manager(request).handoff.diagnostics()


@router.get("/handoff/bootstrap")
def handoff_bootstrap(request: Request):
    """给用户下载的那个小压缩包；目标机解压后双击即可开始接收。"""
    from ..handoff.server import build_bootstrap_zip, lan_address

    state = manager(request).handoff
    status = state.status()
    if status["phase"] != "ready" or not state.manifest:
        raise VoiceError("HANDOFF_NOT_READY", "交接还没准备好", "等清单准备完成再下载引导包。", "设备间复制")
    if not status["package"]:
        # 源码运行时没有打包好的 声笺.exe，引导包里的 开始接收.bat 第一步就会
        # 404。与其把一个注定失败的压缩包交出去，不如在这里说清原因。
        raise VoiceError("HANDOFF_NO_PACKAGE", "没有可下发的程序包",
                         "这台电脑是源码运行（不是安装版），没有打包好的程序可以下发。"
                         "请让对端先装声笺，或直接用地址接收模型与声音。", "设备间复制")
    with state.lock:
        payload = build_bootstrap_zip(lan_address(), state.port, state.code, state.scope, state.manifest)
    return Response(content=payload, media_type="application/zip", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''%s" % quote("声笺-局域网引导包.zip")})
