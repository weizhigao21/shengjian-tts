# 主从模式优化方案与修复记录

- 状态：本轮完成（P0/P1/P2 状态表中的待办已收口；P2-3 的 hub 拆分以模块化拆出为准）
- 建立时间：2026-11-28
- 范围：`voice_workbench/dispatch/`（控制面）+ `voice_workbench/handoff/`（数据面）
- 基线：`98059db`（v0.19.1），`tests/test_dispatch*.py` 59 项通过
- 关联设计：`docs/DISPATCH_V3.md`

## 1. 总体评价

当前实现是一套**协议层质量较高、控制面主路径可用、v2/v3 主要写入路径已收敛**的局域网主从系统。

做得好的部分：

- 长期 token + epoch + sha256 回执 + 幂等 claim + SQLite 账本，构成了「同一段不会被两台机器同时写坏」的基础。
- `plan` / `claim` / `upload` / `commit` 主路径有真实 HTTP 测试；注释把每条规则的失效场景写清楚了。
- 主端与从端的职责边界基本正确：主端拥有 spec、调度与租约，从端只负责执行与安装，回填由注入的 `ResultAdopter` 完成。
- 一 peer 多单通过“主端槽位 + 从机多个单批子代理”实现，不需要把单个 Agent 的状态机重写成并发版；每个槽有独立断点文件。
- v2 的 `report(FAILED)` 与 v3 的 `commit(outcome != ok)` 共用 `control.mark_failed`，失败归因、冷却与 epoch+1 不再两套写法。

已解决的关键问题：

- 调度支持 priority、aging、可选长度配对与容量/显存软感知；一台从机可按槽位同时跑 2–4 批。
- deadline、peer 冷却、逐项状态、从机断点恢复、Bundle 资产语义与 TLS/绑定边界均已落地。
- 状态仍有三份（hub 内存、`dispatch.sqlite3`、作品库 `tasks.sqlite3`），但 per-item 回执与 commit 已闭环，重复/缺项/坏音频有回归拦住。

结论：适合「1 主 + 1~3 从、有人值守、任务量中等」；跨公网、无人值守 HA 仍不是本方案目标。

## 2. 目标与非目标

### 目标

1. 消除「结果静默错配」：旧 run、旧 spec、坏音频不得装进当前作品。
2. 消除「失败即永久卡死」：失败任务可重派，卡死任务能被 deadline 回收。
3. 消除「手动派发与本地队列双算」：两条入池路径语义一致。
4. 让取消、吊销、租约回收形成闭环，不再靠人工清库。
5. 保证从机自己的作品与音色不被 `batch` 资产交接覆盖。
6. 为后续 scheduler / Bundle 留出清晰的扩展点。

### 非目标（本轮不做）

- 多主 / HA / 跨公网调度。
- 完整 Bundle 内容寻址与差量传输（保留 `inventory=501`，只做安全边界）。
- 推理层（批量后端、模型加载）的改造。
- 协议大版本升级。所有改动保持 v2/v3 线格式兼容，只加字段、不加必填字段。

## 3. 修复原则

1. **先正确、后性能**：任何会让用户听到错误音频的问题优先于吞吐。
2. **向后兼容**：旧任务、旧从机、旧账本记录仍要能读；新增字段必须有默认值。
3. **单一语义**：同一件事只留一条写入路径，v2/v3 共用底层状态机。
4. **可观测**：每个自动动作都要留下事件与原因，避免「界面显示完成但作品里没有」。
5. **可回滚**：每一项改动独立成小提交；配置开关优先于代码回退。

## 4. 问题清单与状态

状态：`待修复` / `进行中` / `已完成` / `已验证` / `遗留`

### P0：正确性与数据安全

