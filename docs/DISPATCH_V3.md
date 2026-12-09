# 主从批量推理 v3：空白从机的开箱即用

> 状态：设计稿（2026-11-27）。取代 `HANDOFF.md` 第 15 节（v2 分发）中关于**调度、回收、资产前置**的部分；
> 第 1–14 节的交接传输机制仍然有效，v3 只把它降级为「数据面的一种实现」。

## 0. 三句话

1. **现在这条链路把从机的 GPU 用在了最差的一档**：主端界面固定 `chunk=1`，从机拿到的 job 只有一段，
   批量后端 `claim_batch` 又只能在同一个 job 内合批（`WHERE job_id=? AND generation=?`），
   所以每一次运行都是批 1——实测 248 ms/帧（约 1.5 秒/条），而批 8 是 41–43 ms/帧（约 0.3 秒/条）。
   差 4.5–5 倍，不是优化问题，是**把执行单位当成了调度单位**。
2. **回收是一条裸 POST 流**：没有批次清单、没有逐项账本、没有 epoch，连接一抖就从「已算完 5 段」退回「一段都没有」，
   重算全部；同一个 item 被重派给同一台机器时，旧 run 的迟到写入还会被当成有效结果收下。
3. v3 把三件事拆开：**Item（真相，绑作品段）**、**Run（执行，绑一台机器的 epoch）**、**Bundle（前置资源，内容寻址）**。
   主端只做「把 item 组成 run、发租约、收 manifest、写账本」，从端只做「按 run 执行、按项上传、断点续传」。
   空机开箱即用 = 自举包 → 能力探测 → 差量资产 → 首次就绪，全程零手工。

---

## 1. 目标、边界与硬约束

### 1.1 目标场景

一台**全新 Windows**：没有 Python、没有声笺、没有模型、没有音色，只有网线和一块 NVIDIA 显卡（驱动可能缺失或过旧）。
用户在主电脑上点两下，目标机在 15 分钟内变成「可接活 · 8 条/批」，之后所有操作都在主电脑上完成：
创建与拆分任务、调度、监控、回收、重试、清点。目标机上不需要任何命令行、不需要再点一次「允许」。

### 1.2 职责边界（谁拥有什么）

| 能力 | 主电脑 | 从电脑 |
|---|---|---|
| 作品 / 文本 / 参数（spec） | **拥有**，唯一真相 | 只读执行，逐字照做，**不许**改文本、换音色、调参 |
| 任务拆分与合批 | **拥有**（Item 与 Run 都由主端生成） | 无调度决策权 |
| 租约、重试、回填 | **拥有** | 只能「上报失败原因」与「拒绝接单」（附原因，避免 OOM 硬崩） |
| 环境 / 模型 / 音色的**版本与清单** | **拥有**（Bundle 由主端生成） | 拥有本机**安装动作**与结果校验 |
| 本机音色库、本机作品 | 不碰 | **拥有**（资产同步只按 id 合并，绝不整体覆盖） |
| GPU 驱动 | 不负责安装 | 探测并上报，缺失时阻断并给出可执行指令 |

### 1.3 明确不做

- **不装显卡驱动**。驱动安装要重启、可能黑屏，属于「用户必须在场」的动作。只探测、只阻断、只给版本要求。
- **不做模型切分 / 张量并行**。3 秒音频的中间态传输已经贵过一帧的计算。
- **不做跨公网**。同网段 + 显式配对是安全边界；数据面无 TLS，文档继续写明不要在公共网络使用。
- **不做多主**。一台从机同一时刻只服务一个主端；切换主端必须显式解绑。
- **不做从机之间的 P2P 传资产**（P4 之后可评估：Bundle 是内容寻址的，天然支持，但先不引入第三方面的状态）。
- **不做实时流式**。批量是「整段出」，没有逐帧回传的需求。

### 1.4 硬约束（设计必须绕开的物理事实）

| 约束 | 数值 / 事实 | 对设计的影响 |
|---|---|---|
| 从机没有服务器 | 只有主端监听；从机全部是出站请求 | 主端**不能主动连从机**，所有「推送」都必须是**命令队列 + 轮询取走** |
| 单卡显存 | 2080 Ti 11 GB；批 8 峰值 10.4–11.0 GB | 容量必须按「可用显存 ÷ 单条峰值」算，且要留 1.5 GB 余量给桌面 |
| 桌面占用波动 | Windows 桌面本身 5 GB 上下且随时变 | 容量不能是常数，要在每次组批时按当前空闲显存重算 |
| 冷启动 | `import torch` 2.6 s、`from qwen_tts import ...` 11.7 s；冷盘可到 40–50 s | 租约不能靠「进度上报」续，必须有心跳；不能因加载慢判死 |
| 环境体积 | 独立 Python + torch cu128 + qwen-tts ≈ 3–4 GB；1.7B 权重 ≈ 1.8 GB | 空机首次拉 5–6 GB；必须断点续传、必须预检磁盘（≥12 GB 空闲） |
| 从机零入站 | 不出站就连不上 | 从机侧防火墙无需放行，**不需要管理员权限**；这是「开箱即用」的关键性质 |
| Windows 文件锁 | 运行中的 exe / sqlite 不能被替换 | 升级与 DB 替换走 `.incoming` + 重启替换（已有机制，复用） |

---

## 2. 现状复盘：为什么「简陋」

不是「代码写得糙」，而是**结构没分层**：一个 `task` 同时承担了「真相单位」「执行单位」「传输单位」「记账单位」四种角色。
下面每一条都能指到具体位置，并给出对应的 v3 改造。

