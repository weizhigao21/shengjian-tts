# 本机服务接口

默认地址 `http://127.0.0.1:8765`。启动服务后可在 `/docs` 查看完整请求结构。

`GET /health` 返回实际执行快照：`active` 中的 `backend`（`native` / `qwen3_batch`）、`batch_size`、`indices`、`phase`（`checking` / `generating`）、`cancelling`，以及存在时的调度 / 回退原因。`last_execution` 只代表当前服务会话最近一次处理，含 `status`、`cached` 和完成时间；不能当作当前运行状态。`inference.ready` 是批量环境可用，`inference.loaded` 是模型驻留，均不等于正在批量生成。`inference_benchmark` 是测速进度摘要，完整报告仍从 `/inference/benchmark` 获取。生成历史的 `segments[].inference` 持久记录结果引擎；`cached=true` 表示复用音频，本次未推理。

音频编辑使用独立的项目与版本 ID。[操作说明](docs/AUDIO_EDITING.md)列出文件限制和模型要求。`POST /audio-editor/projects` 接收本机 `path`、可选 `name` 和 `original_text`，返回原始版本。处理请求的 `source_version` 必须来自同一项目已完成的版本：

```json
{
  "source_version": "从项目 versions 中取得的 ID",
  "operation": "render",
  "start": 0.5,
  "end": 3.5,
  "gain_db": -3,
  "fade_in": 0.1,
  "fade_out": 0.2,
  "state": {"name": "旁白后期", "original_text": "原台词", "target_text": "新台词"}
}
```

`end=null` 表示到音频末尾。`operation` 可取 `render`（保留选区并调整）、`append`（另填 `append_path`）、`vc`（Vevo2 换声）、`edit`（Vevo2 台词修改）。AI 请求携带 `model_path`、`device`（cuda / cpu）、`reference_path`、`steps`（默认 32）、`seed`（-1 随机）；`edit` 可省略参考音频沿用选区音色，`vc` 必须提供参考。处理返回 202 后轮询项目的 `versions`，状态为 queued / running / done / failed / cancelled，完成版本包含 `audio_url` 和音频详情。目录中的 `edit_adapted` 表示编辑支持，独立于文章 / 对话使用的 `adapted`。

## 常用接口

