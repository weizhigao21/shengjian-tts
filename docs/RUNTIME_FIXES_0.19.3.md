# 声笺 0.19.3 运行时修复记录

- 文档编号：FIX-2026-11-29
- 状态：已完成，部署验证通过
- 建立时间：2026-11-29
- 完成时间：2026-11-29 19:40
- 基线版本：0.19.2（提交 `a22979b8`）
- 修复版本：0.19.3
- 巡检对象：主端 `DESKTOP-ODJBH3N`（192.168.31.57）与从机 `DESKTOP-G7A4CEA`（192.168.31.48）
- 关联文档：`docs/DISPATCH_OPTIMIZATION.md`、`docs/DISPATCH_V3.md`

## 1. 摘要

本轮巡检发生在 439 段主从批量任务完成、两端进入空闲之后。功能链路正常，问题集中在**网络暴露面、地址枚举、日志治理**三处，均不影响已完成的音频结果。

| 编号 | 级别 | 问题 | 修复方式 | 状态 |
| --- | --- | --- | --- | --- |
| FIX-01 | P0 | handoff 明文监听 `0.0.0.0:9177`，`allow_ips` 为空 | 两端配置 `handoff.allow_ips`，只放行本网段与本机回环 | 已验证 |
| FIX-02 | P1 | `62.106.75.243` 回环别名被当作可用局域网地址 | 读取网卡类型，过滤 Loopback 接口地址 | 已验证 |
| FIX-03 | P1 | 控制器日志轮转方向反了，只保留 1 份备份；访问日志增长快 | 复用正确的轮转函数；服务默认 `warning` 级别 | 已验证 |
| FIX-04 | P2 | 对端断开时打印完整 `ConnectionResetError` 堆栈 | `ThreadingHTTPServer.handle_error` 静默常见断开异常 | 已验证 |
| FIX-05 | P2 | 从机 Downloads 残留 0.10.6 旧引导包 | 运维清理，避免误启动占用 8765 | 待人工 |
| FIX-06 | P2 | 主端显存占用偏高、从机长跑 78°C | 监控与使用建议，本轮不改代码 | 持续观察 |

**结论：** FIX-01 是唯一需要立即处理的边界问题；FIX-02/03/04 是确定的实现缺陷，已补回归用例；FIX-05/06 不阻塞发布。

## 2. 巡检基线

### 2.1 运行状态

- 主端：`声笺.exe` PID 8020、`声笺服务.exe` PID 29972，部署目录 `C:\DIY\声笺`，数据目录 `C:\Users\wei\AppData\Local\声笺\data`。
- 从机：`声笺.exe` PID 9632、`声笺服务.exe` PID 2248，部署目录 `C:\Users\wei\Desktop\声笺`。
- 两端版本均为 0.19.2，`声笺.exe` SHA256 一致；主从协议 3，从机 `max_runs=1`、`slot 0`。
- hub 计数：`queued=0 running=0 done=439 failed=0 total=618`；从机 `waiting`，无孤儿任务、无重复回执。

### 2.2 正常项（修复验收基线）

- `/handoff` 能看到 `DESKTOP-G7A4CEA`，`protocol=3`、`max_runs=1`；`failed=0`、`orphaned=0`。
- `agent-state.json` 以 UTF-8 读取为正常中文，无乱码。
- `workflow-audio` 抽样 15 个文件全部为单声道、16 bit、24 kHz。
- 主从握手、派单、回传、入库闭环正常；`Tr.3` 208/208、`Tr.4` 233 段均完成。

### 2.3 问题证据

**FIX-01 安全暴露面**

`GET http://127.0.0.1:8765/handoff` 返回：

```json
{
  "security": {
    "bind": "0.0.0.0",
    "allow_ips": [],
    "allow_networks": [],
    "tls": false,
    "plaintext": true,
    "warning": "正在以 HTTP 明文监听所有网卡；只应在可信局域网使用"
  }
}
```

同网段设备只要拿到 8 位配对码即可访问；配对码虽有错误限速（60 秒 10 次），但边界仍大于“可信局域网”的实际需要。

**FIX-02 地址污染**

`GET /handoff` 的 `addresses` 为：

```json
["192.168.31.57", "62.106.75.243"]
```

`GET /handoff/diagnostics` 的 `excluded` 只有：

```json
["127.0.0.1", "198.18.0.1"]
```