| # | 现象 | 位置 | 结构原因 | 后果 | v3 改造 |
|---|---|---|---|---|---|
| 1 | 从机永远跑批 1 | `desktop/pairing/master.py` 的 `{"job_id": job, "chunk": 1}`；`hub.plan(chunk)`；`store.claim_batch` 只在本 job 内合批 | 执行单位 = 调度单位 = 传输单位 = 一条文本 | 每条约 1.5 s 而非 0.3 s，**慢 4.5–5×**；GPU 空转 | 拆出 **Item / Run**：Run 由主端按容量组批，一个 Run 就是一个含 N 段的本机 job |
| 2 | 一台从机同时只能有一单 | `hub.claim` 里「手上还有任务就先还给它」 | 认领与执行绑定，没有「槽位」概念 | 无法为重试预留、无法在同一台机器上并行两个 run（大显存机器浪费） | Run 有 `slots`；一台 peer 可持多个 run，上限 = 容量 |
| 3 | 不知道对端能不能扛 | `agent._claim` 只报 `voices` | 没有能力模型 | 6 GB 卡领到批 8 直接 OOM；主端无法决定 chunk | **Capability + Probe**：GPU/显存/驱动/测得的 `peak_mb_by_batch`/磁盘/版本，随心跳上报 |
| 4 | 重启即全丢 | `MasterHub.__init__` 的 `self.tasks={}`、`self.order=[]` | 池子在内存 | 关一次程序，队列、失败原因、审计全没 | **SQLite 账本** `data/dispatch/dispatch.sqlite3`（WAL + 单写者） |
| 5 | 一段失败，整单重来 | `hub.report` 只更新 `done` 计数；`agent._run_task` 段数不符即整单 failed | 没有 item 级状态 | 8 段算完 7 段，第 8 段失败 → 8 段全丢；重试粒度 = 整单 | **Item 状态机** + 逐项账本；`partial` 是合法终态 |
| 6 | 连接一抖，已算的作废 | `agent._run_task` 的 `except (URLError, OSError) → self._finish()` | 上传没有清单、没有断点、没有「已产出」状态 | 传了 5 段断网 → 主端 90 s 后回收，另一台从头算 | **produced / uploading / received 三态** + 上传宽限期 + 逐项幂等 |
| 7 | 旧结果可能污染新段 | `hub._owned` 只比较 `task["slave"]` | 没有 epoch/fencing | 任务重派给**同一台**机器时，上一次的迟到结果会被当成有效（`slave` 相同、状态 RUNNING） | **epoch 单调递增**，所有写入带 `X-Epoch`，不匹配 409 |
| 8 | 一台坏机器烧光所有机会 | `MAX_ATTEMPTS=3` + `hub.claim` 里 `attempts+=1` | 计数按「派发次数」，不按「对端」 | 同一台机器连续三次失败（缺音色/驱动坏）→ item 被判死 | 按 **distinct peer** 计失败；peer 级冷却、熔断、负缓存 |
| 9 | 长任务期间「已连设备」消失 | 存活只在 `hub.claim` 刷新 `peers[].seen`，`report` 不刷；`PEER_TTL=30` | 存活与进度是两条不相干的通道 | 跑 40 秒的任务，从机从「已连的设备」里消失，界面写「还没有从机连着」，而它正在算 | **心跳**独立通道（2 s），`report` 也算心跳；存活与租约分离 |
| 10 | 卡死的任务永远 RUNNING | `protocol.CANCELLED` 常量存在但无入口；`report` 每次都续租 | 没有超时、没有取消、没有 drain | 驱动卡死/显存被抢 → 永远「进行中 100%」 | Run 级 `deadline` + 取消命令 + `draining` 状态 |
| 11 | 缺一个音色也要准备 9 GB | `manifest.SCOPES`（整包）、`assets_start(scope)` | 资产是「整包镜像」而不是「差量」 | 目标机上要等几分钟算 sha256，只为了一个 20 MB 音色 | **Bundle（内容寻址差量）** + 库存协商；程序/环境/模型/音色四类独立 |
| 12 | 资产同步会冲掉从机自有内容 | `client.relocate` / `rewrite_config` 整体覆盖 `config.json`、`tasks.sqlite3` | 应用层是「镜像」语义 | 从机自己建的音色、自己的作品被主端覆盖，用户丢数据 | 分发资产用 **`merge_voices` + 白名单 apply**；整包镜像只保留给「全量迁移」入口 |
| 13 | 每次开会话都要重填地址和码 | `server.link_up` 每次 `pairing_code()`；`agent.start(host, port, code)` | 身份 = 短时配对码，没有长期凭证 | 每天开工都要跑到从机前复制粘贴；码泄露即可抢活 | **enroll → slave_token**（哈希存库、可吊销）；配对码只用于首次登记 |
| 14 | 答不出「为什么慢 / 还要多久」 | `hub.snapshot` 只有 counts + 6 条 events | 没有指标 | 只能靠猜；故障复盘靠回忆 | `runs.metrics` + `attempts` 审计 + `/handoff/dispatch/metrics` |
| 15 | 主端不能主动推资产 | 从机无服务器 | 架构约束（不是 bug） | 主端加了一个音色，只能等人跑到那台机器上点接收 | **命令队列**：`sync_assets` 命令在下一次 poll 里下发，从机自己拉 |
| 16 | inbox 无限增长 | `hub.accept_result` 只写不删 | 没有生命周期 | 跑几万段后 `data/dispatch/inbox` 占几十 GB | 资源引用计数 + 水位 GC + 7 天保留 |

> 第 7、9 两条是**现存缺陷**（不是性能问题），可以在 v3 之前先单独修，成本各约 20 行。

---

## 3. 目标架构

### 3.1 分层与数据流

```
┌──────────────────────────── 主电脑 ────────────────────────────┐
│  UI (pairing/master.py)                                        │
│    │ 本地 HTTP /handoff/dispatch/*（只读快照 + 少量命令）        │
│  ┌─▼──────────────┐   ┌──────────────┐   ┌──────────────────┐  │
│  │ Scheduler      │──▶│ DispatchStore│◀──│ BundleBuilder    │  │
│  │ 组批/租约/冷却  │   │ SQLite 账本  │   │ 差量资产清单      │  │
│  └─┬──────────────┘   └──────┬───────┘   └──────────────────┘  │
│    │                          │                                │
│  ┌─▼──────────────────────────▼──────────────────────────────┐ │
│  │ Hub（HTTP 面）：enroll / poll / upload / commit / status    │ │
│  └─┬──────────────────────────────────────────────────────────┘ │
│    │ 结果落盘 → Adopter（回填作品，锁外执行）                    │
│    │ 资产文件 → /file/<key>（Range，复用 handoff Receiver 语义）  │
└────┼────────────────────────────────────────────────────────────┘
     │  单通道：从机 → 主端，全部出站
┌────▼──────────────────────── 从电脑 ────────────────────────────┐
│  Agent（状态机 + 独立心跳线程）                                  │
│   ├─ Inventory（程序/环境/模型/音色/GPU/磁盘）                    │
│   ├─ Provision（拉 Bundle → 装环境 → 验证 import/cuda → 原子换）  │
│   ├─ Executor（一个 Run = 一个本机 job，N 段）                    │
│   └─ Uploader（逐项 POST + commit 清单 + 断点续传）               │
│  本地：Manager / batch_inference（**不改**）                     │
└──────────────────────────────────────────────────────────────────┘
```

### 3.2 三个新概念（其余都是它们的组合）

| 概念 | 是什么 | 关键字段 | 不是什么 |
|---|---|---|---|
| **Item** | 真相单位：一条文本 + 归一化后的 spec，绑定 `(job_id, seg_idx)` | `id`（内容寻址）、`spec_digest`、`state`、`attempts`、`peers_tried` | 不是执行单位；它不知道自己会被谁、和谁一起算 |
| **Run** | 执行单位：一次在**一台机器的一个 epoch** 上的批 | `run_id`、`peer_id`、`epoch`、`items[]`、`batch`、`lease_until`、`metrics` | 不拥有音频；它只是「这些 item 这一次的执行凭据」 |
| **Bundle** | 前置资源单位：内容寻址的文件集合 | `bundle_id`（内容摘要）、`kind`（program/runtime/model/voice）、`files[]`、`bytes` | 不是「整包镜像」；只含差量，可被多台复用 |

**三条不变量**（后面所有流程都靠它们成立）：

- **I1 一个 item 在一个时刻最多属于一个 active run。** 由 `items.run_id` 唯一约束 + `BEGIN IMMEDIATE` 保证。
- **I2 只有当前 epoch 的写入有效。** 每次分配 `epoch += 1`；旧 run 只能读自己的账，不能写。
- **I3 结果必须先「收到并校验」才算 `received`，`adopted` 是另一回事。** 两件事分开记账，才能回答「传回来了为什么作品里没有」。

