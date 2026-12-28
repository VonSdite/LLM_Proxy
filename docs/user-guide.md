# LLM_Proxy 使用手册

[返回项目首页](../README.md) · [English](../README_EN.md)

> 一个面向多上游、多协议、多认证形态的统一 LLM 接入层。

LLM_Proxy 把模型服务、鉴权方式、协议转换和后台运维收敛到同一个 Flask + gevent 服务中，对下游提供 OpenAI Chat Completions、OpenAI Responses 和 Claude Messages 兼容接口。它既支持常规 Provider 代理，也支持 Codex OAuth 账号文件代理，并内置 Provider 管理、Auth Group 凭据池、白名单控制、日志统计、请求调试和 Hook 扩展能力。

它的定位不是“再做一个 API 转发器”，而是把代理、协议适配、认证管理和运维入口放到同一层统一处理。客户端只需要记住一个地址；服务端可以集中维护模型路由、Key 池、OAuth 账号、访问控制和统计信息。

## 项目亮点

- 统一接入多种上游协议：同一个代理服务可同时对接 OpenAI Chat Completions、OpenAI Responses、Claude Messages 和 Codex 风格接口
- 多下游兼容内建：同一个 Provider 不需要额外配置下游格式，默认即可同时服务 `/v1/chat/completions`、`/v1/responses` 和 `/v1/messages`
- OAuth 账号文件代理：支持 Codex 认证文件代理、账号状态记录和账号候选切换；后台提供 Codex 登录、认证文件管理、模型目录维护和配额查看
- Hook 扩展机制：用于补充 Header、请求护栏和成功响应清洗
- 多 Key 池化调度：`auth_group` 支持并发限制、429 冷却、分钟/日请求配额
- 控制平面模型测试：Provider 编辑页可按当前表单快照直接测试模型可用性、首字延迟和 TPS
- 后台可直接运维：内置 Provider 管理、Auth Group 管理、OAuth 管理、系统设置、白名单管理、日志和统计面板
- 请求调试可开关：支持将下游请求、上游请求、上游响应和下游响应写入独立 trace 日志
- LLM 数据记录可开关：按客户端请求保存输入、最终输出、实际模型与上游协议，支持提示词去重和 JSONL 分片
- 对下游保持稳定接口：支持 `POST /v1/chat/completions`、`POST /v1/responses`、`POST /v1/messages`、`GET /v1/models`

## 3 分钟快速开始

### 1. 安装依赖

```bash
uv sync
```

### 2. 准备配置文件

创建 `config.yaml`，下面是一份最小可运行配置：

```yaml
server:
  host: 127.0.0.1
  port: 8080

# chat:
#   whitelist_enabled: false

# admin:
#   username: admin
#   password: admin123

# oauth:
#   enabled: false
#   proxy_mode: direct
#   proxy: ""
#   verify_ssl: false
#   safe_desensitization_enabled: false

providers:
  - name: openai-chat
    # enabled: false  # 可选；默认 true；禁用后不会出现在 /v1/models
    api: https://api.openai.com/v1/chat/completions
    source_format: openai_chat
    api_key: sk-your-openai-key
    force_upstream_stream: false
    safe_desensitization_enabled: false
    verify_ssl: false
    model_list:
      - gpt-4.1
      - gpt-4.1-mini
    hidden_model_list:
      - gpt-4.1-mini
```

也可以直接从 [config.sample.yaml](../config.sample.yaml) 开始裁剪。
注意：下游调用时的模型名不是裸模型名，而是 `provider/model`，例如 `openai-chat/gpt-4.1`。
如果未配置 `providers[].enabled`，默认就是启用状态。

### 3. 启动服务

```bash
uv run python main.py
```

或者显式指定配置文件：

```bash
uv run python main.py --config path/to/config.yaml
```

### 4. 验证服务是否可用
访问Web: http://127.0.0.1:8080

查询模型列表：

```bash
curl http://127.0.0.1:8080/v1/models
```

发送第一条聊天请求：

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "openai-chat/gpt-4.1",
    "messages": [
      {"role": "user", "content": "你好，帮我用一句话介绍 LLM_Proxy"}
    ],
    "stream": false
  }'
```

后台页面始终可访问；如果配置了 `admin.username` 和 `admin.password`，访问后台时需要先登录；不配置则后台无需登录：

- `/login`：登录页
- `/`：默认进入 Provider / Auth Group 管理
- `/statistics`：统计与日志面板
- `/users`：用户与白名单管理
- `/providers`：Provider / Auth Group 管理
- `/model-mappings`：模型映射、目标顺序、优先级与启停状态
- `/api-keys`：下游 API Key 总开关、模型权限、累计 Token 配额与并发/分钟/每日请求限制
- `/agents`：本机与 SSH 机器上的 Claude、Codex、Opencode v1 / v2、Hermes 配置管理
- `/oauth`：Codex OAuth 认证文件与模型管理，页面提供总开关与网络管理弹窗
- `/settings`：系统、登录、日志与数据记录设置

LLM 数据记录位于 `/settings` 的“LLM 数据记录”区域，默认关闭，目录仅接受服务器绝对路径。字段、协议表示、提示词去重、采集状态和存储边界见 [LLM 数据记录](llm-recording.md)。

API Key 的最大并发数、请求/分钟、请求/天均可独立设置，留空表示不限制。周期按服务本地时间的自然分钟、自然日计算，计数保存在 SQLite，重启或调整限制保留当前周期计数。通过鉴权、模型与权限检查后接收的推理请求计一次，上游失败计入，内部重试不重复计数；被拒绝的请求和 `/v1/models` 查询不计入。并发名额在请求完成、异常或流式断开时释放；达到限制返回 `429` 与 `Retry-After`。累计 Token 配额独立生效。

### 前端开发与部署

管理界面使用 Vue 3、TypeScript 和共享组件，支持明暗主题。仓库包含生产构建资源，部署启动 Python 服务即可。修改前端时使用 Node.js 24 与锁文件：

```text
npm --prefix frontend ci
npm --prefix frontend run dev
```

开发地址为 `http://127.0.0.1:5173`，API 默认代理到 `http://127.0.0.1:8080`，后端地址可通过 `LLM_PROXY_DEV_URL` 环境变量指定。生产构建使用 `npm --prefix frontend run build`，源码、锁文件与 `src/presentation/static/app/` 产物一同交付。

构建产物包含 `manifest.json`、`importmap.json`、`index.html` 和哈希资源，均随 Git 提交。目标机器通过 `git pull` 获取同版本代码与产物后可直接启动 Python，无需 Node.js。浏览器需要支持原生 Import Map；页面通过独立导入映射解析分块文件，单页修改通常只影响相关资源和清单。

组件选择、测试和部署步骤见 [前端开发指南](frontend-development.md)。

### 管理端扩展

管理端支持本地页面扩展和可选 Python 动作扩展。每个扩展使用根目录 `extensions/<id>/` 下的独立包，页面入口为 `frontend/index.ts`，Python 入口为 `extension.py`。页面入口自动获得 `/extensions/<id>` 路由和侧边栏注册能力；Python 动作统一挂载到 `/api/extensions/<id>/` 并使用管理端登录校验。

新增页面扩展后执行 `npm --prefix frontend run build`，刷新页面即可使用。Python 扩展在服务启动时加载，修改后重启 Python 服务。扩展属于受信任本地代码，与主程序同进程、同权限运行。

页面协议、动作示例、生命周期、长任务和安全边界见 [管理端扩展开发](extension-development.md)。

### Agent 配置

Agent 定义集中在根目录 `agents/`。新增 `agents/<id>/agent.yaml` 并重启 Python 服务即可加载自定义表单，复杂格式可增加同目录 `adapter.py`；声明式扩展无需重新构建前端。格式、示例、兼容边界和模型参数维护见 [Agent 配置与兼容性](agent-configuration.md)。

Claude 支持权限模式（含 `bypassPermissions`）、命令沙箱和运行参数。字段含义、平台限制及版本依据见 [Agent 配置与兼容性](agent-configuration.md)。