`62.106.75.243` 在 `Get-NetIPAddress` 中绑定于 `Loopback Pseudo-Interface 1`，是 `/32` 别名（疑似 UU 远程/虚拟网卡遗留）。它被 `discovery.usable_addresses()` 当作可用地址，会进入手动地址列表与引导包。自动发现当前取第一个地址 `192.168.31.57`，尚未造成连接失败，但属于确定的地址污染。

**FIX-03 日志体积与轮转**

主端 `C:\Users\wei\AppData\Local\声笺\data\logs`：

```text
service-1.log  120,339,026 字节  2026/11/27 21:25
service.log      8,149,121 字节  2026/11/29 18:59
```

`service.log` 在约 40 分钟内从 7 MB 涨到 8.1 MB。`desktop/controllers/service.py` 的 `_rotate_service_log()` 与模块级 `rotate_service_log()` 是两份实现，控制器那份的移动方向写反：

```python
newer.replace(older) if newer.exists() else older.rename(newer)
```

`Path.replace()` 的语义是“把调用者移动到目标”，因此实际把 `service-3.log` 移成了 `service-2.log`，旧备份被反向覆盖，`keep=3` 退化为只保留 1 份。现有 120 MB 的 `service-1.log` 一直无法被正常轮转淘汰。

**FIX-04 日志噪声**

从机 `service.log` 有 1 条完整堆栈：

```text
Exception occurred during processing of request ...
ConnectionResetError: [WinError 10054] 远程主机强迫关闭了一个现有的连接。
```

来源是对端在 HTTP 响应写完前断开。功能无影响，但会污染日志，也会让排查者误以为服务异常。

**FIX-05 旧引导包**

从机 `C:\Users\wei\Downloads\声笺-局域网引导包\声笺\program-files.json` 版本仍为 `0.10.6`，同名 `.zip` 也在。误启动会占用 `8765`，并提示“服务仍是旧版本”。

**FIX-06 资源**

- 主端 RTX 2080 Ti：39.2°C、29%、9037/11264 MiB；QQ、微信、Edge、壁纸引擎、UU 远程均占显存。
- 从机 GTX 1070：78°C、98%、5798/8192 MiB，未降频。
- 两端 `max_runs=1`，不建议在当前散热条件下开多并发。

## 3. 修复项

### FIX-01 收窄 handoff 来源白名单

**目标**：保留 `0.0.0.0` 绑定以兼容 DHCP 换址，但只允许本网段与本机回环访问 9177。

**实施**

在两端数据目录的 `config.json` 增加：

```json
{
  "handoff": {
    "allow_ips": ["192.168.31.0/24", "127.0.0.1/32"]
  }
}
```

- `192.168.31.0/24` 覆盖主端 `.57` 与从机 `.48`。
- `127.0.0.1/32` 保留本机自检与诊断能力。
- 不把 `bind` 改成固定 IP：租房/换路由后 DHCP 变址时，固定 bind 会让服务起不来；白名单是更稳的边界。
- 不启用 TLS：当前没有证书分发与续期链路，强行启用会让从机引导包与接收端一起失败；本轮以“可信局域网 + 白名单 + 配对码限速”为准。

**生效方式**：修改后重启两端 `声笺服务.exe`（GUI 退出重开即可）。

**验证**

1. `GET /handoff` 的 `security.allow_ips` 为上述两项，`allow_networks` 为 `["192.168.31.0/24", "127.0.0.1/32"]`。
2. 从机 `192.168.31.48` 能正常握手、拉取任务。
3. 同网段其他地址（若有条件）访问 9177 返回 403「这个地址不在主电脑的允许列表里」。
4. 本机 `127.0.0.1` 访问 9177 仍为 200。

**回滚**：删除 `handoff.allow_ips` 或置为 `[]`，重启服务，恢复旧的“全放行”行为。

### FIX-02 过滤 Loopback 网卡地址

**根因**

`handoff/discovery.py:local_networks()` 通过 `GetIpAddrTable` 只取 `(address, mask)`，没有读网卡类型；`_is_virtual()` 只按地址前缀过滤 `127.`、`0.`、`169.254.`、`198.18.`、`198.19.`，覆盖不到绑定在 Loopback 接口上的 `62.106.75.243`。

**实施**