| 编号 | 问题 | 位置 | 影响 | 状态 |
|---|---|---|---|---|
| P0-1 | 失败任务无法重派，`plan` 命中 FAILED 直接 reused | `hub.py` plan/_take、`http_api/dispatch.py` | 一条坏文本锁死整段，只能删账本 | 已验证 |
| P0-2 | 手动派发不暂停本地队列，本地与远端重复计算 | `http_api/dispatch.py` | 远端结果被 adopter 跳过，两台机器白烧 | 已验证（含 clear 恢复） |
| P0-3 | task/item 幂等键不含 fingerprint/overrides/take；spec 用 voice id | `hub.py` plan、`protocol.py` spec_digest | 改参数、换参考音频不重算；改标题产生重复任务 | 已验证 |
| P0-4 | 从机只判 `run` 有无，不校验 id/epoch；hub 在 run 失效时另派新活 | `agent.py` _run_task_v3、`hub.py` poll | 从机算旧批、新批空转，上传全 409 | 已验证 |
| P0-5 | 回填无 spec/代际校验；上传不验 WAV | `hub.py` upload、`adopter.py`、`agent.py` | 旧 take/旧音色/坏音频可能装进当前段 | 已验证 |
| P0-6 | `batch` 资产 scope 包含 config.json 与 tasks.sqlite3 | `handoff/manifest.py`、`client.py` | 从机自己的音色与作品被主端覆盖 | 已验证（作品库 + 本机音色合并） |

### P1：可用性与一致性

| 编号 | 问题 | 位置 | 影响 | 状态 |
|---|---|---|---|---|
| P1-1 | deadline 无人执行；取消只撤 queued；无命令队列 | `hub.py` start/_expire/cancel_job | 卡死任务永久 RUNNING；取消后仍回填 | 已验证 |
| P1-2 | 无 `peers_tried` / peer 冷却 / 失败归因 | `hub.py` _take/_assign/commit | 一台坏机器可连续吃掉 3 次尝试 | 已验证（peer 冷却用例） |
| P1-3 | 租约到期立即回池，`upload_grace` 未使用；从机无断点 | `hub.py` _expire、`agent.py` | 已生成未传的重算；从机重启整批重算 | 已验证：上传宽限 + 真实子进程 kill/restart 续跑 |
| P1-4 | 无音频合法性校验 | `hub.py` upload | 坏 wav 进入 received，任务仍 DONE | 已验证 |
| P1-5 | 进度覆盖、adopted/skipped 仅进程内计数、throughput 取插入序 | `hub.py` poll/_return/snapshot | 已收条数归零；跨会话数字对不上 | 已验证：跨 hub 重启统计与 throughput 仍可读 |
| P1-6 | 上传在全局锁内写盘；`.part` 文件名不唯一 | `hub.py` upload/accept_result | 上传峰值阻塞所有 peer 心跳 | 已验证（8 路并发） |
| P1-7 | 跨进程写为 last-writer-wins，`_expire` 盲写 | `store.py` save_task、`hub.py` _expire | 多进程时覆盖新租约/epoch | 已验证（陈旧修订号被拒） |
| P1-8 | `revoke` 无 HTTP 入口；enroll 可轮换 token；配对码持久化 | `hub.py` enroll/revoke、`server.py` | 无法从界面踢设备；持码者可顶替身份 | 已完成：revoke、配对码持久化、限速、绑定地址、IP 白名单、可选 TLS 与 HTTPS 引导包 |
| P1-9 | 本地工人任一段失败即整单失败，不上传已成功的段 | `local_worker.py` _run_task | 一条坏文本白算 7 段 | 已验证（部分成功用例） |

### P2：性能、维护与扩展