清除 Claude 模型、API 地址或凭据等允许列表内的环境变量时，保存先写空字符串，最后一次实际保存约 10 秒后移除仍为空的字段。每个文件合并为一条待清理记录，频繁保存不会创建多个定时任务，重新填写的值会保留；页面和原文编辑器展示最终删除后的内容。服务重启后继续清理，SSH 离线时等待连接恢复。`ANTHROPIC_MODEL` 参与启动时的主模型选择，修改环境变量不保证切换运行中会话；终端可使用 `/model`，VS Code 可使用 **Switch model…** 切换当前会话。详见 [环境变量清除与当前会话](agent-configuration.md#24-环境变量清除与当前会话)。

`/agents` 左侧管理机器，右侧按 Claude、Codex、Opencode v1 / v2、Hermes 编辑模型、API 地址、下游 API Key 和运行设置。API 地址可自由填写，指向本服务时，模型下拉来自当前启用的 Provider、OAuth 与模型映射；指向外部服务时，模型 ID 使用手动输入，切换地址时保留当前模型值。保存预览展示逐字段变化，已有文件保留最近五份 `.bak.1` 至 `.bak.5` 备份。点击已存在文件的路径可在网页内编辑和载入备份，编辑器提供 JSON / JSONC / TOML / YAML 语法高亮；点击保存自动校验并写入当前打开的文件。关闭有未保存修改的编辑器时，可选择保存并关闭、不保存或继续编辑。

“本机”指运行 LLM_Proxy 的机器与用户。Windows 与 Linux 均可编辑本机文件，SSH 机器使用远程用户的真实主目录。文件路径旁的设置按钮支持各 Agent 配置文件的独立路径；Codex 的 `config.toml` 与 `auth.json` 分别设置。路径按机器和 Agent 持久保存，重新访问和服务重启后继续使用，清空或恢复默认后使用默认位置。本机默认路径支持 `CODEX_HOME`、`CLAUDE_CONFIG_DIR` 与 `HERMES_HOME`。原有其他配置及 JSONC、TOML、YAML 注释保留，单文件上限为 2 MiB，保存遇到文件版本变化时提示刷新。

各 Agent 表单遇到外部文件修改时保留当前草稿，有待保存修改时仍可点击“保存”。覆盖确认展示相对于最新文件的字段变化，确认后写入并保留备份；确认期间文件再次变化时需要重新确认。红色提示旁的小号刷新图标按钮可直接加载当前 Agent 的最新配置，有未保存修改时先确认是否放弃草稿。字段校验错误仍需修正后保存。

模型参数输入显示当前文件值，推荐菜单保留模型对应的全部候选值、模型名称及来源说明；切换模型和手填外部模型 ID 更新候选，选择候选后填入参数。Claude 优先参考主模型或唯一已配置模型；主模型为空且其他模型不一致时，菜单直接列出各模型的候选值。各模型旁的问号提供上下文和最大输出参考值，未识别模型显示通用候选。Codex 的压缩上限与 opencode 的压缩预留显示在压缩阈值标题旁，数值输入失焦且内容变化时更新，选择候选值时即时更新。

Codex 的“记忆”“子代理”和“多代理 V2”分别对应 `features.memories`、`agents.enabled` 和 `features.multi_agent_v2`。每项可独立选择启用、禁用或不设置。未配置时显示“不设置”，主动选择“不设置”时仅移除对应字段。

Claude 的五项模型设置（主模型、Haiku、Opus、Sonnet、Fable）、顶部“一键设置模型”以及 Codex、Opencode v1 / v2、Hermes 的默认模型均支持“不设置”；外部服务地址下可直接清空模型输入。Claude 一键选择“不设置”同时清空五项。保存时删除当前文件的对应模型覆盖，重新打开保持“不设置”，连接与已注册模型列表保留。Hermes 仅删除 `model.default`。客户端最终使用的模型由其他配置或默认规则决定，并需在目标服务可用。

GPT-6.3 Astra 的上下文窗口为 1,050,000 Token，最大输出为 128,000 Token。MiniMax-M4 的上下文窗口为 1,000,000 Token，推荐输出为 131,072 Token，可选上限为 262,144 Token。

模型参数表位于 [`src/config/agent_model_limits.json`](../src/config/agent_model_limits.json)，新增模型、别名和候选值的格式见 [Agent 模型参数表维护](agent-configuration.md)。执行 `uv run python scripts/check_agent_model_limits.py` 可检查表内命名、数值与候选一致性。

Hermes 的思考强度包含 max 与 ultra；ultra 是 Hermes 内部档位，实际请求强度由 Hermes 按模型及路由能力转换。

SSH 默认使用“密码（可留空）”认证，密码留空时仅尝试免认证或空密码，需要 SSH 服务器允许；“SSH 密钥”使用服务进程可用的 SSH Agent / 默认密钥。编辑机器时需重新填写密码，保存空值会清除当前会话暂存的密码。首次未知主机显示指纹确认。代理模式包括直连、服务进程的系统代理及自定义 `http://`、`https://`、`socks5://`、`socks5h://`，HTTP(S) 使用 CONNECT 隧道，HTTPS 校验证书。密码及代理认证信息在当前浏览器会话中暂存，闲置三十分钟清理，服务重启后重新填写。机器、认证方式和路径登记保存在数据库同级的 `agent-config/state.json`。

已启用管理账号时使用现有登录认证；管理账号关闭时，此页面仅允许本机回环地址访问。远程访问此页面需要配置管理账号。Agent 在远程机器运行时，API 地址填写该机器可访问的代理或外部服务地址。服务仅监听 `127.0.0.1` 时，本机也需使用该回环地址，网卡 IP 需要对应监听或转发。API 地址旁的感叹号提示远程机器、以及本机使用与回环监听不匹配的本服务地址时的访问限制，问号提供地址填写说明。

## 使用场景

### 1. 局域网里的统一 LLM 入口

把服务部署在 NAS、小主机或团队内网服务器上，让桌面客户端、脚本、自动化任务统一走一个地址访问模型。客户端不需要再分别维护不同厂商的 API 地址和鉴权方式。

### 2. 多上游收敛到一层

同时接入 OpenAI、Anthropic、私有网关或自建兼容层，对外仍然提供统一接口。业务侧只关心模型名，不需要感知每个上游的差异。

### 3. 多 Key 池化和限流

当一个上游需要多个 Key 分摊压力时，可以把多个 Header 凭据放进 `auth_group`，由代理统一处理并发、配额、冷却和禁用状态。

### 4. 非标准上游协议适配

当上游不是标准 OpenAI 格式时，优先通过 `source_format` 和当前路由对应的内置下游协议做转换。如果还需要补充 Cookie、自定义 Header、特殊字段，或者对成功响应做额外清洗，再用 Hook 在代理层补充这部分逻辑。

### 5. 协议迁移期兼容

上游已经切到 Responses，但客户端还在走 Chat Completions；或者一部分客户端走 Claude Messages，另一部分走 OpenAI 风格接口。这类迁移期混合场景正适合由代理层统一兜住。

## 接口概览

| 路由 | 说明 | 下游协议 | 支持模型来源 |
| --- | --- | --- | --- |
| `POST /v1/chat/completions` | OpenAI Chat Completions 兼容接口 | `openai_chat` | Provider、Codex OAuth |
| `POST /v1/responses` | OpenAI Responses / Codex 风格接口 | `openai_responses` | Provider、Codex OAuth |
| `POST /v1/messages` | Claude Messages 兼容接口 | `claude_chat` | Provider、Codex OAuth |
| `POST /v1/images/generations` | 独立图片生成 | `openai_images` | Codex OAuth、图片模型映射 |
| `POST /v1/images/edits` | 图片编辑 | `openai_images` | Codex OAuth、图片模型映射 |
| `GET /v1/models` | 返回当前已注册模型列表 | 不适用 | Provider、Codex OAuth |

当 `/v1/responses` 使用 OpenAI Chat 上游时，`response.in_progress` 和 `response.failed` 事件的 `response` 对象包含 `output` 数组。流式和非流式响应在有 `usage` 时均提供 `input_tokens_details.cached_tokens` 与 `output_tokens_details.reasoning_tokens`，缺失的计数默认为 `0`。上游提供的缓存写入量保存在 `input_tokens_details.cache_write_tokens`。

### 模型命名规则

常规 Provider 返回的模型 ID 形如：

- `openai-chat/gpt-4.1`
- `responses-upstream/gpt-4.1`
- `claude-messages/claude-sonnet-4-5`

也就是说，Provider 模型需要使用 `provider/model` 格式。代理转发给上游前只移除最前面的 `provider/` 前缀，真实模型名剩余部分会原样保留。

OAuth 模型是一个例外：模型 ID 直接使用 OAuth 模型目录里的裸模型名，例如 `gpt-5.4`。只有在存在 Codex 认证文件，并且该模型已添加到 `/oauth` 页面模型目录后，它才会出现在 `GET /v1/models` 中。

## 配置介绍

### 顶层配置

- `server.host`：监听地址，默认 `127.0.0.1`
- `server.port`：监听端口，默认 `8080`
- [`proxy_limits`](#模型请求的并发与超时) 控制内置服务的模型请求并发、时限与流式事件大小
- `chat.whitelist_enabled`：是否启用聊天白名单
- `admin.username` / `admin.password`：配置后开启后台登录功能，用于提升后台访问安全性；不配置则后台无需登录
- `auth_groups`：凭据池配置
- `providers`：上游模型入口配置
- `database.path`：SQLite 数据库路径，默认 `data/requests.db`
- `logging.path`：日志目录，默认 `logs`
- `logging.level`：日志级别，例如 `INFO`、`DEBUG`
- `logging.llm_request_debug_enabled`：是否把下游/上游请求与响应写入 `logs/llm_request_trace.log`；四个阶段的认证、API Key、Cookie、Token 请求头和响应头，以及当前所有 Auth Group 条目配置的自定义头，均忽略头名大小写并将完整值记录为 `[REDACTED]`。普通头与实际转发报文保留原值，URL 查询参数及正文仍可能包含敏感信息
- Provider 流式响应的上游、下游调试副本各保留前 1 MiB，超出时追加 `[Stream trace truncated]`。此限制仅适用于调试日志，不影响响应转发和独立的 LLM 数据记录
- `oauth.enabled`：是否允许 OAuth 模型参与新请求；管理页面与网络管理始终可用
- `oauth.proxy`：OAuth 登录、Codex 配额查询和 OAuth 上游请求使用的代理地址，留空表示不使用代理
- `oauth.verify_ssl`：OAuth 网络请求是否校验证书，默认 `false`
- `oauth.safe_desensitization_enabled`：是否对 OAuth 上游（Codex）请求启用安全脱敏，默认 `false`；效果与 Provider 的 `safe_desensitization_enabled` 一致

内置服务支持在系统设置中热切换监听地址和端口，离开这组输入区域或按 Enter 自动保存。格式错误显示在对应字段下，无变化不提交。保存成功后弹窗展示新入口，确认后跳转；已有请求继续完成，登录会话保留。绑定失败时继续使用原监听。同端口地址冲突时可使用空闲端口切换。反向代理、容器端口映射和外部 WSGI 宿主的监听由部署方维护。

### 模型请求的并发与超时

内置 gevent 服务在进入 Flask 前为每个模型请求分配一个名额。Chat Completions、Responses、Responses compact、Messages、图片生成和图片编辑共享进程内上限。名额覆盖请求体读取、上游尝试和响应传输，监听地址热切换期间仍共用同一上限。管理页面、管理 API、`GET /v1/models` 和 CORS 预检不占用名额。

在配置文件顶层填写 `proxy_limits`。各字段只接受正整数，省略时使用下表默认值，修改后重启生效。外部 WSGI 宿主自行管理并发和请求时限。

| 字段 | 默认值 | 作用 |
| --- | ---: | --- |
| `max_concurrency` | 128 | 同时处理的模型请求数。达到上限后立即拒绝新请求 |
| `first_response_timeout_seconds` | 300 | 下游开启流式时，从请求解析与鉴权完成、开始上游处理，到准备写出首个非空响应块的最长秒数。上游注释心跳不延长时限 |
| `total_timeout_seconds` | 1800 | 从准入起的总秒数，包含请求体读取、重试、退避、目标切换和流式传输 |
| `max_stream_event_bytes` | 16777216 | 单条上游 SSE 事件或 NDJSON 行的字节上限，默认 16 MiB，分隔符不计入大小 |

Provider 的 `timeout_seconds` 控制连接和单次读取等待。请求级时限跨上游尝试累计，在 gevent 协作等待点生效。客户端断开后代理会结束正在等待的上游调用。请求体读取结束后，客户端单独关闭 TCP 写端也会被识别为断开。并发名额归还和统计提交等收尾操作完成后再交付中断。上游发出 `[DONE]`、`message_stop` 或 `response.completed` 等终止事件后，代理即可结束读取。仅有 `finish_reason` 时仍会读取后续用量。

| 现象 | 处理方式 |
| --- | --- |
| HTTP 503，`proxy_overloaded` | 代理未发起上游调用。客户端应降低并发，按 `Retry-After: 1` 至少等待一秒并分散重试。API Key 和 Auth Group 各自的限额仍单独生效 |
| HTTP 504，`proxy_first_response_timeout` 或 `proxy_total_timeout` | 分别检查首块等待时间和请求总耗时，长时间推理可按需调高相应时限 |
| HTTP 502，`stream_event_too_large` | 检查上游是否缺少事件分隔符，或单条事件是否包含大段图片数据 |
| 已收到部分流式响应 | HTTP 状态已提交。超时或事件超限时通过当前协议报告错误，无法继续写入时关闭连接 |

代理时限、客户端断开和单条事件超限会结束当前请求，保留已获得的用量。此类中断不会切换 OAuth 账号或映射目标，也不会触发账号故障或映射冷却。上游自身返回的错误仍按账号和模型映射的故障切换规则处理。

内置服务使用应用的异步访问日志，WSGI 层关闭逐请求的终端输出。排查拥塞时可在 `logs/app.log` 查找 `Proxy capacity reached` 和 `Event loop stalled`。前者在有拒绝请求的采样周期内汇总并发上限与被拒数量，默认每秒采样一次。后者在事件循环恢复后记录至少一秒的调度延迟、活动模型请求数、连接数和线程池负载。实际日志目录由 `logging.path` 决定。

### `providers[]` 字段说明

- `name`：Provider 名称，必须唯一；下游模型名会以它作为前缀
- `enabled`：是否启用；默认 `true`。设为 `false` 后该 Provider 不参与运行时注册，也不会出现在 `GET /v1/models`
- `api`：上游接口地址，支持 `http://`、`https://`
- `source_format`：上游真实协议格式
- `api_key`：单 Provider 直接使用的凭据
- `auth_group`：绑定一个凭据池；和 `api_key` 二选一，不能同时使用
- `proxy`：上游代理地址
- `timeout_seconds`：上游连接与读取等待超时，默认 `1200`；成功流式响应按读取等待计时
- 内置模型发现和模型测试还使用 `timeout_seconds` 作为单次探测的总时限。留空时，内置模型发现每个候选地址默认 10 秒，模型测试每次尝试默认 1200 秒
- `max_retries`：一次 Provider 上游操作允许的最大尝试次数，包含首次尝试；默认 `3`，设为 `1` 时只尝试一次
- `verify_ssl`：是否校验证书；代码默认值为 `false`，公网 HTTPS 建议显式设为 `true`
- `force_upstream_stream`：是否在下游非流式请求时强制使用上游流式请求；默认 `false`。启用后代理会聚合上游流式事件，再以非流式响应返回下游
- `safe_desensitization_enabled`：是否启用安全脱敏；默认 `false`。启用后，请求体中的常见密码与中英文口令赋值（含 `DB_PASSWORD=` 等环境变量风格）、AK/SK、Token、常见云厂商与 SaaS 密钥前缀、Authorization、Cookie、私钥与 SSH 公钥、连接串内嵌凭据、Webhook URL、CLI 密码参数、邮箱、手机号、身份证号、银行卡号和 IP 地址会在上游请求前替换为请求级占位符，响应返回下游前再恢复；同时不再向上游转发 `Cookie`、`x-api-key` 等凭据类客户端请求头。模型映射编辑页与系统设置的 OAuth 区域提供同粒度开关：映射级开关开启时，即使目标 Provider 或 OAuth 未开启脱敏，该映射的请求也会脱敏。覆盖范围、已知漏报与误伤场景见「功能介绍 - 7. 安全脱敏」
- `model_list`：当前 Provider 可路由的模型列表
- `hidden_model_list`：不出现在下游 `GET /v1/models` 的模型列表；模型路由、测试和权限配置保持可用
- `hook`：相对 `hooks/` 目录的 Hook 文件路径，文件中需要导出名为 `Hook` 的类

旧配置中如果残留 `transport` 字段，启动加载配置时会自动删除并写回配置文件；上游传输固定由内部 HTTP executor 处理。

Provider 的可重试 HTTP 状态包括 `408`、`409`、`425`、`429`、`500`、`502`、`503` 和 `504`。重试使用协作退避，基准等待从 0.5 秒开始逐次翻倍，附加最多 25% 的随机抖动，单次退避最多 30 秒；模型测试使用相同的退避规则。单凭据请求的有效 `Retry-After` 不超过 30 秒时，等待至少该时长；超过 30 秒时直接向客户端返回上游错误和等待提示。Auth Group 先结算当前凭据的冷却，再退避选择下一条可用凭据。

Provider 与 Codex / Claude OAuth 的 `HTTP >= 400` 响应体最多读取 1 MiB，读取总时限为 5 秒；Provider 的 `timeout_seconds` 小于 5 秒时采用较小值。达到大小或时间边界时返回结构化错误摘要，保留上游 HTTP 状态码与 `Retry-After`。成功响应的正文和流式转发使用原有协议行为。

支持的协议格式：

- `openai_chat`
- `openai_responses`
- `claude_chat`

如何理解 `source_format`：

- `source_format` 描述上游实际上接受什么协议
- 一般按上游真实接口来选，例如 `/v1/chat/completions` 对应 `openai_chat`
- `/v1/responses` 对应 `openai_responses`
- `/v1/messages` 对应 `claude_chat`
- `claude_chat` 上游如果请求体里已经带有 Claude Code billing header / `cch`，代理会在转发前重签已有 `cch`，但不会主动生成 billing header

### `auth_groups[]` 字段说明

- `name`：认证组名称，必须唯一
- `strategy`：当前支持 `least_inflight`
- `cooldown_seconds_on_429`：组级默认冷却时间
- `entries[]`：凭据条目列表，至少包含一个条目

`entries[]` 支持：

- `id`：条目标识
- `enabled`：是否启用
- `headers`：发往上游时注入的 Header 集合，例如 `Authorization`
- `max_concurrency`：单条目最大并发
- `cooldown_seconds_on_429`：条目级 429 冷却时间
- `request_quota_per_minute` / `request_quota_per_day`：请求数配额
- Token 用量用于统计；旧配置的 `token_quota_per_minute` / `token_quota_per_day` 字段兼容读取且忽略，规范化保存与导出只包含受支持的限制字段

运行时行为：

- 遇到 `429` 时，会优先参考 `Retry-After`，只让当前条目进入冷却
- 在途请求较晚返回成功或较短的冷却时间时，当前有效的 429 冷却保持到期时间；全部可用凭据处于冷却时返回 `429` 和最早恢复时间的 `Retry-After`
- 选中凭据时预留分钟及每日请求配额，真正派发后计入持久化用量；Hook 阶段提前结束会释放预留。内部重试的每次实际派发分别计数
- 请求次数和 Token 用量分别更新。每次更新时，同一条目的分钟与每日用量在一个事务内提交
- 遇到 `401` 时，当前条目会被标记为不可用，直到后台手动恢复
- 后台支持清除冷却、启用、禁用、恢复、重置分钟用量、重置运行时状态

## 常见配置示例

### 1. 标准 OpenAI Chat 上游

```yaml
providers:
  - name: openai-chat
    api: https://api.openai.com/v1/chat/completions
    source_format: openai_chat
    api_key: ${OPENAI_API_KEY}
    verify_ssl: true
    model_list:
      - gpt-4.1
      - gpt-4.1-mini
```

### 2. 上游是 Responses，下游暴露 Chat Completions

```yaml
providers:
  - name: responses-upstream
    api: https://api.openai.com/v1/responses
    source_format: openai_responses
    api_key: ${OPENAI_API_KEY}
    verify_ssl: true
    model_list:
      - gpt-4.1
```

### 3. 同一个上游同时服务不同下游客户端

```yaml
providers:
  - name: openai-shared
    api: https://api.openai.com/v1/chat/completions
    source_format: openai_chat
    api_key: ${OPENAI_API_KEY}
    verify_ssl: true
    model_list:
      - gpt-4.1
```

这个 Provider 保存后，客户端可以分别走：

- `POST /v1/chat/completions`
- `POST /v1/responses`
- `POST /v1/messages`

### 4. 使用 Auth Group 管理多个 Key

```yaml
auth_groups:
  - name: openai-shared
    strategy: least_inflight
    cooldown_seconds_on_429: 60
    entries:
      - id: key-a
        headers:
          Authorization: Bearer sk-key-a
        max_concurrency: 3
        request_quota_per_minute: 60
      - id: key-b
        headers:
          Authorization: Bearer sk-key-b
        max_concurrency: 2

providers:
  - name: openai-chat
    api: https://api.openai.com/v1/chat/completions
    source_format: openai_chat
    auth_group: openai-shared
    verify_ssl: true
    model_list:
      - gpt-4.1
```

### 5. 使用 Hook 做协议补充

```yaml
providers:
  - name: custom-gateway
    api: https://example.com/v1/chat/completions
    source_format: openai_chat
    model_list:
      - my-model
    hook: example_hook.py
```

完整样例见：

- [config.sample.yaml](../config.sample.yaml)
- [hooks/example_hook.py](../hooks/example_hook.py)

## OAuth 代理（Codex）

在 `/oauth` 页面管理 Codex 登录、认证文件和模型目录。代理从启用的账号中选择上游凭据，分别向 Codex Responses 和 Images 接口发送对话与图片请求。下游客户端的登录状态独立于代理账号。使用代理 API Key 时，Codex 客户端能否注册原生工具取决于本地认证方式、账号和模型能力。

### 1. 开启 OAuth 代理

在 `/oauth` 页面开启 OAuth，或直接写入配置。

```yaml
oauth:
  enabled: true
  proxy_mode: direct
  proxy: ""
  verify_ssl: false
  safe_desensitization_enabled: false
```

`proxy_mode` 支持 `direct`、`system`、`custom`；只有 `custom` 会读取 `proxy`，但 `custom` 下 `proxy` 为空时会按直连执行。这里的 `proxy` 是服务端访问 OAuth token、配额查询和 OAuth 上游模型接口时使用的出站代理，不是下游客户端访问本服务的入口代理。认证文件未提供 `proxy_url` 时，`proxy_mode` 和 `proxy` 决定 Codex 配额查询的网络出口；`verify_ssl` 继续控制 HTTPS 证书校验。自定义代理 URL 中的账号密码会由系统规范化转义。旧配置缺少 `proxy_mode` 时，启动加载会按是否存在 `proxy` 自动回写为 `custom` 或 `direct`。`safe_desensitization_enabled` 开启后，经 OAuth 上游发出的请求体会先替换为请求级占位符，响应返回前恢复；也可以在 `/oauth` 的「网络管理」中切换。脱敏边界与已知漏报、误伤场景见「功能介绍 - 7. 安全脱敏」。

#### 原生生图与独立图片接口

Codex 声明 `image_gen.imagegen` 或 Code Mode 的 `image_gen__imagegen` 时，代理保留客户端工具、Lite 标记和独立图片请求。客户端选择生成或编辑，并负责保存文件、向模型提供路径。官方 Codex 0.177.3 的独立图片工具使用 `gpt-image-2` 发起图片请求，默认在客户端 `$CODEX_HOME/generated_images/` 下按线程保存。

| 请求 | 输入内容 | Codex 上游 |
| --- | --- | --- |
| `POST /v1/images/generations` | `prompt` 和图片参数 | `/backend-api/codex/images/generations` |
| `POST /v1/images/edits` | `prompt`、1 至 5 张指定的参考图和图片参数 | `/backend-api/codex/images/edits` |

- 独立图片请求使用非 Free 账号和图片模型目录，允许文本模型目录为空。使用客户端指定的图片模型或图片映射 ID，省略 `model` 时采用后台默认图片模型。内置默认值为 `gpt-image-2`。上游可把多个请求型号映射到 `gpt-image-2-codex`，响应和统计保留上游返回的模型名。
- 两个接口均支持 JSON 和 multipart 表单。编辑请求通过 `images` 或 `image` 传入 `image_url`、`file_id` 对象或图片 URL，支持上传同名文件和 `image[]`、`images[]`。只传入明确指定的图片，不附带会话历史。默认 `size=auto`、`quality=auto`、`background=opaque`。
- 默认返回 `data[].b64_json`，可用 `response_format=url` 获取内联 Data URL。上游返回完整 JSON。下游指定 `stream=true` 时，每张结果对应一个 `image_generation.completed` 或 `image_edit.completed` 事件，仅发送完成图。
- `X-Codex-Active-Limit` 为 `image_gen` 或 `imagegen_premium` 的图片额度错误只影响本次图片调用，账号仍可处理文本请求。上游回报的图片请求 ID 通过 `X-Codex-Imagegen-Request-Id` 返回。

以下示例使用已登记的图片模型。启用 API Key 验证时，请同时提供代理 API Key。

```json
{
  "model": "gpt-image-2",
  "prompt": "白色背景上的青色叶片图标",
  "size": "auto",
  "quality": "auto"
}
```

#### 对话中的生图工具

- Codex OAuth 的 Lite 请求保留 Lite 标记、`additional_tools` 和 `reasoning.context`，使用客户端声明的工具。客户端未注册原生生图工具时，可直接调用上面的 Images 接口。
- 标准 `/v1/responses` 请求缺少客户端生图工具时，代理按默认图片模型补齐 `image_generation`。自动添加的工具使用 `action=generate`，客户端明确指定的动作和型号保持原值。Free 账号、名称以 `spark` 结尾的模型和空图片模型目录跳过自动添加。
- 在「统计 → 请求明细」中，Responses 对话里实际发生的生图调用显示在响应模型下方。型号优先取图片输出项，其次取上游声明的唯一图片工具型号。未报告或无法区分时显示「型号未知」。质量和尺寸取自图片输出项。同一条请求内相同的结果合并计次，主模型筛选、请求数和 Token 统计保持原口径。历史记录缺少这些字段时只显示原响应模型。
- 图片结果由客户端接收和保存。需要编辑指定参考图时，使用 `/v1/images/edits`。

`/v1/responses` 和 `/v1/responses/compact` 支持 `Content-Encoding: zstd` 的单帧 JSON。压缩前后请求体各限 256 MiB，解压窗口上限 128 MiB。Python 3.12 和 3.13 使用依赖 `backports.zstd`，Python 3.14 及以上使用标准库。

#### 指定图片模型

「OAuth → Codex → 模型目录 → 图片模型」中的「设为默认」适用于省略 `model` 的独立图片请求，以及代理自动添加的标准 Responses 图片工具。Codex Lite 对话的生图工具由上游决定，Codex 0.177.3 独立图片工具显式发送 `gpt-image-2`，这两种调用都不会随代理默认值切换。

需要按次选择时，在 Codex 中明确要求它通过本机代理的 `POST /v1/images/generations` 发送 JSON，并指定图片目录中的 `model`，例如 `gpt-image-2.6-flare`。可以这样发给 Codex，地址和文件名按实际需要调整。

> 调用 http://127.0.0.1:8080/v1/images/generations，model 设为 gpt-image-2.6-flare，prompt 为「白底青色树叶图标」。将返回的 data[0].b64_json 解码保存为 leaf.png，报告响应里的 model。若请求失败，请直接报告错误，避免改用其他模型。

代理按请求型号转发，上游实际提供的型号受账号权限和服务端路由影响。独立图片请求单独计入请求明细，响应未提供型号时使用请求型号。

### 2. 生成 OAuth 认证文件

在 `/oauth` 页面点击「添加账号」→「生成授权链接」。浏览器完成 Codex 登录后，复制完整的 `http://127.0.0.1:1455/auth/callback` 回调 URL（含查询参数）并粘贴回页面提交。授权码通过 PKCE 交换，刷新令牌使用 JSON 请求。服务使用以下认证文件与目录。

- `data/oauth/codex/*.json`：Codex 认证文件
- `data/oauth/codex/models.json`：手动维护的 Codex 模型目录
- `data/oauth/codex/.state/auth_files.json`：认证文件启停状态、最近状态、配额快照和错误信息

这些文件包含账号认证信息，请不要提交到版本库，也不要暴露给不可信用户。

### 3. 维护模型目录

Codex OAuth 模型在 `/oauth` 页面维护。初始目录包含 `gpt-6.3-astra`。已有目录可通过添加内置模型补齐缺失的模型 ID，已保存的模型会保留。

至少有一个 Codex 认证文件时，`GET /v1/models` 会返回这些模型。模型示例：

```json
{
  "id": "gpt-6.3-astra",
  "provider_name": "codex",
  "source_format": "openai_responses",
  "target_formats": ["openai_chat", "openai_responses", "claude_chat"]
}
```

调用时直接使用裸模型名：

```bash
curl http://127.0.0.1:8080/v1/responses \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-6.3-astra",
    "input": "用一句话介绍 LLM_Proxy",
    "stream": false
  }'
```

### 4. Codex 运行时行为

- 上游根地址为 `https://chatgpt.com/backend-api/codex`。文本、压缩、图片生成和图片编辑分别使用 `/responses`、`/responses/compact`、`/images/generations` 和 `/images/edits`
- 每次请求都会重新构建候选列表；默认按认证文件修改时间倒序排列，但最近一次真实请求成功的认证文件会被提升到候选首位
- 候选筛选会跳过人工禁用、认证失败、持久化额度禁用中、token 刷新失败或缺少 `access_token` 的文件
- 只要最近成功的认证文件仍通过筛选，后续请求会继续优先使用它；其它文件冷却结束不会抢回顺序
- 配额快照显示 Codex 窗口已耗尽且 `reset_at` 尚未到达时，认证文件不参与数据面候选选择
- 手动配额刷新直接使用认证文件当前的 access token 查询 `wham/usage`，不触发 OAuth token 刷新
- 手动刷新或额度到期自动刷新认证文件时，同时查询 `wham/usage` 和 `wham/rate-limit-reset-credits`；页面加载不请求重置卡
- 认证文件包含 `proxy_url` 时，手动配额刷新优先使用该账号代理；其后使用全局 OAuth 代理设置
- 持有 refresh token 时，已过期的 access token 会在数据面请求前刷新。代理对实际使用的账号检查 JWT 的 `exp`，在到期前 5 分钟内尝试提前刷新。缺少 `exp` 时参考认证文件的到期时间和 8 天刷新周期。提前刷新失败且现有令牌仍有效时可继续使用
- 认证文件进入新的粘滞使用段时先查询一次配额并建立统计基线；同一使用段内的后续请求继续使用当前账号，配额查询失败时模型请求继续执行，确认额度耗尽时选择下一个账号
- 收到共享额度 `429 usage_limit_reached` 时，系统冷却当前认证文件并继续尝试下一个候选。图片专属额度错误保留文本请求能力
- 冷却时间优先使用上游 `Retry-After`，其次使用响应体里的 `resets_in_seconds` / `resets_at`；都没有时默认 60 秒，最少 1 秒
- 额度快照显示窗口耗尽时，认证文件等待全部已耗尽 Codex 窗口到达 `reset_at`；没有 `reset_at` 时保留已有冷却或回退到 60 秒
- 额度禁用截止时间保存在 `data/oauth/codex/.state/auth_files.json`；服务重启后继续生效，到达截止时间后下一次构建候选列表会自动解除
- 所有可调度账号都处于额度禁用时，Codex 代理返回 `429 codex_quota_exhausted` 和最早恢复账号的 `Retry-After`；模型映射目标使用该时间保持冷却
- Codex 账号准备按认证文件分别串行，不同账号可以并行查询配额；等待配额刷新时共享状态锁保持释放。较晚完成的成功请求和早于额度耗尽标记开始的配额查询，保持仍有效的冷却
- Codex 令牌刷新使用 45 秒总截止时间，授权码交换、配额及重置卡控制请求使用 30 秒总截止时间。截止时间包含代理风险确认与重试
- 主动或后台配额刷新确认一个已启用账号的全部 Codex 额度窗口均有剩余额度时，会清掉该认证文件的持久化额度禁用，并立即解除模型映射中由 `codex_quota_exhausted` 产生的目标冷却；5 小时窗口恢复但 7 天窗口仍耗尽时保持禁用
- 请求成功后，如果当前使用的认证文件已有配额快照，且 Codex 窗口 `reset_at` 已经过期，会最佳努力刷新这个文件的前端配额快照；刷新失败不会影响本次模型响应
- 遇到代理风险确认页时，会自动确认一次并重试原请求；自动确认失败或重试后仍被拦截时，向下游返回 `proxy_warning_required` 和确认 URL
- Codex 上游当前按流式响应处理；下游仍可以请求非流式响应，代理会聚合后返回
- Codex 流式响应以首个非空目标协议编码字节为提交边界；提交前的 transport 失败会尝试下一个可用认证文件
- Codex 流提交后的 transport 失败会记录当前认证文件失败，按下游协议发送错误事件并结束当前流
- Codex 流只有收到 `response.completed` 或 `response.done` 才记录成功；缺少该终止事件的 EOF 按未完成流处理
- Codex 流被客户端取消时会关闭上游响应，不触发成功完成统计，也不更新认证文件成功或失败状态
- `/oauth` 页面支持逐个启用或禁用认证文件；禁用文件以灰态显示，可通过顶部“禁用”筛选快速定位，并且不参与后续请求调度
- 禁用状态作用于后续请求的候选选择，已经发往上游的请求继续完成
- `/oauth` 页面支持查看配额、筛选认证文件，以及批量启用、批量禁用、批量刷新额度和批量删除认证文件
- `/oauth` 页面手动刷新额度时同步获取当前有效的重置卡明细；下拉框在同一行显示上游名称和过期时间
- “使用”向 `wham/rate-limit-reset-credits/consume` 提交所选 `credit_id`；上游确认消费后刷新额度和重置卡列表
- 最近一次成功获取的重置卡列表保存在 `data/oauth/codex/.state/auth_files.json`；页面刷新读取该快照，下一次额度刷新才覆盖卡片信息
- 认证文件进入认证失败状态后，重置卡仍可保留在快照中供查看，但选择和消费操作会被禁用；重新认证成功后恢复使用

Codex 额度刷新包含后台每小时整轮查询、额度窗口到期查询、活跃账号成功请求后的限频查询，以及页面手动查询。页面每分钟读取认证文件快照，对到期窗口查询额度和重置卡。认证文件列表、额度和重置卡读取请求的前端超时为 60 秒；筛选按钮原位更新状态与数量；远期重置卡过期时间使用有上限的分段定时器。完整频率、触发条件、账号范围和请求边界见 [4+1 架构](architecture-4plus1.md)。

模型映射的故障回退跳过仍处于 429 冷却的目标；全部运行目标都处于 429 冷却时，返回 `429` 和最早恢复目标的 `Retry-After`。较晚完成的成功请求保持该冷却。其他故障的回退策略见 [4+1 架构](architecture-4plus1.md)。

OAuth 认证文件、状态与模型目录的磁盘访问在原生线程池执行。状态文件的完整读改写串行执行，JSON 使用同目录原子替换，读取方获得完整快照。

Codex 和 Claude 按认证文件串行刷新令牌。同一账号的等待请求在获得锁后读取最新凭据，不同账号可以独立刷新。应用正常关闭时停止 Codex 定期配额刷新和已安排的延迟用量刷新。

## 功能介绍

### 1. 代理与协议转换

- 按请求里的 `model` 自动选择对应 Provider
- 支持流式和非流式响应
- Provider 支持开启上游强制流式：下游非流式请求会由代理聚合上游流式事件后返回完整响应，下游流式请求保持流式输出
- 自动识别 SSE、NDJSON 等 HTTP 上游返回形态
- 流式响应以首个非空、已经完成目标协议编码的下游字节为提交边界
- 普通 Provider 提交前的 transport 异常会在 `max_retries` 定义的最大尝试次数范围内重新执行上游请求；尝试次数耗尽后返回结构化 `502` 错误响应
- Codex OAuth 提交前的 transport 异常会记录当前认证文件失败并尝试下一个候选认证文件
- 提交后的 transport 异常会按当前下游协议发送错误事件并结束流，当前请求不执行透明重试
- OpenAI Chat 使用 error JSON data block 和 `[DONE]`，OpenAI Responses 使用 `response.failed`，Claude Messages 使用 `event: error`
- 目标协议终止事件已经发出时，后续 HTTP framing 异常保持当前流的逻辑完成状态
- 客户端取消会关闭上游响应，不触发成功完成统计
- 内置 translator 会在 OpenAI Chat `reasoning_effort`、OpenAI Responses `reasoning.effort` 和 Claude `thinking` 之间转换思考意图；无法精确映射的档位会使用 `xhigh`
- OpenAI Chat 上游响应里的 `reasoning_content` 和 `reasoning_details` 会按下游协议转换为 Claude thinking 或 OpenAI Responses reasoning 输出
- Chat、Responses 与 Claude 跨协议请求中的工具图片、PDF 和文本文件使用目标协议内容块；发往 Chat 的工具媒体补传到 user 消息，保留工具调用关联。来源支持范围见 [4+1 架构](architecture-4plus1.md)
- `GET /v1/models` 会返回当前已启用 Provider 中允许公开的模型和 Codex OAuth 模型列表，以及 `provider_name`、`source_format` 等元信息

### 2. Provider 与 Auth Group 管理

- Provider 增删改查
- 支持行内启用 / 禁用，以及批量启用 / 禁用 / 删除
- 支持复制单个 Provider；复制项会插入到源 Provider 下方
- 支持按选中 Provider 导出 JSON；导出包包含 Provider、引用到的 Auth Group、Auth Entry 运行态和用量桶表项
- 支持导入 Provider JSON；同名 Provider 和 Auth Group 会追加数字后缀，Provider 的 `auth_group` 引用会同步使用导入后的 Auth Group 名称
- Provider JSON 导入会按 Auth Group 重命名结果同步写入 Auth Entry 运行态和用量桶表项；相同主键使用导入值更新
- 拉取上游模型列表并辅助填充 `model_list`
- 重载期间使用当前 Provider 路由表。全部 Provider 构建成功后同时发布新路由和模型目录，构建失败时保留当前路由表
- Provider 表单使用表格方式维护 `model_list`，支持底部 `+` 行新增模型，并通过行内和表头眼睛按钮控制模型在下游 `GET /v1/models` 中的可见性
- Provider 表单支持单个或多个模型测试可用性、首字延迟与 TPS
- Auth Group 增删改查
- YAML 批量导入 Auth Entries
- 查看 Auth Group 运行时状态
- 对单个条目执行清冷却、禁用、启用、恢复、重置等运维动作

补充说明：

- “拉取模型” 属于控制平面预览请求；当 Provider 绑定 `auth_group` 时，必须显式选择一个 `Auth Entry` 发起请求
- “拉取模型” 会使用当前 Provider 表单快照中的 Hook；Hook 返回模型列表时使用该结果，Hook 返回 `None` 时继续使用内置模型端点探测
- 内置模型发现按候选地址独立计时。一个地址超时后继续尝试下一个地址，全部失败时返回各次探测的错误
- “测试模型” 也属于控制平面请求，要求显式选择一个 `Auth Entry`
- 模型测试不会进入正式运行态调度，不会写入 Auth Group 的冷却、并发和配额状态

### 3. Provider 模型测试

Provider 编辑页的模型测试基于当前表单快照执行，不要求先保存 Provider，适合在接入新上游时先做联通性和基础性能确认。

- 支持单个模型测试，也支持多选模型批量测试
- 返回模型是否可用、首字延迟和 TPS
- 兼容 `legacy api_key` 和 `auth_group + auth_entry_id`
- 会复用当前 Provider 的 `source_format`、`proxy`、`timeout_seconds`、`verify_ssl` 和 Hook 配置
- 如果上游支持 usage 返回，测试链路会主动请求 usage，用于计算 TPS
- 每次尝试从发起上游请求开始计时，包含连接与接收响应。持续心跳不延长总时限。收到协议终止事件即可结束读取，超时后按 `max_retries` 和退避规则处理
- 批量测试按选中时的顺序逐条请求，仅锁定正在请求的行。等待中的行可以编辑或移除
- 每个模型一拿到结果就会立即回填到表格，不需要等待整批结束
- Provider 和模型映射的测试表格在「失败」旁显示一行原因。模型不存在、限流、读取超时等常见错误显示中文摘要，其他错误显示原文首行，超出列宽的部分用省略号表示
- 悬停或点按「失败」、问号或摘要，或用 Tab 键聚焦，可查看完整报错和已返回的响应模型。缺少详细错误时，行内显示「未返回错误详情」，浮窗提示检查地址、认证与代理
- 基准请求使用 `stream=true`、`max_tokens=192`，省略 `temperature` 和 `top_p`；GLM Claude 测试使用低档思考预算并保留正文额度
- 首字延迟从发起上游请求到首个非空正文或推理增量到达；非流式响应不计算首字延迟
- TPS = 输出 Token ÷ 本次成功上游尝试总秒数，包含首字等待、思考和末尾用量等待；输出用量缺失、输出为零或测试失败时为空
- OpenAI Chat 明确指出 `max_tokens` 不兼容时，测试可在总尝试次数内切换为 `max_completion_tokens` 一次

![模型测试结果中的性能数据和单行失败原因，使用合成演示数据](images/provider-model-test.png)

当前行为边界：

- 模型测试只走 request side Hook：`header_hook`、`request_guard`
- 不会调用 `response_guard`
- 如果使用 `auth_group`，测试固定走显式选择的 `Auth Entry`
- 即使测试成功，也不会修改正式代理链路里的 Provider 运行态或 Auth Group 运行态
- 批量测试属于当前页面会话内行为；如果刷新页面或离开当前页面，尚未开始的后续测试不会继续执行

### 4. 后台与访问控制

- 登录页：`/login`
- Provider / Auth Group 管理：`/`、`/providers`
- 统计与日志面板：`/statistics`
- 用户管理：`/users`
- OAuth 管理：`/oauth`
- 系统设置：`/settings`
- 白名单按 IP 控制
- 服务按最近使用顺序缓存最多 4096 个 IP 的用户查询结果，包含未登记地址。修改用户时对应缓存失效，其他 IP 的查询可独立进行
- 当 `chat.whitelist_enabled=true` 时，只有已登记且启用白名单权限的用户 IP 才能访问代理接口
- 已登记 IP 始终按用户模型权限限制请求与模型目录；当 `chat.whitelist_enabled=false` 时，未登记 IP 不受用户模型权限限制，已登记用户的白名单访问状态不参与准入
- API Key 校验启用时，请求还需满足该 Key 的模型权限；已登记用户的有效模型范围为用户权限与 Key 权限的交集
- 用户管理支持用户迁移 JSON 导出、JSON 导入和批量删除；导出包包含用户表配置
- 用户迁移 JSON 导入按 IP 写入用户；IP 已存在时更新用户配置，IP 不存在时创建用户

### 5. 日志与统计

- 应用日志写入 `logs/app.log`
- 访问日志写入 `logs/access.log`
- 请求明细和每日聚合统计写入 SQLite。客户端收到流式终止事件后关闭连接，代理继续结算账号与映射。成功请求的响应模型取自完成回调或最后一次成功调用明确返回的型号，缺失时显示「未知」。
- SQLite 使用 WAL，仓储查询与完整事务在 gevent 原生线程池执行；调用协程等待提交结果期间，服务线程继续处理其他请求
- 文件日志、日志轮转和控制台输出由独立原生线程消费有界队列；队列最多保存 10000 条及约 16 MiB 消息与记录字典，达到上限时丢弃新运行日志并记录丢弃数量
- 正常退出和日志设置重载会排空日志队列；数据库请求明细与统计按事务同步确认，独立于运行日志队列
- 流式 transport 失败和客户端取消不触发成功完成统计
- 后台支持按日期、用户名、IP、请求模型、映射模型和响应模型筛选统计与日志；模型支持多选，筛选同时应用于概览、用量、请求明细和导出
- 概览的使用趋势折线图默认展示 Token 用量，支持切换请求数、上游成功率和缓存命中率。可选时间粒度随日期范围显示：单日可选 5 分钟、小时、天，2 至 7 天可选小时、天，超过 7 天仅显示天。日期范围变化后默认选择当前范围最细的粒度，修改其他筛选保留手动选择。分钟、小时趋势按保留的请求明细统计，缺少历史明细时会提示，可切换“天”查看完整历史用量
- 来源 × 模型、请求模型用量、请求明细及 Excel 分别展示请求模型、映射模型和响应模型；没有映射目标时显示 `-`，响应模型缺失时显示未知。请求明细的用户名和 IP 独立成列，没有对应用户名时显示 `-`
- 在「统计 → 请求明细」的结果列，悬停或聚焦「失败」标签及问号可查看 HTTP 状态码、错误类型和失败原因。缺少详细错误的历史记录仅展示已采集的信息。统计迁移 JSON 包含失败摘要，分享前请检查其中的敏感信息
- 用量列表与用量 Excel 保留请求数大于 0 或已记录 Token 大于 0 的分组，包含失败请求；请求数和全部 Token 为 0 的分组不单列，其上游调用仍计入合计。悬停或聚焦合计上游成功率可查看完整计数，Excel 末尾提供合计行。请求明细与 JSON 迁移导出保留完整记录
- 映射请求发生上游调用后，失败和中止记录也保留最后实际调用的映射目标；响应模型缺失时继续显示未知
- 响应模型筛选框右侧的“刷新”按钮更新当前视图数据，保留已应用的筛选、排序和分页；窄屏下按钮与该筛选框保持同组
- 用量与请求明细的 Token 表头使用“输入Tok”“输出Tok”“缓存Tok”和“总Tok”；缓存Tok 表示缓存读取 Token，已包含在输入Tok 中
- 全部用量表格与请求明细使用自适应列宽，表头、数据行与合计行保持对齐并至少铺满容器。列标题完整单行显示，最小列宽包含标题、说明和排序图标；数值列按完整数值、单位及合计保留可读下限，用户名列默认 72px，长用户名完整换行。IP 列按当前已加载数据中的最长地址与表头测量宽度，IPv4 与 IPv6 均完整单行显示；请求模型、映射模型和响应模型三列分别按本列内容计算，短列收窄，长列按需分配空间，达到内容所需宽度时停止自动扩张，空间不足时长模型名完整换行。剩余空间由未手动调整的数值列分配。刷新、筛选和翻页后重新计算；窄屏支持表格内部横向滚动。请求明细的时间保留完整年月日和时分秒，单行显示，默认宽度为 144px。拖动表头右边界可保存手动列宽，双击边界恢复自动宽度，示例见 [统计口径](statistics-design.md)
- 统计面板支持按当前筛选条件导出和导入统计迁移 JSON
- 统计迁移 JSON 的 `request_logs` 明细和 `daily_request_stats` 日聚合来自同一数据库快照。导入时两张表在同一事务内写入，任一行校验或写入失败时整包回滚
- 请求明细导入按 IP、请求模型、响应模型、Token 数、开始时间和结束时间识别重复行；重复行跳过，新行插入
- 日聚合统计按日期、IP、请求模型、映射目标模型和响应模型写入。相同维度累加请求数和 Token 数，不存在的维度插入新行

### 6. Hook 扩展

Hook 文件需要导出一个名为 `Hook` 的类。通常继承 `BaseHook`，也可以直接实现同名方法：

```python
from src.hooks import BaseHook, HookContext
```

可选扩展点有 4 个：

- `header_hook(ctx, headers) -> headers`
- `request_guard(ctx, body) -> body`
- `response_guard(ctx, body) -> body`
- `fetch_models(ctx, payload) -> models | payload | None`

职责边界先说明白：

- 标准协议转换由 `source_format` 和对应接口协议的 translator 完成
- Hook 不是协议转换层，不负责定义 `openai_chat`、`openai_responses`、`claude_chat` 之间的标准映射
- Hook 负责的是请求进入上游前后的定制化处理，例如补 Header、做请求护栏、调整局部字段、清洗成功响应

触发顺序如下：

1. `header_hook`
   - 每次请求尝试都会调用一次，包括重试
   - 调用时默认 `content-type: application/json` 已经写入
   - 如果 Provider 绑定了 `auth_group` 或 `api_key`，对应认证头也已经注入
   - 适合补充或覆盖 Header、Cookie、Token 等信息

2. `request_guard`
   - 在协议转换之后、发送上游之前调用
   - 拿到的是翻译给上游后的请求体，`body["model"]` 为真实上游模型 ID
   - 适合改写上游请求字段、补充 Provider 私有参数、调整 `stream`，或者做请求校验与护栏
   - 返回 `None` 时，代理会保留当前上游请求体

3. `response_guard`
   - 在协议转换之后调用
   - 处理的是“已经翻译成下游协议的数据”，不是原始上游响应
   - 非流式响应下，拿到的是完整的下游响应 payload
   - 流式响应下，会对每个下游 chunk 的 payload 调用一次；终止 chunk 不经过这个 Hook
   - 返回 `None` 时，代理会保留原内容

4. `fetch_models`
   - 在 Provider 编辑页点击“拉取模型”时调用
   - `payload` 包含 `api`、`api_key`、`headers`、`request_headers`、`candidate_urls`、`provider_name`、`source_format`、`auth_group`、`auth_entry_id`、`proxy_mode`、`proxy`、`timeout_seconds` 和 `verify_ssl`
   - 返回模型名列表，或返回包含 `data` / `models` 列表的 OpenAI 风格 payload
   - 返回 `None` 时，系统继续使用内置 `/v1/models` / `/models` 端点探测

当前行为边界：

- `response_guard` 可以改写成功响应，但不会处理上游 `HTTP >= 400` 的错误响应；这类错误会按当前代理逻辑直接返回
- 已经提交的流式响应中，`response_guard` 异常会按当前下游协议发送错误事件并结束流
- 如果 `request_guard` 改写了 `body.stream`，后续请求与响应流程会按新的流式设置继续执行
- Provider 编辑页里的模型拉取使用 `fetch_models`，不会调用 `header_hook`、`request_guard` 或 `response_guard`
- Provider 编辑页里的模型测试只会复用 `header_hook` 和 `request_guard`，不会调用 `response_guard`
- Hook 按配置路径懒加载，不扫描 `hooks/` 目录；每次调用 Hook 扩展点前都会检查对应 Hook 文件签名
- Hook 文件新增、删除或内容变化后，下一次使用该 Hook 路径时会按当前文件重新加载
- Hook 缓存弱引用实际 Hook 实例；没有 Provider 或控制平面临时对象引用时，实例可由运行时回收

适合用于：

- 注入额外 Header / Cookie / Token
- 在请求转发前做字段补充、删改和请求护栏
- 对成功响应做字段清洗、补全或内容改写
- 通过 `HookAbortError` 主动中止当前请求

内置 Claude / Responses 转 OpenAI Chat 上游兼容 Hook 使用 `claude_responses_to_chat` 文件名前缀：

- `claude_responses_to_chat_compat.py`：汇总 Hook，按真实上游模型名和请求体 `model` 自动匹配 MiniMax、DeepSeek、GLM / Z.AI、Qwen / DashScope
- `claude_responses_to_chat_minimax_compat.py`：MiniMax 专用 Hook
- `claude_responses_to_chat_deepseek_compat.py`：DeepSeek 专用 Hook
- `claude_responses_to_chat_glm_compat.py`：GLM / Z.AI 专用 Hook
- `claude_responses_to_chat_qwen_compat.py`：Qwen / DashScope 专用 Hook

这些 Hook 面向 OpenAI Chat 风格上游。角色兼容处理覆盖所有下游格式，把 `developer` 消息映射为语义最接近且厂商普遍支持的 `system` 消息。只有 Claude / Responses 下游跨协议进入 OpenAI Chat 上游时，才会把 `reasoning_effort`、Responses 风格 `reasoning.effort`、Claude 风格 `thinking` 和 `enable_thinking` 规整成对应厂商参数；OpenAI Chat 下游的 reasoning 参数保持原样。

- MiniMax：`reasoning_split=true`；MiniMax-M3 使用 `thinking.type`
- DeepSeek V4：`thinking.type`，开启思考时使用 `reasoning_effort=high|max`
- DeepSeek 的 Responses → Chat 请求会把不受上游支持的 `custom` 工具、强制工具选择和历史 custom 调用降级为 `function`；响应转换按原始 Responses 工具定义恢复 custom tool call
- GLM / Z.AI：`thinking.type`，开启思考时使用 `reasoning_effort=high|max`，历史 assistant 消息含 `reasoning_content` 时设置 `clear_thinking=false`
- Qwen / DashScope：`enable_thinking`、`thinking_budget`，历史 assistant 消息含 `reasoning_content` 时设置 `preserve_thinking=true`

内置 OpenAI Responses 上游兼容 Hook 使用 `responses_upstream` 文件名前缀：

- `responses_upstream_compat.py` 面向 `source_format=openai_responses` 的 Provider
- `input[].role=developer` 映射为 `system`；跨协议请求的其他输入项保持不变
- `text` 对象缺少 `format.type` 或该值为空时补为 `text`，显式的 `text`、`json_object`、`json_schema` 保持不变
- 角色映射覆盖 Chat、Responses、Claude 三种下游格式
- Chat 下游的 `system` / `developer` 已由标准 translator 合并到 Responses 顶层 `instructions`，不会以 `developer` 角色发送给上游
- Responses 直传和 Claude 转 Responses 产生的 `developer` 消息会执行角色映射
- Responses → Responses 请求还会把 `namespace`、`custom` 和 `additional_tools` 降级为旧上游支持的 `function` 工具；`mcp`、`knowledge_search` 保持不变，其他不支持的工具会移除
- Responses → Responses 响应会恢复 namespace、custom tool call 和对应的流式终止事件

不接受 `developer` 角色的 Responses 上游按 Provider 显式启用这个 Hook：

```yaml
providers:
  - name: responses-compat
    api: https://example.com/v1/responses
    source_format: openai_responses
    model_list:
      - upstream-model
    hook: responses_upstream_compat.py
```

未配置该 Hook 的 Responses Provider 继续接收标准 translator 生成的请求，不会执行旧工具方言降级。

`HookContext` 会提供这些上下文信息：

- `retry`：当前是第几次尝试，从 `0` 开始
- `provider_name`
- `request_model`：下游请求里的模型名，通常是 `provider/model`
- `upstream_model`：真正发往上游的模型名
- `provider_source_format`
- `transport`：当前固定为 `http`
- `stream`
- `auth_group_name`
- `auth_entry_id`
- `last_status_code`
- `last_error_type`

其中：

- 首次尝试时，`last_status_code` 和 `last_error_type` 都是 `None`
- 如果上一轮重试失败是 HTTP 状态码导致的，例如 `429`，下一轮会看到 `last_status_code`
- 如果上一轮失败是本地传输错误，例如超时或连接错误，下一轮会看到 `last_error_type`
- 流式响应提交后不产生新的 Provider 尝试，该阶段的失败不会进入下一轮 `HookContext`

### 7. 安全脱敏

内置服务对 Provider、Codex OAuth 和 Claude OAuth 共用一个请求体脱敏扫描名额。请求在协程中等待扫描，扫描由原生线程执行。不同请求的占位符映射各自独立，扫描完成后即可并发调用上游。

开启后，代理会在请求发往上游前把请求体中的敏感内容替换为请求级占位符（形如 `__LLM_PROXY_REDACTED_SECRET_0001_<随机串>__`），上游响应回到下游前再按占位符逐字精确恢复；上游全程只看到占位符。三个开关任一生效即对该请求启用：

- Provider 级：`providers[].safe_desensitization_enabled`
- OAuth 级：`oauth.safe_desensitization_enabled`，覆盖 Codex 路径（含图片生成 prompt）
- 模型映射级：映射编辑页的脱敏开关，即使目标 Provider 或 OAuth 未开启，该映射的请求也会强制脱敏。请求切换到其他目标时，已启用的映射级脱敏持续到本次请求结束

Provider 路径开启后，同时不再向上游转发凭据类客户端请求头（`cookie`、`set-cookie`、`api-key`、`x-api-key`、`x-goog-api-key`、`x-auth-token`、`x-session-token`、`x-csrf-token`、`x-amz-security-token`）。

这是规则型假名化（正则与字段名启发式），不是完整匿名化。以下边界按当前实现说明，开启前建议对照评估。

**会失效的场景（漏报，敏感内容仍会到达上游）：**

- 有意跳过的内容：`data:` URI 内嵌文件不脱敏——视觉模型请求里的截图、图片会原样送达上游，图片内部的敏感信息（如截图里的密码）不在保护范围内；超过 4096 字符且 98% 为 base64 字符集的大段编码内容同样跳过；任意层级中键名为 `model` 的字符串值不脱敏（保护模型路由）。
- 纯字母口令：为避免把 "Password Policy" 这类英文说明当作凭据，英文关键词后跟纯字母单词时会跳过，`basic` 纯字母凭据同理。中文关键词（如 `密码：abcdefg`）不受此豁免影响，仍会脱敏。
- 裸密钥：既不带已知前缀、也不在敏感字段名下的随机字符串不会被识别。
- 密钥前缀清单有限：当前识别 `sk-`、`sk-ant-`、`AIza`、`AKIA`/`ASIA`、`ghp_`/`github_pat_`、`sk_live_`/`pk_live_`/`rk_live_`（含 `_test_`）、`glpat-`、`hf_`、`npm_`、`xox*`、`SG.`、`ya29.` 和 Telegram Bot Token 等格式；Azure、阿里云（`LTAI`）、腾讯云、DeepSeek、智谱等厂商的密钥前缀不在清单内，只能依赖字段名或赋值样式命中。
- 个人信息识别范围：手机号仅中国大陆 `1[3-9]` 号段（支持 `+86` 与分隔符）；身份证仅 18 位；银行卡需 15-19 位且通过 Luhn 校验；IP 仅合法 IPv4/IPv6 字面量。座机、港澳台与国际号码、15 位旧身份证、域名、中文姓名、住址等均不覆盖。
- 请求头剔除按路径不同：Provider 路径只剔除固定清单，自定义命名的凭据头（如 `x-my-token`）仍会转发；Codex 路径的上游请求头按白名单重建，客户端头基本不透传。
- Hook `request_guard` 拿到的已是脱敏后的上游请求体，Hook 内部重新写入的敏感内容不会二次脱敏。

**会误伤的场景（正常内容被替换）：**

- 数字类：形如 IP 的版本号或坐标（如 `2.5.7.1`）会被当作 IPv4；`1[3-9]` 开头的 11 位订单号会被当作手机号（无运营商校验）；恰好通过 Luhn 校验的 15-19 位数字（部分订单号、时间戳拼接）会被当作银行卡；文档示例 IP（`127.0.0.1`、`192.168.1.1`）一律替换。
- 字段名含关键词：请求体 JSON 中键名包含 `token`、`session`、`password`、`secret`、`cookie`、`credential`、`api_key`、`authorization` 等子串时，其字符串值会被整体替换——`tokenizer`、`prompt_tokens`、`total_tokens`、`session_timeout`、`password_policy` 都会命中，且此时纯字母值也不豁免（"Password Policy" 豁免只作用于文本赋值形式，不作用于 JSON 字段）。`max_tokens`、`max_output_tokens`、`max_completion_tokens`、`num_tokens`、`token_limit` 已在保护白名单。
- 赋值样式：值不是纯字母时，`session: 2h30m`、`token: 1000` 这类说明性赋值会被当作口令；`Bearer` 后跟 16 位以上连续字母数字串（如 `Bearer AbCdEf123456789012`）会被当作令牌（`basic` 纯字母有豁免，`bearer` 没有）；`cookie: ` 等头样式后面的整行文本会被吞掉；示例连接串 `postgres://user:example@localhost/db` 中的 `user:pass@` 整段替换。
- 邮箱一律替换，包括 `user@example.com` 这类示例邮箱和公开联系方式。
- 行为变化：Provider 路径开启后 `Cookie` 不再转发，依赖 Cookie 会话的上游接口可能异常。

误伤的直接影响是上游模型看不到原文：让模型排序版本号、核对订单号、讲解示例 IP 时，模型收到的是占位符，这部分推理会失真。下游响应虽会恢复原文，但模型输出已经基于占位符生成。

**恢复失效的场景（下游看到 `__LLM_PROXY_REDACTED_...` 残串）：**

- 上游模型改写或截断了占位符（丢字符、Markdown 转义 `\_`、HTML 实体等），逐字匹配的恢复会失败。
- 非 UTF-8 的二进制响应体不做恢复。
- 流式响应中断时，跨 chunk 的占位符尾部随缓冲一起丢失。
- 上游 `HTTP >= 400` 的错误响应不做恢复；错误信息回显脱敏后请求时，下游会看到占位符。
- 占位符只在本次请求内有效：把上一次响应里的占位符文本复制进新请求，会原样发往上游且不会被还原。

**使用建议：**

- 面向不完全可信的上游、或需要满足"敏感信息不出内网"的合规要求时开启；对精度敏感的代码与数据处理任务（涉及版本号、订单号、示例 IP、邮箱）先评估误伤面再决定。
- 需要模型真实处理敏感内容本身的任务（例如"核对这个手机号的归属地"）会失败：内容不会到达上游。
- LLM Trace 的 `upstream_request` 阶段记录的是出站脱敏后的请求体；`downstream_request` 阶段记录原始请求体。四个阶段的敏感 HTTP 头均显示为 `[REDACTED]`，包括 Auth Group 自定义认证头。URL 查询参数和正文仍可能包含敏感信息，日志文件需要访问控制。

## 数据与目录

- 配置文件：`config.yaml`
- 配置样例：`config.sample.yaml`
- Hook 目录：`hooks/`
- 管理端扩展目录：`extensions/`
- Codex OAuth 认证目录：`data/oauth/codex/`
- SQLite 默认库：`data/requests.db`
- 日志目录：`logs/`
- 请求调试日志：`logs/llm_request_trace.log`
- 架构文档：[docs/architecture-4plus1.md](architecture-4plus1.md)
- 管理端扩展开发：[docs/extension-development.md](extension-development.md)

## 使用建议

- 公网 HTTPS 上游建议显式设置 `verify_ssl: true`
- 新增 Provider 时，先用后台“拉取模型”确认接口可达，再用模型表格里的“测试”确认目标模型可用性后再保存 `model_list`
- 多 Key 场景优先使用 `auth_group`，不要把轮询和限流逻辑下放到客户端
- OAuth 场景先在 `/settings` 开启 OAuth，再到 `/oauth` 完成登录、添加模型；Codex 可按需刷新配额
- OAuth 认证文件属于敏感文件，只应保存在受控机器本地
- 如果只是简单直连代理，不需要启用 Hook；只有在协议不兼容或鉴权不一致时再增加扩展逻辑

## 合规说明

Hook 和认证扩展能力的设计目标是支持合法授权前提下的协议兼容与私有集成。请仅在拥有访问权限的前提下使用相关能力，并遵守上游服务的产品条款、访问策略和安全要求。