| 方法与路径 | 用途 |
| --- | --- |
| `GET /health` | 服务版本、数据目录、能力、队列与引擎状态 |
| `GET /workflow` | 工作流接入信息、可用声音预设及配置版本 |
| `GET /voices`、`PUT /voices/{id}` | 查询、保存声音预设 |
| `GET /parameter-presets`、`POST /parameter-presets` | 查询、创建高级参数预设（创建返回 201） |
| `PUT /parameter-presets/{identity}`、`PATCH /parameter-presets/{identity}`、`DELETE /parameter-presets/{identity}` | 更新参数、仅重命名、删除参数预设 |
| `DELETE /voices/{id}`、`POST /voices/{id}/restore` | 删除、恢复预设 |
| `GET /references`、`POST /references`、`PATCH /references/{id}` | 查询、导入、编辑参考声音 |
| `DELETE /references/{id}`、`POST /references/{id}/restore` | 删除、恢复参考声音 |
| `POST /jobs/draft`、`PATCH /jobs/{id}/document` | 创建作品、保存标题与草稿 |
| `POST /jobs`、`POST /jobs/{id}/generate` | 提交生成、向作品追加批次，返回 202 |
| `GET /jobs`、`GET /jobs/{id}` | 普通作品列表、片段进度与错误 |
| `GET /recent-works` | 最近 100 个文章、对话、音频编辑、识别和批量识别任务的只读摘要，按创建时间倒序 |
| `DELETE /jobs/{id}`、`POST /jobs/{id}/restore`、`PATCH /jobs/{id}` | 删除、恢复、重命名作品 |
| `POST /jobs/{id}/retry`、`POST /jobs/{id}/cancel` | 重试失败片段、取消生成 |
| `POST /jobs/{id}/generations/{generation}/cancel` | 取消指定批次 |
| `GET /jobs/{id}/generations/{generation}/progress` | 批次总数、完成数与已结束片段的轻量进度，不返回声音配置快照 |
| `POST /jobs/{id}/generations/{generation}/pause`、`POST /jobs/{id}/generations/{generation}/resume` | 暂停 / 恢复指定批次；暂停默认撤回任务池里在跑的批并停到执行端，`pause?hard=false` 可让当前批跑完；已派发到任务池的段同步暂停 |
| `GET /inference/batches`、`POST /inference/batches` | 对外批量推理：列出最近批次、提交一批文本 |
| `GET /inference/batches/{id}` | 查询一个 batch_id 的状态、逐条进度与音频 |
| `POST /inference/batches/{id}/pause`、`POST /inference/batches/{id}/resume`、`POST /inference/batches/{id}/cancel` | 按请求暂停 / 恢复 / 取消批量推理，取消会真正停止当前推理 |
| `POST /inference/batches/{id}/wait`、`GET /inference/batches/{id}/items/{index}/audio` | 等批次到终态（或超时）、直接下载某一条音频 |
| `DELETE /inference/batches/{id}` | 删除已完成的隐藏批量任务记录；音频缓存保留 |
| `GET /inference/control`、`POST /inference/control` | 全局批量控制：暂停 / 恢复 / 排空 / 中止，只作用于对外批量任务 |
| `GET /audio/{filename}`、`GET /logs/{id}/{index}` | 普通生成音频、错误详情 |
| `GET /generated-audio`、`POST /generated-audio/delete` | 查询与批量删除生成音频 |
| `GET /audio-editor/options`、`POST /audio-editor/models` | 编辑可用模型 / 参考声音与本地 Vevo2 GGUF 导入 |
| `GET /audio-editor/projects`、`POST /audio-editor/projects` | 编辑项目列表、导入 PCM WAV |
| `GET /audio-editor/projects/{id}`、`PATCH /audio-editor/projects/{id}` | 编辑版本列表、保存名称 / 台词 / 当前版本 |
| `POST /audio-editor/projects/{id}/process`、`POST /audio-editor/projects/{id}/cancel` | 后台音频处理（202）、取消处理 |
| `GET /audio-editor/audio/{filename}` | 读取管理目录内的编辑版本 WAV |
| `GET /recognition/options`、`POST /recognition/selection` | 识别可用的 ASR / 对齐器模型、引擎与语言；保存默认选择 |
| `GET /recognition/sessions`、`POST /recognition/sessions` | 识别记录列表、导入音频或视频并开始识别（返回 201） |
| `GET /recognition/sessions/{id}`、`PATCH /recognition/sessions/{id}` | 识别状态、文本与分行；保存名称 |
| `PATCH /recognition/sessions/{id}/lines` | 修正字幕行文本（不改时间码；旧译文会被清除） |
| `POST /recognition/sessions/{id}/retry`、`POST /recognition/sessions/{id}/cancel` | 重新识别、取消当前识别 |
| `DELETE /recognition/sessions/{id}` | 删除识别记录及其音频副本 |
| `GET /recognition/audio/{filename}` | 读取管理目录内的识别音频 |
| `GET /recognition/batches`、`POST /recognition/batches` | 批量识别记录列表、创建并启动队列（返回 201） |
| `GET /recognition/batches/{id}`、`DELETE /recognition/batches/{id}` | 批量队列状态与每项进度、删除批次及其子会话和音频副本 |
| `POST /recognition/batches/{id}/cancel`、`POST /recognition/batches/{id}/retry` | 停止队列、继续未完成项 |
| `POST /recognition/sessions/{id}/translation` | 翻译该条识别结果（同步返回译文） |
| `GET /translation/options`、`POST /translation/settings` | 翻译提供方、语言与 API 设置 |
| `GET /translation/terms`、`POST /translation/terms` | 查询术语、新增术语（返回 201） |
| `PATCH /translation/terms/{id}`、`DELETE /translation/terms/{id}` | 修改术语、软删除术语 |
| `GET /translation/memory`、`POST /translation/memory` | 查询翻译记忆、手动新增记忆（返回 201） |
| `PATCH /translation/memory/{id}`、`DELETE /translation/memory/{id}` | 修改记忆译文/质量/启用状态、软删除翻译记忆 |
| `POST /translation/agent/translate` | Agent 翻译某条识别记录，返回译文和运行 trace |
| `POST /translation/agent/chat` | 用自然语言调用受控术语/记忆工具 |
| `POST /translation/sessions/{id}/apply` | 写回外部 Agent 自己模型产出的完整译文 |
| `GET /translation/agent/runs`、`GET /translation/agent/runs/{id}` | 查询 Agent 运行记录与单次 trace |
| `GET /models`、`POST /models/import` | 模型目录、下载状态、导入 GGUF |
| `POST /models/scan` | 后台扫描当前引擎声明及官方 GGUF 目录，返回 202；使用 `source` 字段 |
| `POST /models/{id}/download`、`POST /models/{id}/pause`、`POST /models/{id}/remove` | 下载、暂停、移除模型 |
| `PUT /models/runtime` | 设置本地统一引擎路径 |
| `POST /models/runtime/download`、`POST /models/runtime/pause`、`POST /models/runtime/use` | 下载、暂停、启用引擎 |
| `POST /models/runtime/verify` | 验证引擎、计算后端和 DLL 依赖 |
| `POST /models/runtime/check-updates` | 检查 audio.cpp 官方正式版，不下载程序 |
| `POST /models/runtime/upgrade`、`POST /models/runtime/rollback` | 升级或回退引擎，使用 `backend` 字段 |
| `POST /models/check-updates` | 检查已知 GGUF 文件更新，使用 `source` 字段 |
| `POST /models/{id}/update`、`POST /models/{id}/rollback` | 更新或回退已安装模型；`id` 来自 `installed`，更新请求携带 `source` |
| `GET /settings/performance`、`PUT /settings/performance` | 读取、设置 `workflow_workers` 与 `cpu_threads` |
| `POST /engine/release` | 释放空闲推理引擎 |

引擎操作使用 `{"backend":"cuda"}` 或 `{"backend":"cpu"}`。`GET /models` 中的 `engine.options` 提供分项下载与验证状态。

v0.7.51 起，`POST /models/runtime/download` 和 `/models/runtime/upgrade` 可附加 `source`：`auto`（ghfast → GH-Proxy → 官方直连）、`ghproxy`、`ghfast` 或 `github`，例如 `{"backend":"cuda","source":"ghfast"}`。省略或传 `null` 时沿用上次来源，尚未选择则默认 `auto`；显式来源在接受下载任务时保存，非法来源返回 422。活动安装期间不能更换来源，先暂停再以新来源重新提交即可续传同一 `.part` 文件。