### 3.3 模块划分（新增 / 改造 / 复用）

| 文件 | 动作 | 职责 | 依赖 |
|---|---|---|---|
| `dispatch/protocol.py` | 改造 | v3 常量：状态名、错误码、`spec_digest`、`item_id`、头名；协议版本区间 | 无（纯函数） |
| `dispatch/store.py` | **新增** | SQLite 账本：items/runs/attempts/peers/commands/bundles/artifacts/events；单写者、短事务 | sqlite3 |
| `dispatch/capability.py` | **新增** | `probe()`（GPU/显存/驱动/torch/cuda）、`capacity_for()`、`peak_mb_by_batch` 校准 | 仅从机侧调用，惰性 import torch |
| `dispatch/scheduler.py` | **新增** | `pack()` 组批、`offer()` 发租约、`expire()` 回收、`cooldown()`、`failover()` | store、capability |
| `dispatch/hub.py` | 重写（薄） | HTTP 面：鉴权、参数校验、调用 scheduler/store、把异常映射成错误码 | store、scheduler |
| `dispatch/agent.py` | 重写 | 状态机：enroll → probe → sync → idle → run → upload → report；`agent-state.json` 崩溃恢复 | store（本机只读）、runtime |
| `dispatch/inventory.py` | **新增** | 从机库存扫描与摘要（程序/环境/模型/音色/prompt-cache/磁盘） | config、batch_inference |
| `dispatch/bundles.py` | **新增** | 主端：`needs(inventory)` → Bundle；构建缓存；四类资产的分组 | manifest、app_updates |
| `dispatch/transport.py` | **新增** | Bundle 的 chunk/Range 传输（从机拉）、结果上传的幂等 POST | urllib（标准库） |
| `dispatch/provision.py` | **新增** | 从机：解包 → 验证 → 原子替换 → 回滚；环境身份 `env_id` | 标准库 + 子进程 |
| `dispatch/adopter.py` | 改造 | 逐项账本、`skipped` 原因、reconcile（迟到的可采纳结果） | store、Manager |
| `dispatch/selftest.py` | 改造 | 50 条真跑 + 断网/重启注入 | 全部 |
| `handoff/client.py` | 复用 | `Receiver` 的断点/凭证/校验逻辑被 `transport` 包裹，不重写 | — |
| `handoff/manifest.py` | 局部改 | 暴露 `entries_for(kind, ids)`，供 Bundle 取子集；整包入口保留 | — |
| `http_api/dispatch.py` | 扩展 | 主端本地 API：快照、派发、重试、取消、推送、度量 | hub |
| `desktop/pairing/master.py` | 改造 | 机队视图、每台一张卡、队列、失败归因、动作按钮 | 本地 API |
| `desktop/pairing/receive.py` | 改造 | 五步向导：连接 → 环境 → 模型 → 音色 → 就绪（带阻塞原因） | 本地 API |

---

## 4. 核心流程

### 4.1 首次自举：从「什么都没有」到「能连上」（目标机零命令行）

1. 主端「开启连接」→ 显示 `http://192.168.31.57:4881/8BLHSAE8` + 二维码 + 「下载引导包」。
2. 目标机浏览器打开该地址 → 落地页显示「这台电脑将接收：程序 78 MB / 环境 3.4 GB / 模型 1.8 GB / 音色 24 MB」
   （数字来自 Bundle 预估，不是猜）→ 下载 `声笺-从机引导包.zip`（约 1.2 MB）。
3. 解压 → 双击 `开始接收.bat`：
   - `Unblock-File` 去掉 Mark-of-the-Web（否则 SmartScreen 会拦解压出来的 exe）；
   - PowerShell 拉 `program.zip`（约 70 MB）→ 解压到 `.\声笺\`；
   - 起 `声笺服务.exe agent --host <h> --port <p> --code <c>`（**无 UI 模式**，托盘可选）。
4. 服务执行 enroll → inventory → needs → 依次拉 runtime/model/voice → 逐项 apply → probe → 上报 `ready`。
5. 主端「已连的设备」出现这台机器：`初始化 3/5 · 环境 1.2/3.4 GB` → `可接活 · 8 条/批 · 0.30 s/条`。

**为什么用「服务 + 出站」而不是「装完整 UI」**：目标机上没有人需要音色库和编辑器；无 UI 模式下
安装包更小、启动更快、不需要 Qt、不会误点「删除作品」，也不需要任何入站端口（防火墙不弹窗）。

**兜底**：目标机能上网时，环境可走 `--runtime=pip`（镜像装 torch），省掉 3.4 GB 局域网传输但要多等下载；
判定规则写进向导：Bundle 传输预估 > 25 分钟且目标机能连通 pypi 镜像 → 提示改走 pip。

### 4.2 从端初始化：五步，每步都有阻塞原因

| 步 | 动作 | 通过条件 | 失败时用户看到的一句话 |
|---|---|---|---|
| 1 连接 | enroll（码 + machine_id） | 拿到 `slave_token` | 「配对码不对，或主电脑已关闭连接」 |
| 2 程序 | 版本对比；落后则拉 program bundle | 版本 == 主端，`/health` 通 | 「程序版本 0.7.79，主电脑是 0.7.81，正在自动升级」 |
| 3 环境 | 拉 runtime bundle → 解到 `env-cuda.new` → `import torch, qwen_tts` → `torch.cuda.is_available()` | 三条全过 | 「显卡驱动 5xx 太旧，torch 需要 ≥ 525；请更新 NVIDIA 驱动后点重试」 |
| 4 模型 | 拉 model bundle（按 revision）→ 校验 → 原子换目录 | sha256 全对 + `*.gguf`/`*.safetensors` 存在 | 「磁盘还差 2.1 GB」 |
| 5 音色 | 拉 voice bundle → `merge_voices` → 采样落 `voices/<id>/` | 每个 voice id 都能 `config.voices()` 读到且非 template | 「音色 12 个里缺 2 个：深夜电台、旁白」 |

**环境身份**：`env_id = sha256(python 版本 + torch 版本 + cuda 变体 + qwen-tts 版本)[:12]`。
主端的 runtime bundle 用同一个 `env_id` 命名，从机只需比较字符串就知道要不要重装——不需要逐文件比对。

**原子性**：解到旁路目录 → 验证通过 → `os.replace` 换名（旧目录改 `.old`，下次启动删）。验证失败就删旁路，
现有环境保持不变（不会出现「装了一半，原来的也不能用了」）。

### 4.3 任务创建与拆分（主端）

```
作品(job) ──取未生成段──▶ Segment[]  ──归一化──▶ Item[]
                                              │  spec = text + voice_fingerprint + overrides + model_revision + take
                                              │  id   = "it-" + sha1(job|idx|spec_digest)[:12]
                                              ▼
                                     入池（pending，priority）