| 编号 | 问题 | 位置 | 影响 | 状态 |
|---|---|---|---|---|
| P2-1 | 一 peer 一单；无容量/显存/长度配对/优先级/aging | `hub.py` _take | 强卡闲置、弱卡 OOM、padding 浪费 | 已完成：priority + aging + 长度配对 + 容量/显存软感知 + 一 peer 多单（2–4 槽） |
| P2-2 | 7 天任务全量驻留；`order` 只增不减；inbox 无 GC；save_tasks 伪批量 | `hub.py`、`store.py` | 长期运行内存/IO/磁盘线性增长 | 已验证（order/inbox/内存/账本均回收） |
| P2-3 | hub 1006 行、v2/v3 双写路径、无类型模型、死代码 | `hub.py` | 新人按文档误判，改一处要动两套 | 已完成：`model.py` 类型/视图、`legacy.py` v2、`maintenance.py` 回收、`control.py` 失败归因；hub 拆分到约 1209 行 |
| P2-4 | 缺崩溃/并发/坏音频/陈旧 spec/手动派发/deadline 用例 | `tests/` | 上述缺陷无法被 CI 拦住 | 已完成：并发 8 路上传、真实进程崩溃续跑、300 任务长跑、跨重启统计 |
| P2-5 | `dispatch.protocol=2` 只拦 enroll，poll/run 仍走 v3 | `server.py` | 回滚开关名不副实 | 已验证 |

## 5. 修复方案

### P0-1 失败重派

- `MasterHub.retry(task_ids)`：只允许 FAILED/CANCELLED；重置 `state=QUEUED`、`attempts=0`、清 slave/lease/run_state/partial/error，`epoch += 1`，保留 `received`（已交回的条目不重算）。
- `plan(..., retry_failed=False)`：手动派发传 `True`，自动分流保持 `False`，避免自动路径反复重试内容错误的任务。
- 新增 `POST /handoff/dispatch/retry`，body `{"task_ids": [...]}` 或 `{"job_id": "..."}`；传 `job_id` 时重派该作品所有 FAILED 任务。
- 验收：失败任务的段可再次进入池子；重派后 epoch 增加；已收到的条目不重算。

### P0-2 手动派发暂停

- `dispatch_plan` 在 `m.lock` 内完成 `plan` + `store.pause_segments(job_id, idxs, True)`，与 `dispatch/auto.py` 同源。
- 返回 `paused` 数量，便于诊断。
- 验收：手动派发后本地队列不再取这些段；`clear` 后恢复。
- 路由级回归：派发后 `paused` 计数增加、对应段 `queue_paused=1`；`POST /handoff/dispatch/clear` 后恢复为 0。

### P0-3 身份键统一

- task seed 改为：`job | voice_id | fingerprint | overrides | take | start | texts`（去掉 title，标题只用于展示）。
- item spec 使用 `fingerprint`（缺省回退 voice id），并把 `spec` 写入 item。
- `run_view[items]` 带 `spec`；上传带 `X-Spec`，hub 比对后再落盘。
- `plan` 前按 `(job, idx, spec)` 查重：已被其他活动任务覆盖的条目不再入池；同段不同 spec 时，旧的 QUEUED 任务标记 CANCELLED（RUNNING 任务 `epoch += 1` 后失效）。
- 验收：改 speed/参考音频后再次派发会创建新任务；同一 spec 重复派发不产生重复任务；改标题不再产生新任务。

### P0-4 run 身份校验

- `Agent._run_task_v3` 校验返回 run 的 `id` 与 `epoch`；不一致视为 lost。
- `MasterHub.poll`：带 `run` 但已不属于调用者时，不再顺手 `_take`，返回 `{"run": None, "lost": True}`；从机下一轮不带 run 再领新活。
- 验收：断网/租约回收后，从机不会继续算旧批；新批不会被静默搁置。

### P0-5 spec 与音频校验

- `upload` 增加 `spec` 参数：条目有 spec 且请求头不一致 → `DISPATCH_STALE_SPEC`。
- `upload` 落盘前用标准库 `wave` 校验：非 WAV、0 帧、无法读取 → `DISPATCH_BAD_AUDIO`，不写回执。
- `ResultAdopter` 复核：item spec 与当前 segment 的 text + fingerprint + task.overrides 重算不一致 → skip（`stale-spec`）。
- 新增错误码 `DISPATCH_STALE_SPEC`。
- 验收：旧 take/旧音色结果被拒收；坏 wav 不进 received；作品不会被静默错配。

### P0-6 资产 scope