`GET /models` 的 `engine.download_source` 返回保存的来源，`download_sources` 列出可用来源；活动选项的 `source` 是本次选择，`active_source` 是当前尝试的具体来源，`source_errors` 保存本个安装包先前来源的失败原因。自动模式遇到网络、响应范围 / 大小或 SHA-256 校验失败时换源；手动来源失败不自动切换，取消 / 暂停不触发换源。官方目录、大小和校验值不经过镜像改写；检查更新仍通过 GitHub 官方 API。下载来源仅影响引擎安装包，与模型下载来源独立。

新服务在 `/health.capabilities` 中声明 `engine_download_sources`。新桌面端连接旧服务时提示关闭旧窗口和独立服务后重新启动，避免镜像选择被旧接口忽略。

## 对外批量推理

其他程序不需要创建作品，也不需要理解 generation 或任务池，直接按“一批文本进、一个 batch_id 出”调用：

```json
POST /inference/batches
{
  "voice_id": "default",
  "title": "批量推理",
  "request_id": "program-a-batch-001",
  "items": [
    {"id": "line-1", "text": "第一句"},
    {"id": "line-2", "text": "第二句"}
  ],
  "overrides": null,
  "priority": 0
}
```

返回 202，body 包含 `batch_id`、`status`、`paused`、`total`、`completed`、`failed` 和 `items`。`items[].id` 优先取请求里的 `id`，缺省用段序号；`audio_url` 在完成后可直接 `GET`，或用 `GET /inference/batches/{id}/items/{index}/audio` 下载。`request_id` 是可选的幂等键：同一个键重试会返回原来的 `batch_id`，不会重复建任务或重复烧 GPU；同一个键配不同的文本/参数会返回 `400 BATCH_REQUEST_CONFLICT`，避免重试拿错批次。

- `GET /inference/batches/{id}`：当前状态与逐条进度。
- `GET /inference/batches?limit=50&active_only=true`：列出最近的隐藏批量任务，只返回批次摘要，不展开 items。
- `POST /inference/batches/{id}/pause`：默认撤回在跑的批并停到执行端；`?hard=false` 只停新条目，当前批跑完。
- `POST /inference/batches/{id}/resume`：恢复派发；仍被任务池占着的片段不会回到本地重复计算。
- `POST /inference/batches/{id}/cancel`：取消排队项并中止当前批，`Manager.cancel` 会 interrupt 批处理进程，GPU 不再继续算。暂停/取消运行中的批次时，控制面会通过从机下一次 poll 的 `commands` 下发 `pause` / `cancel`，从机收到后立即停本地批，不依赖租约自然过期。
- `POST /inference/batches/{id}/wait?timeout=30`：等终态或超时，返回 `timed_out`。
- `DELETE /inference/batches/{id}`：删除这个隐藏批量任务及片段记录，音频缓存保留；运行中的批次会先取消。已删除或不存在返回 404。

全局控制只影响 `/inference/batches` 建的隐藏任务，不会暂停用户作品：

```json
POST /inference/control
{"action": "pause", "hard": true}
```

`action` 支持 `pause`、`resume`、`drain`、`abort`。`pause` 默认 hard，`hard=false` 让当前批跑完；`drain` 用 `{"action":"drain","enabled":true}` 停止接收新批次，已提交的继续跑，`enabled=false` 恢复；`abort` 取消所有排队/运行中的批量任务。`GET /inference/control` 返回 `paused`、`draining` 和 `active_batches`。

这些任务带 `dispatch_hidden`，不会出现在“最近作品”或音频库；如果开启了 `dispatch.auto` 且连接开着，提交后会直接进入任务池，否则留在本机队列。同一音色/参数的相邻 batch 请求会在队列里跨 job 合成一次 GPU batch，每个请求仍保留自己的 `batch_id`、进度和暂停/取消控制。任务结束后音频仍按内容寻址写入缓存，重复文本可直接命中。

最小调用示例（外部程序只需要这一段）：

```python
import requests

base = "http://127.0.0.1:8765"
batch = requests.post(f"{base}/inference/batches", json={
    "voice_id": "default",
    "request_id": "program-a-001",
    "items": [{"id": "a", "text": "第一句"}, {"id": "b", "text": "第二句"}],
}).json()

# 硬暂停：撤回在跑的批，从机在下一次 poll 收到 pause 命令并停本地 GPU。
requests.post(f"{base}/inference/batches/{batch['batch_id']}/pause")
requests.post(f"{base}/inference/batches/{batch['batch_id']}/resume")

done = requests.post(f"{base}/inference/batches/{batch['batch_id']}/wait",
                     params={"timeout": 60}).json()
for item in done["items"]:
    print(item["id"], item["audio_url"])
```

## 高级参数预设

创建 / 更新请求包含 `name`（1–100 字）、`model`（现有 `VoiceConfig` 结构，用于读取当前模型能力）和 `request_options`（当前模型支持的高级参数）。服务仅存储名称、ID、生成参数及模型关联描述，不保存传入的音色、参考声音或运行配置，也不会更新声音预设。响应包含 `id`、`name`、`model`、`model_key`、`request_options`、`created` 和 `updated`。重命名请求仅含 `name`；删除返回 `{"deleted":"参数预设 ID"}`。