```

- **幂等**：同一 `(job, idx, spec_digest)` 只会有一个 item；用户连点两次「派发」只增加 `reused` 计数。
- **强制重生成**：`take` 参与摘要 → 新 item id，旧 item 的结果不会被误采纳（现在的 v2 在这一点上靠 adopter 的
  `status == done` 挡，属于「事后补救」）。
- **参数归一化**：`voice` 存的是 **fingerprint** 而不是 id；参考音频换了，fingerprint 变，item 自然不同。
- **优先级**：用户当前打开的作 priority=10；后台/历史作品 100；`aging = (now - created) / 60` 参与排序，避免饿死。

### 4.4 调度与执行（一次 claim 的完整生命周期）

```
从机 poll(心跳, 2s)
  ├─ 带：state、run 进度、inventory_digest、capacity、free_vram、commands_ack
  └─ 主端：
       1. 更新 peers.last_seen（**心跳即存活**，与是否在跑无关）
       2. 取命令队列（sync_assets / cancel_run / upgrade / probe）→ 返回即标记 delivered
       3. 若 peer 空闲且有槽位：scheduler.offer(peer)
            a. 候选 = pending ∪ retry_wait(next_at<=now)，且 voice ∈ peer.voices，且 model_revision 匹配
            b. 按 (priority desc, wait desc) 取第一组，按 voice/spec 分组（**不同音色不能合批**）
            c. batch = min(peer.capacity, 组内条数, 8)，长度相近优先（skew ≤ 35%）
            d. epoch = peer.next_epoch++；建 run；items→assigned；lease = now + 20s
       4. 返回 {run, lease, commands, server_time}
```

- **控制权**：对外批量推理只调 `Manager`（提交、暂停、取消、全局控制）；队列与取消权的唯一入口是 `Manager` / `Store`。`MasterHub` 只做租约、认领和结果账本，不自行决定继续推理；暂停/取消通过上面的 `commands` 反向通知执行端。主从层因此退化为“领活—执行—回传”的执行器。
- **容量从哪来**：`capacity = clamp(floor((free_vram_gb - 1.5) / per_item_gb), 1, peer.max_batch)`，  `per_item_gb` 由从机 setup 时的校准结果给出（1 条与 8 条各跑一次，记录峰值；初始值 1.25 GB）。
  每次 offer 用**当前**空闲显存重算——桌面程序随时会吃掉 2 GB，这是实测过的。
- **为什么 Run 里必须是同一个音色**：批量后端 `group_key(item["voice"])` 只合并同组；混音色会退化成多次加载。
- **当前命令通道**：`poll` 的 `commands` 已承载 `pause` / `cancel` 两种短命令。
  主端在硬暂停/取消 RUNNING 任务时按 `(slave, run, epoch)` 排队；从机只收到
  匹配自己当前 run 且 epoch 相同（或命令 epoch=0）的命令，命令交付一次即删。
  从机 `Agent._run_task_v3` 收到后立即走 `Manager.cancel` 停本地 GPU，不依赖
  下一轮租约或 `lost`。`sync_assets` / `upgrade` 等其余命令仍走既有旁路。
- **长度配对只在 Run 内做**：全局按长度排序的收益经过实测只有 8%（字符数相关 r=0.83）到 19%（真实时长），
  不值得打乱调度顺序；而在一个 8 条的批里把长度拉齐，收益是直接的（减少 padding 帧）。
- **执行**：从机把 run 的 N 条文本一次性 `manager.submit` 成**一个** job → `claim_batch` 才能拿到 8 条。
  这就是第 2 节第 1 条的正解，不需要改推理层一行代码。

### 4.5 结果回传与回填

```
逐项：POST /dispatch/run/<run>/item/<item_id>   X-Epoch, X-Digest, X-Spec
        → 主端算 sha256；不符 422，不落盘；相符落 inbox/<run>/<item>.wav.part → rename
        → items.state = received（幂等：同 digest 重复上传直接 200）
整批：POST /dispatch/run/<run>/commit
        body {epoch, items:[{id, sha256, bytes, duration}], outcome: ok|partial|failed, error}
        → 校验：清单里的 id 必须都属于这个 run；缺项 → 保留 produced，允许补传
        → 事务：run→committed；逐项 received；写 attempts
回填：Adopter.adopt(job, idx, path, spec_digest)（**事务外**，逐项）
        → adopted | skipped(原因)