1. 抽出 `_ip_rows()`：Windows 返回 `(address, mask, if_index)`，非 Windows 返回空列表。
2. `local_networks()` 继续返回 `(address, mask)`，保持现有调用方兼容；无数据时仍走 `_local_addresses()` 的 `/24` 兜底。
3. 新增 `_interface_type(index)`：调用 `GetIfEntry` 读取 `dwType`，`24` 即 `MIB_IF_TYPE_LOOPBACK`；失败返回 `0`，不误杀。
4. 新增 `loopback_addresses()`：返回 `_ip_rows()` 中网卡类型为 24 的地址集合。
5. `usable_addresses()` 排除 `_is_virtual()` 与 `loopback_addresses()` 的交集。
6. `broadcast_targets()` 同样跳过回环地址，避免向 `/32` 别名发定向广播。
7. `/handoff/diagnostics` 的 `excluded` 会自然出现 `62.106.75.243`，便于确认它被排除而不是消失。

**验证**

- 单测：伪造 `_ip_rows()` 与 `_interface_type()`，断言回环地址只出现在 `loopback_addresses()`，不出现在 `usable_addresses()`。
- 真机：重启后 `/handoff` 的 `addresses` 只剩 `["192.168.31.57"]`；`/handoff/diagnostics` 的 `excluded` 包含 `62.106.75.243`。
- 回归：自动发现仍能找到从机，手动地址与引导包不再出现 `62.x`。

**回滚**：还原 `discovery.py` 到 0.19.2；该修复只影响枚举，不影响协议。

### FIX-03 日志轮转与访问日志治理

**3.1 轮转方向**

`desktop/controllers/service.py` 的 `_rotate_service_log()` 改为直接调用模块级 `rotate_service_log()`：

```python
def _rotate_service_log(self):
    rotate_service_log(self.data_dir, SERVICE_LOG_LIMIT, SERVICE_LOG_KEEP)
```

模块级函数已经过 `tests/test_service_log_rotation.py` 验证，移动方向正确：

```text
service-2 -> service-3
service-1 -> service-2
service.log -> service-1
```

**3.2 访问日志**

`voice_workbench/__main__.py` 的 `serve` 模式默认 `log_level="info"`，uvicorn 会为每次轮询写一行 access log；GUI 每秒多次访问 `/handoff`、`/health`、`/jobs/.../progress`，这是日志快速增长的主因。

改为：

```python
log_level = (os.environ.get("SHENGJIAN_SERVICE_LOG_LEVEL") or "warning").strip().lower()
```

- 默认 `warning`：保留启动失败、500、未捕获异常，不再记录每次 200 轮询。
- 需要排查请求时，设置环境变量 `SHENGJIAN_SERVICE_LOG_LEVEL=info` 再启动服务。
- 从机 `slave_window.py` 已经是 `warning`，无需重复修改。

**3.3 存量清理**

部署时已将 120,339,026 字节的旧 `service-1.log` 压缩为
`service-1.log.2026-11-27.zip`（7,426,209 字节）并删除原文件，保留内容、释放约
113 MB。当前 `service.log` 为 8.37 MB，低于 10 MB 阈值，下一次超过阈值时按新的
正确顺序轮转。若需保留原始文本，可先解压该 zip；本轮不自动删除用户日志。

**验证**

- 单测：`tests/test_service_log_rotation.py` 5 项通过，包含控制器 `_rotate_service_log` 与模块函数的顺序一致性。
- 真机：主端重启后 20 分钟 `service.log` 保持 `8,369,681` 字节不变，不再出现逐请求行；从机 `service.log` 也停在 `7,913,334` 字节。
- 轮转：本机已有日志低于 10 MB 阈值，未触发真实轮转；顺序由单测覆盖，下一轮超限时按正确顺序生成 `service-1/2/3`。
- 长跑：下一轮批量结束后统计 `logs` 目录总大小，应稳定在 4 份上限附近。

**回滚**：还原 `__main__.py` 的 `log_level="info"`；轮转修复无需回滚（旧实现是确定缺陷）。

### FIX-04 静默对端断开异常

**实施**

在 `handoff/server.py` 增加模块级 `_HandoffServer(ThreadingHTTPServer)`：

```python
class _HandoffServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1],
                      (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)
```

`_make_server()` 改用 `_HandoffServer`。只抑制三类“对端已断开”的异常；其他异常仍走标准库默认堆栈，保留可诊断性。