- `manifest._data_entries`：`tasks.sqlite3` 只在 `full` scope 带；`batch/recognition` 不再覆盖从机作品库。
- `client.receive` 在接收前把本机 `config.json` 的 voices/model_templates 读进内存；新配置落盘后由 `merge_local_voices` 并回（不是只依赖 `.incoming` 路径），同 id 以主端为准，本机独有音色保留。
- 验收：batch 交接后从机自己的作品仍在；本机独有音色条目仍在；full 仍可整机镜像。

### P1-1 deadline 与取消

- `_expire` 检查 `task["deadline"]`；超时 → `ORPHANED/ABANDONED` 后回池，并记事件。
- `cancel_job` 对 RUNNING 任务：置 CANCELLED、清 slave、`epoch += 1`、租约清零并落盘；从机下一次 poll 得到 `lost`，本地取消。
- 新增 `cancel_task(task_id)` 与 `POST /handoff/dispatch/cancel`。
- 验收：卡死任务在 deadline 后回池；取消后不再回填。

### P1-2 peer 冷却与失败归因

- task 增加 `failure_by`（slave → 次数）与 `peers_tried`；同一 peer 对同一任务失败 2 次后不再派给它。
- 失败写 `peer["failures"]`；连续 3 次失败 → `cooldown_until = now + 300`，`_take` 跳过；成功清零并记 `last_error`。
- 判死条件：`attempts >= MAX_ATTEMPTS` 或 `len(peers_tried) >= MAX_ATTEMPTS`。
- 验收：一台坏机器不会吃掉全部 3 次；冷却期任务只派给其他 peer。

### P1-3 上传宽限与从机断点

- `_expire`：租约到期且已有回执时，先进入 `ORPHANED`，保留 `upload_grace`；宽限内原从机可用同一 epoch 续传；宽限后才回池。
- 全部条目已回执的任务直接关单（保持原行为）。
- `Agent` 写 `dispatch/agent-state.json`（run/epoch/job）；重启后同 run 优先复用本地 job，按文本匹配已产出段，只补传缺的条目。
- 验收：kill 从机后重启，不重算已上传段；断网 30 秒内回来可续传。
- 回归已覆盖「租约过期且有回执 → ORPHANED → 原从机同 epoch 补传 → commit DONE」；`tests/test_agent_crash_resume.py` 用真实子进程 kill/restart 验证断点续跑。

### P1-4 音频校验

与 P0-5 合并实现：hub 落盘前 `wave` 校验，adopter 保留二次校验。

### P1-5 进度与统计口径

- `done = min(total, len(received) + progress)`；`progress` 单独存 `progress` 字段。
- `_return` 把 adopted/skipped 写回 task（`adopted_count`/`skipped_count`），`snapshot.returned` 汇总账本，不再只用进程内计数。
- `throughput` 取 `updated` 最大的任务。
- 验收：部分重派后已收条数不归零；重启后 adopted/skipped 仍可读。

### P1-6 锁外 IO

- `upload` 两阶段：锁内取 item/判重；锁外写唯一 `.part` + WAV 校验；锁内复核 epoch 后 rename + 写回执。
- v2 `accept_result` 同样使用唯一临时名。
- 验收：8 路并发上传/commit 时回执不丢、`.part` 不互相覆盖，任务到齐后 DONE。

### P1-7 条件过期

- `DispatchStore.expire_task(ident, now, mutate)`：`BEGIN IMMEDIATE` 内复核 `state == running` 且 `lease_until < now` 才写入；否则返回 None。
- `_expire` 使用它；失败则从账本重载。
- 验收：两个进程同时过期同一任务，只有一个写入生效；后写者看到新租约后不动。

### P1-8 身份与吊销