```

- **为什么仍然是「一项一 POST」**：单段 wav 1–3 MB，重传成本低于引入分块协议的复杂度；幂等键是
  `(run, item, digest)`，重传是安全的。GB 级的 Bundle 才需要 Range/断点（那一层复用 `Receiver`）。
- **commit 的意义**：把「文件到齐」与「这批算完了」合成一次判断。v2 是先逐段 POST、再单独 `report done`，
  两条通道之间没有原子性——report 丢了就整批重算。
- **上传宽限期**：run 的租约到期后不立即回收，先转 `orphaned`，保留 `UPLOAD_GRACE=600s`：
  从机重连后可以只补传，不重算。这是第 6 条缺陷的正解。
- **回填规则保留 v2 的三条**（本地 running 不采纳、已有音频不覆盖、登记失败撤文件），但 `skipped` 会进账本，
  并有一个 `reconcile()` 在本地段生成完成后重试采纳（现在是被跳过后永远躺在 inbox 里）。

### 4.6 失败重试（按原因分类，不是按次数重试）

| 分类 | 触发 | 处置 | 是否计入 item 失败 |
|---|---|---|---|
| `TRANSPORT` | 上传超时/连接重置 | 同 peer 重传（最多 5 次，指数退避 2/4/8/16/32 s） | 否 |
| `LEASE_LOST` | 心跳中断 > 租约 | run→orphaned；同 peer 回来则续传，换 peer 则重算 | 否（换 peer 才 +1） |
| `PEER_GONE` | peer 离线/被吊销 | 立即回收；peer 冷却 0 | 否 |
| `MISSING_ASSET` | `VOICE_NOT_FOUND` / 模型 revision 不符 | 不入失败：给该 peer 下发 `sync_assets` 命令；item 回 pending（next_at +30 s） | 否 |
| `OOM` | `GPU_OUT_OF_MEMORY` / CUDA error | 该 peer `capacity = max(1, capacity//2)`，冷却 60 s；item 换 peer | 是（+1） |
| `BAD_AUDIO` | 时长超出 `chars/4.2 * [0.3, 2.0]` 或 0 字节 | 拒收，保留证据（artifact），换 peer 重试 | 是 |
| `VERSION` | 协议/程序版本不符 | peer→`unsupported`，下发 `upgrade` 命令；不派活 | 否 |
| `CONTENT` | 文本/参数被推理层拒绝 | 直接 `failed`，原因写账本，界面可「改完重派」 | 是 |
| `MASTER_DISK` | 主端剩余 < 5 GB | **暂停池子**（不是丢结果）：run 停在 produced，界面红字给清理入口 | 否 |

**item 判死条件**：`peers_tried >= 3`（三台不同机器都失败）或 `attempts >= 6`。判死后保留最后一次原因与
artifact 路径，界面上可一键「重派」——重派会 `attempts=0, peers_tried=[]` 但保留历史。

**peer 熔断**：连续 3 次非 TRANSPORT 失败 → `cooldown 300s`；冷却中被 offer 跳过，界面显示「冷却中（2 分）」。
这一条专门针对「一台机器缺音色，把整个池子的 item 一个个烧死」。

### 4.7 协议与程序升级

- 握手带 `protocol_min/protocol_max`；主端选交集里最高的一版。无交集 → 409 `DISPATCH_VERSION` + 所需版本。
- 主端版本更高且自己 `package` 可用 → 自动下发 `upgrade` 命令（就是 `program.zip`，走 Bundle 通道）；
  从机下载 → `声笺更新器.exe` 换文件 → 重启 → 重新 enroll（token 复用）。
- **不兼容就停**，不做字段级兼容：v2 的教训（idx 语义变了却静默兼容，音频串行）已经付过学费。

### 4.8 关停与重启

- 主端「关闭连接」= `draining`：不再 offer，等在跑的 run 在 60 s 内 commit；超时转 orphaned，账本保留。
- 主端进程重启：`store.recover()` —— 所有 `active` 且租约过期的 run → orphaned；`uploading` 的 item 保留；
  池子从 SQLite 恢复，不需要用户重新派发。
- 从机进程重启：读 `agent-state.json`（run_id、epoch、本地 job_id、已产出 item 列表）→ 先问主端
  `run/<id>` 是否还属于自己且 epoch 未变 → 是则续传；否则丢弃，重新 poll。

---

## 5. 状态机

### 5.1 Item

```
                 ┌──────────── retry_wait ◀──┐
                 │  (next_at, 退避)          │
 pending ──assign──▶ assigned ──start──▶ producing ──file ok──▶ produced
   │                   │                    │                     │
   │                   │ lease lost         │ error               │ upload ok
   │                   ▼                    ▼                     ▼
   │                pending              failed(attempt+1)     received
   │                                                             │
   └──cancel──▶ cancelled                             adopt ──▶ adopted
                                                      skip  ──▶ skipped ──reconcile──▶ adopted
```

| 迁移 | 守卫 | 副作用 |
|---|---|---|
| `pending → assigned` | 有可用 peer、voice 匹配、`next_at<=now` | `run_id`、`epoch`、`attempts+1` |
| `assigned → producing` | 从机 `start` 带正确 epoch | 写 `started_at`（算 ETA） |
| `producing → produced` | 从机回报文件就绪（含本地路径） | 保留 10 分钟等上传 |
| `produced → received` | 上传摘要匹配 | 落 inbox、`audio_sha256` |
| `received → adopted` | adopter 准入通过 | 写 `segments.audio`、`cache_put` |
| `received → skipped` | 本地 running / 已有音频 | 账本记原因；`reconcile` 可再试 |
| 任意 → `failed` | 见 4.6 判死条件 | 保留 `last_error` + artifact |
| 任意 → `cancelled` | 用户取消 | 从机收到 `cancel_run` |

非法迁移一律 **不许**（`store.transition(item, expect, to)` 用 `WHERE state=?` 的影响行数判断，
0 行即 409）。这是「两台同时写同一段」的最后一道闸。

### 5.2 Run

```
forming ──offer──▶ offered ──start──▶ active ──commit(ok)──▶ committed
   │                  │                 │  │
   │                  │ 未取走(60s)      │  └─commit(partial)──▶ committed(partial)
   │                  ▼                 │
   │               expired              ├─lease 过期 + 有 produced ─▶ orphaned ──补传──▶ committed
   │                                   └─lease 过期 + 无产出 ─────▶ abandoned
   └─用户取消──▶ cancelled
```

`offered` 的存在是为了幂等：从机 poll 拿到 run 后网络断了、没收到，下一个 poll 会**再拿到同一个 run**
（同一个 epoch），而不是新组一批把 item 饿死——这是 v2 `claim` 幂等的等价物。

### 5.3 Peer

```
enrolled ──probe ok──▶ idle ⇄ busy ──drain──▶ draining ──0 run──▶ offline
   │                    │                                        ▲
   │ 缺资产              └─heartbeat 超时(3×2s)──────────────────┘
   ▼
needs_assets ──apply ok──▶ idle
   └─版本/驱动不符──▶ unsupported ──升级/换驱动──▶ idle
revoked（终态，需重新 enroll）
```

### 5.4 派生进度（界面只读这一份）

- `pool.queued = count(items where state='pending')`
- `pool.producing = count(items where state in ('assigned','producing'))`
- `pool.received_not_adopted = count(state='received')` ← 这一项现在是 0 也没人知道，必须单列
- `job.progress = adopted / (adopted + pending + producing + failed)`
- `eta = Σ(剩余文本字符) / (peer 实测 chars_per_second)`，peer 没有样本时不给数字，只写「估算中」

---

## 6. 数据与接口设计

### 6.1 账本（`data/dispatch/dispatch.sqlite3`，WAL）

```sql
PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;

CREATE TABLE peers(
  id TEXT PRIMARY KEY,                -- handoff machine_id
  name TEXT NOT NULL DEFAULT '',
  token_sha256 TEXT NOT NULL,
  protocol INTEGER NOT NULL,
  program_version TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'idle',
  capacity INTEGER NOT NULL DEFAULT 1,
  max_batch INTEGER NOT NULL DEFAULT 8,
  gpu_json TEXT NOT NULL DEFAULT '{}',
  inventory_json TEXT NOT NULL DEFAULT '{}',
  inventory_digest TEXT NOT NULL DEFAULT '',
  next_epoch INTEGER NOT NULL DEFAULT 1,
  cooldown_until REAL NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0,
  enrolled_at REAL NOT NULL,
  last_seen REAL NOT NULL DEFAULT 0,
  revoked_at REAL);

CREATE TABLE items(
  id TEXT PRIMARY KEY,                -- it-<sha12>
  job_id TEXT NOT NULL DEFAULT '',
  seg_idx INTEGER,
  spec_digest TEXT NOT NULL,
  text TEXT NOT NULL,
  voice TEXT NOT NULL,                -- fingerprint，不是 id
  overrides_json TEXT NOT NULL DEFAULT '{}',
  priority INTEGER NOT NULL DEFAULT 100,
  state TEXT NOT NULL DEFAULT 'pending',
  run_id TEXT, epoch INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  peers_tried TEXT NOT NULL DEFAULT '[]',
  next_at REAL NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  audio_sha256 TEXT NOT NULL DEFAULT '',
  duration REAL,
  created REAL NOT NULL, updated REAL NOT NULL);

CREATE UNIQUE INDEX items_identity ON items(job_id, seg_idx, spec_digest) WHERE job_id<>'';
CREATE INDEX items_pick ON items(state, priority DESC, next_at);

CREATE TABLE runs(
  id TEXT PRIMARY KEY, peer_id TEXT NOT NULL, epoch INTEGER NOT NULL,
  state TEXT NOT NULL, batch INTEGER NOT NULL DEFAULT 1,
  lease_until REAL NOT NULL DEFAULT 0,
  deadline REAL NOT NULL DEFAULT 0,
  created REAL NOT NULL, updated REAL NOT NULL,
  metrics_json TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '');

CREATE TABLE attempts(               -- 审计：谁、哪一批、什么结果、花了多久
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL, run_id TEXT NOT NULL, peer_id TEXT NOT NULL,
  epoch INTEGER NOT NULL, outcome TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
  seconds REAL NOT NULL DEFAULT 0, at REAL NOT NULL);

CREATE TABLE commands(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  peer_id TEXT NOT NULL, kind TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL DEFAULT 'pending',   -- pending|delivered|acked|expired
  created REAL NOT NULL, delivered REAL, acked REAL);
CREATE INDEX commands_peer ON commands(peer_id, state, id);

CREATE TABLE bundles(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, bytes INTEGER NOT NULL,
  files INTEGER NOT NULL, digest TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE bundle_files(
  bundle_id TEXT NOT NULL, entry_id TEXT NOT NULL, rel TEXT NOT NULL,
  sha256 TEXT NOT NULL, size INTEGER NOT NULL, action TEXT NOT NULL,
  PRIMARY KEY(bundle_id, entry_id));

CREATE TABLE artifacts(              -- 回传成品；adopted/skipped 都保留，供手动采用与审计
  sha256 TEXT PRIMARY KEY, bytes INTEGER NOT NULL, path TEXT NOT NULL,
  item_id TEXT NOT NULL, created REAL NOT NULL, refs INTEGER NOT NULL DEFAULT 0);

CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL, level TEXT NOT NULL, scope TEXT NOT NULL, text TEXT NOT NULL);
```

**写模型**：一个 `DispatchStore` 实例、一把 `RLock`、每个公开方法一个短事务（`BEGIN IMMEDIATE`）。
回填（读 DB、读 wav 头、写作品目录）**一律在事务外**，与 v2 `accept_result` 的取舍一致：
把 200 ms 的 IO 塞进池子的锁里，别人的 claim 就会一起卡住。

**恢复**：`recover()` 在 `Manager.__init__` 里调用一次：
`runs where state in ('offered','active') and lease_until < now` → `orphaned`（有 produced）或 `abandoned`；
对应 items 回 `pending` 或保持 `produced`；`commands where state='delivered'` 且 5 分钟无 ack → `pending`。

### 6.2 磁盘布局

```
data/dispatch/
  dispatch.sqlite3                账本
  inbox/<run_id>/<item_id>.wav    received 的暂存（GC：adopted 且 refs=0 后 7 天）
  bundles/<bundle_id>/index.json  主端构建的差量包索引（可重建，可删）
  agent.json                      从机：token、master、enroll 信息（权限 0600 等价）
  agent-state.json                从机：当前 run 的断点（epoch、本地 job、已产出项）
  env-staging/                    从机：解包旁路，验证失败整目录删
```

### 6.3 线协议 v3（挂在 handoff 的 HTTP 服务上，全部出站）

鉴权：首次 `POST /dispatch/enroll` 用配对码；之后 `Authorization: Bearer <slave_token>` + `X-Slave: <machine_id>`。
配对码每会话轮换不再影响已登记的从机。

| 方法 | 路径 | 请求 | 响应 | 幂等 |
|---|---|---|---|---|
| POST | `/dispatch/enroll` | `{code, machine_id, name, protocol_min, protocol_max, program_version}` | `{token, protocol, master_id, required:{...}}` | 同 machine_id 返回同一 token（不重复登记） |
| POST | `/dispatch/poll` | `{state, run?, progress?, inventory_digest?, capacity?, free_vram_mb?, ack:[cmd_id]}` | `{run?, lease, commands[], server_time, pause?}` | 是（未取走的 run 原样再给） |
| POST | `/dispatch/inventory` | `{inventory}` | `{bundles[], blocked[], required_free_mb}` | 是 |
| POST | `/dispatch/run/<run>/start` | `{epoch}` | `{ok, deadline}` | 是 |
| POST | `/dispatch/run/<run>/item/<item>` | 裸 wav；`X-Epoch`、`X-Digest`、`X-Spec` | `{ok, duplicate?, adopted?, reason?}` | 是（同 digest 不重复落盘） |
| POST | `/dispatch/run/<run>/commit` | `{epoch, items[], outcome, error}` | `{accepted[], rejected[], adopted}` | 是 |
| POST | `/dispatch/run/<run>/abort` | `{epoch, reason}` | `{ok}` | 是 |
| POST | `/dispatch/asset-progress` | `{bundle_id, done_bytes, phase}` | `{ok, cancel?}` | 否（只用于显示） |
| GET | `/<code>/bundle/<bundle_id>/index.json` | — | 文件清单 + 校验值 | 是 |
| GET | `/<code>/file/<key>` | `Range` | 字节流 | 是（支持断点） |
| GET | `/<code>/dispatch/status` | — | 诊断快照（脱敏，无 token） | 是 |

主端本地 API（只给 UI，绑 127.0.0.1）：

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/handoff/dispatch` | 机队 + 池子 + 指标 + 告警（一份快照画完整个页面） |
| POST | `/handoff/dispatch` | 派发（`{job_id, indices?, priority?}`；`chunk` 参数**废弃**） |
| POST | `/handoff/dispatch/retry` | `{item_ids[]}` 或 `{run_id}` 重派 |
| POST | `/handoff/dispatch/cancel` | `{item_ids[]}` 取消 |
| POST | `/handoff/dispatch/pause` | 暂停/恢复池子（`{paused:true}`） |
| POST | `/handoff/peers/<id>/push` | 下发 `sync_assets`（可带 `{voice_ids[], model_revision}`） |
| POST | `/handoff/peers/<id>/revoke` | 吊销 token |
| GET | `/handoff/dispatch/metrics` | 近 1 小时吞吐、失败分布、每台 p50 |

### 6.4 能力与库存（从机上报，主端只读）

```json
{
  "machine_id": "…", "name": "STUDIO",
  "program": {"version": "0.7.81"},
  "env": {"id": "env-cuda-8f3a1c", "torch": "2.9.0+cu128", "python": "3.10.11",
          "cuda_ok": true, "import_ms": 14300},
  "gpu": {"name": "NVIDIA GeForce RTX 2080 Ti", "vram_mb": 11264, "free_mb": 9820,
          "driver": "580.88", "compute": "7.5"},
  "models": [{"family": "qwen3_tts", "revision": "fd4b25", "kind": "gguf", "bytes": 1932735283}],
  "voices": [{"id": "v-3f2a", "prompt_key": "v1-9c1d", "sample_sha": "…"}],
  "capacity": {"max_batch": 8, "per_item_mb": 1280, "peak_mb_by_batch": {"1": 6200, "8": 10800}},
  "disk": {"free_mb": 48000}, "protocol": 3
}
```

主端只用它做三件事：**挑活**（voice/model 匹配）、**定 batch**（capacity）、**决定要不要推资产**（缺什么）。
任何一项读不到时按「保守值」处理（capacity=1、不推活给缺模型的机器），不按「乐观值」赌。

### 6.5 组批伪代码（可以直接照抄成 `scheduler.pack`）

```python
def pack(candidates, capacity, limit=8):
    # 候选已按 (priority desc, waited desc) 排好；只在第一个可用的 spec 组内成批
    head = candidates[0]
    group = [it for it in candidates if it.spec_group == head.spec_group][:64]
    anchor = len(head.text)
    group.sort(key=lambda it: abs(len(it.text) - anchor))
    batch, chars = [head], len(head.text)
    for it in group[1:]:
        if len(batch) >= min(capacity, limit):
            break
        if chars + len(it.text) > MAX_BATCH_CHARS:
            continue
        if abs(len(it.text) - anchor) > 0.35 * anchor:   # 长度离群会拖长整批的解码
            continue
        batch.append(it); chars += len(it.text)
    return batch
```

排序与分组在 SQL 里做（`ORDER BY priority DESC, next_at ASC`），Python 只做打包；不要在锁内做全表扫描。

---

## 7. 异常处理与一致性

### 7.1 不变量清单（每条都有对应测试）

| # | 不变量 | 违反后的表现 | 保障手段 |
|---|---|---|---|
| I1 | 一个 item 同时只属于一个 active run | 同一段被两台算，结果互相覆盖 | `items.run_id` + 条件 UPDATE 影响行数 |
| I2 | 只有当前 epoch 能写 | 旧结果污染新 spec | 所有写接口校验 `X-Epoch` |
| I3 | `received ≠ adopted` 分开记账 | 「交了但作品里没有」查不出来 | 两个状态 + `skipped` 原因 |
| I4 | 结果必须逐字节校验 | 损坏 wav 进库 | sha256 + wav 头 + 时长区间 |
| I5 | 租约到期不立即重算 | 网络抖动导致的整批重来 | orphaned + `UPLOAD_GRACE` |
| I6 | 资产只按 id 合并 | 从机自有音色/作品被覆盖 | `merge_voices` + 白名单 apply |
| I7 | 配对码不是身份 | 码泄露即可抢活 | enroll token + 吊销 |
| I8 | 时钟只信主端 | 从机时间错 5 分钟 → 租约立刻过期 | 响应带 `server_time`，从机只用相对间隔 |

### 7.2 崩溃矩阵

| 崩溃点 | 主端状态 | 从机恢复动作 | 用户看到 |
|---|---|---|---|
| 上传第 3/8 段时从机断电 | run=active→orphaned（有 3 项 produced） | 重启后读 `agent-state.json`，问主端 epoch 是否仍有效 → 续传 5 段 | 「正在补传 5 段」 |
| commit 前主端崩 | SQLite 已提交到 received 的项保留 | 重新 poll，run 转 orphaned，补 commit | 「已恢复，缺 2 段」 |
| 主端在 offer 后立刻崩 | run 未落库或 offered 未取 | 重启 `recover()` → offered 超时 → items 回 pending | 无感 |
| 从机进程被杀，任务已算完 | lease 到期 → orphaned | 重启后 epoch 仍有效 → 只上传 | 不重算 |
| 磁盘写满（从机） | — | 上报 `DISK_LOW`，run abort；不再领活 | 「C 盘只剩 800 MB」 |
| 驱动崩溃（TDR） | run 超 deadline | abort 后 capacity 减半、冷却 5 分钟 | 「显卡驱动重置，已降级重试」 |

### 7.3 并发与锁

- 账本：单连接 + `RLock` + `BEGIN IMMEDIATE`；单条 SQL 事务，不做「读—算—写」跨语句的长事务。
- 回填：事务外；用 `store.adopt(...)` 的条件 UPDATE 决定成败，失败则撤掉刚写的文件（沿用 v2 逻辑）。
- 调度：`offer()` 在账本锁内完成「选批 + 建 run + 标 assigned」，一次事务，避免两台并发领到同一批。
- 上传：每个 run 一把内存锁，避免同一 run 的两个并发 POST 互相覆盖 `.part`。

### 7.4 安全

- token 只存哈希；`agent.json` 里是明文（本机文件系统权限即边界），吊销后立即 403。
- 主端链路只绑局域网地址，`/dispatch/*` 不返回任何绝对路径；`/file/<key>` 只能取清单内的文件（沿用 v2 的序号寻址）。
- 从机不接受主端下发的任何「可执行脚本」——只有内容寻址的二进制 + 固定的 apply 动作。
- 日志脱敏：token、配对码不落日志；诊断导出里替换成 `<redacted>`。

---

## 8. 实施阶段

每个阶段都可独立上线、独立回滚。开关：`dispatch.protocol = 2 | 3`（配置项），v2 端点保留到 P4 结束。

### P0 账本与心跳（约 3–4 人日）

- 新增 `store.py`；`MasterHub` 改为「读写 store 的门面」，对外快照字段保持兼容（UI 不用改）。
- 心跳通道：`report` 也刷新 `peers.last_seen`；`PEER_TTL` 提到 60 s 并单独记 `last_seen`。
- 顺便修 I2 缺口（同一台机器重派时旧 epoch 可写）：先加 `epoch` 字段并校验，暂不改调度。
- **交付**：重启不丢池子；长任务期间「已连设备」不消失；脏 epoch 写入被拒。
- **回滚**：开关关掉 → 走 v2 内存池（store 仍写，只是不被读）。

### P1 Run 与容量调度（约 5–7 人日）

- `capability.py` + `scheduler.py`；`agent.py` 重写为「run 级心跳 + 逐项上传 + commit」。
- 主端 UI 去掉 `chunk`，改为显示「本批 N 条 / 容量 8」。
- **交付**：批 8 真正跑起来（每条 ≤ 0.35 s）；两台从机分同一作品不重复、不遗漏；部分成功保留。
- **门槛**：`tests/test_dispatch_v3_runs.py` 全绿 + 50 条自测吞吐 ≥ 2.5 条/秒（2080 Ti）。

### P2 差量资产与开箱即用（约 6–8 人日）

- `inventory.py` / `bundles.py` / `transport.py` / `provision.py`；`merge_voices`；命令队列。
- 引导包改造：`agent` 无 UI 模式、`Unblock-File`、版本对比、进度上报。
- **交付**：空机从 URL 到「可接活」全自动；缺一个音色只传 20 MB；从机自有音色不被覆盖。
- **门槛**：空机验收脚本（见 10.2）通过；资产同步 3 次重入幂等。

### P3 升级、观测与运维（约 3–4 人日）

- `upgrade` 命令（复用 `app_updates`）、协议协商拒绝路径。
- 指标面板、失败归因、`/handoff/dispatch/metrics`、inbox GC、磁盘水位、诊断导出。
- **交付**：一台落后版本的从机能被主端自动升到同版；磁盘满时不丢结果只暂停。

### P4 收尾（约 2 人日）

- 删除 v2 端点与 `chunk` 语义；文档合并回 `HANDOFF.md`；`selftest` 增加断网/重启注入；
  压力：500 条 × 3 台，重复计算率 < 1%，租约误判 0。

---

## 9. 风险与缓解

| 风险 | 触发条件 | 影响 | 缓解 | 观测 |
|---|---|---|---|---|
| 驱动缺失/过旧装不了 | 目标机没装 NVIDIA 驱动或 < 525 | 环境验证必失败，用户以为程序坏了 | 探测三件套（`nvidia-smi`、`torch.cuda.is_available`、驱动版本）+ 明确指令 + 「仅 CPU」降级（仅供验收） | `env.cuda_ok=false` 单独一个 peer 状态 |
| 5 GB 资产传一半断了 | 无线、休眠、拔网线 | 环境半装，从机不可用 | Bundle 逐文件 sha256 + Range 断点 + 旁路目录原子替换 | `asset-progress` |
| 磁盘不足 | 目标机 C 盘只剩 3 GB | 装到一半失败 | 预检 `required_free_mb × 1.2`，不够直接给数字，不开始 | 上报 `disk.free_mb` |
| 从机用户自己在用 | 那台机器上有人生成 | 显存被抢，OOM | `reserve_local` 设置：容量按 `free_vram` 实时扣；`draining` 时不再派 | 心跳 `free_vram_mb` |
| 主端单点 | 主端关机 | 全部从机停摆 | 明确「单主」定位；账本持久化保证重启可续；不做 HA | — |
| 时钟漂移 | 从机时间差 > 租约 | 租约瞬间过期，任务抖动 | 只用 `server_time` + 相对间隔；不比较绝对时间 | 断言测试（从机 -300 s） |
| SQLite 写放大 | 每 2 s 心跳写一次 | 账本膨胀、IO 抖动 | 心跳只更新内存 + 每 10 s 落一次 `last_seen`；事件表只留 5 000 条 | 账本大小 |
| 协议演进半新半旧 | 一台升了、一台没升 | 静默错位 | 版本区间 + 不兼容即拒 + 自动升级命令 | `DISPATCH_VERSION` 计数 |
| 恶意/误配从机 | 码泄露、IP 冲突 | 抢活、空转 | token + 吊销 + 每 peer 队列 + 速率限制（60 次/分钟） | 401/429 计数 |
| 结果质量不可控 | 远端模型/驱动差异 | 音频异常但流程显示成功 | 时长区间校验 + 抽样 A/B（`selftest` 可比对同一段的本地结果） | `BAD_AUDIO` 比例 |

---

## 10. 验收标准

### 10.1 自动化（全部要在 `pytest` 里可跑，环境：`CODEBUDDY_SAFE_DELETE_ENABLED=0 QT_QPA_PLATFORM=offscreen`）

| 编号 | 用例 | 断言 |
|---|---|---|
| A1 | `test_pool_survives_restart` | 写 200 items → 重建 store → 200 条状态不变，`recover()` 后 active run 全变 orphaned/abandoned |
| A2 | `test_run_fills_capacity` | peer cap=8，池内 16 条同音色 → 一次 offer 给 8 条，且从机本地 job 有 8 段 |
| A3 | `test_two_peers_no_item_twice` | 200 条 / 2 peers → 每条恰好 adopted 一次，`attempts` 总和无重复产出 |
| A4 | `test_stale_epoch_rejected` | run 重派后，旧 epoch 上传 → 409，`inbox` 无新文件 |
| A5 | `test_upload_resumes_without_recompute` | 8 段传 5 段断网 → 重连补 3 段；断言第二次 `produce_seconds == 0` |
| A6 | `test_partial_success_keeps_good_items` | 8 段 1 段失败 → 7 段 adopted，1 段 retry_wait，run=committed(partial) |
| A7 | `test_peer_visible_while_producing` | 跑 40 s，`peers[].last_seen` 持续刷新（回归第 9 条缺陷） |
| A8 | `test_missing_voice_plans_assets` | 缺音色 → 不下发 run，下发 `sync_assets`，item 不增 attempts |
| A9 | `test_voice_merge_keeps_local` | 从机有 A，推 B → A/B 并存，A 的 `model_dir` 未变 |
| A10 | `test_protocol_mismatch_blocks` | 从机 v2 → 409 + `upgrade` 命令；不发 run |
| A11 | `test_master_disk_low_pauses` | 水位不足 → `paused=true`，无 item 被判 failed |
| A12 | `test_clock_skew` | 从机时钟 -300 s → 租约不提前过期 |
| A13 | `test_bad_audio_rejected` | 时长 0.05 s / 超 2 倍 → 422 `DISPATCH_BAD_AUDIO`，换 peer 重试 |
| A14 | `test_adopt_skip_then_reconcile` | 本地 running 时到达 → skipped；本地完成后 `reconcile()` 采纳成功 |

### 10.2 端到端（人工 + 脚本，交付前必跑）

1. **空机验收**：全新 Windows 11 + 仅装 NVIDIA 驱动。从浏览器打开地址到主端显示「可接活」≤ 15 分钟，全程只在主端点 2 次。
   失败时界面必须给出**一句可执行的话**（驱动版本、磁盘差多少、哪台机器没响应）。
2. **吞吐验收**：2080 Ti 从机、3 秒音频、批 8 ≥ 2.5 条/秒；两台从机相对单台 ≥ 1.8×。
3. **断网验收**：跑到一半拔网线 30 s 再插回 → 最终 0 缺失、0 重复，已算段不重算（`metrics.recompute_items == 0`）。
4. **崩溃验收**：`taskkill /F` 从机与主端各一次 → 双方重启后自动续跑，作品段数 == 派发段数。
5. **资产差量验收**：主端新增 1 个音色 → 从机只传 ≤ 30 MB，2 分钟内可领用该音色的活。
6. **回归**：现有 `tests/test_dispatch*.py`、`tests/test_handoff*.py` 全绿；`POST /handoff/selftest` 50 条真跑无失败。

### 10.3 指标门槛（写进交付报告）

| 指标 | 门槛 |
|---|---|
| 单条 3 秒音频耗时（批 8，2080 Ti） | ≤ 0.35 s |
| offer → start 延迟（局域网） | ≤ 1 s |
| 上传吞吐 | ≥ 60 MB/s（千兆） |
| 租约误判（活着的机器被回收） | 0 |
| 重复计算率 | < 1% |
| 空机 → 可接活 | ≤ 15 分钟（千兆） |
| 资产同步重入 | 3 次重入后结果一致、字节数不增 |

---

## 11. 与现有代码的迁移对照

| 现有 | 迁移动作 | 备注 |
|---|---|---|
| `hub.plan(chunk=…)` | 废弃 `chunk`；`plan(job_id, indices=None)` 只入池 | 界面同步去掉参数 |
| `hub.claim()` | 变 `scheduler.offer()`，保留 v2 端点做兼容层 | 兼容层只读账本 |
| `hub.report(done,total)` | 变 `poll(progress)`；`done/total` 继续接受但只用于显示 | 心跳即存活 |
| `hub.accept_result()` | 变 `upload(item)` + `commit(run)` | 单段仍是一个 POST |
| `protocol.PROTOCOL=2` | 升 3，加 `PROTOCOL_RANGE` | 无交集即拒 |
| `adopter.py` | 加 `spec_digest` 校验、`skipped` 账本、`reconcile()` | 三条准入规则不变 |
| `manifest.SCOPES` / `assets_start` | 保留为「全量迁移」入口；分发走 `bundles.py` | 整包不再用于日常派活 |
| `client.relocate` | 拆出 `merge_voices`；镜像模式仅全量入口可用 | 分发资产只走合并 |
| `server.link_up` 的配对码 | 保留为 enroll 凭据；会话内不变 | token 才是身份 |
| `desktop/pairing/master.py` | 机队视图 + 动作按钮；`chunk` 移除 | 文案按 5.4 的派生进度重写 |
| `dispatch/selftest.py` | 增加断网/重启注入、吞吐与 recompute 计数 | 交付门槛的一部分 |