预设按后端、模型家族、模型路径、模型变体及官方 IndexTTS 版本区分，与音色 ID、引擎路径和计算设备无关。同一模型的名称不区分大小写且不能重复；更新不能改变模型关联。查询返回全部预设，客户端按 `model_key` 筛选。参数预设不存在返回 404，非法值 / 不支持的参数或重复名称返回 400，请求结构错误返回 422。保存预设不启动推理，套用由客户端明确操作，并按当前模型的参数契约再次检查；生成时仍使用现有 `overrides.request_options`。

## 引擎与模型版本

引擎和已安装模型的版本检查由用户触发。支持模型扫描在首次读取模型页、更换引擎或缓存超过一天时后台运行；同一引擎每次启动最多自动尝试一次，也可手动扫描。检查或扫描失败不移除当前引擎、模型或已知目录；下载继续使用固定文件大小和 SHA-256 校验。

`GET /models` 新增 `scan` 状态，包含 `scanning`、`checked`、`families`、`error`、`warnings`。目录条目的 `adapted` 表示能否用于声笺配音，`downloadable` 表示能否自动下载，两者独立。待适配单文件模型下载后仅登记文件，不创建预设；多文件包的 `downloadable` 为 `false`。扫描详情见 [MODEL_DISCOVERY.md](docs/MODEL_DISCOVERY.md)。

`catalog` 和 `installed` 的 `published_at` 为当前 GGUF 文件版本的仓库提交时间，使用 UTC ISO 8601；`publication_commit` 为日期来源的文件提交 ID。无法确认时返回 `null`。已安装模型使用实际文件版本的日期，不随可下载的新版本变化。

`engine.options` 包含 `installed_version`、`recommended_version`、`update_available`、`can_rollback`，安装状态包含 `target_version` 与 `upgrade`。升级下载、校验和启动检查完成后显示 `waiting`，当前生成结束才切换；暂停等待启用后，可继续安装，重启后也可启用已安装的新引擎。

`installed` 的模型记录提供 `catalog_id`、`revision`、`new_revision`、`update_available`、`update_status`、`can_rollback`。新版保存在 `models/versions/<摘要前缀>/`，校验包内模型能力后更新预设路径；旧文件保留，历史任务的旧路径仍可使用。回退需要旧文件仍存在，生成或下载期间拒绝回退。

`GET /models` 的 `catalog` 条目增加 `speed_bps`（字节 / 秒），模型更新的已安装条目提供 `update_speed_bps`。它们按本次下载实际传输的字节计算，断点续传的已有文件不计入；暂停、校验、完成或停滞三秒后为零。下载状态仍使用原 `status` / `received` 与暂停、下载、更新接口，界面据此构建独立任务区域。

## 语音识别

侧栏使用 `GET /recent-works` 汇总各模式。文章 / 对话保留原作品 ID；音频编辑、识别与批量识别摘要分别使用 `audio:<id>`、`recognition:<id>`、`recognition_batch:<id>` 作为列表 ID，并通过 `source_id` 返回原 ID、`task_type` 返回模式。已有批次记录的子会话不会再作为独立 `recognition` 行返回；批次记录的 `completed` / `total` 按条目状态统计。外部任务的详情仍从 `/audio-editor/projects/{source_id}`、`/recognition/sessions/{source_id}` 或 `/recognition/batches/{source_id}` 读取。汇总只读现有数据库，不迁移或合并数据库，不返回工作流临时记录；原 `/jobs` 结构不变。

识别复用统一引擎：`GET /recognition/options` 按引擎的 `model_specs` 任务声明把已安装模型分为 `asr` 与 `align` 两组，并返回 `runtime`、`selection`、`languages` 和当前是否 `active`。`POST /recognition/selection` 的全部字段可选，只覆盖传入项，`asr_model` / `align_model` 已不存在的路径会被剔除。

```json
{
  "path": "本机音频或视频路径",
  "name": "显示名称",
  "language": "zh"
}
```

`POST /recognition/sessions` 复制音频到数据目录并返回 201 与会话 ID；未选择或缺少 ASR 模型时返回 400，格式或路径无效时返回 400。会话状态为 `queued` / `running` / `done` / `failed` / `cancelled`，`done` 时包含 `text`、`lines`、`duration`、`warning`、`recognized_language`、`timing` 和 `audio_url`；`source_kind` 记录导入的是 `audio` 还是 `video`。批量识别的每个文件是一条独立会话，摘要和详情都带 `batch_id` / `batch_index`；`GET /recognition/sessions` 还返回 `line_count`、`translated_lines` 和 `target`，便于外部 Agent 找出未翻译的批次条目；`translated_lines` 只统计非空译文。`PATCH /recognition/sessions/{id}/lines` 接受 `corrections` 数组（每项 `index`、`text`、可选 `reason`），只改字幕文本并保留 `start` / `end`，同时刷新会话的 `text`；如果已有译文，会把 `translation` 置空，提示重新翻译。识别仍在进行时返回 400。

`lines` 每项含 `index`（从 1 开始）、`start`、`end`（秒，相对音频开头）与 `text`，可直接用于点击播放；时间戳来自引擎的 16 kHz 采样帧号换算，分行按句末、从句、长度、时长与停顿综合判断。未安装强制对齐器时按标点估算每行时间，并通过 `warning` 说明。`language` 可取 `auto` 或 `recognition/options` 中给出的代码。

识别与音频编辑共用管理器的推理互斥，`GET /health` 的 `recognition` 字段显示当前会话 ID；识别期间 `POST /engine/release` 和 `PUT /models/runtime` 返回 400。删除会话会同时删除该音频副本，重新识别沿用同一会话并覆盖上一次结果。详见[语音识别说明](docs/SPEECH_RECOGNITION.md)。