- 新增 `POST /handoff/peers/{slave}/revoke`。
- `enroll` 在已有 token 且请求 token 不匹配时记一条警告事件（保留轮换行为，避免丢 token 的从机无法自助恢复），文档明确「配对码是长期入场券」。
- 配对码与端口写入 `data/pairing/link.json`，重启沿用；`test_link_persistence.py` 已覆盖。
- 错误配对码按来源 IP 限速：60 秒内错 10 次，封 5 分钟，返回 `DISPATCH_RATE_LIMIT`(429)；成功请求清零。GET 资产路径与 POST 派活路径都计数。
- 网络边界：`config.json -> handoff` 可配 `bind`（默认 `0.0.0.0`）、`allow_ips`（单 IP 或 CIDR，逗号/空格分隔）、`tls_cert` / `tls_key`。白名单对所有 GET/POST 生效；非法条目 fail-closed；TLS 文件缺失或只填一半时 `link` 直接报错，不回落明文。
  ```json
  {"handoff": {"bind": "192.168.1.5", "allow_ips": ["192.168.1.0/24"],
               "tls_cert": "data/certs/server.crt", "tls_key": "data/certs/server.key"}}
  ```
- `status.security` 暴露 bind/白名单/TLS/`tls_error` 与「明文监听所有网卡」提示；`public_host()` 按绑定地址生成给从机的地址，绑 `127.0.0.1` 时不会误报局域网 IP。
- HTTPS 时引导包记住 `scheme=https`，批处理把 `--scheme https` 带给 `handoff-receive`；接收端支持 `--ca` 与显式 `--insecure`，自签证书需在接收命令里加 CA 路径。

### P1-9 本地工人部分成功

- `_run_task` 逐段上传成功的音频；只要有失败段，先交回好的段，再 `report(FAILED)`，让主端保留回执并重派缺项。
- 验收：2 段坏 1 段时，好的 1 段已装回。

### P2-1 优先级、aging、多单

- task 新增 `priority`（默认 0）；`plan(..., priority=)` 与手动派发 body 可传。
- `_take` 按「priority + 等待时长/AGING_SECONDS」降序挑任务；同有效优先级仍按 `order` 的 FIFO，并在同一槽位上保持幂等。
- aging 每等满 5 分钟加一级，最多 100 级：高优先级仍先走，但低优先级不会因持续新流量永久压尾。
- `pair_lengths=True`（手动派发 body 可传）按文本长度稳定排序后再切块，让同批长短更接近；默认关闭，不改变原顺序与任务 id。
- 容量/显存只做同有效优先级内的次级排序：剩余条目超过从机「每批 N 条」的任务排在刚好放得下的任务后面；GPU 余量低于 10% 时优先小批，低于 25% 只记录偏紧、不改变顺序；资源快照超过 `PEER_METRICS_TTL`（30 秒）即失效。
- 容量偏好不构成硬拒绝：池子里只剩大任务、或只剩单台不合适的机器时仍会派出去，避免为了省显存把任务饿死。
- 一 peer 多单：主端按 `(slave, slot)` 记录每槽的任务，`max_runs` 是「主端配置 + 从机自报」夹紧后的上限；从机侧由 `Agent._start_pool` 起 2–4 个单批子代理，各占一个槽、各有一份 `agent-state-<slot>.json`。默认仍是 1，保持旧行为和旧断点文件；主端与从机都设 `dispatch.max_runs_per_peer` 为 2–4 才启用。
  ```json
  {"dispatch": {"max_runs_per_peer": 2}}
  ```
- 验收：高优先级任务先于低优先级任务被领走；等得够久的低优先级任务能追上新鲜的高优先级任务；开启长度配对后短文本与短文本同批；同优先级下设备批量放得下的任务先于超批量任务；显存紧张时小批先走；陈旧资源快照不影响顺序；旧账本缺 `priority` 时按 0 处理；两个槽各领一批、第三槽拿不到；两个子代理能同时在飞。

### P2-3 拆分与路径收敛