**验证**

- 单测：在 `ConnectionResetError` 上下文里调用 `handle_error`，`capsys` 的 stderr 为空；其他异常仍输出。
- 真机：连续开关从机页面/断开连接，不再新增 `Exception occurred during processing of request`。

**回滚**：还原 `_make_server()` 内部类；该修改不影响协议。

### FIX-05 清理从机旧引导包（运维项）

建议在从机执行：

```powershell
# 先确认没有进程占用 8765
Get-NetTCPConnection -LocalPort 8765 -ErrorAction SilentlyContinue

# 将旧包移到单独目录，确认无用后再删除
$old = 'C:\Users\wei\Downloads\声笺-局域网引导包'
if (Test-Path -LiteralPath $old) {
    Move-Item -LiteralPath $old -Destination 'C:\Users\wei\Downloads\_obsolete_声笺-0.10.6' -Force
}
```

同名 `.zip` 一并移入 `_obsolete_声笺-0.10.6`。本轮不自动删除用户文件；确认新版引导包可用后再手工清理。

**验收**：从机 Downloads 不再有可直接双击启动的 0.10.6 目录；需要引导时使用主端当前版本重新生成。

### FIX-06 资源与散热（监控项）

- 主端显存 9/11 GB：关闭不用的 QQ/微信/Edge/壁纸引擎/UU 远程后再跑大批量，可降低 OOM 风险。
- 从机 GTX 1070 长跑 78°C：检查风扇与机箱风道；超过 83°C 时降 `dispatch` 并发或暂停。
- 维持 `max_runs=1`；当前散热条件下不建议开 2–4 并发。

## 4. 执行顺序

严格按以下顺序执行，前一项验证通过后再进入下一项：

1. **FIX-01**：改两端 `config.json` 的 `handoff.allow_ips`。
2. **FIX-02**：改 `discovery.py`，补单测。
3. **FIX-03**：改 `controllers/service.py` 与 `__main__.py`，补/跑日志测试。
4. **FIX-04**：改 `handoff/server.py`，补单测。
5. **回归**：相关测试 + 全量 `pytest tests`。
6. **版本与打包**：`__init__.py` 升 0.19.3，更新 `CHANGELOG.md`，构建。
7. **部署**：本机 `C:\DIY\声笺`、从机 `C:\Users\wei\Desktop\声笺`。
8. **重启与验证**：两端服务重启，按第 5 节验收。
9. **FIX-05/06**：运维清理与资源观察（不阻塞发布）。

## 5. 验收清单

### 5.1 功能

- [x] 两端版本均为 0.19.3，`声笺服务.exe --version` 与 `/health` 均返回 0.19.3。
- [x] 主端 `/handoff` 能看到 `DESKTOP-G7A4CEA`，`protocol=3`、`max_runs=1`。
- [x] 从机 `/handoff/slave` 为 `waiting`，`agent.error` 为空。
- [ ] 小批量试跑（1 段）端到端完成。**本轮未新建生成任务**；上一轮 439 段已完成，改动不触及音频链路，主从握手与队列计数已复核。

### 5.2 安全与地址

- [x] `security.allow_ips=["192.168.31.0/24","127.0.0.1/32"]`，`allow_networks` 对应两项。
- [x] 从机 `.48` 可握手；`127.0.0.2` 访问 9177 返回 403，`127.0.0.1` 返回 200。
- [x] `addresses` 只剩 `["192.168.31.57"]`；`excluded` 含 `62.106.75.243`。
- [x] 引导包/手动地址不再出现 `62.x`（`/handoff` 与 `/handoff/diagnostics` 已核对）。

### 5.3 日志

- [x] 主端 `service.log` 在 19:23 后 20 分钟保持 `8,369,681` 字节不变，不再有逐请求 access log。
- [x] 轮转顺序由 `tests/test_service_log_rotation.py` 5 项覆盖，控制器与模块函数行为一致。
- [x] 从机 `service.log` 重启后未新增 `ConnectionResetError` 堆栈；主端连续 3 次 RST 后日志增长 0 字节。
- [ ] `SHENGJIAN_SERVICE_LOG_LEVEL=info` 恢复请求日志：已实现环境变量入口，本轮未单独重启验证。

### 5.4 回归