`POST /recognition/batches` 接受 `paths`（1–200 个本机路径）、`language`、`format`（`srt` / `txt` / `srt+txt`，默认 `srt`）、可选 `name` 和 `dedupe`（默认 `true`）。创建时校验全部文件存在且格式受支持，随后在后台按顺序复用单文件识别流程；每项完成后把字幕写到该文件所在目录，同名字幕内容相同则复用、不同则另存为 `<文件名>.识别字幕.<ext>`。`dedupe` 开启时在写行前折叠连续重复词和相邻重复行，用来清理 ASR 在音乐、噪声上的解码循环；传 `false` 可保留原始输出。批量状态为 `queued` / `running` / `cancelling` / `done` / `cancelled` / `failed` / `interrupted`；`items` 每项含 `path`、`name`、`status`、`session_id`、`exported`（导出文件列表）、`export_error`、`error`、`hint`。批量运行期间单文件导入返回 400；停止后未处理项为 `cancelled`，可由 `/retry` 继续。删除批次会同时删除其子会话和音频副本；`/retry` 对仍有音频副本的失败项复用原会话，不重复解码源文件。

`POST /recognition/sessions/{id}/translation` 接受可选的 `provider`（`api` / `local`）与 `target`。`api` 会把字幕按最多 20 行一批发往 OpenAI 兼容的 `/chat/completions`，要求返回等长 JSON 数组，结果写入会话的 `translation`（含 `target`、`provider`、`model`、`seconds` 与每行 `translated`），原 `lines` 不变；本地模型当前返回 400 并提示接口预留。`GET /translation/options` 的 `settings` 只暴露 `has_key`，不返回 API Key。

`POST /translation/agent/translate` 的请求体为 `session_id`（必填）、可选 `target` / `provider` / `use_memory`（默认 `true`）。Agent 按启用术语和翻译记忆处理：术语按原文子串匹配，最多 100 条注入提示词；记忆按归一化原文与语言对精确命中，命中行不再请求模型；其余行分批翻译，并检查行数、术语和数字。成功返回 `{translation, run}`，`translation.agent` 含 `terms`、`memory_hits`、`issues`、`repaired` 和 `agent_run_id`；失败返回 400，`translation` 不覆盖旧结果，`run.status` 为 `failed`。

`GET /translation/terms` 支持 `query`、`target`、`enabled_only`，以及分页参数 `limit`（默认 200，最大 500）和 `offset`（默认 0）；`POST /translation/terms` 接受 `source`、`target`、可选 `source_lang`、`target_lang`、`note`、`priority`（0–100）和 `preserve_metadata`。同一原文与语言对重复新增会更新译法，不产生重复行；传 `preserve_metadata=true` 时保留原有说明和优先级（桌面新增默认如此，避免只改译法却把备注清空）；`DELETE` 为软删除。`GET /translation/memory` 支持 `query`、`target`、`limit`、`offset`；`POST /translation/memory` 接受原文、译文、语言对、来源与质量，重复原文与语言对会更新译文；传 `preserve_metadata=true` 时保留原有来源信息（桌面手动新增默认如此）；`PATCH /translation/memory/{id}` 可改 `target`、`quality`（1 普通 / 2 确认）和 `enabled`，不改原文与来源；`DELETE` 为软删除。桌面端按每页 50 条加载，未传 `limit` 的 MCP 调用仍保持原来的 200 条上限。

`POST /translation/agent/chat` 接受 `message`（必填）、可选 `session_id` 与 `target`，使用当前翻译 API 模型；模型必须支持 OpenAI 兼容的 `tools` / `tool_calls`，否则返回明确的 HTTP 错误，不会静默降级。可用工具包括 `search_terms`、`list_terms`、`add_term`、`update_term`、`disable_term`、`search_memory`、`add_memory`、`delete_memory`、`get_subtitle`；每次最多 5 轮、8 次工具调用，运行 trace 写入 `agent_runs`。API Key 不进入消息、trace 或响应。

`POST /translation/sessions/{id}/apply` 接受 `target`、`provider`、`model` 和 `lines`（每项含原始 `index` 与 `translated`）。它用于外部 MCP Agent 用自己的模型额度翻译后回写：`lines` 必须覆盖原始字幕的每一个行号，不能重复、不能多行，有文字的行不能返回空译文；服务端保留原文与时间码，只写 `translation` 字段。缺行、重复或空译文返回 400，旧译文保持不变。成功返回 `{translation, run}`，`translation.agent.external` 为 `true`；通过术语和数字质检的行会写入本地翻译记忆，`translation.agent.memory_written` 返回写入行数。

翻译目标语言在设置、Agent、术语、记忆和 `apply` 中统一归一：`zh-CN`、`zh_CN`、`zh-Hans`、`zh-TW` 都写成 `zh`，`en-US` 写成 `en`，`ja-JP` 写成 `ja`；不支持的语言仍返回 400 `TRANSLATION_TARGET_UNKNOWN`。

语音识别导入时，PCM WAV 保存独立副本，其他支持格式转换为私有 PCM WAV。视频容器（MP4 / MKV / MOV / AVI / WEBM 等）只提取第一条音轨写成同样的私有 PCM WAV，原文件不改动；没有音轨的视频返回 400。推理引擎被配音、识别或 AI 编辑占用时拒绝新识别，返回 400，不留下等待记录或音频副本；重试被拒绝时保留原状态。成功提交固定本次模型与语言，取消旧版残留的等待记录会将其标记为已取消。