- 新增 `voice_workbench/dispatch/scheduler.py`：`remaining_items`、`effective_priority`、`capacity_rank`、`rank_key` 四个纯函数，不碰锁、账本与网络。
- `hub._take` 只保留「遍历候选、硬约束、领取」；排序原因集中在 scheduler，可脱离运行中的 hub 单测。
- 新增 `model.py`：`Task`/`Item`/`Peer` TypedDict 与 `open_items`、`public_view`；`legacy.py` 接管 v2 的 claim/report/accept_result；`maintenance.py` 接管租约回收、FIFO 裁剪、收件箱 GC；`control.py` 统一 v2/v3 失败归因与 peer 冷却。
- `hub.py` 从约 1480 行降到约 1209 行，保留领取/续租/上传/commit/快照主路径；v2 与 v3 的失败写入都走 `control.mark_failed`。
- 验收：拆分前后 dispatch 全套行为不变；失败重派、peer 冷却、epoch+1 在 v2 report 与 v3 commit 两条路都成立。

### P2-5 回滚开关

- `_dispatch_v3` 入口检查 `hub.protocol >= 3`，否则回 `DISPATCH_VERSION`。
- `Agent._loop_v3` 收到 `DISPATCH_VERSION` 时把 `self.protocol` 置 2 并返回外层，走 v2。
- 验收：`dispatch.protocol=2` 后，已登记从机下一次 poll 被拒并自动切回 v2。

## 6. 验收与测试

每项修复至少补一条回归用例。当前已自动化覆盖：

- `tests/test_dispatch_scheduler.py`：纯函数层覆盖剩余条目、优先级压过容量、容量打平、aging 封顶、显存压力与指标过期。
- `tests/test_dispatch_fixes.py`：身份键（指纹/标题）、失败重派且不重算已收回执、旧 run 不串新批、陈旧 spec、坏音频、deadline 回收、取消运行中任务、peer 连续失败冷却、优先级先于 FIFO、aging 追上新鲜高优先级、可选长度配对、容量适配、显存紧张小批优先、陈旧指标不影响顺序、上传宽限补传、8 路并发上传。
- `tests/test_handoff.py`：batch 不带 `tasks.sqlite3`（full 才带）、batch 接收保留从机本机音色与模板、错误配对码限速。
- `tests/test_handoff_network.py`：绑定地址、IP 白名单、非法条目 fail-closed、TLS 缺文件或只填一半均不回落明文、HTTPS 引导包保留协议。
- `tests/test_agent_crash_resume.py`：真实子进程被 kill 后重启，复用同一 job、不重新 submit、只补传缺项。
- `tests/test_dispatch_multi_run.py`：两个槽各领一批、第三槽拿不到、两个子代理同时在飞。
- `tests/test_dispatch_store.py` / `test_local_worker.py`：陈旧修订号拒写、终态任务内存回收、本机工人部分成功后交回、跨 hub 重启 adopted/skipped/throughput 仍可读、300 任务长跑后 order 不膨胀。
- `tests/test_dispatch.py` / `test_dispatch_v3.py`：主路径、v2/v3 协议回退、手动派发的本地暂停与 clear 恢复。
- `tests/test_selftest.py`：50 条池子回环；夹具已改为真实 WAV，确保音频校验不会误杀。
- 已自动化：从机崩溃续跑、八路并发、300 任务长跑、绑定/白名单/TLS 配置错误。

基线命令（PowerShell）：

```powershell
cd E:\code\集成文本生语音程序
.venv\Scripts\python.exe -m pytest tests -q --no-header
```

本轮实测：全量 `pytest tests -q --no-header` 为 `1310 passed, 2 skipped, 2 warnings`（8:07）。两条 warning 都是 Starlette/httpx 的依赖弃用提示；dispatch/handoff 相关用例全绿。

## 7. 进度记录