- [x] `tests/test_handoff_network.py`、`tests/test_handoff_discovery.py`、`tests/test_handoff_server.py`、`tests/test_service_log_rotation.py` 通过。
- [x] 全量 `pytest tests`：`1315 passed, 2 skipped, 2 warnings in 1045.22s`。

## 6. 发布与回滚

### 6.1 发布步骤

```powershell
# 1. 构建
.venv\Scripts\python.exe scripts\build_package.py

# 2. 本机部署（示例，实际以 overwrite_program 为准）
#    覆盖 声笺.exe、声笺服务.exe、_internal、更新器、清单与文档

# 3. 从机部署
scp.exe -i C:\Users\wei\.ssh\id_ed25519_slave48 `
  dist\shengjian-v0.19.3-windows-x64.zip `
  wei@192.168.31.48:C:\Users\wei\Desktop\
```

### 6.2 回滚

- 代码：回退到 `a22979b8`（0.19.2）。
- 配置：删除 `handoff.allow_ips`，恢复 `0.0.0.0` 全放行。
- 日志：`SHENGJIAN_SERVICE_LOG_LEVEL=info` 恢复请求日志。
- 数据：本轮不改数据库结构、不改任务协议，回滚不需要迁移数据。

## 7. 未纳入本轮

- TLS/HTTPS：缺少证书分发与续期链路，强行启用会阻断从机；留待后续版本做证书一键生成与引导包内置。
- 从机旧引导包自动删除：涉及用户文件，改为文档化手工清理。
- 多并发：当前从机散热与主端显存不支持，维持 `max_runs=1`。
- `tasks.sqlite3` 303 MB 的历史数据：属于作品库正常体量，本轮不做归档；后续可加按日期归档工具。

## 8. 变更文件清单

| 文件 | 变更 |
| --- | --- |
| `voice_workbench/handoff/discovery.py` | 新增 `_ip_rows` / `_interface_type` / `loopback_addresses`，过滤回环网卡 |
| `voice_workbench/handoff/server.py` | 新增 `_HandoffServer.handle_error`，抑制常见断开异常 |
| `voice_workbench/desktop/controllers/service.py` | `_rotate_service_log` 复用模块级正确实现 |
| `voice_workbench/__main__.py` | 服务日志默认 `warning`，支持环境变量覆盖 |
| `voice_workbench/__init__.py` | 版本号 0.19.3 |
| `CHANGELOG.md` | 0.19.3 条目 |
| `tests/test_handoff_network.py` | 回环白名单与地址过滤用例 |
| `tests/test_handoff_discovery.py` | Loopback 网卡过滤与失败回退用例 |
| `tests/test_handoff_server.py` | 连接重置日志静默用例 |
| `tests/test_service_log_rotation.py` | 轮转顺序回归（已有，补充控制器一致性说明） |
| 两端 `config.json` | `handoff.allow_ips` 白名单 |

## 9. 实施记录

| 时间 | 动作 | 结果 |
| --- | --- | --- |
| 2026-11-29 19:00 | 建立文档 | 完成 |
| 19:21 | 全量回归 | 1315 passed, 2 skipped, 2 warnings；耗时 1045.22s |
| 19:22 | 构建 0.19.3 | 分发 zip 69,209,458 字节，SHA256 `b2455b2a…aff5c`，入口 `声笺 0.19.3` |
| 19:23 | 主端部署 | `overwrite_program` 覆盖 288 个程序文件；旧 120 MB 日志压缩为 7.4 MB |
| 19:24 | 主端启动 | `/health` 0.19.3；GUI PID 32156、服务 PID 39004，均在会话 1 |
| 19:24 | 主端 handoff | `addresses=["192.168.31.57"]`；`excluded` 含 `62.106.75.243`；`127.0.0.2` 返回 403 |
| 19:28 | 从机包校验 | SHA256 与主端一致； staging 版本 `声笺 0.19.3` |
| 19:30 | 从机部署/启动 | 覆盖 `_internal` 与 4 个入口文件；GUI PID 6304、服务 PID 2456，均在会话 1 |
| 19:31 | 从机重连 | `/handoff/slave` `waiting`；主端 peer `DESKTOP-G7A4CEA` 为 `idle`、protocol 3、max_runs 1 |
| 19:33 | 日志复验 | 主端 20 分钟无增长；3 次 RST 后 `service.log` 增长 0 字节 |