v0.7.41 中，自动判断模式优先保留 ASR 返回的具体语言，手选语言优先；`recognized_language` 表示实际用于对齐的语言名称。没有文字时跳过对齐，语言未知 / 不受支持或对齐失败时仍返回 `done` 与已识别的文字，`warning` 明确说明时间估算；取消返回 `cancelled`。升级前失败的记录可用原 `/retry` 接口重新识别。

v0.7.42 桌面端可右键识别结果保存参考声音：后台裁剪所选的 1–60 秒连续音频，在原参考声音窗口确认后调用现有 `POST /references`。整段入库入口位于当前音频名称的右键菜单。此功能不新增识别接口，不修改识别数据库或原音频；库中保存独立副本。

## 生成与工作流

### IndexTTS 表达方式

v0.7.26 起，IndexTTS 2.0 / 2.5 的预设、全局 `overrides` 和对白 `overrides` 支持以下可选字段，旧预设无需迁移。

| 字段 | 说明 |
| --- | --- |
| `emotion_mode` | `speaker` 跟随音色、`reference` 参考演绎、`vector` 情绪调节、`text` 文字引导；默认 `auto` 按旧 `emotion` 是否为空选择跟随音色或文字引导 |
| `emotion_strength` | 0–1，默认 0.6；跟随音色模式不使用此值 |
| `emotion_reference_audio` | 演绎参考 WAV 路径，1–60 秒；与 `reference_audio` 的音色参考分开 |
| `emotion_vector` | 八个 0–1 的值，顺序为高兴、愤怒、悲伤、恐惧、厌恶、低落、惊讶、平静 |
| `emotion` | 文字引导中的情绪描述，最多 500 字 |
| `emotion_infer_from_text` | 文字引导中从当前片段正文推断情绪，默认 `false`；开启时忽略 `emotion` |

四种模式互斥，仅发送当前模式的参数；12 个按钮是八维组合的快捷预设。正文推断需要模型包内的情绪语言模型。演绎参考在提交时复制到数据目录并参与缓存校验，排队后移动原文件不影响生成；切换模式不会覆盖音色参考。

普通创作提交示例；`voice_id` 来自 `/voices`：

```json
{
  "voice_id": "预设ID",
  "title": "作品名称",
  "segments": [{"text": "你好，欢迎使用声笺。", "timestamp": "00:00:00.00"}],
  "overrides": {"request_options": {"seed": 123}}
}
```

固定种子只适用于支持该参数的模型；`-1` 表示随机。提交返回 `job_id`、`generation`、`segment_indices` 和 `status_url`。查询时可使用 `GET /jobs/{id}?generation=<编号>`，只看当前批次。`use_preset:false` 表示未使用预设，默认值为 `true`。

v0.7.21 起，片段可选填 `voice_id` 指定已有声音预设：`{"text":"这句话使用另一个音色","voice_id":"speaker-id"}`。该片段使用预设保存的完整配置，不叠加整批 `overrides`；未指定的片段沿用原整批配置。不同音色仍按原文顺序在一个作品、一个批次中生成，片段 `voice` / `provenance` 记录实际配置。客户端需先检查 `/health` 中的 `script_voice_mentions` 能力。

作品创建、保存及生成请求支持可选 `script_mentions`：`[{"start":0,"end":3,"preset_id":"speaker-id","label":"御姐"}]`，用于重开编辑器时恢复 `@御姐` 的身份，偏移按 Qt UTF-16 单位计算。此字段仅保存编辑标签；推理以片段 `voice_id` 为准。旧客户端无需新增字段，普通文稿更新未携带标签时会清空旧标签，避免误用声音。

v0.7.22 增加可选 `editor_state`，保存 `mode`（`article` / `dialogue`）、`article_text`、`article_mentions` 和 `dialogue_entries`（每条含 `id`、`text`、`voice_id`、`voice_name`）。对白提交仍使用原生成接口；片段的可选 `source_id`、`source_revision` 关联条目及提交版本，`force_generate: true` 执行新推理并保留旧音频。未更新文稿的追加生成沿用作品当前编辑状态；旧客户端仍可按原字段提交普通文章。

v0.7.23 的对白条目可保存 `model_id` 和 `overrides`；片段可填局部 `overrides`，只叠加在这一条的模型 / 预设上。使用未保存的模型设置时，以模型配置 ID 填写 `voice_id`，同时设置 `use_preset: false`。这些能力在 `/health` 中标为 `dialogue_audio_scope`，整批覆盖不会修改其他对白。

作品查询增加 `work_type` 和 `display_title`；生成音频记录增加 `content_type`（`article` / `dialogue`）、`source_label` 与 `audio_label`。完整对白 ID 仍是 `source_id`，短 ID 只用于显示。两类记录保存在同一 SQLite，通过 `article_audio_records` / `dialogue_audio_records` 视图分类。

v0.7.24 增加能力标记 `fixed_creation_type`：任务类型在创建时的 `editor_state.mode` 中确定，未提供时按文章处理。保存文稿或追加生成不能改变类型，否则返回 HTTP 400、`TASK_TYPE_LOCKED`；省略 `editor_state` 时保留已有状态。另一种类型应创建新任务，旧记录不受影响。