| 日期 | 内容 | 结果 |
|---|---|---|
| 2026-11-28 | 建立方案，完成代码走读与基线测试 | 59 passed |
| 2026-11-28 | P0-1 ~ P0-6 全部落地 | 核心组全绿；新增 6 条 dispatch 回归 |
| 2026-11-28 | P1-1 ~ P1-9 主要路径落地 | deadline/取消/spec/音频/回填/本机工人/配置合并均有实现 |
| 2026-11-28 | 修复被新 WAV 校验暴露的测试夹具 | `test_selftest.py` 改真实 WAV；边界/服务/UI 组 44 passed |
| 2026-11-28 | 汇总回归（dispatch/handoff/自测/边界/服务/UI） | 218 passed, 1 warning |
| 2026-11-28 | P2-2/P2-4/P2-5 | order/inbox 已裁剪、回归已补、v2 回滚已验证；其余遗留 |
| 2026-11-29 | 补 peer 冷却、陈旧修订号、本机部分成功用例 | 30 passed（相关三文件） |
| 2026-11-29 | P2-2 完成内存/账本回收 | 汇总回归 222 passed, 1 warning |
| 2026-11-29 | P2-1 第一小步：优先级调度 | 核心 dispatch 41 passed；容量/aging 仍遗留 |
| 2026-11-29 | P2-1 第二小步：aging | 汇总回归 224 passed, 1 warning |
| 2026-11-29 | P2-1 第三小步：可选长度配对 | 核心 dispatch 73 passed；容量/多单仍遗留 |
| 2026-11-29 | P2-1 第四小步：容量/显存软感知 | 容量调度 4 例全绿；一 peer 多单仍遗留 |
| 2026-11-29 | P2-3 第一步：调度排序抽出纯函数 | 新增 scheduler 5 例；汇总回归 234 passed |
| 2026-11-29 | P1-6 补 4 路并发上传回归 | 汇总回归 235 passed |
| 2026-11-29 | P1-8 错误配对码限速 | handoff 47 passed；TLS/绑定仍遗留 |
| 2026-11-29 | P1-3 补上传宽限补传回归 | 汇总回归 237 passed；真机 kill 恢复由后续真实子进程用例覆盖 |
| 2026-11-29 | 全量 `pytest tests` | 1293 passed, 2 skipped, 2 warnings（5:23） |
| 2026-11-29 | P0-2 路由级暂停/恢复用例 | 全量回归 1294 passed, 2 skipped |
| 2026-11-29 | P2-4 metrics 线程异常守卫 | 全量回归 1295 passed, 2 skipped, 2 warnings |
| 2026-11-29 | P1-8 绑定地址/IP 白名单/可选 TLS/HTTPS 引导包 | 网络组 8 passed |
| 2026-11-29 | P1-3 真实子进程 kill/restart 续跑 | 崩溃续跑 1 passed |
| 2026-11-29 | P2-1 一 peer 多单（槽位 + 子代理池） | 多单 2 passed，核心 dispatch 83 passed |
| 2026-11-29 | P2-3 模块化拆分与失败归因收敛 | dispatch 83 passed |
| 2026-11-29 | P2-4 八路并发/300 任务长跑/跨重启统计 | store 19 passed |
| 2026-11-29 | 本轮收口：P1-3/P1-8/P2-1/P2-3/P2-4 | 全量 1310 passed, 2 skipped, 2 warnings（8:07） |

## 8. 风险与回滚

- 身份键升级会让升级前已入池的旧任务与新任务并存一次；升级前建议先「清空任务池」。
- `batch` 不再带 `tasks.sqlite3` 后，靠资产交接迁移作品的用户需要改用 `full`；文档与界面文案要同步。
- 所有改动均可通过 `dispatch.database.enabled=false` 退回纯内存，或通过 `dispatch.protocol=2` 退回 v2 通道。

## 9. 收口与后续

- 状态表中的 P0/P1/P2 待办已收口：一 peer 多单、hub 拆分、真实进程崩溃续跑、八路并发、300 任务长跑、绑定/白名单/可选 TLS 均已落地；真实 TLS 握手仍需在有证书的环境做一次端到端验证。
- 非目标（不是欠账）：多主/HA、跨公网调度、完整 Bundle 内容寻址与差量传输、推理层改造、协议大版本升级。
- 后续可选加固：HTTPS 自签证书的自动引导（目前接收命令需手工 `--ca` 或调试用 `--insecure`）、从机崩溃时的显存残留清理、更多真机型号的长跑验证。