v0.7.28 增加 `dialogue_role_names`：对白条目可填 `role_name`（最多 100 字），例如 `{"id":"row-1","role_name":"姐姐","text":"你好"}`。角色名属于显示信息，改名不改变 `source_id`、提交版本或声音快照。同名角色按 ID 区分；有名称时，查询片段和生成音频列表返回当前 `source_name`，`audio_label` 优先显示角色名加音色，未命名或已移除的对白沿用短 ID。完整 ID 始终保留，旧客户端无需新增字段。

v0.7.19 起，生成时按当前模型定义兼容已知旧参数：Qwen 的旧 `text_chunk_mode:default` 在新版不再提供此参数时省略；VoxCPM2 的 `voxcpm2.chunk_strategy` / `chunk_strategy` 按引擎契约转换。原预设及版本标签保留，新生成记录保存实际使用的参数；未知参数、非默认的旧分段方式及无效值仍报错。

片段与生成音频列表中的 `generation_seconds` 为本次推理调用至 WAV 校验完成的耗时（秒），含首次模型加载，不含排队；`duration` 为音频时长。缓存复用时 `cached:1`、`generation_seconds:0`，旧记录或尚未推理时耗时为 `null`。失败重试记录本次尝试的耗时。

双语工作流另加 `record_only:true`、`delivery_ack:true` 和同一次运行共用的 `workflow_key`。生成记录保存模型、文本、预设、参数、时间和错误，侧栏不创建作品。工作流适配器要求声笺 v0.7.11+。

未发布源码增加 `/health` 顶层标记 `workflow_incremental:true`。新适配器在单个声笺 API 且开启工作流批量模式时，先复用有效的工作流缓存，再一次提交剩余片段；超过每次 10,000 条的接口上限时分次提交，同一次运行继续使用相同 `workflow_key`。GPU 每批条数仍由声笺批量设置控制，与工作流原微批大小独立。旧服务沿用原微批与查询方式。

另有能力 `workflow_progress_pending`：进度接口支持 `?pending=1`，只返回尚未释放的成功音频以及失败/取消片段；已释放的片段不再重复返回，`total`/`completed`/`status` 仍为整批统计。适配器检测到该能力后自动启用，长字幕轮询的响应体从“全部已结束片段”降为“新增待取片段”。

进度接口返回 `job_id`、`generation`、`status`、`total`、`completed`、`paused` 和 `segments`。`segments` 只含当前已完成、失败或取消的片段，包含 `idx`、`status`、`audio`、`audio_url` 与 `error`；默认返回当前全部已结束片段，`?pending=1` 时只返回尚未释放的成功音频和失败/取消片段；允许乱序完成，客户端按提交返回的 `segment_indices` 对应原字幕并去重。不要将 `segments` 数量视为整批总数。工作流音频下载后会释放：默认查询中已释放音频的 `audio_url` 为 `null`，`?pending=1` 时直接不再返回。

暂停只阻止该批次尚未开始的片段被调度或合批，已开始的原生调用 / 张量批次继续完成，其他批次可以继续执行。恢复后继续处理剩余片段，取消清除暂停标记；重试失败或取消片段也会清除其暂停标记。暂停状态写入数据库，服务重启后仍可通过 `/resume` 恢复。批次或作品不存在 / 已删除时，进度与控制接口返回 404。客户端暂停期间继续接收已完成结果，暂停时长不计入其生成等待超时。

适配器用 3 路下载线程并行接收成功结果，轮询线程不等待单条音频落盘；每条先写入同目录临时文件，核验完整 WAV 后替换目标音频，保存工作流缓存后再调用 `/release`。损坏、截断或失败的下载不覆盖原文件、不确认交付；取消或请求失败保留此前已下载的成功片段，未处理项带原字幕序号报错，不自动重复提交。交付确认丢失仍保留成功输出，服务副本等待到期清理。增量服务每出现一条新的结束结果便重新计算等待时限（默认无新结果 3600 秒），重复返回旧结果不会延长时限；旧服务仍使用原总等待时限。

| 方法与路径 | 工作流用途 |
| --- | --- |
| `GET /workflow/records?limit=200` | 查询生成记录及音频清理状态，最多 500 条 |
| `GET /workflow/audio/{filename}` | 下载临时 WAV |
| `POST /workflow/audio/{filename}/release` | 保存、校验成功后确认接收，删除临时音频；重复调用安全 |
| `POST /workflow/records/cleanup` | 清理历史工作流音频，保留数据库记录；生成期间拒绝清理 |

启用接收确认后，先将 WAV 保存到工作流自己的输出目录并校验，再调用 `release`。未接收音频在整批完成 1 小时后清理，重启继续执行；取消批次会清理该批未接收的音频。普通作品或参考声音仍在使用的共享文件会保留。

兼容旧 `/infer_single`、`/infer_bulk`、`audio_url` / `audio_urls`。旧请求中已知工作流标题或 `workflow_key` 自动启用只记录模式；没有接收确认的旧适配器完整下载后清理，`HEAD`、`Range` 和断连保留重试机会。

## 批量推理路由 · v0.7.50

**未发布实验字段：** 源码新增 `predictor_cuda_graph`（默认 `false`），现有 v0.7.50 发行构建不包含。已完成本机 RTX 2080 Ti 的 GPU 验证，范围及性能见[验证报告](docs/CUDA_GRAPH_VALIDATION.md)。结果可记录 `predictor_mode: graph` 及 `predictor_graph_captures` / `predictor_graph_replays` / `predictor_graph_fallbacks` / `predictor_graph_reason`；仅实际重放才报告图路径。

Qwen 独立批量配置的 `predictor_fastpath` 默认 `true`，可通过 `PUT /settings/batch-inference` 关闭编码预测专用循环。是否实际启用以生成结果 `inference.predictor_mode`（`fixed`、`standard`、`mixed`）为准，另含 `predictor_revision`、`predictor_calls`、`predictor_fallback_calls`、`predictor_reason`。不兼容 SDK / 模型 / 调用保留原循环，不能仅用配置开关判断结果经过加速。测速报告记录开关及各轮实际路径；成品缓存按开关和实现版本隔离。

现有 `POST /jobs` 和 `POST /jobs/{id}/generate` 新增可选 `inference_mode: "auto" | "native" | "batch"`。默认自动按同任务 / 生成批次的模型、参考音色和参数匹配；`native` 明确走原生后端，`batch` 优先尝试独立后端，不可用时返回原生结果及回退原因。

| 方法与路径 | 用途 |
| --- | --- |
| `GET /inference/backends` | 后端能力、是否就绪、未就绪原因、是否驻留。 |
| `GET /settings/batch-inference` | 配置、运行库版本、上批统计和近期回退；v0.7.45 新增 `setup`（本地候选、目录、大小、安装任务阶段 / 速度 / 状态），仅自动检测，不下载。 |
| `POST /inference/setup` | 异步安装 / 关联，202。`action: all / runtime / model / detect`（默认 all），`source_model` 为已导入 Base GGUF 路径（空值自动选），`device: cuda / cpu`。v0.7.52 的模型来源 `source: modelscope / mirror / huggingface`（默认 modelscope），运行环境来源 `runtime_source: mirror / official`（默认 mirror）。 |
| `POST /inference/setup/pause` | 暂停专用安装，已下载文件保留；再次提交 setup 可复用 / 续传。 |
| `GET /inference/benchmark` | v0.7.46：可选预设、测速状态 / 进度 / 最近报告。`GET /settings/batch-inference` 同时新增 `benchmark` 快照。 |
| `POST /inference/benchmark` | v0.7.46：202 异步速度对比。`voice_id` 必填，`workload_name: bilingual / zh / en`，`warm_rounds` 为 1–3，默认 1。v0.7.47 每组增至 20 条；原生单实例与批量后端使用固定短句、种子 1234、每条不超过 256 tokens，不改预设。报告包含 `sample_count` 和冷 / 热组的 `seconds_per_item`（组耗时 / 条数）。v0.7.54 起报告另含 `ignored_options`：模型规范声明、但只对原生引擎生效或当前模型已不声明而剔除的参数，不参与对比。 |
| `POST /inference/benchmark/cancel` | 取消测速，释放引擎并保留部分结果。 |
| `PUT /settings/batch-inference` | 设置独立 `python`、原始 `model_dir`、关联 GGUF `source_model`、`enabled`、`device`、`dtype`、`max_batch_size`、`max_batch_chars`、`prompt_cache_slots`、`idle_seconds`。v0.7.48 新增 `min_batch_size`（2–8，默认 2，不能大于 `max_batch_size`），控制自动启动新批量模型的兼容文本门槛；不足走原生，已驻留模型继续处理尾段。显式 `inference_mode: batch` 仍允许两条合批。活动推理时拒绝修改。 |
| `POST /inference/plan` | `{ "voice_id": "qwen-preset", "texts": ["第一句", "第二句"] }`，只读预览，不创建任务、复制参考音频或加载模型。 |

`runtime_source` 控制 Python、PyTorch 与 SDK 安装来源，和模型 `source` 相互独立；`detect` 不下载任何文件。国内环境源按固定顺序尝试镜像，失败后回退官方，暂停不会触发切换；活动安装中先暂停后再换源。安装状态 `runtime_source` / `source` 表示本次选择，`download_source` 表示当前依赖来源，`source_errors` 为最近一组来源的失败记录。Python 与权重沿用固定文件大小 / SHA-256，权重在不同来源间共享同一份 `.part`；未完成安装不改写批量推理设置。新服务在 `/health` 声明 `batch_setup_sources:true`，新桌面端拒绝复用不支持这些字段的旧服务。

每条生成结果新增 `inference_mode` 与 `inference`，记录实际后端 / 批大小 / 模型签名 / 缓存命中 / 整批耗时，回退时提供 `fallback_reason`。批量任务的 `generation_seconds` 是整批完成延迟，不是各条独立 GPU 耗时。取消、重试、框 ID、排序与工作流交付接口保留。

首版批量后端为 Qwen3-TTS Base 官方 Python 列表生成接口，需要按需安装独立环境和原始权重，不能直接加载 GGUF。后端发现只报告环境就绪情况，首次加载仍可能报错并回退。配置、安装与行为边界见 [BATCH_INFERENCE.md](docs/BATCH_INFERENCE.md)。

## 错误与删除

失败响应提供 `error.code`、`stage`、`message` 和 `hint`；片段错误也保存在任务详情与日志中。生成中不能修改性能设置或删除正在使用的模型。

作品和声音库支持恢复删除。模型文件与生成音频的永久删除需要确认；音频删除应提交确认时的 ID 列表，避免删除随后新完成的音频。只有最后一个生成引用被移除时才清理共用 WAV 与缓存，文件占用失败保留记录以便重试。
