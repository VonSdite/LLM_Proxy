# 4+1 Architecture

## 1. Context

这个项目是一个协议翻译型 LLM Proxy。

它的目标不是“支持所有厂商的所有接口”，而是用一套干净的首版架构，稳定支持：

- 上游协议族
  - `openai_chat`
  - `openai_responses`
  - `claude_chat`
- 下游协议面
  - `POST /v1/chat/completions`
  - `POST /v1/responses`
  - `POST /v1/responses/compact`，使用 Codex OAuth 模型或含 Codex OAuth 目标的映射
  - `POST /v1/messages`
  - `POST /v1/images/generations`
  - `POST /v1/images/edits`
  - `GET /v1/models`
  - `OPTIONS /v1/*` CORS 预检

这个版本不保留 Gemini / Antigravity。配置加载阶段会清理少量历史废弃字段并回写配置文件；除此之外不再继续扩展旧字段兼容逻辑。

控制平面除了 Provider、Auth Group、用户、统计和系统设置，还可以：

- 提供常驻 OAuth 管理入口，用于生成、查看、启停、导入、导出和归档删除 CLI/OAuth 类本地认证文件
- 提供常驻 API Key 管理入口，用于创建下游访问 key、设置模型权限、设置总 token 上限并查看 key 级用量
- 提供常驻模型映射入口，用于维护独立对外模型 ID，以及跨 Provider / OAuth 模型的最高优先级或粘滞故障切换目标
- 在 `/agents` 提供本机和 SSH 机器上的 Claude、Codex、opencode 配置编辑、逐字段预览、文件编辑和备份恢复
- 通过统一页面注册表提供管理端页面扩展，并通过受信任的本地 Python 扩展挂载 `/api/extensions/<id>/` 动作接口

## 2. Logical View

### 2.0 管理界面装配

`frontend/` 包含 Vue 3、TypeScript 和 Vite 工程。页面依赖领域组件，领域组件通过统一 API 客户端访问控制平面，共享控件通过 Reka UI 与 TanStack Table 提供交互。Pinia 保存界面会话、功能可见性和主题，业务草稿属于领域组件。

`UiController` 提供 `/api/ui/bootstrap`，返回版本、认证状态、当前用户、功能开关和 Agent 页面能力。该响应不包含配置内容或凭据，采用 `no-store`；Agent 能力按已认证会话或本机回环 Host 与连接对端判定，文件 API 继续执行原有完整保护链路。

`render_ui` 从 `static/app/manifest.json` 解析入口资源，从 `static/app/importmap.json` 读取分块导入映射。Vite 的 `build.chunkImportMap` 使分块引用稳定的资源标识，由映射定位当前内容哈希文件。Flask 校验映射目标位于构建目录且文件存在，并在模块预加载与模块脚本前内嵌映射；缺少有效清单或资源时返回 HTTP 503。HTML 使用 `no-store`，两份清单使用 `no-cache`，内容哈希资源使用长期不可变缓存。Vue 生产资源与清单随 Git 交付，由 Flask 同源提供；Node.js 属于开发与构建工具。

`/login`、`/`、`/providers`、`/users`、`/api-keys`、`/model-mappings`、`/oauth`、`/agents`、`/statistics`、`/settings` 和 `/extensions/<id>` 使用同一 Vue 入口。Flask 保留页面认证与 Agent 访问保护；Vue Router 处理站内导航和登录校验，OAuth、API Key 和模型映射管理页始终可进入。API、数据平面与未知路径使用各自 Flask 路由，不进入页面兜底。旧业务模板、页面脚本、Bootstrap 资源不参与生产装配；Ace 由本地 vendor 按需加载。

管理页面通过统一注册表装配。内置页面在 `frontend/src/app/builtin-pages.ts` 声明路径、标题、组件和导航信息；本地扩展包在 `extensions/<id>/frontend/index.ts` 默认导出页面描述。Vite 在构建期发现扩展，Pinia 注册表合并内置与扩展页面，路由和 `AppNavigation` 消费同一份描述。扩展页统一访问 `/extensions/<id>`，由 `ExtensionPageHost` 异步加载组件并处理加载、失败重试和未知页面状态。注册表校验 ID、路径、别名和导航排序，核心路径和扩展路径命名空间互斥。页面与可选 Python 后端共用 `extensions/<id>/` 包边界。

表单草稿与服务器快照分开保存，列表使用稳定业务 ID。`useRequest` 管理替换读取与迟到响应，`useAction` 管理串行操作、错误和操作后刷新，页面与弹窗卸载时取消未完成请求。Agent 预览按当前机器、Agent 和草稿版本关联，原始文件编辑期间暂停表单预览。OAuth 首次读取本地账号快照，每分钟按已到期窗口同步，页面隐藏或操作忙碌时跳过，卸载时移除定时器和监听器。客户端取消不回滚已经完成的服务端事务。

单项开关由 `useToggle` 保存临时目标值和记录锁，已确认数据通过 `useRequest.patch` 写入页面快照；在途读取完成时合并期间已确认的更新，后续新读取接收服务器最新状态。同一模型映射及其目标共享记录锁，不同记录可独立提交。用户与 API Key 的开关调用既有 PUT 接口，携带显式布尔值。OAuth 单项启停期间暂停自动同步，认证组条目操作后读取当前运行快照。系统设置仅展示服务监听、管理登录、客户端 IP、日志与调试和 LLM 数据记录；API Key 与 OAuth 的总开关位于所属页面，OAuth 网络选项位于该页弹窗。监听地址与端口在离开编辑区域或按 Enter 时一起自动保存，组内切换焦点不提交；其他开关、选择与编辑完成的文本自动提交。每组维护已确认值、草稿和串行提交队列，在途修改合并为下一次提交；响应只合并仍与提交值相同的字段，不覆盖后续输入。LLM 数据记录目录只接受绝对路径，并仅在开启记录后显示。上述状态均属于当前页面，卸载时取消未完成请求；控制平面 API、数据平面和部署拓扑保持既有职责。

浏览器非敏感偏好使用 `localStorage.theme` 和 `table-widths:*`。API Key、SSH 密码和文件内容仅处于当前页面或既有服务器隔离会话中。样式、菜单、帮助和对话框来自共享控件，文件编辑器实例随所属弹窗销毁。

`AppShell` 在组件内独立保存宽屏侧栏选择与窄桌面临时选择。901–1280px 默认收起，可在该区间内手动展开；1280px 以上恢复宽屏选择；900px 及以下使用抽屉。`matchMedia` 只在跨越断点时更新响应式状态，监听随外壳卸载清理；侧栏选择不写入本地存储，宽度变化保留业务页面实例及草稿。

```mermaid
flowchart LR
    Vue[Vue 页面与领域组件] --> UI[共享 UI 与主题]
    Vue --> API[类型化 API 客户端]
    Builtin[内置页面描述] --> Registry[Pinia 页面注册表]
    Local["extensions/*/frontend/index.ts"] --> Registry
    Registry --> Router[Vue Router]
    Registry --> Navigation[AppNavigation]
    Router --> Host[ExtensionPageHost]
    Host --> LocalPage[扩展页面组件]
    API --> Bootstrap[UiController /api/ui/bootstrap]
    API --> Control[现有管理控制器与服务]
    API --> ExtensionAPI["/api/extensions/<id>/*"]
    Backend["extensions/*/extension.py"] --> Manager[AdminExtensionManager]
    Manager --> ExtensionAPI
    Vite[Vite 构建] --> Assets[static/app 内容哈希资源]
    Vite --> ImportMap[importmap.json 分块导入映射]
    ImportMap --> Flask
    Assets --> Flask[Flask 同源页面与静态资源]
    DataClient[模型调用客户端] --> Data[现有 /v1/* 数据平面]
```

### 2.1 Core Pipeline

系统按下面的统一链路工作：

```text
downstream request
  -> built-in listener: shared ProxyGate for model POST requests (503 when full)
  -> data-plane CORS preflight / response headers
  -> controller
  -> model mapping / provider / OAuth route lookup
  -> check the resolved model against user and API key permissions
  -> optional model mapping strategy target selection
  -> resolve route model key to upstream model id
  -> strip downstream Authorization from upstream headers
  -> auth header resolve (api_key or auth_group + auth_entry)
  -> optional outbound privacy desensitization
  -> header_hook
  -> translator.translate_request()
  -> request_guard
  -> usage request enrichment / provider protocol signing
  -> executor
  -> decoder
  -> raw upstream usage collector
  -> translator.translate_nonstream_response() or translate_stream_event()
  -> response_guard
  -> optional outbound privacy restore
  -> encoder
  -> prefetch first non-empty encoded downstream bytes (stream only)
  -> downstream response
  -> optional bounded LLM record capture on final downstream bytes
  -> response outcome finalization
  -> cooperative wait for native-thread request-log transaction commit
  -> nonblocking LLM record queue submission when enabled
  -> close response and release listener slot
```

`RequestObservation` 同时维持原有请求统计和可选 LLM 数据记录。统计职责与记录存储分离；`actual_request_model` 与 `upstream_protocol` 只传递给记录采集，不进入既有统计字段。图片生成、图片编辑与 Responses compact 不创建采集上下文。

Provider 开启 `force_upstream_stream=true` 且下游请求未开启流式时，链路在 decoder 之后走聚合分支：

```text
decoder
  -> source protocol native stream accumulator
  -> complete source-to-target response translator
  -> response_guard
  -> optional outbound privacy restore
  -> JSON encoder
  -> downstream response
```

该分支向上游发送 `stream=true`，在代理进程内完成响应聚合，向下游只发送一个非流式 JSON 响应。下游明确发送 `stream=true` 时继续使用标准流式链路。

- 原生聚合器校验协议完整性：OpenAI Chat 要求至少一个 choice，并以 `[DONE]` 或全部 choice 的 `finish_reason` 结束；OpenAI Responses 要求 `response.completed` / `response.done`；Claude 要求 `message_stop`
- 聚合阶段出现流内错误、非 JSON 事件、非法文本或不完整 EOF 时，下游响应尚未提交；系统按错误 `type` / `code` 推断本次尝试状态，结算当前 Auth Entry 后进入下一次 Provider 尝试
- 聚合错误耗尽最大尝试次数时，系统按目标协议生成非流式结构化 `502` 响应；认证项仍按推断出的 `401`、`403`、`429` 或 `502` 状态结算

流式响应以首个非空、已经完成目标协议编码的下游字节为提交边界：

- 普通 Provider 提交前的 transport 异常会关闭当前上游响应，并在 `max_retries` 定义的最大尝试次数范围内重新执行上游请求
- 普通 Provider 的最大尝试次数耗尽后返回结构化 `502` 错误响应
- Provider 与模型测试使用协作退避，基准等待为 0.5、1、2 秒逐次翻倍，加最多 25% 的抖动，单次退避最多 30 秒。单凭据的有效 `Retry-After` 不超过 30 秒时至少等待该时长，超过 30 秒时返回当前错误；Auth Group 先结算条目冷却，再退避选择凭据
- HTTP transport 先接收响应头；`HTTP >= 400` 正文最多读取 1 MiB、5 秒，Provider 配置更短读取超时时采用较小值。达到边界时关闭上游并生成错误摘要，保留 HTTP 状态与 `Retry-After`；成功响应继续按原协议消费
- Codex / Claude OAuth 提交前的 transport 异常会记录当前认证文件失败并尝试下一个候选认证文件
- 提交后的 transport 异常会编码为当前下游协议的流内错误事件，当前请求不执行透明重试
- 目标协议终止事件已经发出时，后续 HTTP framing 异常保持当前流的逻辑完成状态
- 客户端取消会关闭上游响应并释放请求占用的运行时资源；已采集的 usage 以 `known` 或 `partial` 状态记录，未采集到 usage 的请求以 `unknown` 状态记录

模型映射在进入具体 Provider 或 OAuth 代理前增加一层目标策略选择：

- 每个映射 ID 对应一个或多个 Provider、Codex OAuth 文本或图片、Claude OAuth 文本目标
- `highest_priority` 是缺省策略；每次请求都选择当前正常候选中优先级最高的目标，高优先级目标恢复后自动切回
- `sticky_failover` 保存当前成功目标；该目标保持正常候选状态时，后续请求继续使用它
- 目标按优先级从高到低选择，同优先级按配置顺序选择；未提供策略或策略为空时使用 `highest_priority`
- 目标自身的 Provider 最大尝试次数、Auth Group Auth Entry 或 OAuth 认证文件候选先耗尽，映射层才切换到下一个目标
- `429` 优先采用 `Retry-After` 进入冷却；Codex OAuth 全部账号额度耗尽时使用最早恢复账号的等待时间；`401`、`403`、`408`、`425`、`5xx`、网络异常和流异常采用映射配置的冷却秒数
- `3xx`、`404`、`405`、`410` 自动禁用目标；其他 `4xx` 只触发当前请求的故障切换并记录错误，不改变目标可用状态
- 正常候选为空时，兜底选择跳过仍有效的 429 冷却目标；全部运行目标处于 429 冷却时返回 `429` 和最早恢复时间的 `Retry-After`。其余目标的人工禁用、自动禁用和其他故障冷却允许参与最高优先级兜底选择
- 较晚的成功或可恢复失败保持已经生效的 429 冷却，新的 429 可以延长截止时间
- 正常故障切换在同一个下游请求内每个目标最多尝试一次；进入兜底态后固定最高优先级目标，该目标失败时结束本次请求；新请求重新选择目标，单目标或全部目标禁用时仍会再次映射到该目标
- 流提交前失败可以在当前请求内切换目标；流提交后失败不改写当前响应，只更新运行状态供后续选择
- 客户端取消不改变映射目标状态

补充：hook 在 retry 场景下还可以读取上一轮失败摘要，用于做轻量级重试决策：

- `last_status_code`
- `last_error_type`

模型语义：

- 数据平面下游请求中的 `model` 是代理路由 key，格式为 `{provider_name}/{upstream_model_id}`
- 模型映射 ID 是不带 Provider 前缀的独立路由 key，由英文字母、数字、下划线、点号和连字符组成，并以字母或下划线开头
- 进入上游请求构建前会先解析出真实 `upstream_model_id`
- `request_guard` 接收的是即将发往上游的请求体，`body["model"]` 为真实上游模型 ID
- `HookContext.request_model` 保留下游路由 key，`HookContext.upstream_model` 保留当前真实上游模型 ID

### 2.2 Major Components

- `AgentConfigController` / `AgentConfigService`
  - 提供 `/agents` 页面与 `/api/agent-config/*` 控制平面接口，使用现有管理员认证、同源请求校验和浏览器隔离的会话标识
  - 管理员认证关闭时，仅接受回环地址和回环主机名访问；读取响应使用 `Cache-Control: no-store`
  - 汇总当前可见 Provider、已启用 OAuth 和模型映射目录，API Key 候选使用下游访问凭据
  - 根据真实用户主目录读取配置，以文件摘要核对读取、预览、写入之间的版本，预览票据保存实际待写字节
  - 受管字段按路径数组及值摘要登记，自动清理仅作用于本页面管理且未被手动修改的旧值；用户主动清空的表单字段列入删除预览，其他配置和 JSONC / TOML 注释保留
- `AgentConfigRepository` / `agent_config_documents` / `agent_config_transport`
  - 状态文件位于数据库同级目录的 `agent-config/state.json`，保存机器、已确认主机指纹、自定义路径及受管字段摘要
  - JSONC、TOML 与 dotenv 局部编辑、本机原子替换、SSH 主机验证及 SFTP 文件访问分别承担格式与传输职责
  - SSH 支持直连、进程系统代理及 HTTP / HTTPS CONNECT、SOCKS5、SOCKS5h 自定义代理；HTTPS 代理校验证书
  - SSH 密码与代理凭据按浏览器在内存中暂存，登记文件中的代理地址移除认证信息；机器保存请求的 `proxy.clearCredentials=true` 表示显式移除当前会话的代理认证。机器登记的 `authMode` 默认为 `password`，空密码仅尝试免认证或空密码；`key` 使用 SSH Agent / 默认密钥并清除暂存密码。保存与连接请求省略 `password` 时复用暂存值，显式空字符串覆盖暂存密码
- `ProxyController`
  - 根据当前 route family 选择下游接口协议
  - 根据 `client_ip.real_ip_enabled` 和 `client_ip.real_ip_header` 解析白名单、模型权限、统计和 trace 使用的客户端 IP
  - 在 `api_keys.enabled=true` 时校验下游 API Key，并按 key 模型权限、总 token 上限、并发及分钟/每日请求限制执行准入
  - 每次请求按客户端 IP 查询已登记用户；Chat 白名单开启时要求用户存在且 whitelist_access_enabled=1，关闭时允许未登记 IP，已登记用户仍执行模型权限检查
  - 启用 API Key 管理时，已登记用户的最终模型权限为用户权限与 key 权限的交集；白名单关闭的未登记 IP 仅受 key 权限约束
  - 处理 `/v1/images/generations` 与 `/v1/images/edits`，图片模型使用 Codex OAuth 图片模型目录和默认图片模型
  - 对模型映射 ID 执行配置的目标选择策略，并在目标自身候选耗尽后切换 Provider、Codex OAuth 或 Claude OAuth 文本目标
  - 构造标准错误体
- `DataPlaneCors`
  - 只为 `/v1/*` 数据平面添加 CORS 响应头
  - 直接处理 `OPTIONS /v1/*` 预检请求
- `WebController`
  - 提供 Provider、用户、API Key、统计与系统设置页面
  - 为 `/extensions/<id>` 返回统一 Vue 入口，复用管理页面登录校验和 `no-store`；嵌套扩展路径返回 404
  - 暴露统计汇总、用户用量汇总、请求明细、当前页签 Excel 导出与统计迁移 JSON 导入导出接口
  - OAuth、API Key 管理和模型映射顶层导航入口常驻
  - 暴露系统设置读取与保存接口
- `AdminExtensionManager`
  - 在服务启动时扫描根目录 `extensions/*/extension.py`，导入受信任模块并实例化 `Extension`
  - 构造 `/api/extensions/<id>/` Blueprint，注入 `AdminExtensionContext`，挂载现有管理端认证和统一错误响应
  - 调用可选 `register_routes()`、`start()` 和 `close()`，单个扩展失败不阻止其他扩展或主程序
  - 保存已加载扩展实例和加载错误，业务服务通过只读映射传入
  - 扩展修改后在下一次服务启动时生效
- `ProviderService`
  - 维护 Provider 配置的创建、复制、编辑、删除、启停、排序和批量删除
  - 在配置写入和管理 API 输出时校验本机 hook 文件；不存在、绝对路径或跳出 `hooks/` 的 hook 字段为空
  - 按选中 Provider 导出 JSON，导出包包含被选 Provider、它们引用到的 Auth Group、Auth Entry 运行态和用量桶表项
  - 导入 Provider JSON 时为同名 Provider 和 Auth Group 生成数字后缀名称，并同步重写导入 Provider 的 `auth_group` 引用
  - 导入 Provider JSON 时按 Auth Group 重命名结果同步写入 Auth Entry 运行态和用量桶表项
- `UserService`
  - 维护用户、IP 白名单状态和模型权限
  - 支持用户迁移 JSON 导入导出与批量删除；导出包包含用户表配置
  - 导入用户迁移 JSON 时按 IP 创建或更新用户
- `OpenAIModelCatalog`
  - 数据保存在 `src/config/openai_model_catalog.json`，由 `src/config/openai_model_catalog.py` 加载
  - 提供 Codex OAuth 内置文本模型、内置图片模型、默认图片模型、OpenAI API 价格快照、价格来源和快照日期
  - `CodexOAuthService` 从该配置模块读取内置模型目录；`openai_model_pricing` 从该配置模块读取价格表并执行请求费用估算
- `LogService`
  - 读取请求日志、统计汇总、用户用量汇总和筛选项
  - 按 Codex 认证文件、账号和七天窗口边界聚合请求数、Token 与请求发生时保存的预计费用
  - 支持按筛选条件导出统计迁移 JSON，迁移包包含请求明细和日聚合统计
  - 导入请求明细时按明细业务字段识别重复行；导入日聚合统计时按日期、IP、请求模型、映射目标模型和响应模型累加数值
- `LLMRecordingService` / `llm_record_builder`
  - 在准入后的三种对话路由创建有界输入快照，并随最终下游响应采集输出字节
  - 从普通 Provider、Codex OAuth 和 Claude OAuth 的实际发送请求体取得真实模型 ID，从原始上游响应取得实际响应模型，并记录最终上游调用的 `upstream_protocol`
  - 使用独立有界原生队列和单个专用原生线程完成协议聚合、提示词去重、JSON 序列化、原子提示词写入和 JSONL 分片
  - 以 `capture_status` 和 `capture_issues` 区分完整、失败、中断、解析失败、采集截断与明确部分采集
  - 配置按请求快照；队列或磁盘失败不影响代理响应，正常退出排空队列
- `ApiKeyController`
  - 暴露 API Key 列表、创建、编辑、启停、删除、模型权限、Token 上限与三项请求限制更新接口；PUT /api/api-keys/order 接收移动项、目标项及前后位置，经 Service 校验后由 Repository 在单个事务中写入 api_keys.sort_order
- `ApiKeyService`
  - 生成 `sk-` 前缀的下游 API Key
  - 持久化明文 key 供管理端复制和显示，同时保留 hash 用于数据面鉴权
  - 复用 `*` / 显式模型列表语义维护 key 模型权限
  - 校验数据面请求携带的 `Authorization: Bearer sk-...` 或 `X-API-Key`
  - 管理 key 级内存并发名额，协调 SQLite 周期请求计数与请求准入
- `ModelCatalogService`
  - 汇总模型权限控制平面的可选模型目录
  - Provider 模型从配置中的 `providers[].model_list` 读取，继续包含已禁用 Provider 的模型
  - OAuth 模型从 Codex / Claude OAuth 服务读取当前可用模型目录，Codex 图片模型同时进入权限目录
  - 生效的模型映射 ID 进入用户与 API Key 权限可选目录
  - 权限同步使用包含全部已定义映射 ID 的保留目录，关闭总开关时不删除已保存权限
  - 供用户模型权限与 API Key 模型权限的选择、保存校验、展示计数和同步清理共用
- `ModelMappingController`
  - 暴露模型映射 CRUD、目标启停、JSON 导入导出和目标模型目录接口
- `ModelMappingService`
  - 校验映射 ID 和目标模型范围；映射 ID 可以与 OAuth 文本或图片模型 ID 重名
  - 维护缺省 `highest_priority` 与可选 `sticky_failover` 策略、优先级、可恢复故障冷却、长期不可用自动禁用、故障兜底和跨重启当前目标
  - 自定义映射 ID 的路由优先级高于 Provider、Codex OAuth 和 Claude OAuth；同名 OAuth 模型由自定义映射接管
- `ModelMappingRepository`
  - 在 SQLite 中事务持久化映射定义、选择策略、目标配置、目标运行状态和当前目标
  - 模型存在性按主键查询，权限目录仅读取映射 ID。单条路由和管理列表在一次读事务中读取定义、目标与运行状态，列表查询次数与映射数量无关
  - `SelectedModelMappingTarget` 携带同一快照中的目标和映射级脱敏开关。请求回退到其他目标时，已生效的映射级保护持续到请求结束
- `OAuthController`
  - 暴露 Codex / Claude OAuth 登录、回调提交、认证文件列表、启停、JSON/ZIP 导入、ZIP 导出、归档删除与 Codex 配额刷新接口
  - 暴露 Codex 文本模型、图片模型、默认图片模型和添加内置模型目录接口
- `CodexOAuthService`
  - 生成 Codex OAuth PKCE 授权链接，使用本机回调地址、S256 和客户端来源标识。授权码通过表单提交，令牌刷新使用 JSON 并区分到期刷新和认证错误恢复
  - 使用回调 URL 换取 token 并写入本地认证文件
  - 导入认证文件时支持多 JSON 和多 ZIP，逐个校验合法内容后写入
  - 导出选中认证文件时始终打包为 ZIP
  - 删除本地认证文件时移动到 `data/oauth/codex/deleted/`，并同步清理该文件的本地状态
  - 读取认证文件状态，并使用当前 access token 查询 Codex 配额
  - Codex 配额查询优先使用认证文件 `proxy_url`，其后使用全局 OAuth 代理设置
  - token 交换、token 刷新与配额查询遇到代理风险确认页时，会走统一自动确认重试流程
  - 按认证文件名限制同一时刻只有一个配额刷新请求会真实访问上游
  - 持久化认证文件人工禁用状态、额度禁用截止时间、最近一次配额快照、配额刷新错误、最近成功认证文件与 Codex 模型代理使用状态
  - 持久化每个账号当前和上一 Codex 七天窗口的本地统计边界、首次接管用量基线与最近用量快照
  - 当前和上一窗口分别按本地累计模型费用与额度增量折算七天满额度的 API 等价价值；活跃粘滞认证文件在成功请求后限频刷新额度终点
  - 启动 Codex 配额后台刷新任务，每小时刷新一轮可查询认证文件，并在已知 Codex 额度窗口到达 `reset_at` 时刷新对应认证文件；认证文件之间间隔 10 秒
  - 额度快照显示窗口耗尽时，认证文件等待全部已耗尽 Codex 窗口到达 `reset_at`；截止时间跨进程重启生效，到点后自动恢复；缺少 `reset_at` 时保留已有截止时间或使用 60 秒兜底
  - 主动或后台配额刷新确认已启用账号的全部 Codex 额度窗口均有剩余额度时，通知模型映射服务立即清理 `codex_quota_exhausted` 目标冷却；Free 账号不恢复图片映射目标
  - 维护本地 Codex OAuth 文本模型目录、图片模型目录和默认图片模型
  - 从配置层模型目录读取内置 Codex 文本模型和图片模型 ID；添加内置模型只把缺失的内置 ID 加回本地目录，保留用户自行添加的模型 ID
  - 按本地模型目录、人工禁用状态、持久化额度禁用、认证失败状态和最近成功认证文件提供 Codex 请求候选账号
  - 认证文件进入新的粘滞使用段时先查询一次配额；查询失败不阻断模型请求，确认额度耗尽时跳过该认证文件
- `ClaudeOAuthService`
  - 生成 Claude OAuth PKCE 授权链接
  - 使用回调 URL 或手动粘贴的 `code#state` 换取 token 并写入本地认证文件
  - 列出、JSON/ZIP 导入、ZIP 导出和归档删除 `data/oauth/claude/*.json`
  - 维护本地手动 Claude OAuth 模型目录
  - 持久化认证文件人工禁用状态与最近一次模型代理状态
  - 按本地模型目录、人工禁用状态、认证失败状态和最近成功认证文件提供 Claude 请求候选账号
  - token 交换与 token 刷新遇到代理风险确认页时，会走统一自动确认重试流程
- `CodexProxyService`
  - 代理下游直接使用的 Codex 普通模型名
  - 使用 `data/oauth/codex/*.json` 中的 OAuth access token 请求 Codex backend
  - 通过 HTTP Responses / SSE 处理原生 Codex 请求，透传轮次、窗口、线程和流排除字段，保留客户端的并行工具选项、加密输出和 Lite 标记。客户端为已识别的 Codex 工具时保留其 User-Agent，其他请求使用代理版本标识。上游认证头来自候选 OAuth 账号
  - `src/presentation/codex_request.py` 在客户端鉴权后解码 Responses 和 Compact 请求中的单帧 Zstandard JSON。解码使用原生线程池，限制传输和解压大小各 256 MiB、窗口 128 MiB，向上游转发 JSON 时清除压缩标记
  - `src/translators/codex_images.py` 识别顶层和 `additional_tools` 中的客户端生图工具，包括命名空间、独立函数及 Code Mode 的 `exec` 声明。Lite 请求保留协议标记、工具声明位置和推理上下文，工具执行和图片保存由客户端负责。
  - 会话标识优先采用 `prompt_cache_key`，其后采用 `Session-Id`、`Session_id`、`Thread-Id` 或 Claude metadata 中的 session；缺少标识时为当前请求生成 UUID，账号切换和认证重试复用同一标识
  - 上游 `prompt_cache_key`、`Session-Id` 和 `Session_id` 使用同一会话标识，`X-Codex-Routing-Hint` 采用最终上游模型和服务档位
  - `service_tier=fast` 规范化为 `priority`，同时支持 `ultrafast`；保留搜索来源 include 和 `stream_options.reasoning_summary_delivery`
  - 原生 Responses 请求保留 `client_metadata`、客户端工具定义和加密推理历史，清理输入缓存断点和不支持的请求字段，空函数调用参数使用 `{}`
  - 在独立请求副本上执行字段规范化，原始下游请求保持可供响应翻译和账号重试使用
  - Chat 与 Claude 系统消息使用 developer 输入项，Chat 系统消息保留原始顺序；跨协议请求默认 reasoning effort 为 medium，显式 effort 保持原值
  - Claude `tool_choice.disable_parallel_tool_use=true` 对应上游 `parallel_tool_calls=false`
  - `CodexRequestCompatibility` 为三种协议统一处理工具 schema、64 字符工具名和调用标识限制、输入项 ID 前缀与冲突；响应中的工具名及关联标识使用原始下游值
  - schema 处理覆盖 namespace 中的工具、已知 schema 关键字位置、不支持的正则和至少八个互异纯常量分支的枚举；默认值、业务枚举数据、整数声明和含额外校验的分支保留原值
  - Chat 使用 `reasoning_details` 携带完整加密推理项；Claude 使用 `codex#` 标记的 thinking signature 携带完整推理项，解码仅在 Codex 请求路径生效
  - `CodexResponseAdapter` 收集 output item、补齐终态响应缺少的 output、还原标识并记录成功响应的推理历史；Chat 与 Claude 流式响应支持只含终态 output 的上游返回
  - `CodexReasoningCache` 按下游 API Key ID 或 IP、最终模型、OAuth 认证文件与账号、协议和脱敏模式隔离；系统指令、工具定义及完整消息历史前缀一致时补齐客户端遗漏的加密推理项
  - 推理缓存采用进程内有界 LRU，保留一小时，最多 512 项和 8 MiB，单项最多 1 MiB；服务重启后缓存清空
  - 上游明确拒绝推理密文或签名时，清除对应范围缓存并在同一账号上重试一次，仅移除 reasoning 历史；脱敏处理保留签名密文及关联 ID
  - `/v1/responses/compact` 使用独立的 JSON 请求与返回窗口，保留上游完整 output，复用鉴权、模型权限、额度检查、认证刷新、账号切换及用量日志；模型映射仅选择具备 Codex OAuth 压缩能力的目标
  - 标准 Responses 请求缺少客户端生图工具时，代理按默认图片模型补齐 `image_generation`，自动添加的工具使用 `action=generate`，保留已有工具的显式动作和模型。Free、Spark 或没有图片模型时跳过自动注入
  - `src/translators/codex_images.py` 规范化图片请求、文件引用和返回数据。生成与编辑使用独立 Images 端点及非 Free 账号，透传图片轮次、轮次元数据和上游图片请求 ID
  - 图片专属额度 `image_gen` 和 `imagegen_premium` 的错误携带重置时间和窗口信息，保留文本账号可用性。共享额度按账号冷却
  - 遇到账号配额耗尽时持久化额度禁用截止时间、刷新该认证文件配额快照并尝试下一个账号；全部账号额度禁用时向模型映射传播最早恢复时间
  - 完成回调携带最终认证文件名和稳定账号 ID，并按实际响应模型优先计算请求发生时的 API 美元等价费用
  - 将每个认证文件最近一次数据面成功或失败结果写回 OAuth 状态
  - 按首个非空目标协议字节区分流提交前后的 transport 失败
  - 流提交后的 transport 失败会发送下游协议错误事件并记录当前认证文件失败
  - 缺少 `response.completed` 或 `response.done` 的 EOF 按未完成流处理
  - 客户端取消会关闭上游响应；下游已提交时记录带 `usage_status` 的请求统计，认证文件成功或失败状态保持不变
- `ClaudeProxyService`
  - 代理下游直接使用的 Claude 普通模型名
  - 使用 `data/oauth/claude/*.json` 中的 OAuth access token 请求 Anthropic Messages
  - 按 CPA / CLIProxyAPI 请求方式补齐 Claude Code OAuth headers，并在存在 billing header 时重签 `cch`
  - 将每个认证文件最近一次数据面成功或失败结果写回 OAuth 状态
  - 按首个非空目标协议字节区分流提交前后的 transport 失败
  - 流提交后的 transport 失败会发送下游协议错误事件并记录当前认证文件失败
  - 缺少 `message_stop` 的 EOF 按未完成流处理
  - 客户端取消会关闭上游响应；下游已提交时记录带 `usage_status` 的请求统计，认证文件成功或失败状态保持不变
- `ProviderManager`
  - 在独立容器中构建 `provider/model -> provider`、只读视图和排序后的模型目录。全部 Provider 构建成功后一次发布注册表，构建期间和失败时保留当前注册表
  - 数据面直接使用已解析的单个模型校验权限。模型列表请求按来源读取目录，生成同一份名称和协议元数据。映射 ID 语法排除含斜杠的 Provider 模型名，这类请求跳过映射查询
- `AuthGroupManager`
  - 加载 `auth_groups`
  - 选择 `auth_entry`
  - 支持 `least_inflight` 与 `sticky_failover` 两种 entry 选择策略
  - 维护进程内 inflight、待派发请求配额预留和组级选择游标；实际派发后转为持久化计数，提前结束或协程取消时释放占用；运行时重载保留在途计数和预留，进程重启清空
  - 该游标在 `least_inflight` 中用于同负载轮转，在 `sticky_failover` 中表示当前粘滞 entry
  - 持久化冷却、禁用与配额运行态
  - 组摘要在同一读快照批量取得状态与用量。无周期限额的组只按运行状态和在途数量选择凭据。每次更新请求次数或 Token 用量时，分钟桶和日桶在同一事务内提交
- `ProxyService`
  - 组装整条代理链路
  - 根据当前请求所处接口选择 translator 和 encoder
  - Provider 开启 `safe_desensitization_enabled`（或请求经开启脱敏的模型映射路由，`force_safe_desensitization` 生效）时，先把请求体中的常见敏感信息替换为请求级占位符，并在下游响应编码前恢复占位符；同时剔除不应转发上游的凭据类客户端请求头（Cookie、x-api-key 等）
  - Provider 开启 `force_upstream_stream` 且下游非流式时，强制上游请求使用流式并选择聚合响应路径
  - 在下游流提交前管理 Provider 上游 transport 失败和原生流聚合失败的最大尝试次数
  - 聚合失败时重新选择 Auth Entry，并把推断出的尝试状态提供给 Hook 重试上下文和 Auth Group 运行态
  - 对 `source_format=claude_chat` 的 Provider，在上游 body 已有 Claude Code billing header 时重签 `cch`
  - 在开启 `logging.llm_request_debug_enabled` 时输出独立 trace
- `ProxyResponseBuilder`
  - 构建非流式响应和流式响应
  - 将强制上游流式场景的上游事件聚合为完整 source payload，再依次执行 response translation、`response_guard` 和非流式编码
  - 在响应编码前执行请求级安全脱敏占位符恢复
  - 在中间尝试传播聚合错误，在最后一次尝试按目标协议构造结构化 `502` 响应
  - 预取首个非空目标协议字节并建立流提交边界
  - 跟踪协议终止事件、上游 transport 失败和客户端取消
  - 在翻译和 `response_guard` 之前从原始上游响应或事件采集 usage，合并 Claude `message_start` 与 `message_delta` 的 token
  - 对缺失 `total_tokens` 的 OpenAI usage 按输入与输出 token 重算 total；对缓存创建、缓存读取和推理 token 保留协议扩展细项
  - 按下游协议编码流内错误事件并结算上游响应资源
  - 在流实际结束后记录成功、失败或客户端取消结果
- `ProviderModelTestService`
  - 复用 translator / executor / request-side hook
  - 按当前 Provider 表单快照直连上游测试模型可用性、首字延迟与 TPS
  - 在协议支持时显式请求 usage 返回
  - 每个成功模型测试完成后通过 `LogService` 写入请求明细和日聚合统计
  - 批量测试按前端当前选择的模型行逐条执行并逐条回填结果
- `ModelDiscoveryService`
  - 按当前 Provider 表单快照拉取上游模型列表
  - Hook 实现 `fetch_models` 时使用 Hook 返回的模型列表或模型 payload
  - Hook 返回 `None` 时使用 `/v1/models` 与 `/models` 候选端点探测
- `SettingsService`
  - 维护 `server`、`admin`、`oauth`、`api_keys`、`model_mapping`、`logging` 与 `llm_recording`
  - 在配置写锁内协调监听预绑定、配置落盘与监听启用，启用失败时回写原配置
  - 在原生 I/O 线程校验 LLM 记录目录可创建、可写；目录仅接受绝对路径，校验通过后才保存配置
- `ProxyGate` 与 `RequestGuard`
  - 内置监听器共享进程级并发信号量，六个模型 POST 入口共用 `proxy_limits.max_concurrency` 个名额，默认 128。准入失败直接返回 503 和 Retry-After，管理请求、模型列表和 OPTIONS 独立处理
  - 服务启动时读取 `proxy_limits`，请求协程通过 `ContextVar` 获取流式事件大小上限。准入时启动总计时器，请求体解析与鉴权完成后监测下游断开，流式请求同时启动首块计时器
  - WSGI 写出首个非空响应块前解除首块计时。超时或断开通过当前请求协程的协作等待点中止上游处理，跳过重试与目标切换。下游协议终止帧写出后，客户端关闭连接不会中断账号与映射结算，请求总时限仍有效。凭据结算、API Key 名额归还与最终统计提交期间延后交付中断，每个请求只处理中断一次。响应迭代和关闭结束后取消监听与计时器，释放名额
- `ListenerRuntime`
  - 由 Application 装配并管理内置 gevent HTTP 监听，提供候选监听上下文给 SettingsService
  - 应用等待事件独立于单个 WSGIServer；监听切换保留服务实例、登录会话和后台任务
  - 旧监听停止接收新连接，已接入请求继续完成；连接响应结束后退出 keep-alive
- `ProviderRuntimeFactory`
  - 负责临时 / 正式 Provider 运行时对象构建
  - 统一 hook 路径校验、懒加载、文件签名检查与弱引用缓存
  - Hook 路径固定相对项目根目录 `hooks/`
  - Hook 加载期间临时加入项目根目录和 Hook 文件所在目录到 `sys.path`
- `ExecutorRegistry`
  - 负责 HTTP 上游连接
  - 统一处理 Provider 出站请求中的代理风险确认页自动确认与一次重试
- `Decoder`
  - 将上游流拆成统一事件
- `StreamAggregator`
  - 按上游协议原生结构聚合 OpenAI Chat、OpenAI Responses 和 Claude 流式事件
  - 校验各源协议终止条件，拒绝非 JSON 事件和不完整响应
  - 保留源协议扩展字段、usage、工具调用、音频、引用和自定义 output item
  - 在上游响应完成后向 response translator 提供完整 source payload
- `TranslatorRegistry`
  - 负责协议适配
  - 为 `openai_chat`、`openai_responses`、`claude_chat` 的 3×3 协议组合注册 9 个直接转换器
  - OpenAI Chat 与 OpenAI Responses 的请求、非流式响应和 SSE 事件直接互转，保留 custom tool、namespace、additional tools、推理历史和缓存零值字段
  - Chat 上游转 Responses 时，流式与非流式响应共用用量转换，缺少缓存读取或推理计数时对应字段为零。流式开始、进行中和失败事件包含输出数组。
  - OpenAI Responses 与 Claude Messages 的请求、非流式响应和 SSE 事件直接互转，保留原生工具、推理、引用、媒体和缓存字段
  - 为原生响应聚合后的完整 source payload 提供 source-to-target response translation
  - 维护 OpenAI Chat `reasoning_effort`、OpenAI Responses `reasoning.effort` 与 Claude `thinking` 的请求语义映射
  - 将 OpenAI Chat 上游 reasoning 内容转换为下游协议对应的 thinking / reasoning 输出
  - 工具结果媒体转换遵循以下契约：
    - Chat → Responses 将文本、图片、文件映射为 `input_text`、`input_image`、`input_file`，放入对应 `function_call_output.output` 或 `custom_tool_call_output.output`
    - Chat → Claude 将文本、图片、内联文件映射为 `text`、`image`、`document`，放入对应 `tool_result.content`
    - Responses → Chat 与 Claude → Chat 保留工具消息文本，将全部并行工具消息之后的媒体补入 user 消息，并用文字标记关联工具调用 ID
    - Responses ↔ Claude 在对应 `tool_result.content`、`function_call_output.output` 或 `custom_tool_call_output.output` 中传递原生文本、图片和文件内容块
    - 同协议请求保留原有工具内容；只有媒体的工具结果使用简短文本占位，未知的非媒体内容块保留为 JSON 文本
    - Claude `source.type=text` 映射为目标协议文本，`base64` 使用文件字段，`url` 使用 Responses 或 Claude 的 URL 文件来源；缺少文件名的内联 PDF 使用 `document.pdf`
    - Chat 不兼容的 URL 文件、目标协议不兼容的文件 ID、缺失媒体来源和不支持的内联文档类型返回 HTTP 400，错误码为 `unsupported_tool_result_content`
    - Claude 工具内容块的 `cache_control` 提升到外层 `tool_result`；共享实现位于 `src/translators/tool_result_utils.py`
- `UsageNormalizer`
  - 位于 `src/proxy_core/usage.py`
  - 统一 OpenAI Chat、OpenAI Responses、Claude Messages 和 Gemini 风格 usage 的输入、输出、total、缓存与推理字段
  - 定义 `known`、`partial`、`unknown` 三种记录状态，并提供 OpenAI 与 Claude usage 双向映射
  - 单独记录缓存 usage 的 `known` / `unknown` 状态；缓存字段显式为零属于 `known`
- `Encoder`
  - 将统一 chunk 编码成下游协议
- `Hook`
  - 负责 header、guard、成功响应清洗和模型拉取扩展
  - 按配置路径懒加载，不扫描 `hooks/` 目录
  - 每次调用扩展点前检查 Hook 文件签名；文件新增或内容变化后按当前文件重新加载
  - Hook 文件支持导入项目根目录模块和同目录辅助模块
  - Hook 文件删除后，已加载实例继续可用；从未成功加载过的路径保持 no-op
  - 实际 Hook 实例使用弱引用缓存，没有 Provider 或控制平面临时对象引用时可被回收
  - `request_guard` 运行在协议转换之后，用于上游前的厂商私有参数适配
  - `fetch_models` 运行在控制平面的 Provider 模型拉取链路中
  - 内置 Claude / Responses 转 OpenAI Chat 上游兼容 Hook 位于 `hooks/claude_responses_to_chat_compat.py`
  - OpenAI Chat 上游的角色兼容覆盖所有下游格式；厂商 reasoning 参数适配只处理 Claude / Responses 跨协议请求
  - DeepSeek 的 Responses → Chat 请求会把 Chat `custom` 工具、强制工具选择和历史 custom 调用降级为 `function`，响应 translator 根据原始 Responses 请求恢复 custom 工具身份
  - 内置 OpenAI Responses 上游兼容 Hook 位于 `hooks/responses_upstream_compat.py`
  - OpenAI Responses 上游的 `input[].role=developer` 统一映射为 `system`；`text.format.type` 缺少或为空时补为 `text`；其他跨协议请求字段保持不变
  - Responses → Responses 请求会按上游能力降级 namespace、custom 和 additional_tools 工具，响应侧恢复原始工具身份与流式事件
  - MiniMax、DeepSeek、GLM / Z.AI、Qwen / DashScope 各有独立处理类和单厂商入口文件

Hook 组件除了 header / guard / 模型拉取 payload，还会收到最小重试上下文：

- `retry`
- `auth_group_name`
- `auth_entry_id`
- `last_status_code`
- `last_error_type`

### 2.3 Protocol Families

| family | 用途 |
| --- | --- |
| `openai_chat` | OpenAI Chat Completions 语义 |
| `openai_responses` | OpenAI Responses 语义 |
| `openai_images` | OpenAI Images 生成和编辑语义 |
| `claude_chat` | Anthropic Messages 语义 |

OpenAI Chat SSE 下游编码会移除空的 `choices[].delta.tool_calls`，避免兼容客户端把空列表误判为工具调用开始；非空工具调用保持原样。

## 3. Process View

### 3.1 Downstream Route Contract

route family 直接决定当前请求的下游接口协议：

| route | downstream protocol |
| --- | --- |
| `/v1/chat/completions` | `openai_chat` |
| `/v1/responses` | `openai_responses` |
| `/v1/responses/compact` | `openai_responses`，非流式压缩窗口 |
| `/v1/messages` | `claude_chat` |
| `/v1/images/generations` | `openai_images` |
| `/v1/images/edits` | `openai_images` |

`GET /v1/models` 除了模型 id，还会按模型类型返回：

- `provider_name`
- `source_format`
- `target_formats`
- `capabilities`

当 `api_keys.enabled=true` 时，`GET /v1/models` 与模型请求接口一样必须携带有效 API Key。返回模型列表会按以下顺序收窄：

1. 当前运行时模型，其中 Provider 模型按 `hidden_model_list` 过滤公开可见项
2. 当前客户端 IP 已登记时，取该用户可访问模型；白名单开启时同时要求已登记且允许白名单访问，关闭时未登记 IP 不执行用户权限过滤
3. 如果启用 API Key 管理，再取当前 key 可访问模型

因此同时启用用户模型权限和 API Key 模型权限时，下游最终看到和能请求的模型是两者交集。

OAuth 模型是数据平面的例外路由：

- Provider 配置模型仍使用 `{provider}/{model}` key
- Codex / Claude OAuth 模型使用原始模型名，例如 `gpt-5.3-codex`、`claude-sonnet-4-5`
- Codex OAuth 图片模型使用原始模型名，例如 `gpt-image-2.5-sunburst`
- 模型映射 ID 使用原始 ID，不增加 Provider 前缀；它可以映射 Provider、Codex OAuth 文本、Codex OAuth 图片和 Claude OAuth 文本模型，并可用于对应的 Chat、Responses、Messages 和 Images API
- 用户模型权限和 API Key 模型权限的可选目录同时包含 Provider 模型和当前可用 OAuth 模型
- 权限字段保存显式列表时，Provider 模型保存 `{provider}/{model}`，OAuth 模型保存原始模型名
- `ProxyController` 先查自定义模型映射目录，再查 Provider、Codex OAuth 和 Claude OAuth；同名 OAuth 模型由自定义映射优先接管
- `/v1/models` 对 Codex OAuth 暴露普通模型名，`provider_name` 固定为 `codex`
- `/v1/models` 对 Codex OAuth 图片模型暴露 `target_formats=["openai_images"]` 与 `capabilities=["image_generation"]`
- `/v1/models` 对 Claude OAuth 暴露普通模型名，`provider_name` 固定为 `claude`
- Codex OAuth 代理复用 translator registry，把下游 `openai_chat` / `openai_responses` / `claude_chat` 转成 Codex backend 的 Responses 请求
- Codex OAuth 图片请求分别转发到 `/backend-api/codex/images/generations` 和 `/backend-api/codex/images/edits`，使用 `openai_images` 协议记录实际请求与响应型号
- Claude OAuth 代理复用 translator registry，把下游 `openai_chat` / `openai_responses` / `claude_chat` 转成 Anthropic Messages 请求

`OPTIONS /v1/*` 由表现层 CORS 钩子直接返回 `204`，用于支持浏览器、Obsidian 插件等第三方应用的跨域预检，不进入 provider lookup、白名单校验或上游代理链路。实际 `/v1/*` 响应也会附加 CORS 响应头；后台 `/api/*` 和管理页面不开放跨域。

### 3.2 Control-Plane Settings Contract

系统设置页与配置接口：

- 页面
  - `GET /settings`
- API
  - `GET /api/settings/system`
  - `PUT /api/settings/system/basic`
  - `PUT /api/settings/system/client-ip`
  - `PUT /api/settings/system/oauth`
  - `PUT /api/settings/system/api-keys`
  - `PUT /api/settings/system/model-mapping`
  - `PUT /api/settings/system/debug`
  - `PUT /api/settings/system/llm-recording`
  - `PUT /api/settings/system`

当前支持的配置项：

- `server.host`
- `server.port`
- `admin.username`
- `admin.password`
- `client_ip.real_ip_enabled`
- `client_ip.real_ip_header`
- `logging.path`
- `logging.level`
- `logging.llm_request_debug_enabled`
- `llm_recording.enabled`
- `llm_recording.directory`
- `oauth.enabled`
- `oauth.proxy_mode`
- `oauth.proxy`
- `oauth.verify_ssl`
- `api_keys.enabled`

行为约束：

- `PUT /api/settings/system/basic`
  - 接收 `server`、`admin` 中至少一组完整配置；省略组保持当前服务端值，读取与写入共用配置写锁
  - 服务监听和管理登录独立自动提交，各组在离开整个编辑区域或按 Enter 时提交；组内切换焦点与无变化不发送请求
- `server.host` / `server.port`
  - 页面先校验完整 IP 和端口范围，错误显示在对应字段下；格式正确且有变化时自动提交
  - 内置服务先绑定新监听，再写回配置文件并启用新监听；Python 进程持续运行
  - 绑定或写入失败时保留旧监听；候选监听启用失败时回写原配置
  - 同端口的通配地址与具体地址可能冲突，此时使用空闲端口切换
  - 旧监听只关闭接收入口，正在处理的流式与普通请求继续完成
  - 保存后弹窗显示新访问地址，用户确认后跳转；域名、代理转发、端口映射及跨 IP 地址族等无法确定入口的场景仅展示监听地址，由部署方维护访问入口
  - 外部 WSGI 宿主负责其监听，接口返回 server_restart_required；内置热切换返回 server_listener_changed
- `admin.username` / `admin.password`
  - 离开账号密码编辑区域或按 Enter 时一并保存，区域内切换焦点不提交
  - 两者都非空时启用后台登录
  - 任一为空时关闭后台登录
  - 保存后会清空进程内 session，避免旧凭据继续生效
- `client_ip.real_ip_enabled`
  - 归类为“客户端 IP”
  - 页面修改后自动生效
  - 保存后立即影响数据平面白名单、模型权限、访问日志、请求统计和 trace 中使用的客户端 IP
  - 默认值为 `false`，关闭时使用连接到本服务的对端 IP
- `client_ip.real_ip_header`
  - 归类为“客户端 IP”
  - 页面修改后自动生效
  - 输入框仅在 `client_ip.real_ip_enabled=true` 时显示，结束编辑后保存；此时请求头参与客户端 IP 解析
  - 默认值为 `X-Forwarded-For`
  - header 值为逗号分隔列表时取第一个 IP
  - header 缺失或首个值不是合法 IP 时回退到对端 IP
  - 仅应在可信反向代理会覆盖该 header 的部署中开启
- `logging.*`
  - 归类为“Debug”
  - 页面修改后自动生效
- `logging.path` / `logging.level`
  - 保存后会重新装配 logger
  - 新请求会按新的日志路径和日志级别输出
- `logging.llm_request_debug_enabled`
  - 打开后写入独立 trace 日志
  - 记录四个阶段：
    - 下游请求
    - 转换后的上游请求
    - 上游响应
    - 转换后的下游响应
  - 每条记录包含起始行、header 与 payload
- `llm_recording.enabled`
  - 默认 `false`，关闭时不创建记录目录或输入快照
  - 开启后覆盖 Chat、Responses 和 Messages 的普通 Provider、OAuth、模型映射、流式与非流式请求
  - 新请求读取当前开关；关闭后已开始采集的请求继续完成
- `llm_recording.directory`
  - 仅接受运行 Proxy 的服务器文件系统绝对路径，保存时验证可创建、可写
  - 未配置或空值在系统设置中显示项目根目录下 `data/llm-records` 的绝对路径
  - 每条新请求持有目录快照；切换后历史文件不搬迁，在途请求仍写原目录
- `oauth.enabled`
  - 在 OAuth 页面即时保存，控制文本与图片模型是否参与数据面目录和新请求路由
  - 默认值为 `false`；已在途请求继续完成
  - OAuth 管理入口与网络管理弹窗始终可用，关闭时页面下方认证列表置灰并禁止操作，后台额度刷新保持独立
- `oauth.proxy_mode`
  - 保存后立即影响 OAuth 控制平面请求和 OAuth 数据面代理
  - 支持 `direct` / `system` / `custom`
  - `direct` 会绕开进程环境代理，`system` 会使用进程环境代理，`custom` 会读取 `oauth.proxy`
- `oauth.proxy`
  - 保存后立即影响 OAuth 控制平面请求
  - 用于 Codex / Claude OAuth token 交换、token 刷新、Codex 配额查询与 OAuth 数据面代理
  - 仅在 `oauth.proxy_mode=custom` 且非空时生效，`custom` 空值按直连执行
  - 自定义代理 URL 中 userinfo 的账号密码会在保存时规范化转义
- `oauth.verify_ssl`
  - 保存后立即影响 OAuth 控制平面请求和 OAuth 数据面代理
  - 默认值为 `false`
  - 关闭时不校验 HTTPS 证书，便于本地代理或抓包代理场景
- `api_keys.enabled`
  - 在 API Key 页面修改后自动生效
  - 管理入口常驻，关闭认证时 Key 列表保留可见但置灰且不可操作，启用成功后可维护 Key 与权限
  - 保存后立即影响数据平面 `/v1/chat/completions`、`/v1/responses`、`/v1/responses/compact`、`/v1/messages`、`/v1/images/generations`、`/v1/images/edits` 和 `/v1/models` 是否要求下游携带 API Key
  - 默认值为 `false`
- 模型映射常驻
  - 旧配置 `model_mapping.enabled=false` 不关闭功能，兼容读取入口始终返回启用
  - 旧版总开关保存接口接受原格式并写回启用；单条映射与目标的启停继续生效

运行时内存状态补充：

- `Application`
  - 在保存日志配置后可重新装配 logger handler
  - 每次访问日志写入前读取当前 `client_ip.*` 配置解析客户端 IP
- `WebController`
  - 管理页面统一执行登录校验，功能总开关不影响页面可达性
  - `/extensions/<id>` 复用同一页面入口和认证规则，嵌套路径不进入页面兜底
- `AdminExtensionManager`
  - 持有已加载 Python 扩展实例、Blueprint 和加载错误
  - 扩展上下文中的服务映射使用只读视图；扩展自有后台任务由扩展在 `close()` 中释放
  - 后端扩展代码、模块实例和动作任务属于当前单进程，不跨进程共享
- `ProxyController`
  - 每次数据面请求读取当前 `client_ip.*` 配置解析客户端 IP
  - 解析结果用于白名单、模型权限、请求统计、访问日志关联和 LLM trace
  - 每次数据面请求读取当前 `api_keys.enabled`，开启时要求有效 API Key
  - 数据面转发始终从发往上游的 header 中移除下游 `Authorization`
  - 统计完成回调写日志时会带上 `api_key_id`，用于同步累加 key 级用量
  - Codex 完成回调同时写入最终认证文件名、账号 ID 和请求发生时的预计费用
  - 流式 transport 失败和客户端取消在下游已提交后调用统计完成回调；usage 未知时记录 `unknown`，只采集到部分 token 时记录 `partial`
- `LLMRecordingService`
  - 每条启用采集的请求持有独立输入快照、输出字节缓冲和目录快照
  - 活跃采集总量上限为 64 MiB；单条输入与输出分别上限 8 MiB
  - 待写队列上限为 256 条及 64 MiB，使用原生锁协调请求侧入队与写入侧出队
  - 每个目录持有独立分片写入状态和最多 1024 项提示词引用缓存；服务实例标识避免重启覆盖既有文件
- `ModelCatalogService`
  - 每次用户 / API Key 权限管理读取当前 Provider 配置模型和 Codex / Claude OAuth 可用模型
  - Codex OAuth 图片模型和普通 OAuth 模型使用同一显式权限列表语义
  - 不缓存模型目录，OAuth 模型变化后管理端重新加载即可出现在权限选择列表
- `ModelMappingService`
  - 每次路由和管理查询读取当前 Provider / OAuth 文本模型目录，不缓存目标可用性
  - 映射策略、目标人工启用状态、故障冷却、自动禁用错误和当前目标保存在 SQLite
  - `highest_priority` 在每次请求中重新比较正常候选，高优先级目标恢复后立即参与选择
  - `sticky_failover` 在当前目标仍正常可用时保持流量，当前目标不可用时重新按优先级选择
  - 接收 Codex OAuth 额度确认恢复通知，只清理由 `codex_quota_exhausted` 产生的对应文本或图片目标冷却
  - 正常候选为空时，排除有效 429 冷却目标后按最高优先级兜底；其余人工禁用、自动禁用和故障冷却允许参与，兜底目标在当前请求失败后不重复调用
- `CodexOAuthService`
  - 每次 token / quota / models 请求读取当前 `oauth.proxy_mode`、`oauth.proxy` 与 `oauth.verify_ssl`
  - 维护 OAuth PKCE 临时会话、Codex 账号配额禁用状态、认证文件配额刷新锁与 Codex 配额后台刷新 greenlet；后台任务按每小时周期和已知额度窗口重置时间调度
  - 在 `data/oauth/codex/.state/auth_files.json` 持久化认证文件人工禁用状态、额度禁用截止时间、配额、最近一次模型代理状态、最近成功认证文件和七天用量窗口基线
  - 进程内记录当前粘滞认证文件和主动用量刷新限频；认证文件首次进入粘滞使用段时同步刷新额度起点，成功请求后延迟 60 秒刷新终点，持续使用时最多每 10 分钟刷新一次
  - 在 `data/oauth/codex/models.json`、`data/oauth/codex/image_models.json` 和 `data/oauth/codex/image_settings.json` 持久化本地文本模型目录、图片模型目录和默认图片模型
- `ClaudeOAuthService`
  - 每次 token / models 请求读取当前 `oauth.proxy_mode`、`oauth.proxy` 与 `oauth.verify_ssl`
  - 维护 OAuth PKCE 临时会话
  - 认证文件保存在 `data/oauth/claude/`
  - 在 `data/oauth/claude/.state/auth_files.json` 持久化认证文件人工禁用状态、最近一次模型代理状态与最近成功认证文件
- `CodexProxyService`
  - 每次 Codex 数据面请求读取当前 `oauth.proxy_mode`、`oauth.proxy` 与 `oauth.verify_ssl`
  - 标准 Responses 请求按客户端工具、模型、账号计划和默认图片模型决定是否补齐 `image_generation` 工具
  - 独立 Images 请求直接使用指定或默认的图片模型，允许文本模型目录为空，按返回的图片模型和用量更新统计
  - 使用内置日期化价格快照按响应模型优先估算单次 API 美元等价费用；未知模型或不完整 Token 用量不产生费用值
  - 当前价格快照日期为 `2026-12-13`，数据源为 OpenAI 官方 API 价格表，内置数据位于 `src/config/openai_model_catalog.json`
- `ClaudeProxyService`
  - 每次 Claude 数据面请求读取当前 `oauth.proxy_mode`、`oauth.proxy` 与 `oauth.verify_ssl`

#### 内置 HTTP 监听切换

```mermaid
sequenceDiagram
    participant UI as SettingsPage
    participant API as WebController
    participant Settings as SettingsService
    participant Runtime as ListenerRuntime
    participant Config as ConfigManager
    participant Old as Old WSGIServer
    participant New as New WSGIServer
    UI->>API: PUT basic / server
    API->>Settings: validate and acquire config write lock
    Settings->>Runtime: prepare host and port
    Runtime->>New: bind candidate socket
    alt bind succeeds
        Settings->>Config: atomically persist config
        Runtime->>New: start accepting
        Runtime->>Old: close listener, retain active handlers
        API-->>UI: applied + access URL when identifiable
        UI->>UI: show confirmation, then navigate
        Old-->>Old: finish active responses and close connections
    else bind or persistence fails
        Runtime->>New: release candidate socket
        API-->>UI: error, retain old listener
    end
```

Application 在独立停止事件上等待；切换期间复用 Flask 应用、服务实例与认证会话。候选监听启用失败时，SettingsService 在配置写锁内回写原配置，ListenerRuntime 保留旧监听。监听协程统一由进程级 Pool 跟踪，切换使用 close 排空连接，应用退出时统一结束剩余协程。

### 3.3 Control-Plane Model Mapping Management

模型映射页始终提供顶层 `模型映射` 导航项。页面按映射级启用状态展示“已启用”和“已禁用”表格，支持组内拖拽排序、复制、勾选导出、勾选批量删除和映射级启停。批量删除使用行内二次确认，并在确认后一次删除选中的映射。复制项插入到源映射下方，只复制映射定义，不复制当前目标、冷却和自动禁用等运行状态。弹窗维护映射 ID、目标选择策略、故障冷却秒数和目标列表；目标模型通过可搜索下拉选择，并可设置优先级、启用状态、拖拽顺序或删除。选择策略、优先级和故障冷却使用统一的说明卡片，支持悬停、点击、键盘焦点、关闭按钮和视口自动定位；选择策略说明两种策略，优先级说明排序和兜底规则，故障冷却说明临时冷却、自动禁用和请求级切换规则。人工禁用和自动禁用目标都显示“禁用”标签；人工禁用提示显示“手动禁用”，自动禁用提示展示最近一次失败的状态码和错误内容。重新启用并保存映射会清除该目标的运行故障状态。目标模型候选包含当前已启用 Provider 的运行时模型、Codex OAuth 文本和图片本地模型目录、Claude OAuth 本地模型目录；已禁用 Provider 的模型不进入候选。导入模型映射时保留当前目录中不存在的目标模型 ID，并在页面中标记为不可用。

页面与 API：

- `GET /model-mappings`
- `GET /api/model-mappings`
- `POST /api/model-mappings`
- `PUT /api/model-mappings/order`
- `GET /api/model-mappings/targets`
- `GET /api/model-mappings/<mapping_id>`
- `PUT /api/model-mappings/<mapping_id>`
- `DELETE /api/model-mappings/<mapping_id>`
- `POST /api/model-mappings/<mapping_id>/copy`
- `POST /api/model-mappings/<mapping_id>/enable`
- `POST /api/model-mappings/<mapping_id>/disable`
- `POST /api/model-mappings/<mapping_id>/targets/toggle`
- `POST /api/model-mappings/export`
- `POST /api/model-mappings/import`
- `POST /api/model-mappings/batch`

SQLite 表：

- `model_mappings` 保存映射 ID、映射级启用状态、显示顺序、目标选择策略和默认故障冷却秒数
- `model_mapping_targets` 保存目标模型、优先级、人工启用状态和同优先级顺序
- `model_mapping_target_runtime` 保存自动禁用、冷却截止时间、最近状态码和错误摘要
- `model_mapping_runtime` 保存当前目标；`sticky_failover` 使用该值保持目标，`highest_priority` 使用该值展示最近选择

已启用的映射 ID 可以与当前 Codex OAuth 文本、Codex OAuth 图片或 Claude OAuth 文本模型 ID 重复；创建和更新都允许使用同名 ID，数据平面按自定义映射路由。已禁用映射保留定义、目标顺序和模型权限记录，不参与路由或可用模型目录。`/v1/models` 将生效的同名条目标记为模型映射，并保留映射能力信息。底层目标从目录消失时标记为不可用，编辑器支持重新选择模型 ID 或删除目标；原 ID 保留期间维持原优先级和启停状态。弹窗中的目标行直接删除，编辑内容在保存后生效；整条映射的删除操作保留行内确认。

目标行的性能测试复用 `POST /api/providers/test-models`，展示可用性、首字延迟、TPS 和错误详情。测试使用所选 Provider 的配置、真实上游模型 ID 和 Auth Entry；Auth Group 默认选择首个启用条目，支持在行内调整测试凭据。该测试能力面向 Provider 目标；OAuth 目标使用对应调用接口验证。测试结果仅保留在当前编辑弹窗中，与映射的启停、冷却和自动禁用状态独立。更换模型 ID、删除目标行或关闭弹窗时清理测试状态，已失效请求的结果不回填到新目标。

Provider、模型映射、API Key、用户、Auth Group 运行态和统计表使用共享 `UiTable`。列宽独立调整，表格超出容器时内部横向滚动；配置 `storageKey` 的表格将列宽持久保存至 `table-widths:*`，其余表格使用当前组件内状态。表头分隔条支持鼠标拖动和键盘左右键。Provider 弹窗模型使用同一表格，映射目标使用 `UiSortableList`；两者均使用稳定行 ID、拖动和上下移动按钮。

统计表启用 `adaptive`，组件内测量表头与当前已加载内容的固有宽度。IP 列按最长地址保留完整单行，请求、映射与响应模型三列分别在表头下限与内容所需宽度之间伸缩，短列达到内容宽度后停止扩张；未手动调整的数值列分配剩余空间，使表头、数据行与合计行至少铺满容器。测量值仅保留在组件内存中，刷新、筛选与翻页时重新计算；手动列宽优先，双击列边界恢复自动分配。

### 3.4 Provider Runtime Contract

Provider 公共配置字段只有：

- `name`
- `enabled`
- `api`
- `source_format`
- `api_key`
- `auth_group`
- `proxy_mode`
- `proxy`
- `timeout_seconds`
- `max_retries`
- `verify_ssl`
- `force_upstream_stream`
- `safe_desensitization_enabled`
- `model_list`
- `hidden_model_list`
- `hook`

其中：

- `source_format`
  - 上游真实协议
- `proxy_mode`
  - 支持 `direct` / `system` / `custom`
  - `direct` 明确绕开环境代理，`system` 使用进程环境代理，`custom` 使用 `proxy`
- `proxy`
  - 仅在 `proxy_mode=custom` 且非空时生效，`custom` 空值按直连执行
  - 自定义代理 URL 中 userinfo 的账号密码会在保存时规范化转义
- `max_retries`
  - 表示一次 Provider 上游操作允许的最大尝试次数，包含首次尝试
  - 默认值为 `3`
  - 值为 `1` 时只执行一次上游尝试
  - 流式 transport 异常只在下游响应提交前进入下一次尝试
- `force_upstream_stream`
  - 下游非流式请求使用上游流式请求，并在代理进程内聚合为非流式响应
- `safe_desensitization_enabled`
  - 默认值为 `false`
  - 启用后，普通 Provider 数据面请求体在 translator 前执行规则型敏感信息替换
  - 请求级占位符映射保存在当前请求内，普通响应、聚合响应、流式响应和上游错误响应在下游编码前恢复占位符
  - 规则覆盖结构化字段和文本中的密码与中英文口令赋值（含环境变量风格）、AK/SK、Token、常见云厂商与 SaaS 密钥前缀、Authorization、Cookie、私钥与 SSH 公钥、连接串内嵌凭据、Webhook URL、CLI 密码参数、邮箱、手机号、身份证号、银行卡号和 IP 地址
- 系统设置 `oauth.safe_desensitization_enabled`
  - 默认值为 `false`，在 `/settings` OAuth 区域或配置文件中切换
  - 开启后，Codex / Claude OAuth 数据面（含图片生成请求）在上游请求前执行同样的规则型脱敏与响应恢复；Claude 链路在重签 `cch` 前完成脱敏，保证签名覆盖实送请求体
- 模型映射 `safe_desensitization_enabled`
  - 默认值为 `false`，在模型映射编辑页切换，随映射定义持久化在 SQLite
  - 开启后，经该映射路由的请求强制脱敏，无论目标 Provider 或 OAuth 是否开启
- `hook`
  - 路径固定相对项目根目录 `hooks/`
  - 管理 API 输出和配置写入只保留本机存在且位于 `hooks/` 下的 hook 文件路径

历史配置载入时会自动删除 `target_format`、`target_formats` 和 `transport` 并回写配置文件，用于兼容迁移窗口内的旧配置。
历史 Provider / OAuth 配置缺少 `proxy_mode` 时也会在载入阶段自动回写：有 `proxy` 的配置补为 `custom`，没有 `proxy` 的配置补为 `direct`。

没有公共 `transport` 或 `stream_format` 字段；Provider 上游传输固定由 HTTP executor 处理。

Hook 运行时上下文还会暴露最小重试状态：

- `retry`
- `auth_group_name`
- `auth_entry_id`
- `last_status_code`
- `last_error_type`

其中 `last_error_type` 使用 `HookErrorType` 枚举，当前值为：

- `TIMEOUT`
- `CONNECTION_ERROR`
- `TRANSPORT_ERROR`

### 3.5 Internal Stream Detection

流式识别完全是内部实现细节：

- HTTP `Content-Type = text/event-stream`
  - 按 SSE JSON 处理
- HTTP `Content-Type` 含 `ndjson/jsonl`
  - 按 NDJSON 处理
- 其他
  - 按非流式处理
- 如果请求声明为流式，但首块看起来像 SSE
  - 触发首块探测兜底

这层能力保留在 executor / decoder 中，不暴露给用户配置。

#### Stream Commit And Completion

首个非空、已经完成目标协议编码的下游字节定义流提交边界。上游 HTTP 状态和原始上游 chunk 不定义该边界。

普通 Provider 提交前的 `RequestException` 和 `OSError` 会返回 `max_retries` 控制的 Provider 尝试循环。Codex / Claude OAuth 的同类异常会返回认证文件候选循环。提交后的 transport 异常通过当前下游协议结束流：

| downstream protocol | 流内错误输出 |
| --- | --- |
| `openai_chat` | OpenAI 兼容 error JSON data block，随后发送 `[DONE]` |
| `openai_responses` | `response.failed` |
| `claude_chat` | `event: error` |

目标协议终止事件已经发出时，后续 HTTP framing 异常保持逻辑完成状态。客户端取消会关闭上游响应并释放 Auth Group inflight；下游已经提交时写入带有 `usage_status` 的请求日志，但不把取消请求标记为成功流完成。

Codex / Claude OAuth 流分别以 `response.completed` / `response.done` 和 `message_stop` 作为成功终止事件。缺少这些事件的 EOF 按未完成流处理：提交前进入下一认证文件候选，提交后发送下游协议错误事件并记录当前认证文件失败。普通 Provider 保持现有协议兼容收尾行为。

### 3.6 Runtime Trace Logging

当 `logging.llm_request_debug_enabled = true` 时：

- 应用会写入 `logs/llm_request_trace.log`
- 与 `app.log`、`access.log` 分离
- `ProxyTraceLogger` 在格式化下游请求、上游请求、上游响应和下游响应时，忽略头名大小写，将认证、API Key、Cookie、Token 类 HTTP 头的完整值替换为 `[REDACTED]`。当前 `auth_groups` 配置中全部条目的头名也纳入屏蔽范围，包含停用条目；每次写入读取当前配置，无额外运行时缓存。
- 屏蔽作用于日志副本，实际转发报文与普通诊断头保留原值。URL 查询参数和正文仍可能包含敏感信息。
- Provider 流式响应在上游和下游各保留最多 1 MiB 调试正文，超过时追加一次 `[Stream trace truncated]`。该缓冲独立于转发、统计和训练记录。
- 采用相同的滚动策略：
  - `RotatingLogHandler`，继承 `RotatingFileHandler`，使用 UTF-8 和 LF
  - `maxBytes = 10 MiB`
  - `backupCount = 3`
- `app.log`、`access.log`、trace 文件和控制台输出共用有界运行日志队列，由专用原生线程消费。
- 队列上限为 10000 条及约 16 MiB 的消息与记录字典；达到上限时丢弃新运行日志，消费线程记录丢弃数量。数据库请求明细和统计使用独立的事务持久化链路。
- 运行日志队列使用原生可重入锁保护容量计数，支持同一线程的 GC 清理回调再次入队；消息元组在取得队列锁前构造。
- 请求侧 `AsyncLogHandler` 格式化独立记录并直接入队，线程同步由 `LogQueue` 承担；文件与控制台 handler 的原生锁由消费线程使用。
- 请求侧 handler 使用无操作锁对象，兼容 Python 3.12 的显式 `acquire/release` 与 Python 3.14 的锁上下文协议；格式化和入队阶段不持有额外互斥锁。
- 日志重载和正常退出会排空已入队记录，再关闭文件句柄。进程被强制终止时，队列中的运行日志可能尚未落盘。

### 3.7 LLM Data Recording

当 `llm_recording.enabled=true` 时，Chat、Responses 和 Messages 路由在鉴权与请求合法性检查后创建采集上下文。图片生成、图片编辑和 Responses compact 不进入该链路。每个客户端请求只生成一条记录，Provider 内部重试、OAuth 候选切换和模型映射回退不会生成重复样本。

```mermaid
flowchart LR
    Request[并发客户端请求] --> Prepare[通用原生线程池解析路径并复制有界输入]
    Prepare --> Snapshot[请求级有界输入与目录快照]
    Upstream[Provider / Codex / Claude 实际上游调用] --> Models[实际请求与响应模型]
    Models --> Snapshot
    Downstream[最终下游字节] --> Capture[请求级有界输出采集]
    Snapshot --> Queue[有界原生队列，最多 256 条且合计 64 MiB]
    Capture --> Queue
    Queue --> Writer[单个专用原生写入线程]
    Writer --> Parse[三种下游协议聚合与完整性标记]
    Parse --> Prompts[prompts 内容哈希与原子落盘]
    Parse --> Records[records UTF-8 LF JSONL 分片]
    Queue -->|容量不足| Drop[锁内更新丢弃计数]
    Writer -->|写入失败| Drop
    Drop --> Warning[释放采集锁后输出应用日志]
```

- 输入在 Hook 与协议转换前复制，输出在最终下游编码后采集；采集口径不是上游完整原始报文
- `request_model` 使用最终发送请求体的 `model`；`response_model` 只使用上游实际返回值；`upstream_protocol` 使用同一次最终上游调用的协议族，与下游接口协议独立
- Chat 多候选、Responses 原生 output items、Claude 原生 content blocks 保持各自结构；媒体正文与隐藏上下文引用明确标记未完整采集
- system/developer、Responses instructions 和 Claude system 通过内容 SHA-256 去重，提示词先于引用记录落盘
- 记录目录只接受绝对路径；默认关闭不创建目录。新请求读取开关和目录，在途请求使用开始时快照
- 队列、磁盘或权限失败只放弃对应记录并输出有节制英文应用日志，不改变客户端响应
- 采集状态使用原生可重入锁，支持 GC 清理回调结束其他请求的采集；丢弃计数与日志限频状态在锁内更新，应用日志调用在锁外执行
- 首次启动写入线程前先预留队列容量；启动状态保护同线程重入提交，所有记录共用一个消费者
- 正常退出先停止接收请求，再排空记录队列、fsync 并关闭分片，随后关闭应用日志线程；强制终止可能丢失未落盘记录

数据字段、协议表示、内部边界和使用方式见 [LLM 数据记录](llm-recording.md)。

### 3.8 Control-Plane Model Fetching And Testing

Provider 编辑页包含两条控制平面上游探测链路：

- `GET /api/providers/fetch-models`
- `POST /api/providers/test-models`

链路如下：

```text
provider editor form snapshot / mapping target provider snapshot
  -> controller
  -> auth header resolve (api_key or auth_group + auth_entry)
  -> ProviderRuntimeFactory
  -> header_hook
  -> translator.translate_request()
  -> request_guard
  -> usage request enrichment when protocol supports it
  -> executor
  -> decoder
  -> translator.translate_response(openai_chat benchmark view)
  -> metric collector
  -> response outcome with usage status -> LogService -> request_logs / daily_request_stats
  -> modal result table
```

模型拉取链路如下：

```text
provider editor form snapshot
  -> controller
  -> auth header resolve (api_key or auth_group + auth_entry)
  -> fetch_models hook
  -> hook model result or model endpoint inference
  -> optional upstream fetch (/v1/models or /models)
  -> fetched model picker
  -> provider form model table
```

行为约束：

- 这两条都是控制平面能力，不经过下游 `/v1/chat/completions` / `/v1/responses` / `/v1/messages` / `/v1/images/*`
- 测试模型列表中的模型值按真实上游模型 ID 处理，不执行 `{provider_name}/` 路由前缀裁剪
- 两条链路都会使用 Provider 表单快照中的 `proxy_mode`、`proxy` 和 `verify_ssl`
- Provider 编辑页的 `model_list` 采用表格编辑，并以当前前端行状态作为唯一数据源
- Provider 编辑页通过行内和表头可见性按钮维护 `hidden_model_list`；该字段只收窄下游 `GET /v1/models`，不改变运行时模型注册、请求路由、模型测试、权限目录或模型映射候选
- 拉取模型只应用 `fetch_models`；Hook 返回 `None` 时使用内置端点探测
- 内置模型发现按候选地址设置 gevent 总时限，默认 10 秒。模型测试按每次上游尝试设置总时限，默认 1200 秒。两者优先使用表单的 `timeout_seconds`，重试退避独立计时
- 模型测试与代理共用 `iter_stream_bytes`，未分块 HTTP 响应按可用字节增量交给解码器，协议终止事件结束读取
- 测试模型只应用 request-side hook：
  - `header_hook`
  - `request_guard`
- 两条链路都不应用 `response_guard`
- `auth_group` 模式下：
  - 拉取模型必须显式选择 `auth_entry`
  - 测试模型也必须显式选择 `auth_entry`
  - 两者都不经过 `AuthGroupManager.acquire()`
  - 两者都不写运行态冷却、并发、配额
- 首字延迟从 executor 发起上游请求开始，到首个非空正文或推理增量完整到达时记录；请求构建与代理参数准备不计入
- TPS 通过 `utils.request_metrics.output_tps` 计算 `completion_tokens × 1000 / duration_ms`，表示全程平均输出速度，包含首字等待、思考、末尾 usage 和终止事件等待
- 首字接收时间在读取网络数据块时记录，同一数据块的事件共享时间；TPS 从调用上游到完成响应计时，缺少输出用量、输出为零或总时长无效时为空
- 隐藏思考、Responses 思考摘要、Claude redacted thinking 和单数据块使用相同 TPS 公式；输出用量已包含的推理 Token 不重复相加
- 每个成功模型测试写入一条请求历史，包含成功状态、HTTP 状态、流式标记、首字延迟、TPS、总耗时及缓存明细；失败结果不写请求明细和日聚合统计
- 模型测试通过统一 usage 合并器保留缓存读取、缓存写入与已知零值，每次尝试独立收集；日志计时包含模型测试准备与重试，弹窗性能使用本次成功上游尝试
- 上游重试属于同一次模型测试；最终成功时记录一次，最终失败时不记录
- 测试基准请求使用 `stream=true`、`max_tokens=192`，省略 `temperature` 和 `top_p`；GLM Claude 兼容请求使用 `reasoning_effort=low`，对应 `thinking.budget_tokens=2048`，总输出上限包含思考预算和 192 Token 正文额度
- OpenAI Chat 明确返回输出上限字段不兼容的 400/422 时，可在 `max_retries` 总尝试次数内将 `max_tokens` 切换为 `max_completion_tokens` 一次；兼容状态仅存在于当前模型测试的调用内，不跨模型缓存
- 请求历史中的请求模型使用 `{provider_name}/{upstream_model_id}`；未填写 Provider 名称时使用上游模型 ID
- 请求历史使用当前管理请求按 `client_ip` 设置解析出的客户端 IP，并记录上游返回的 usage
- 如果上游成功但未返回 usage：
  - `available = true`
  - `tps = null`
- 批量测试按选中时的行顺序逐条请求，仅锁定正在测试的模型。移除等待行后，队列跳过该行
- 每一条测试结果一返回就立即回填到对应表格行
- 批量测试属于当前页面会话内行为；页面刷新或离开后，尚未开始的后续测试不会继续执行

能力边界：

- 数据平面主代理链路独立于 Provider 编辑页联通性测试链路
- Provider 编辑页提供控制平面的上游模型拉取与性能测试能力

### 3.9 Control-Plane OAuth Management

OAuth 管理页始终提供顶层 `OAuth` 导航项，页面直接展示 Codex 登录、模型目录和认证文件管理。页面初始化只请求 Codex 管理接口，认证文件自动同步按页面可见性和操作状态调度。Claude OAuth 管理能力由 `/api/oauth/claude/*` 接口提供。`oauth.enabled` 默认关闭，因此新配置默认不会展示 OAuth 页签。

页面与 API：

- 页面
  - `GET /oauth`
- API
  - `POST /api/oauth/codex/session`
  - `POST /api/oauth/codex/callback`
  - `GET /api/oauth/codex/models`
  - `POST /api/oauth/codex/models`
  - `POST /api/oauth/codex/models/restore-builtins`
  - `DELETE /api/oauth/codex/models/<model_id>`
  - `GET /api/oauth/codex/image-models`
  - `POST /api/oauth/codex/image-models`
  - `POST /api/oauth/codex/image-models/restore-builtins`
  - `PUT /api/oauth/codex/image-models/default`
  - `DELETE /api/oauth/codex/image-models/<model_id>`
  - `GET /api/oauth/codex/auth-files`
  - `POST /api/oauth/codex/auth-files/export`
  - `POST /api/oauth/codex/auth-files/import`
  - `POST /api/oauth/codex/auth-files/<name>/disable`
  - `POST /api/oauth/codex/auth-files/<name>/enable`
  - `DELETE /api/oauth/codex/auth-files/<name>`
  - `GET /api/oauth/codex/auth-files/<name>/quota`
  - `GET /api/oauth/codex/auth-files/<name>/reset-cards`
  - `POST /api/oauth/codex/auth-files/<name>/reset-cards/consume`
  - `POST /api/oauth/codex/auth-files/<name>/reset-quota`
  - `POST /api/oauth/claude/session`
  - `POST /api/oauth/claude/callback`
  - `GET /api/oauth/claude/models`
  - `POST /api/oauth/claude/models`
  - `DELETE /api/oauth/claude/models/<model_id>`
  - `GET /api/oauth/claude/auth-files`
  - `POST /api/oauth/claude/auth-files/export`
  - `POST /api/oauth/claude/auth-files/import`
  - `POST /api/oauth/claude/auth-files/<name>/disable`
  - `POST /api/oauth/claude/auth-files/<name>/enable`
  - `DELETE /api/oauth/claude/auth-files/<name>`

Codex OAuth 登录链路如下：

```text
Codex OAuth management page
  -> create session
  -> generate PKCE verifier / challenge and state
  -> return auth.openai.com authorization URL
  -> user opens URL and signs in
  -> user pastes full callback URL
  -> token exchange
  -> write data/oauth/codex/*.json
  -> list / manage local Codex text model IDs
  -> list / manage local Codex image model IDs and default image model
  -> list auth file token/status/quota snapshot
  -> manually refresh quota to query wham/usage and wham/rate-limit-reset-credits with the auth file access token
  -> render available reset-credit title and expiry time on one line in the card dropdown
  -> update auth-file filter selection and counts in place while retaining the button nodes
  -> apply a 60-second browser deadline to auth-file-list, quota, and reset-card reads, including response-body reads
  -> schedule reset-card expiry redraws with bounded timer segments and rearm future segments without rebuilding the list
  -> select one reset card
  -> click “使用” to consume the selected credit_id through wham/rate-limit-reset-credits/consume
  -> clear the old local quota state and refresh quota and reset-credit details after a successful consume response
  -> skip duplicate quota refresh when the same auth file is already refreshing
  -> persist quota snapshot or quota error
  -> persist the first-use baseline and current / previous Codex 7-day window boundaries
  -> aggregate request count, tokens, actual saved cost, and full-window estimated value from request_logs
  -> check reset_at on the open page every minute, hide expired windows, refresh due windows through the quota and reset-card APIs, and render the updated snapshot
  -> optional reset local quota snapshot and cooldown state
```


Claude OAuth 管理接口的登录链路如下：

```text
Claude OAuth management API
  -> create session
  -> generate PKCE verifier / challenge and state
  -> return claude.ai authorization URL
  -> user opens URL and signs in
  -> user pastes full callback URL or code#state
  -> token exchange
  -> write data/oauth/claude/*.json
  -> list / manage local Claude model IDs
  -> list auth file token status
```

运行时与存储约束：

- OAuth state、PKCE verifier 只保存在进程内内存中
- 临时 OAuth 会话 TTL 为 10 分钟
- 认证文件保存在 `data/oauth/codex/`
- Claude 认证文件保存在 `data/oauth/claude/`
- 删除认证文件不会直接 `unlink`；Codex / Claude 都会移动到各自认证目录下的 `deleted/` 子目录
- 删除归档文件名前缀为删除时的本地年月日时分秒，例如 `20260605123045_<原文件名>`；如果目标文件已存在，会在扩展名前追加 `-1`、`-2`、`-3`
- Codex 认证文件名沿用 CLIProxyAPI 规则：普通账号为 `codex-{email}-{plan}.json`，team 账号为 `codex-{account_id_sha256前8位}-{email}-team.json`
- Claude 认证文件名沿用 CLIProxyAPI 规则：`claude-{email}.json`
- Codex 文本模型目录缓存在 `data/oauth/codex/models.json`，文件内容只保存模型 ID 字符串数组
- Codex 图片模型目录缓存在 `data/oauth/codex/image_models.json`，文件内容只保存模型 ID 字符串数组
- Codex 图片模型设置缓存在 `data/oauth/codex/image_settings.json`，当前保存默认图片模型 ID
- Claude 模型目录缓存在 `data/oauth/claude/models.json`，文件内容只保存模型 ID 字符串数组
- 认证文件的人工禁用状态、最近配额、配额错误、数据面使用状态、最近成功认证文件以及当前和上一七天窗口基线保存在 `data/oauth/codex/.state/auth_files.json`
- `request_logs` 为 Codex 请求保存最终 `auth_file_name`、稳定 `auth_account_id` 和请求发生时的 `estimated_cost_usd`；历史价格变化不重算已保存费用
- 当前窗口从认证文件首次接管时的上游 `used_percent` 建立基线；本地消耗占比为“当前已用百分比减首次基线”，等价于“首次剩余额度减当前剩余额度”
- 当前和上一窗口的满额度预计价值分别使用“窗口内本地累计费用 × 100 ÷ 窗口内本地消耗占比”；消耗占比不大于零、Token 不完整或模型价格未知时不显示金额
- 配额刷新确认已使用窗口的 `reset_at` 后移或 `used_percent` 显著下降时切换窗口；基线和最近用量均为零、且原重置时间尚未到达时，重置时间后移只更新当前窗口并保留记账起点与上一窗口
- 新窗口优先使用 `reset_at - limit_window_seconds` 作为边界；推算边界不晚于上次观测时间时使用本次观测时间，上一窗口只保留一份
- OAuth 卡片始终显示当前窗口的请求数、Token、累计 API 等价费用和按窗口时长标注的满额度预计价值（如“5 小时预估”“7 天预估”）；上一窗口存在请求或 Token 时显示同一组数据，只有 Token 使用 `K/M/B` 缩写
- Claude 认证文件的人工禁用状态、最近一次数据面使用状态和最近成功认证文件保存在 `data/oauth/claude/.state/auth_files.json`
- 认证文件列表会把候选筛选结果和触发原因作为状态显示；最近一次数据面错误摘要单独作为信息显示
- OAuth 页面为启用的认证文件显示禁用按钮，为禁用的认证文件显示启用按钮；禁用文件块使用灰态显示，并可通过顶部“禁用”筛选快速定位
- OAuth 页面认证文件列表依次按已保存快照确认有额度、非禁用、`pro`、`prolite`、`plus`、`free`、其他套餐和认证文件名升序排列；每页最多展示 50 个，支持多文件导入、全选后批量启用、批量禁用、批量刷新额度和重置卡、卡片内选择并使用重置卡、ZIP 导出和批量归档删除
- 手动刷新或额度到期自动刷新时，同时查询 `wham/usage` 和 `wham/rate-limit-reset-credits`；页面加载不获取重置卡
- 重置卡下拉框在同一行显示名称和过期时间，选中态与展开项使用一致间距；控件宽度最大为 280px；过期卡由页面本地定时隐藏，不触发额外上游请求
- “使用”提交所选重置卡 ID；上游返回 `reset` 或 `already_redeemed` 后刷新额度和重置卡明细
- 最近一次成功获取的重置卡列表持久化到 `data/oauth/codex/.state/auth_files.json`；页面刷新只读取该快照，额度刷新才更新它
- 认证失败状态下保留重置卡快照用于展示，前端禁用选择和消费，后端消费接口拒绝失效认证文件
- OAuth 页面导入认证文件时支持选择多个 JSON 文件或多个 ZIP 包；ZIP 必须是导出 API 生成的根目录 JSON 文件结构；每个 JSON 都会校验 provider 类型、access token、email 和过期时间，合法才写入认证目录
- OAuth 页面导入完成后按导入结果 toast 提示成功数量和失败数量
- OAuth 页面导出选中认证文件时调用导出 API，单个文件也会以 ZIP 下载
- OAuth 页面删除认证文件前会用气泡确认，确认后调用删除 API 把文件移动到 `deleted/`
- 同名 OAuth 登录和认证文件导入会更新认证内容并保留人工禁用状态；只有显式启用或删除文件会清除该禁用约束
- Codex 文本模型 ID 由用户在 OAuth 页面维护，初始目录包含项目内置常用 Codex 文本模型 ID
- Codex 图片模型 ID 由用户在 OAuth 页面维护，初始目录包含项目内置常用 Codex 图片模型 ID
- Codex 图片默认模型由用户在 OAuth 页面对应图片模型项中设置；先使用目录中有效的用户默认值，再使用内置默认图片模型 `gpt-image-2`，目录中不存在时使用图片模型目录第一项
- Codex 文本模型和图片模型都支持添加内置模型；添加操作只追加缺失的项目内置模型 ID，不删除用户自行添加的模型 ID
- Claude 模型 ID 通过 `/api/oauth/claude/models` 接口维护，默认列表为空
- OAuth 页面提供 `router-for-me/models` 仓库的 `models.json` 与 `https://models.router-for.me/models.json` 作为外部参考链接，不自动拉取
- Codex 查询配额时直接使用认证文件当前的 access token，不执行 token 刷新或认证失败后的刷新重试
- Codex 配额查询的代理优先级为认证文件 `proxy_url`、全局 OAuth 代理设置、直连
- Codex 访问令牌优先采用 JWT 的 `exp`，其次使用令牌响应的 `expires_in`，缺少两者时使用 8 天刷新周期。实际选中的账号在 JWT 到期前 5 分钟内提前刷新，锁内重读凭据。缺少 JWT 到期时间时按已存到期时间和最近刷新时间调度
- Codex 数据面请求遇到 401 或认证类错误时，如果认证文件存在 refresh token，会先刷新认证文件并使用当前认证文件重试一次
- Codex access token 过期和认证失败后的刷新共用单账号进程内锁；锁内重读认证文件，其他请求已更新有效 token 时直接复用；认证失败刷新携带本次被拒绝的 access token，当前 token 与它相同时执行交换
- Codex 各账号分别维护 token 刷新锁，不同账号的 token 交换可以并行执行；token 刷新锁与额度查询锁分别维护
- Claude OAuth 数据面请求前如果认证文件 access token 已过期，且存在 refresh token，会先刷新认证文件
- Codex / Claude 候选列表仍会按请求重建；人工禁用的认证文件不会进入候选列表；其余文件默认按认证文件修改时间倒序排列，最近一次真实请求成功的认证文件如果未被过滤，会被提升为第一候选
- Codex 候选认证文件进入新的粘滞使用段时会在真实模型请求前查询一次 `wham/usage`；同一粘滞使用段不按请求重复查询，服务重启后的第一次使用会重新查询
- 禁用状态作用于后续候选列表构建；已经选中或已经发往上游的请求继续完成
- 同一个认证文件的配额刷新使用单账号锁；手动及后台重复刷新非阻塞返回跳过结果，请求首次准备可以协作等待。账号准备使用单账号准备锁，等待配额锁和网络期间保持共享状态锁释放；其他账号可以独立准备
- Codex 额度耗尽和人工重置维护进程内版本号，配额查询记录开始版本，旧查询结果不能覆盖查询期间产生的新冷却；数据面成功保留仍有效的冷却。恢复回调在配额锁释放后执行
- Codex 令牌刷新总截止时间为 45 秒。授权码交换、配额、重置卡和 Claude OAuth 令牌请求的总截止时间为 30 秒，包含代理风险确认与重试
- Codex 认证文件的 `reset-quota` 会清除本地配额快照、配额错误和持久化额度禁用；该操作不重置 OpenAI / ChatGPT 上游真实额度，也不清除认证失败状态
- 如果认证文件 access token 已过期且缺少 refresh token，请求候选筛选不会直接跳过；系统会先用当前 access token 尝试请求一次，再按上游返回的认证、配额或其他错误决定后续状态
- Codex 配额后台刷新任务随应用启动，第一轮在启动后 1 小时触发；每轮刷新所有未标记为认证失败、类型合法且包含 access token 的 Codex 认证文件，每个文件之间间隔 10 秒
- 配额刷新会同步持久化额度禁用状态：Codex 窗口耗尽时记录自动恢复截止时间，恢复可用时立即清除该状态
- Codex 数据面请求成功后，如果本地配额快照中的 Codex 窗口重置时间已经到期，会最佳努力刷新该认证文件的前端配额快照；刷新失败不会阻断本次模型响应
- Codex 数据面请求成功后会为当前粘滞认证文件调度一次延迟 60 秒的配额刷新，同一认证文件的主动用量刷新间隔不小于 10 分钟；刷新在后台执行，不增加模型响应等待时间
- Codex 数据面请求收到上游额度耗尽响应后，会立即真实刷新该认证文件的配额快照；刷新结果写入 OAuth 页面展示数据，刷新失败写入配额错误且不阻断候选账号切换
- Codex HTTP 400 或 429 响应中的 `error.type` 或顶层 `type` 为 `usage_limit_reached` 时进入套餐额度耗尽流程；普通 429、临时限流和缺少明确额度信号的响应保留上游错误、`Retry-After`，并按已有数据面流程尝试其他候选账号
- 认证类错误会持久显示为认证失败并参与候选过滤；重新 OAuth 登录、token 刷新成功或后续真实请求成功后会清除该状态
- OAuth 顶层导航项常驻，页面开关使用 `oauth.enabled` 控制数据面目录与新请求路由
- token 交换、token 刷新与 OAuth 数据面代理使用 OAuth 网络管理弹窗维护的 `oauth.proxy_mode`、`oauth.proxy` 和 `oauth.verify_ssl`；Codex 配额查询在认证文件没有 `proxy_url` 时使用该网络管理
- Codex 额度相关默认值维护位置：
  - `src/services/codex_oauth_service.py`：`CODEX_QUOTA_AUTO_REFRESH_INTERVAL_SECONDS=3600`、`CODEX_QUOTA_AUTO_REFRESH_FILE_DELAY_SECONDS=10`、`CODEX_USAGE_ACTIVE_REFRESH_INTERVAL_SECONDS=600`、`CODEX_USAGE_ACTIVE_REFRESH_DELAY_SECONDS=60`
  - `frontend/src/features/oauth/quota.ts`：`OAUTH_SYNC_INTERVAL_MS=60000`、`MAX_TIMER_DELAY_MS=2**31-1`；远期重置卡过期时间按该单段上限分段等待
  - `frontend/src/api/oauth.ts`：`OAUTH_READ_TIMEOUT_MS=60000`，覆盖认证文件列表、额度和重置卡读取；单账号刷新的两个串行读取分别适用该超时
- OAuth 批量手动刷新在启动时固定认证文件列表，并按所选顺序串行处理；后续筛选变化只影响展示与选择，不改变本轮范围。页面隐藏、当前为 Claude 页签或存在互斥操作时跳过自动同步
- Codex 后台任务的下一次唤醒取周期刷新与已知窗口 `reset_at` 中较早的时间；后台查询跳过无效 JSON、类型错误、缺少 access token 和已标记认证失败的文件
- Codex 数据面请求在下游流提交前遇到上游错误或请求失败时，会记录当前认证文件信息并尝试下一个候选认证文件，直到成功或候选耗尽
- Codex 数据面请求在下游流提交后遇到 transport 失败时，会记录当前认证文件失败并发送下游协议错误事件，当前流不切换认证文件
- Codex 数据面请求被客户端取消时会关闭上游响应，不更新当前认证文件成功或失败状态
- Claude OAuth 数据面请求会在转发 Anthropic Messages 前按 CPA 请求方式重签已有 Claude Code billing header 的 `cch`
- 普通 Provider 如果 `source_format=claude_chat`，也会在上游 body 已有 Claude Code billing header 时重签 `cch`；不会主动生成 billing header
- Claude 数据面请求在下游流提交前遇到上游错误或请求失败时，会记录当前认证文件信息并尝试下一个候选认证文件，直到成功或候选耗尽
- Claude 数据面请求在下游流提交后遇到 transport 失败时，会记录当前认证文件失败并发送下游协议错误事件，当前流不切换认证文件
- Claude 数据面请求被客户端取消时会关闭上游响应，不更新当前认证文件成功或失败状态
- 出站 HTTP 请求遇到代理风险确认页时，会自动确认一次并重试原请求；自动确认失败或重试后仍被拦截时，返回 `proxy_warning_required` 和确认页 URL
- Codex 数据面请求在刷新重试后仍遇到 401 或认证类错误时，会将当前认证文件标记为认证失败，后续请求优先跳过
- Claude 上游返回 401 或认证类错误时，会将当前认证文件标记为认证失败，后续请求优先跳过
- OAuth 登录、文件、配额、模型目录与默认图片模型管理属于控制平面
- Codex / Claude 模型代理属于 `/v1/*` 数据平面，但不进入 Provider 路由或 Auth Group 选择流程
- Codex 图片生成和图片编辑接口属于 `/v1/*` 数据平面，使用 Codex OAuth 认证文件和图片模型目录，不进入 Provider 路由或 Auth Group 选择流程

### 3.10 Control-Plane API Key Management

API Key 管理页始终提供顶层 `API Key` 导航项。`api_keys.enabled` 默认关闭，新配置不要求下游请求携带 Key；页面总开关启用后即时执行认证。

页面与 API：

- 页面
  - `GET /api-keys`
- API
  - `GET /api/api-keys`
  - `POST /api/api-keys`
  - `GET /api/api-keys/<key_id>`
  - `PUT /api/api-keys/<key_id>`
  - `DELETE /api/api-keys/<key_id>`
  - `POST /api/api-keys/<key_id>/toggle`

创建与存储约束：

- 新建 key 使用 `sk-` 前缀随机字符串
- 明文 key 保存在 SQLite 中；管理端列表提供显示、隐藏与复制按钮，明文单行显示，列宽不足时表格内部横向滚动
- 创建和编辑都可以设置名称、模型权限、累计 Token 配额、启用状态、最大并发数、请求/分钟和请求/天
- SQLite `api_keys` 表保存：
  - `api_key`
  - `key_hash`
  - `key_prefix`
  - `key_suffix`
  - `enabled`
  - `model_permissions`
  - `token_limit_k`
  - `max_concurrency`、`request_quota_per_minute`、`request_quota_per_day`
  - `request_minute`、`minute_request_count`、`request_day`、`day_request_count`：最近自然分钟与自然日的准入计数
  - 累计请求数与 token 用量
  - 创建、更新和最近使用时间
- `model_permissions='*'` 表示允许全部模型
- 显式模型权限以 JSON 数组保存，Provider 模型使用 `{provider}/{model}` 路由 key，OAuth 模型使用原始模型名
- `token_limit_k=NULL` 表示不限额；非空时单位为 k，最小有效值为 `1`，按 `api_keys.total_tokens` 计量
- 三个请求限制字段为 `NULL` 时不限制；非空值为 `1–2147483647` 的整数，更新时省略字段保留原值，显式 `null` 清空限制
- Provider 模型变化后，`Application.reload_providers()` 会按当前模型权限目录同步清理 API Key 显式授权中已经不存在的模型

数据面 API Key 鉴权链路如下：

```text
/v1 request
  -> resolve client IP
  -> registered user lookup by client IP
  -> optional Chat whitelist admission (registered + enabled)
  -> optional API Key lookup by hash
  -> request body model validation
  -> provider / OAuth model lookup
  -> model permission check for registered users
  -> API Key model permission check
  -> API Key token limit check
  -> API Key concurrency check + atomic minute/day request reservation
  -> upstream proxy
  -> release concurrency slot on completion / exception / stream close
  -> statistics completion callback
  -> request log insert
  -> API Key usage counter update
```

行为约束：

- `api_keys.enabled=false`
  - 数据面不要求下游 key
  - API Key 管理页保持可见，可编辑记录与重新开启认证
- `api_keys.enabled=true`
  - `/v1/chat/completions`、`/v1/responses`、`/v1/responses/compact`、`/v1/messages`、`/v1/images/generations`、`/v1/images/edits` 和 `/v1/models` 必须携带有效且启用的 key
  - 支持 `Authorization: Bearer sk-...`
  - 支持 `X-API-Key`
  - 缺少 key 返回 `missing_api_key`
  - key 不存在或已停用返回 `invalid_api_key`
  - key 无权访问请求模型返回 `api_key_model_not_allowed`
  - key 的累计 `total_tokens` 已达到 `token_limit_k * 1000` 时返回 `api_key_token_limit_exceeded`
- 用户模型权限：
  - 按客户端 IP 解析已登记用户，无论 Chat 白名单是否开启均执行其模型权限限制
  - Chat 白名单关闭时，未登记 IP 不受用户模型权限限制，已登记用户的 whitelist_access_enabled 不参与准入
  - Chat 白名单开启时，未登记 IP 或 whitelist_access_enabled=0 返回 ip_not_whitelisted
  - API Key 管理开启时，已登记用户与 key 的模型权限都必须允许请求模型，`/v1/models` 只返回两者交集
- 请求限速：
  - `ApiKeyService` 按 key ID 使用协作锁保护准入和归还。其他 key 的并发名额归还可独立完成，活跃操作与释放回调持有对应锁
  - `ApiKeyRepository.reserve_request()` 在 SQLite `BEGIN IMMEDIATE` 事务内读取启用状态和限额，结合当前在途数量检查并发、分钟与每日配额。准入成功时同步递增自然分钟和自然日两个周期的计数
  - 周期使用服务器本地自然分钟与自然日，重启和修改限制保留当前周期计数；并发状态随进程重启释放，适用单进程部署
  - 通过鉴权、模型与权限检查后，每个客户端推理请求准入一次；跨模型共享限制，上游失败计入，Provider、OAuth 和模型映射内部重试不重复计数
  - 鉴权或准入失败不消耗次数，`/v1/models` 查询不进入限速；累计 Token 用量继续由完成回调记录
  - `ProxyController` 在普通请求结束或异常时释放并发；流式响应的迭代结束、异常与 `close()` 共用幂等释放，首块尚未消费时关闭也释放
  - 达到上限返回 `429` 与 `Retry-After`，错误码分别为 `api_key_concurrency_limit_exceeded`、`api_key_minute_limit_exceeded`、`api_key_day_limit_exceeded`；Claude 使用既有协议错误格式
- Auth Group 继续按上游条目控制并发、429 冷却和分钟/每日请求次数。Token 用量用于统计；历史 `token_quota_per_minute`、`token_quota_per_day` 兼容读取且忽略，规范化保存与导出省略这两个字段
- 统计完成回调执行后：
  - `request_logs.api_key_id` 记录本次使用的 key
  - `request_logs.target_model_id` 记录模型映射实际命中的目标模型，未经过模型映射的请求为空
  - `request_logs.usage_status` 与 `daily_request_stats.usage_status` 标记 usage 为 `known`、`partial` 或 `unknown`
  - `request_logs` 记录缓存读取 Token、缓存写入 Token 和缓存 usage 状态
  - `daily_request_stats` 按日期、IP、请求模型、映射目标模型和响应模型聚合
  - `daily_request_stats` 累加缓存读取 Token、缓存写入 Token，以及缓存 usage 已知请求的完整输入 Token
  - `api_keys.total_request_count`
  - `api_keys.prompt_tokens`
  - `api_keys.completion_tokens`
  - `api_keys.total_tokens`
  - `api_keys.last_used_at`
  - 这些字段与请求日志在同一 SQLite 事务中更新

`request_logs` 和 `daily_request_stats` 的 token 数值在无法从上游得到 usage 时保持为零，`usage_status=unknown` 保留“未提供 usage”的事实；聚合行混合不同状态时使用 `partial`。缓存字段使用独立的 `cache_usage_status`，上游显式返回零缓存 Token 时状态为 `known`，上游没有返回缓存字段时状态为 `unknown`。

缓存命中率按 `SUM(cache_read_input_tokens) / SUM(cache_known_prompt_tokens)` 计算。`cache_known_prompt_tokens` 只包含缓存 usage 已知请求的完整 prompt/input Token，混合已知和未知请求时未知请求不进入分母；没有有效分母时命中率为空，已知且缓存读取为零时命中率为 `0%`。

统计管理页面使用概览、用量和请求明细三个视图。用量按来源与模型交叉、完整请求流向、响应模型、IP、用户或 API Key 分组；来源与模型交叉、请求模型用量和请求明细的表格与 Excel 分列展示请求模型、映射模型和响应模型。概览提供核心汇总指标与通栏的请求量、Token、成功率、缓存命中率趋势，默认展示 Token，模型筛选与请求明细共用，模型维度统计位于用量页。`GET /api/statistics/overview` 经 `WebController`、`LogService`、`LogRepository` 调用 `statistics_queries`，在同一读取事务内组合日聚合用量与请求结果、性能样本，包含按响应模型汇总的 `response_models`。页面保存 5 分钟、小时或天的趋势粒度，仅提供当前范围支持的选项：单日提供三种粒度，2 至 7 天提供小时和天，超过 7 天仅提供天；日期范围变化时选择当前范围最细的粒度。分钟及小时用量按请求开始时间从保留明细聚合，日用量和概览总量由日聚合提供，`series_partial` 标识缺少历史明细的细粒度趋势。

六个用量维度均提供上游成功率及调用结果计数。`statistics_queries.usage_outcomes` 使用同一日期、用户、请求模型、映射模型、响应模型和 IP 筛选，按来源与完整模型流向、完整模型流向、响应模型、IP 或用户关联日聚合与请求日志；API Key 直接聚合请求日志。响应模型合并不同请求、映射目标和来源，空模型 ID 统一归入未知，不用请求模型替代。`upstream_rates` 通过 SQLite `json_each` 展开调用明细，按每次调用的实际目标与响应模型聚合。上游成功率为成功次数除以成功与失败总次数；异常、中止和未知单列。只有日聚合的记录保留未知，只有调用样本的分组不重复叠加用量。页面合计按调用次数加权，Excel 使用同一数据与筛选范围。

`RequestObservation` 在数据面准入后创建，观察最终下游响应；上游完成回调向它提供规范化 usage、实际目标和上游协议。内部重试与模型映射切换只提交一条最终请求记录。普通响应、流式结束、异常及关闭共享幂等提交；未迭代的流关闭时也释放原始迭代器。统计不改变响应字节。

控制器将路由结果中的映射标记传入 `RequestObservation`。上游调用的映射目标即使与请求 ID 相同也保留；直接调用省略该映射阶段。`upstream_rates` 查询对最终记录含映射目标、调用明细省略同名目标的历史记录按请求 ID 补齐分组键，原始记录与日聚合用量保持不变。

`ObservedResponse` 为每次上游尝试独立维护 `ImageCalls`，在协议转换前从 Responses 工具声明、图片调用事件和最终输出收集型号与结果。每次最多保留 128 个调用，调用 ID 与输出索引只在内存中用于去重。仓储在 `upstream_attempts` 中按字段白名单保存图片摘要。`LogService` 将各次尝试的摘要汇总为请求级 `image_calls` 供请求明细显示。

`RequestObservation` 使用请求范围的 `ContextVar` 注册上游调用记录器。`upstream_observation.ObservedResponse` 在 Provider、Codex OAuth 和 Claude OAuth 的实际调用处捕获记录器，在转换与 Hook 之前读取原始响应结果；流式读取在请求派发范围结束后仍使用捕获的记录器。各次重试、认证重试及模型映射切换独立计数。明确的 HTTP 错误和响应错误事件计失败，连接失败、超时、连接中断计异常，本地处理失败不计上游失败。成功后发生本地转换错误时保留原始成功结果。SSE、NDJSON 和纯文本流按对应协议识别完成；提前关闭单列中止。

```mermaid
flowchart LR
    Request[RequestObservation] --> Scope[请求范围 ContextVar]
    Scope --> Attempt[Provider / OAuth 每次上游调用]
    Attempt --> Raw[ObservedResponse 原始响应观测]
    Raw --> Translate[协议转换与 Hook]
    Raw --> Results[成功 / 失败 / 异常 / 中止]
    Results --> Request
    Translate --> Client[最终客户端结果、错误摘要与性能]
    Client --> Request
    Request --> Log[(request_logs 含 error_message 和 upstream_attempts)]
    Log --> Detail[请求明细失败原因浮窗]
    Request --> Usage[(同事务累计一次用量)]
    Log --> Expand[json_each 按实际调用分组含响应模型维度]
    Expand --> Rate[上游成功率与分类计数]
```

`request_logs` 的可空字段包含 `outcome`、`http_status`、`error_type`、`error_message`、`is_stream`、`duration_ms`、`first_token_latency_ms`、`tps`、`tps_unavailable_reason` 和 JSON 文本 `upstream_attempts`。最终客户端结果区分成功、失败、取消与未知。上游调用明细独立保存目标模型、响应模型、结果与 HTTP 状态。明细为空值代表未采集，空数组代表已采集但没有可记录调用。

`RequestObservation` 从控制器传入的失败信息、普通错误响应或流式错误事件提取最终失败原因。`LogRepository` 在实时写入与导入时遮盖常见凭据，`error_message` 最多保存 1000 个字符。请求明细接口和统计迁移 JSON 返回该字段。管理端使用 `UiHelpPopover` 展示请求失败摘要和模型测试接口返回的错误。

首字延迟使用单调时钟，从收到请求到首个正文、思考或工具参数片段；TPS 与模型测试共用 `utils.request_metrics.output_tps`，使用上游输出量除以完整请求秒数；隐藏思考、单数据块及非流式均可计算。观察器在结束时确定 TPS 缺失原因，与请求日志同事务持久化；管理页面通过悬浮提示展示原因，JSON 和 Excel 导出保留该信息。查询、排序、概览及导出通过 `statistics_queries` 的统一 SQL 表达式计算 TPS 与缺失原因，历史记录使用已存耗时或起止时间差，原始记录保持原样。概览仅平均已知成功请求的有效 TPS。其他未采集的历史观测字段保持空值。具体口径见 [统计与请求观测](statistics-design.md)。

Excel 导出包含结果与性能列，以及 Token 状态和缓存写入 Token：`known` 展示为“完整”，`partial` 展示为“部分”，`unknown` 展示为“未知”。统计 JSON 迁移包使用版本 6，保留结果、上游调用明细、性能、原始 `usage_status`、映射目标模型、缓存 Token 和 `cache_usage_status`；旧版本缺失的观测字段保持未知，版本 2 的缓存状态按 `unknown` 导入。

### 3.11 Blocking I/O Execution

HTTP 请求协程和 Hub 在服务线程中运行。上游 HTTP、客户端连接和 SSE 网络等待使用 gevent socket；SQLite 与配置文件操作通过 `run_blocking()` 交给 Hub 的原生线程池，调用协程等待任务结果。

- 五个 Repository 的数据库入口使用 `database_operation`，同一任务内完成连接创建、SQL、结果读取、提交或回滚和连接关闭。
- SQLite 使用 WAL 和默认同步策略。连接工厂的写锁在协程侧串行提交写任务，读任务独立提交到原生线程池。
- 请求日志、日聚合统计及 API Key 累计用量保持同事务提交，仓储成功返回时提交已经完成。
- 调用协程取消时，等待已提交的原生任务收尾后再释放写锁。等待期间重复收到 `GreenletExit` 或 gevent `Timeout` 时继续等待原任务，结束后传播初始中断。
- Auth Group 的选择、派发记账、完成状态和管理操作使用实例级协作锁。未选用凭据池的 Provider 跳过派发与结算锁。模型映射的复合选择与更新使用独立的实例锁。
- 用户 IP 缓存按最近使用顺序保留最多 4096 个地址，包含未登记地址的查询结果。相同 IP 的首次查询、填充和失效共用协作锁，其他地址可独立查询。用户与 API Key 在数据面只解析已存权限，管理端按目录过滤并计算展示数量。
- YAML 加载、原子写入和 `fsync` 在原生线程执行；Provider、Auth Group 和系统设置共用配置实例的写锁，覆盖读取快照、修改、保存和运行时重载，配置快照在调用线程更新。
- `oauth_file_io` 将 Codex / Claude 状态文件、模型目录的完整读改写提交到原生线程；服务实例的文件锁在调用协程侧串行准入，等待者不占用原生工作线程。JSON 写入采用同目录临时文件与原子替换，保留已有文件权限；认证文件读取、目录扫描、元数据与归档访问同样通过原生线程执行。
- Codex 凭据准备、令牌刷新和配额查询各按账号互斥，Claude 令牌刷新按认证文件互斥。内置服务使用 gevent 协作锁，未替换 `threading` 的宿主在竞争时执行非阻塞获取和协作等待。正常关闭时先停止 HTTP 处理，再取消 Codex 定期刷新与延迟刷新任务。
- Hook 路径与签名检查、源码读取通过原生线程执行；Hook 缓存加载与清理使用实例协作锁。模块执行和 Hook 回调在请求协程中执行。
- 内置服务在请求协程中通过共享信号量控制出站脱敏，Provider、Codex OAuth 和 Claude OAuth 共用一个扫描名额。请求体扫描通过 `run_blocking()` 在通用原生线程池执行，等待名额的请求不占用线程。扫描后释放名额，请求级占位符映射随响应迭代使用，按占位符匹配后查表恢复。
- 代理时限、下游断开与事件大小超限独立于模型故障。提交后的中断通过完成回调保留已知用量和 Codex 账号，映射仅记录实际目标，不触发重试、目标冷却或故障恢复。提交后的本地限制错误由 `RequestObservation` 统一编码为当前下游协议的错误事件。
- WSGI 关闭默认同步访问日志，错误转交应用日志。监听器每秒汇总过载拒绝数量并检查 Hub 调度延迟，延迟达到一秒时在调度恢复后记录活动模型请求、连接和线程池负载。
- SSE 和 NDJSON 解码按字节增量识别分隔符，密集分片和事件定期让出调度。单事件默认最多 16 MiB，协议终止标记结束上游读取。上游统计与协议转换共用一次事件解码。独立观察原始字节流和下游统计时使用 1 MiB 的单事件观察缓冲，超限时跳至下一条完整事件。
- 运行日志使用独立的 `ThreadPool(1)` 消费原生队列，文件输出和控制台等待占用该专用线程。队列容量状态使用原生可重入锁。
- LLM 记录目录解析和有界输入复制在通用线程池完成。请求协程追加有界输出并入队，独立的 `ThreadPool(1)` 负责协议聚合、哈希、JSON 序列化、提示词原子替换、JSONL 写入和分片 fsync。
- `proxy_core.stream_text` 为协议翻译、非流式聚合和 LLM 记录提供增量文本缓冲。聚合时按实际收到的序号存放工具、正文和摘要块，在输出时按序号排列。Claude 计费字段的请求体序列化与计算使用通用线程池。
- LLM 采集状态的原生可重入锁仅协调共享状态；丢弃或写入失败日志在释放采集锁后输出，日志 handler 锁与采集锁之间没有采集侧持锁调用日志的依赖。
- LLM 记录目录校验通过 `run_blocking()` 在通用原生 I/O 线程执行，配置写锁覆盖校验与配置提交。
- 页面入口的清单校验、模板加载和内置静态资源读取使用通用线程池。外部 WSGI 宿主提供 `wsgi.file_wrapper` 时使用该宿主的文件发送方式。自定义 Hook 负责在回调中使用协作 I/O 或显式的阻塞任务边界。
- 请求明细分页和统计迁移导出各使用单个读快照，统计包导入在一个事务中逐行校验和写入。Excel 的查询、行格式化与分批压缩在同一原生线程中完成。

```mermaid
flowchart LR
    Client[Client / Agent / Console] --> Hub[gevent HTTP greenlets and Hub]
    Hub -->|model POST| Gate{ProxyGate}
    Hub -->|admin, preflight, model list| Flask[Flask application]
    Gate -->|full| Reject[503 and Retry-After]
    Gate -->|slot, deadline, disconnect watch| Flask
    Flask -->|cooperative socket I/O| Upstream[Provider upstream]
    Upstream --> Frames[Bounded SSE and NDJSON decoder]
    Frames -->|response iterator| Flask
    Flask -->|model response closed| Release[Release slot and timers]
    Hub -->|submit repository, config, OAuth or Hook file task| Workers[Native I/O thread pool]
    Flask -->|outbound redaction| Scan[One shared redaction slot]
    Scan -->|one request body| Workers
    Workers --> DB[(SQLite WAL)]
    Workers --> YAML[Config YAML / fsync]
    Workers --> OAuthFiles[OAuth JSON snapshots / atomic replacement / archives]
    Workers --> HookFiles[Hook signatures / source reads]
    Workers --> AdminFiles[UI assets / Agent config parsing / XLSX generation]
    Workers --> RequestWork[Bounded input snapshots / Claude body processing]
    Frames --> Text[Incremental text and indexed stream parts]
    Workers -->|result / exception| Hub
    Hub -->|nonblocking enqueue| Queue[Bounded runtime log queue]
    Queue --> Logger[Dedicated native log worker]
    Logger --> Files[Rotating log files]
    Logger --> Console[Console output]
    Hub -->|nonblocking enqueue when enabled| RecordQueue[Bounded LLM record queue]
    RecordQueue --> RecordWriter[Dedicated native record worker]
    RecordWriter --> PromptFiles[Atomic prompt files]
    RecordWriter --> RecordFiles[JSONL record shards]
```

### 3.12 Control-Plane Agent Configuration

浏览器以 localStorage 的 `agent-active-tab` 记忆最近选中的 Agent。页面在服务端定义加载完成后恢复该页签；已隐藏或不存在的项回退到第一个可见项。此偏好只保存页签 ID，配置文件仍在进入页面时重新读取。

Agent 页签每次切入时请求最新文件快照，无修改的表单使用最新配置重建；未保存草稿保留原始文件版本指纹，外部文件变化时提示用户，保存继续执行版本冲突校验。快速切换取消前一次读取，迟到响应不更新当前页签；读取期间暂停预览和保存。表单保存预览由后端按选项顺序跨文件排列，自动生成的附属字段排在表单字段之后。

表单预览在 Vue 当前批次的字段更新结束后立即请求，同批次多字段修改合并为一次请求。后续修改取消前次预览，响应同时校验请求取消状态与草稿版本；恢复相同草稿也只接收最新请求的结果。检查期间保留已显示的预览行，保存继续使用后端重新校验生成的票据。

表单保存成功后，浏览器以已应用票据的目标值原位更新预览行，状态为“无修改”；缓存关联保存返回的文件版本和回填后的草稿。相同草稿不重复发起保存后预览，后续字段修改或重新读取恢复正常校验。失败保存保留现有草稿和预览。

Agent 定义由 `AgentExtensions` 在服务启动时从根目录 `agents/*/agent.yaml` 加载，同目录 `adapter.py` 提供可选的受信任格式转换。bootstrap 返回声明式字段、文件格式和加载错误。前端登记表接收服务定义，Opencode v2 / Hermes / 用户扩展共用 `AgentExtensionForm`；已有三个 Agent 保留专用表单。JSONC、TOML、YAML 和 dotenv 字段编辑均通过同一文件事务、本机或 SSH 传输完成。自定义文件路径按动态文件目标 ID 持久化；扩展加载失败不影响其他 Agent。

```mermaid
flowchart LR
    Definitions["agents/*/agent.yaml + adapter.py"] --> Registry["AgentExtensions 启动注册表"]
    Registry --> Bootstrap["bootstrap: 定义 / 字段 / 文件 / 错误"]
    Bootstrap --> UI["Vue 通用表单 / 专用表单"]
    UI --> Service["AgentConfigService 预览与保存事务"]
    Registry --> Service
    Service --> Adapter["字段校验 / JSONC / TOML / YAML / dotenv 编辑"]
    Adapter --> Service
    Service --> Transport["LocalConfigFiles / SSH SFTP"]
    Transport --> Files["Agent 配置 / 凭据 / 备份"]
```

Opencode v2 适配器管理 providers/settings、permissions 数组与 compaction.buffer，独立文件目标 opencodeV2 使用通用 JSONC 编辑流程；默认路径与 V1 相同，自定义路径分别登记。Hermes 使用 YAML 配置，支持字符串模型简写。新扩展只新增目录并重启服务，声明式表单无需重新构建前端。接口、数据面路由和 SSH 会话隔离保持现有职责。

- 前端 `features/agents/registry.ts` 接收服务端 Agent ID、名称和文件目标，供页签、工作区草稿初始化、预览缓存清理和文件路径行共用。页签设置复用 UiDialog / UiSortableList / UiSwitch，提供排序、显隐和恢复默认，弹窗内操作保留为本地草稿，保存时统一更新页签，取消放弃本次调整，外侧点击和 Escape 使用共享未保存确认；偏好以 `agent-tab-preferences` 保存到当前浏览器 localStorage，对所有机器共用，至少显示一项。隐藏当前项会切到第一个可见项，已有配置和内存草稿保留，保存期间禁止调整。此偏好只影响界面，不影响后端快照或文件读写授权。
- Opencode v1 表单读写 V1 的 `provider/options`、`compaction.reserved` 和顶层 `permission`。权限策略使用 allow / ask / deny 字符串，自定义权限对象在未主动替换时保留；V2 字段不进入表单快照或写入计划，历史登记过的 `permissions` 不参与自动清理。

- `GET /api/agent-config/bootstrap` 返回机器、当前模型目录、下游 Key 候选及页面和写入逻辑共用的模型限制候选。
- `/api/agent-config/machines` 和 `/machines/<id>` 提供机器登记、更新和删除；`local` 表示服务进程所属用户所在的机器。
- `/machines/<id>/connect`、`disconnect` 和 `snapshot` 提供 SSH 会话和文件快照。`PUT /machines/<id>/path` 接收 `target` 与完整文件 `path`，支持已注册 Agent 的全部文件目标，包括 Codex 配置、认证与环境变量文件；未提供 `target` 的旧请求按 opencode 处理。
- `agent-config/state.json` 使用版本 3，路径按机器 ID 与文件目标保存；读取版本 1 时将 opencode 路径字符串转换为对应的路径记录，读取版本 1 / 2 时将 Codex 目录展开为 config.toml 与 auth.json 两个独立路径。清空路径仅恢复当前文件的默认位置。候选路径成功读取且登记文件写入成功后更新内存状态；配置内容格式错误通过快照的 `parseError` 展示。
- 浏览器使用模型台账中的完整参数候选，配置输入与推荐独立。Claude 优先参考主模型或唯一已配置模型；多个模型且没有主模型时，菜单直接展示各模型的候选值与名称。切换模型和手填模型 ID 更新候选，选择候选时即时修改参数草稿，手填数值在失焦且值变化时提交草稿。Codex 压缩上限和 opencode 压缩预留显示在压缩阈值标题旁；每个模型的悬停说明显示上下文和最大输出参考值。
- `/machines/<id>/<agent>/preview` 接受表单或文件编辑内容与读取版本，生成有效期五分钟的预览票据；进程内最多保留四十份票据。原文编辑的票据仅包含 `raw` 中提交的文件及其读取版本。
- Agent 表单收到 `file_conflict` 时保留草稿并允许有修改的表单继续保存。前端读取最新快照、使用原草稿重新预览，将票据与机器、Agent、草稿版本绑定并展示覆盖确认；确认后提交该票据，服务端继续执行版本检查。取消保留草稿，切换目标或修改草稿使确认票据失效。预览错误旁的刷新入口复用当前 Agent 的读取流程，放弃未保存草稿需要确认。
- `/machines/<id>/apply` 核对浏览器、SSH 会话、路径、文件版本与受管字段摘要，轮转五份备份后原子替换票据中的文件。Codex 表单将配置、认证与 .env 文件作为一组写入，文件路径入口单独编辑对应文件。写入失败时回滚已写文件；回滚遇到外部修改时返回需要人工恢复的文件。
- `/machines/<id>/<agent>/files?backup=0..5` 提供文件编辑器和备份内容。浏览器复用本地 Ace 资源提供 JSON / JSONC / TOML / YAML 高亮，以当前文件文本为修改基线；关闭未保存的编辑器时提供保存、放弃和继续编辑选项。
- 文件编辑器的保存动作依次请求 `/preview` 和 `/apply`，以最新校验票据写入当前文件。校验或写入失败时，浏览器保留编辑内容；保存期间编辑器只读，关闭后释放编辑器实例及主题观察器。
- SSH 连接和密码按浏览器与机器隔离，闲置三十分钟释放；单个清理 greenlet 每秒扫描会话、预览及 Claude 环境变量待清理记录，应用退出关闭全部会话。管理操作使用独立协作锁，本机磁盘与状态文件操作使用原生 I/O 线程池，Paramiko 的协作网络连接保留在服务线程的 Hub 中。
- SSH 握手在管理锁外执行。重连、断开、机器变更或关闭服务会使对应的在途连接标识失效。建立连接或隧道、初始化 SFTP 各有 15 秒协作时限。路径解析结果仅在单次快照中复用，文档解析、编辑和 Claude 待清理字段处理在原生线程执行。
- Claude 删除允许列表中的非空环境变量时先写空字符串，同一机器身份与路径只登记一条清理记录，实际保存合并字段并将到期时间设为约 10 秒后，无变化的保存保持到期时间。`state.json` 的可选 `claudeEnvCleanup` 字段保存机器、路径、字段名和到期时间，不保存变量值；服务重启继续扫描，SSH 离线等待有效连接，机器身份变化放弃原记录，访问或解析失败约 60 秒后重试。清理仅删除仍为空的登记字段，写入前复读文件检查外部变更。快照、原文编辑器、预览版本与备份使用最终逻辑内容，物理文件暂存空字符串；保存失败按物理原文回滚。此流程属于 Agent 配置控制平面，代理模型映射与正在运行的 Claude 会话选择分别由数据面和客户端管理。
- Claude 默认路径为 `~/.claude/settings.json`；Codex 为 `~/.codex/config.toml`、`auth.json` 和 `.env`；opencode 为 `~/.config/opencode/opencode.json`。本机支持 `CLAUDE_CONFIG_DIR` 和 `CODEX_HOME`；远程主目录由 SFTP 查询。每个文件上限为 2 MiB。

```mermaid
sequenceDiagram
    participant Browser as Agent 配置页面
    participant API as AgentConfigController
    participant Service as AgentConfigService
    participant Files as 本机文件 / SSH SFTP
    participant State as AgentConfigRepository
    Browser->>API: 同源请求 + 管理会话
    opt 保存自定义路径或恢复默认
        API->>Service: 机器 ID + 文件目标 + 完整文件路径
        Service->>Files: 读取候选路径的配置快照
        Service->>State: 原子保存各机器各文件的路径
        Service-->>Browser: 新路径与文件快照
    end
    API->>Service: 读取机器文件
    Service->>Files: 查询主目录与配置
    Files-->>Browser: 文件字段 + 版本摘要
    Note over Browser: 模型推荐独立于配置草稿，选择候选时填入参数
    Browser->>Service: 表单或文件内容 + 读取版本
    Note over Browser,Files: 表单按 Agent 生成写入计划，原文编辑按提交的文件生成计划；文件编辑器单次保存自动完成预览与写入
    Service->>Files: 复核当前版本
    Service-->>Browser: 字段预览 + 票据
    Browser->>Service: 保存票据
    opt Claude 环境变量删除
        Service->>Service: 允许列表字段暂写空串，合并该文件清理记录
    end
    Service->>Files: 复核、备份、原子写入
    Service->>State: 原子保存受管字段摘要与待清理记录
    Service-->>Browser: 最新逻辑文件快照
    opt 单个后台任务扫描到期记录且文件可访问
        Service->>Files: 读取当前文件，仅移除仍为空的登记字段
        Service->>Files: 复读校验后原子写入
        Service->>State: 移除已完成记录
    end
```

### 3.13 Control-Plane Extensions

页面扩展在 Vite 构建阶段进入 `import.meta.glob`，页面描述从 `extensions/<id>/frontend/index.ts` 合并到 Pinia 注册表。路由生成、侧边栏排序和 `/extensions/<id>` 页面请求都读取当前注册表。扩展组件按需加载；加载异常由宿主转换为页面级错误状态，主外壳继续可用。

后端扩展在 `Application` 完成服务和控制器装配后加载：

```text
Application
  -> AdminExtensionManager.scan(extensions/*/extension.py)
  -> import module
  -> Extension(AdminExtensionContext)
  -> Blueprint(/api/extensions/<id>)
  -> register_routes(blueprint)
  -> snapshot Flask routing and registration state
  -> Flask register_blueprint (once; restore snapshot on failure)
  -> start()
```

动作请求链路：

```text
browser extension page
  -> POST /api/extensions/<id>/actions/<action>
  -> management authentication
  -> extension Blueprint handler
  -> optional extension background greenlet
  -> JSON response
```

扩展接口属于控制平面。Provider 路由、模型映射、下游准入和 `/v1/*` 数据平面链路不调用管理端扩展。

```mermaid
flowchart LR
    Page["/extensions/<id>"] --> WebController
    WebController --> Auth[管理端认证]
    Auth --> Vue[统一 Vue 入口]
    Vue --> Registry[Pinia 页面注册表]
    Registry --> Host[ExtensionPageHost]
    Host --> Component[扩展页面组件]
    Component --> Action["/api/extensions/<id>/actions/*"]
    Action --> Blueprint[AdminExtensionManager Blueprint]
    Blueprint --> Auth
    Blueprint --> Handler[Extension 路由处理函数]
```

单个扩展加载、注册、启动或请求失败时记录英文日志；Blueprint 在主 Flask 应用上注册一次，注册回调的 `state.app` 指向主应用。注册失败时恢复路由、视图、Blueprint、请求回调、错误处理器、模板注册项及 CLI 命令，随后关闭失败扩展。应用配置、业务状态、文件、数据库及其他外部副作用由扩展管理，后台任务在 `start()` 中启动，已分配资源在 `close()` 中释放。扩展模块名和 Blueprint 名按原始 ID 唯一编码，连字符与下划线不会混用同一运行时名称。请求异常返回标准 `{"error": "Extension action failed"}`。HTTP Listener 停止并结束后，`Application.close()` 逆序调用扩展 `close()`。后端扩展目录和模块修改在服务重启后生效，Python 代码不做热加载。

## 4. Development View

### 4.1 Directory Responsibilities

- `src/presentation/`
  - HTTP route、管理页面、API controller
- `src/services/`
  - 代理主流程和业务服务
- `src/config/`
  - 配置加载、schema、provider runtime
- `src/executors/`
  - HTTP executor
- `src/proxy_core/`
  - decoder、encoder、shared contracts
- `src/translators/`
  - 请求与回包协议转换、共享 reasoning 语义和工具多模态内容处理
- `src/hooks/`
  - hook contracts
- `frontend/src/app/`
  - 页面协议、页面注册表、内置页面描述、Vue Router、应用外壳和扩展页宿主
- `extensions/`
  - 本地受信任管理端扩展包；页面入口位于 `frontend/index.ts`，Python 入口位于 `extension.py`

### 4.2 Key Files

- [src/presentation/ui.py](../src/presentation/ui.py)、[app.html](../src/presentation/templates/app.html)
  - Vue 页面入口、内容哈希资源与导入映射装配、启动上下文
- [frontend/src/app](../frontend/src/app)、[components/ui](../frontend/src/components/ui)、[styles](../frontend/src/styles)
  - 路由外壳、页面注册表、扩展页宿主、共享控件、主题与设计变量
- [src/presentation/admin_extension_manager.py](../src/presentation/admin_extension_manager.py)、[extension-development.md](extension-development.md)
  - Python 扩展发现、上下文、动作路由、生命周期、页面协议和使用边界
- [Agent 配置控制器](../src/presentation/agent_config_controller.py)、[AgentsPage.vue](../frontend/src/pages/AgentsPage.vue)、[features/agents](../frontend/src/features/agents)
  - Agent 路由、机器侧边栏、连接弹窗、参数表单与预览状态
- [ConfigFileEditor.vue](../frontend/src/features/shared/ConfigFileEditor.vue)
  - 原始文件编辑、备份、保存和未保存关闭确认
- `src/services/agent_config_service.py`、`agent_config_documents.py`
  - 机器会话、预览写入事务、格式保留与允许管理的字段
- `src/services/claude_env_cleanup.py`
  - Claude 环境变量清除允许列表、临时空值生成与按当前值删除
- `src/external/agent_config_transport.py`、`src/repositories/agent_config_repository.py`
  - 本机与 SSH 文件访问、代理隧道和目标状态持久化
- `src/config/agent_model_limits.json`
  - 页面与配置写入共用的模型限制候选
- [src/services/proxy_service.py](../src/services/proxy_service.py)
  - 主代理 orchestration
- [src/services/proxy_response_builder.py](../src/services/proxy_response_builder.py)
  - 首块预取、流提交边界、协议错误事件和流终态结算
- [src/services/settings_service.py](../src/services/settings_service.py)
  - 系统设置保存与生效边界
- [src/services/llm_recording.py](../src/services/llm_recording.py)、[llm_record_builder.py](../src/services/llm_record_builder.py)
  - 有界请求采集、独立原生写入线程、三种协议记录构建、提示词去重与 JSONL 分片
- [LLM 数据记录说明](llm-recording.md)
  - 设置、字段、协议表示、采集状态、存储格式与资源边界
- [src/services/provider_service.py](../src/services/provider_service.py)
  - Provider 配置管理、复制、排序、迁移 JSON 导入导出和重载触发
- [src/repositories/auth_group_repository.py](../src/repositories/auth_group_repository.py)
  - Auth Entry 运行态、用量桶、迁移表项导入导出和 Auth Group 运行态查询
- [src/services/user_service.py](../src/services/user_service.py)
  - 用户管理、模型权限、IP 缓存、迁移 JSON 导入导出和批量删除
- [src/services/log_service.py](../src/services/log_service.py)
  - 请求日志查询、统计聚合、Excel 数据读取和统计迁移 JSON 导入导出
- [src/repositories/log_repository.py](../src/repositories/log_repository.py)
  - 请求日志、日聚合统计、筛选查询、请求明细去重导入和日聚合统计合并导入
- [src/services/api_key_service.py](../src/services/api_key_service.py)
  - API Key 生成、hash 鉴权、模型权限、token 上限和 key 级用量管理
- [src/services/model_catalog_service.py](../src/services/model_catalog_service.py)
  - 汇总 Provider 配置模型、Codex / Claude OAuth 可用模型、Codex 图片模型与模型映射 ID，供用户和 API Key 模型权限共用
- [src/services/model_mapping_service.py](../src/services/model_mapping_service.py)
  - 模型映射校验、映射级启停与排序、目标选择策略、故障冷却、自动禁用、故障兜底和当前目标编排
- [src/repositories/model_mapping_repository.py](../src/repositories/model_mapping_repository.py)
  - 模型映射定义、启用状态、显示顺序、目标配置和运行状态 SQLite 持久化
- [src/presentation/model_mapping_controller.py](../src/presentation/model_mapping_controller.py)
  - 模型映射管理 API
- [ModelMappingsPage.vue](../frontend/src/pages/ModelMappingsPage.vue)、[features/model-mappings](../frontend/src/features/model-mappings)
  - 模型映射列表、可搜索目标选择、编辑和 JSON 导入导出页面
- [UiTable.vue](../frontend/src/components/ui/UiTable.vue)、[UiSortableList.vue](../frontend/src/components/ui/UiSortableList.vue)
  - 统一表格、选择、排序、列宽持久保存和列表移动
- [src/repositories/api_key_repository.py](../src/repositories/api_key_repository.py)
  - API Key 持久化、列表排序和累计用量字段
- [src/services/codex_oauth_service.py](../src/services/codex_oauth_service.py)
  - Codex OAuth PKCE、token 文件、本地文本模型目录、图片模型目录、默认图片模型与配额查询
- [src/services/claude_oauth_service.py](../src/services/claude_oauth_service.py)
  - Claude OAuth PKCE、token 文件、本地模型 ID 目录与认证文件管理
- [src/services/oauth_auth_file_archive.py](../src/services/oauth_auth_file_archive.py)
  - OAuth 认证文件 ZIP 导出、JSON/ZIP 导入展开与删除归档移动
- [src/services/codex_proxy_service.py](../src/services/codex_proxy_service.py)
  - Codex OAuth 数据面代理、账号配额切换、原生 Lite 转发及独立 Images 转发
- [src/services/claude_proxy_service.py](../src/services/claude_proxy_service.py)
  - Claude OAuth 数据面代理与账号切换
- [src/presentation/oauth_controller.py](../src/presentation/oauth_controller.py)
  - OAuth 管理 API
- [src/presentation/api_key_controller.py](../src/presentation/api_key_controller.py)
  - API Key 管理 API
- [src/config/provider_config.py](../src/config/provider_config.py)
  - Provider schema
- [src/executors/registry.py](../src/executors/registry.py)
  - HTTP executor
- [src/proxy_core/decoders.py](../src/proxy_core/decoders.py)
  - 流式解码
- [src/proxy_core/encoder.py](../src/proxy_core/encoder.py)
  - 下游编码
- [src/services/outbound_privacy.py](../src/services/outbound_privacy.py)
  - 安全脱敏的规则型出站替换与请求级响应恢复，供 Provider、Codex OAuth、Claude OAuth 与模型映射链路复用
- [src/translators/registry.py](../src/translators/registry.py)
  - Chat、Responses 与 Claude 的 3×3 translator registry
- `src/translators/tool_result_utils.py`
  - 跨协议工具文本、图片和文件转换，Chat 媒体补传标记，以及目标协议不可承载来源的转换错误
- [src/translators/reasoning_utils.py](../src/translators/reasoning_utils.py)
  - reasoning / thinking 语义映射与 OpenAI 兼容 reasoning 字段提取
- [ProvidersPage.vue](../frontend/src/pages/ProvidersPage.vue)、[features/providers](../frontend/src/features/providers)
  - Provider 页面与 `source_format` / Auth Group 编辑
- [SettingsPage.vue](../frontend/src/pages/SettingsPage.vue)
  - 系统设置页面与帮助说明
- [ApiKeysPage.vue](../frontend/src/pages/ApiKeysPage.vue)、[features/api-keys](../frontend/src/features/api-keys)
  - API Key 管理页面、创建/编辑弹窗、模型权限选择、Key 复制气泡和用量表格
- [OAuthPage.vue](../frontend/src/pages/OAuthPage.vue)、[features/oauth](../frontend/src/features/oauth)
  - Codex OAuth 管理页面、文本模型与图片模型设置
- [StatisticsPage.vue](../frontend/src/pages/StatisticsPage.vue)、[features/statistics](../frontend/src/features/statistics)
  - 统计筛选、调用与用户/Key 用量、请求日志、排序分页、导入导出
- [UsersPage.vue](../frontend/src/pages/UsersPage.vue)、[features/users](../frontend/src/features/users)
  - 用户、白名单、共享模型权限和批量管理

## 5. Physical View

部署上是单体服务：

- 一个 Flask 应用
- 一套随 Git 交付的预构建 Vue 静态资源、manifest 与 import map，Node.js 仅在开发、测试和构建环境使用
- 一个 Pinia 页面注册表和一组内置或本地源码页面扩展
- 一个配置文件
- 一个 SQLite 数据库，保存用户、请求日志、日聚合统计、API Key、模型映射定义和映射运行状态
- 一组受信任的本地 Python 扩展实例及其 `/api/extensions/<id>/` Blueprint
- 一个 gevent Hub 原生线程池，执行仓储事务和配置文件任务
- 一个运行日志专用原生线程与有界队列
- 一个 LLM 数据记录专用原生线程与独立有界队列，以及绝对路径目录下的提示词文件和 JSONL 分片
- 一组 Auth Group、模型映射、配置保存和用户缓存协作锁
- 一组滚动日志文件
- 一个 Codex 配额后台刷新 greenlet
- 一个 Agent 会话、预览与 Claude 环境变量清理 greenlet，一组按浏览器隔离的 SSH/SFTP 连接和临时凭据
- 一个 Agent 配置登记文件，包含可恢复的按机器身份与文件路径合并的 Claude 待清理记录，以及本机或远程用户目录内的 Agent 配置和最多五份备份
- 一组本地 OAuth 认证文件
- Codex 与 Claude 各自的单账号令牌刷新锁，以及 Codex 独立的凭据准备锁和额度查询锁
- 一组本地 OAuth 模型目录缓存
- 一个按调用方、账号、模型和历史前缀隔离的有界 Codex 推理重放缓存
- 一组本地 Codex 图片模型默认设置
- 多个 provider 指向多个真实上游
- 下游统一接入这个代理

```text
Client / Agent / IDE
        |
        v
    LLM Proxy
        |
        +--> OpenAI Chat upstream
        +--> OpenAI Responses upstream
        +--> Claude Messages upstream
        +--> Codex upstream
        +--> auth.openai.com / chatgpt.com OAuth control-plane endpoints
        +--> claude.ai / api.anthropic.com OAuth control-plane endpoints
        +--> local Agent configuration files
        +--> optional HTTP / HTTPS / SOCKS proxy --> remote SSH / SFTP --> Agent configuration files
```

## 6. Scenarios

### 6.1 OpenAI Chat Downstream -> Responses Upstream

```mermaid
sequenceDiagram
    participant Client
    participant Gate as ProxyGate
    participant Controller
    participant KeyLimits as ApiKeyService
    participant Service
    participant Observation as RequestObservation
    participant Translator
    participant Executor
    participant NativeIO
    participant SQLite

    Client->>Gate: POST /v1/chat/completions
    break 并发已满
        Gate-->>Client: 503 + Retry-After
    end
    Gate->>Controller: 分配名额并启动总计时
    Controller->>Controller: 按 client_ip.* 解析客户端 IP
    Controller->>Controller: 查询已登记用户；存在则检查请求模型权限
    opt chat.whitelist_enabled=true
        Controller->>Controller: 要求用户已登记且允许白名单访问
    end
    opt api_keys.enabled=true
        Controller->>Controller: 校验 API Key hash、key 模型权限和 token 上限
        Controller->>KeyLimits: acquire_request(key)
        KeyLimits->>KeyLimits: 按 Key 加锁并读取当前在途数量
        KeyLimits->>NativeIO: 检查当前启用状态、并发上限并预占分钟和每日次数
        NativeIO->>SQLite: BEGIN IMMEDIATE / UPDATE / COMMIT
        SQLite-->>KeyLimits: 准入结果
        KeyLimits-->>Controller: 幂等释放回调，或 429 + Retry-After
    end
    Controller->>Observation: 准入后创建，保留请求入口的计时起点
    Controller->>Gate: 监测断开，流式请求启动首块计时
    Controller->>Service: proxy_request()
    Service->>Translator: openai_chat -> openai_responses
    Note over Translator: 工具结果按 input_text / input_image / input_file 保留，并关联原调用 ID
    break 工具媒体来源无法由上游协议承载
        Translator-->>Service: UnsupportedToolResultContent
        Service-->>Controller: 400 invalid_request_error / unsupported_tool_result_content
        Controller->>Observation: 记录最终失败结果
        Controller-->>Client: 当前下游协议的错误响应
    end
    Translator-->>Service: translated upstream request
    Service->>Executor: execute HTTP request
    Executor-->>Service: HTTP response + lazy stream
    Service->>Translator: translate first stream event
    Translator-->>Service: first openai_chat chunk
    Service->>Service: 编码并预取首个非空下游字节
    alt 提交前 transport 失败且仍有尝试次数
        Service->>Executor: 关闭当前上游响应
        Service->>Service: 下一次尝试重新进入请求、转换、编码与首块预取
    else 首个下游字节就绪
        Service-->>Controller: SSE response + prefetched bytes
        Controller->>Observation: 包装最终响应，观察内容与协议错误
        Controller-->>Client: first chat.completion.chunk
        Note over Controller,Client: 首个下游字节发送后流已提交
        loop remaining stream events
            Executor-->>Service: stream event
            Service->>Translator: translate stream event
            Translator-->>Service: openai_chat chunk
            Service-->>Controller: encoded SSE chunk
            Controller-->>Client: chat.completion.chunk
        end
        alt 目标协议终止事件完成
            Service->>Observation: 完成回调提供 usage 与上游协议
        else 提交后 transport 或流处理失败
            Service-->>Controller: OpenAI error data + [DONE]
            Controller-->>Client: protocol error in stream
        else 客户端取消
            Client-->>Controller: close downstream connection
            Controller-->>Service: close response iterator
            Service->>Executor: close upstream response
            Service->>Observation: 提供已获取的 usage
        end
    end
    opt 上游 Responses 含图片调用
        Observation->>Observation: 合并上游尝试中按图片调用去重的摘要
    end
    Observation->>NativeIO: 经 LogService 提交最终结果、性能与用量
    NativeIO->>SQLite: 请求明细、日统计与 Key 用量同事务提交
    SQLite-->>NativeIO: 提交结果
    opt API Key 已准入
        Controller->>KeyLimits: 完成、异常或响应 close 时释放并发
    end
    Gate->>Gate: 关闭响应后清理计时器和断开监听，释放名额
```

### 6.2 Plain Codex Model -> Codex OAuth Backend

```mermaid
sequenceDiagram
    participant Client
    participant Controller
    participant ModelMapping
    participant CodexOAuth
    participant CodexProxy
    participant ReasoningCache
    participant ChatGPT

    Client->>Controller: POST Chat / Responses / Messages model=gpt-5-codex
    Controller->>Controller: Provider 未命中后查 Codex 模型目录
    Controller->>CodexProxy: proxy_request()
    CodexProxy->>CodexOAuth: iter_auth_candidates_for_model()
    CodexOAuth->>CodexOAuth: 过滤人工禁用/认证失败/额度禁用文件，并优先最近成功认证文件
    Note over CodexOAuth: 过期 token 刷新取得单账号锁后重读凭据，复用已更新的有效 token
    CodexProxy->>CodexOAuth: prepare_auth_candidate_for_use()
    Note over CodexOAuth: 单账号准备锁覆盖一次准备；等待额度锁与网络时释放共享状态锁
    CodexProxy->>CodexProxy: 转换协议、规范化 schema 与标识、解码 Codex 思考载体
    alt 原生 Lite 请求
        CodexProxy->>CodexProxy: 保留 Lite 标记、工具声明和推理上下文
    else 标准 Responses 请求且缺少客户端生图工具
        CodexProxy->>CodexProxy: 按账号与模型能力补齐生图工具
    end
    CodexProxy->>ReasoningCache: 按调用方、账号和模型匹配完整历史前缀
    ReasoningCache-->>CodexProxy: 补齐缺失的推理项
    Note over CodexProxy: 跨协议工具图片和文件使用原生 function_call_output.output 内容块
    CodexProxy->>ChatGPT: POST /backend-api/codex/responses
    Note over CodexProxy,ChatGPT: stream=true、store=false、include encrypted content；parallel_tool_calls 遵循 Claude 工具配置和 Lite 约定
    alt 代理风险确认页
        ChatGPT-->>CodexProxy: 302 proxycontrolwarn
        CodexProxy->>ChatGPT: GET warning page and check endpoint
        CodexProxy->>ChatGPT: retry original POST once
        alt 自动确认失败或重试后仍被拦截
            CodexProxy-->>Controller: proxy_warning_required + confirmation_url
            Controller-->>Client: error response
        end
    else 图片专项额度耗尽
        ChatGPT-->>CodexProxy: 429 和图片专项限额标记
        CodexProxy->>CodexOAuth: 记录图片限额，保留文本调度
    else 账号共享配额耗尽
        ChatGPT-->>CodexProxy: 429 usage_limit_reached
        CodexProxy->>CodexOAuth: 持久化 quota_cooldown_until
        CodexProxy->>CodexOAuth: record_auth_file_failure()
        CodexProxy->>CodexOAuth: refresh_auth_file_quota_snapshot()
        CodexProxy->>ChatGPT: 使用下一个认证文件重试
    else 临时限流或缺少明确额度信号的 429
        ChatGPT-->>CodexProxy: 429 rate_limit_exceeded / rate_limit_error
        CodexProxy->>CodexOAuth: record_auth_file_failure()
        Note over CodexProxy,CodexOAuth: 保留上游错误与 Retry-After，账号后续继续参与候选选择
        CodexProxy->>ChatGPT: 使用下一个认证文件重试
    else 账号认证失败
        ChatGPT-->>CodexProxy: 401 authentication_error
        opt 当前认证文件存在 refresh_token
            CodexProxy->>CodexOAuth: refresh_auth_candidate(failed_access_token)
            CodexOAuth->>CodexOAuth: 单账号锁内重读：复用已更新的有效 token，或交换并保存新凭据
            CodexOAuth-->>CodexProxy: 最新认证文件快照
            CodexProxy->>ChatGPT: 使用当前认证文件重试一次
        end
        alt 刷新不可用或重试后仍认证失败
            CodexProxy->>CodexOAuth: record_auth_file_failure()
            CodexProxy->>ChatGPT: 使用下一个认证文件重试
        end
    end
    ChatGPT-->>CodexProxy: Responses SSE lazy stream
    CodexProxy->>CodexProxy: 还原工具名与标识，编码 Chat / Claude 思考载体
    opt response.completed / response.done
        CodexProxy->>ReasoningCache: 保存加密推理项与输出锚点指纹
    end
    CodexProxy->>CodexProxy: 翻译、编码并预取首个非空下游字节
    alt 提交前 transport 失败
        CodexProxy->>CodexOAuth: record_auth_file_failure()
        CodexProxy->>CodexProxy: 下一候选认证文件重新进入请求、转换、编码与首块预取
    else 下游流已提交
        CodexProxy-->>Controller: 下游协议响应 + prefetched bytes
        Controller-->>Client: first stream chunk
        alt response.completed / response.done
            CodexProxy->>CodexOAuth: record_auth_file_success()
            CodexOAuth->>CodexOAuth: 记录最近成功认证文件
            opt 主动用量刷新限频已到
                CodexOAuth->>CodexOAuth: 调度 60 秒后的后台刷新
                CodexOAuth->>ChatGPT: GET /backend-api/wham/usage
                CodexOAuth->>CodexOAuth: 更新七天用量终点
            end
            opt 本地配额快照 reset_at 已到期
                CodexOAuth->>ChatGPT: GET /backend-api/wham/usage
                CodexOAuth->>CodexOAuth: 更新认证文件配额快照
            end
        else 提交后 transport 失败
            CodexProxy->>CodexOAuth: record_auth_file_failure()
            CodexProxy-->>Controller: target protocol error event
            Controller-->>Client: protocol error in stream
        else 客户端取消
            Controller->>CodexProxy: close response iterator
            CodexProxy->>ChatGPT: close upstream response
            CodexProxy->>Controller: 完成统计回调携带 usage_status
            Note over CodexProxy,CodexOAuth: 认证文件状态保持不变
        end
    end
    opt 后续主动或后台刷新确认全部 Codex 额度窗口均有剩余额度
        CodexOAuth->>ModelMapping: 清理 codex_quota_exhausted 目标冷却
    end
    Note over CodexProxy,ChatGPT: response.completed 后的 HTTP framing error 保持逻辑完成状态
```

#### 6.2.1 Codex Standalone Compaction

```mermaid
sequenceDiagram
    participant Client
    participant Controller
    participant ModelMapping
    participant CodexProxy
    participant ChatGPT
    participant LogService

    Client->>Controller: POST /v1/responses/compact
    Controller->>Controller: 校验白名单、API Key、模型权限与 Token 上限
    opt 请求模型使用映射 ID
        Controller->>ModelMapping: 选择具备 Codex OAuth 压缩能力的目标
        ModelMapping-->>Controller: 最终 Codex 模型
    end
    Controller->>CodexProxy: proxy_request(route=responses_compact)
    CodexProxy->>CodexProxy: 保留完整 input，规范化工具与标识，准备 OAuth 账号
    CodexProxy->>ChatGPT: POST /backend-api/codex/responses/compact，Accept JSON
    Note over CodexProxy,ChatGPT: 认证刷新和账号额度切换复用普通 Codex 请求机制
    ChatGPT-->>CodexProxy: JSON output 压缩窗口与 usage
    CodexProxy->>Controller: 原始窗口中全部 output 项与认证账号用量
    Controller->>LogService: 记录映射目标、账号及 Token 用量
    Controller-->>Client: 完整压缩窗口
    Note over Client: 后续 Responses 请求使用完整 output 作为历史窗口
```

### 6.3 OpenAI Images Downstream -> Codex Images

```mermaid
sequenceDiagram
    participant Client
    participant Controller
    participant CodexOAuth
    participant CodexProxy
    participant ChatGPT

    Client->>Controller: POST /v1/images/generations 或 /v1/images/edits
    Controller->>Controller: 校验白名单和 API Key，读取 JSON 或 multipart
    Controller->>Controller: 解析模型和映射，校验权限、用量与并发
    Controller->>CodexProxy: proxy_image_request(action)
    CodexProxy->>CodexProxy: 准备图片参数，编辑时校验 1 至 5 张参考图
    CodexProxy->>CodexOAuth: iter_image_auth_candidates()
    CodexOAuth-->>CodexProxy: 非 Free、已启用且可用的账号
    alt 新建图片
        CodexProxy->>ChatGPT: POST /backend-api/codex/images/generations
    else 编辑图片
        CodexProxy->>ChatGPT: POST /backend-api/codex/images/edits
    end
    ChatGPT-->>CodexProxy: Images JSON，包含 data、model 和 usage
    alt 非流式
        CodexProxy-->>Controller: JSON 图片、元数据与上游回报型号
        Controller-->>Client: b64_json 或内联 Data URL
    else 下游要求流式
        CodexProxy-->>Controller: 每张图片一个 completed 事件
        Controller-->>Client: OpenAI Images SSE
    end
    CodexProxy->>CodexOAuth: record_auth_file_success()
    opt 主动用量刷新限频已到
        CodexOAuth->>CodexOAuth: 调度 60 秒后的后台刷新
        CodexOAuth->>ChatGPT: GET /backend-api/wham/usage
        CodexOAuth->>CodexOAuth: 更新七天用量终点
    end
```

编辑请求按原顺序将上传文件、图片 URL 或文件 ID 放入 `images`。生成和编辑均不发送对话历史。客户端在原生工具成功后自行保存图片并将路径返回模型。

### 6.4 Claude Downstream -> OpenAI Chat Upstream

```mermaid
sequenceDiagram
    participant Client
    participant Controller
    participant Service
    participant Translator
    participant Executor

    Client->>Controller: POST /v1/messages
    Controller->>Service: proxy_request()
    Service->>Translator: claude_chat -> openai_chat
    Note over Translator: tool 消息保留文本；媒体在全部并行 tool 消息之后补传到 user 消息，并标注调用 ID
    Translator-->>Service: upstream chat request
    Service->>Executor: execute HTTP request
    Executor-->>Service: HTTP response + lazy chat SSE stream
    Service->>Translator: translate first stream event
    Translator-->>Service: first Claude event
    Service->>Service: 编码并预取首个非空下游字节
    alt 提交前 transport 失败且仍有尝试次数
        Service->>Executor: 关闭当前上游响应
        Service->>Service: 下一次尝试重新进入请求、转换、编码与首块预取
    else 下游流已提交
        Service-->>Client: first Claude-style SSE event
        alt message_stop 完成
            Service->>Service: 成功完成回调与统计
        else 提交后 transport 或流处理失败
            Service-->>Client: event: error
        else 客户端取消
            Client-->>Service: close downstream connection
            Service->>Executor: close upstream response
            Service->>Service: 记录 known、partial 或 unknown usage 统计
        end
    end
```

### 6.5 Model Mapping Strategy and Failover

```mermaid
sequenceDiagram
    participant Client
    participant Controller
    participant Mapping
    participant TargetA
    participant TargetB
    participant SQLite

    Client->>Controller: request model=public_model
    Controller->>Mapping: acquire_target(public_model)
    Mapping->>SQLite: read strategy, current target and runtime states
    Mapping-->>Controller: TargetA
    Controller->>TargetA: exhaust provider/auth/OAuth candidates
    alt TargetA returns 429 before stream commit
        TargetA-->>Controller: 429 + Retry-After
        Controller->>Mapping: record_failure(429)
        Mapping->>SQLite: persist cooldown and clear current target
        Controller->>Mapping: acquire_target(exclude TargetA)
        Mapping-->>Controller: TargetB
        Controller->>TargetB: proxy request
        TargetB-->>Controller: 2xx response
        Controller->>Mapping: record_success(TargetB)
        Mapping->>SQLite: persist current TargetB
        Controller-->>Client: TargetB response
    else TargetA has a recoverable failure after stream commit
        TargetA-->>Client: protocol error in current stream
        Controller->>Mapping: record_failure(TargetA)
        Mapping->>SQLite: cool down TargetA for later requests
    else TargetA reports a long-lived unavailable status
        TargetA-->>Controller: 3xx / 404 / 405 / 410
        Controller->>Mapping: record_failure(TargetA)
        Mapping->>SQLite: auto-disable TargetA for later requests
    else client cancels
        Client-->>Controller: close downstream connection
        Note over Controller,SQLite: mapping runtime state remains unchanged
    end
    Note over Mapping,SQLite: highest_priority re-ranks normal candidates on every request
    Note over Mapping,SQLite: sticky_failover keeps the current normal candidate
    Note over Mapping,SQLite: fallback excludes active 429 cooldowns
    Note over Mapping,SQLite: all targets cooling returns 429 and Retry-After
    Note over Mapping,SQLite: otherwise choose the highest-priority runtime target and stop fallback retry after one failure
```

## 7. Runtime Boundaries

### 7.1 Protocol Families

当前协议族面向以下目标客户端：

- OpenCode
- Codex
- Claude Code
- Cherry Studio

系统内置协议族聚焦 OpenAI Chat Completions、OpenAI Responses / Codex 与 Claude Messages。Gemini / Antigravity 等协议面不属于当前内置协议族范围。

### 7.2 Stream Format Ownership

流格式判断属于代理内部责任。

用户只需要清楚：

- 上游是什么协议
- 下游要暴露成什么协议集合

上游到底是 SSE、NDJSON 还是非流式，由 executor / decoder 自动判断。

流提交边界由首个非空目标协议编码字节定义。提交后的错误输出格式由下游协议决定，当前流不执行透明重试。目标协议终止事件已经发出时，后续 HTTP framing 异常保持逻辑完成状态。

API Key 管理列表默认读取持久化自定义顺序。旧库首次增加 sort_order 时按 created_at 降序、id 升序初始化，新建 Key 位于列表开头。排序操作读取全量 ID 并在同一事务内移动单项，分页外记录保持相对顺序；此顺序不参与鉴权、限流或数据平面路由，不持有新增运行时缓存。

统计候选接口 GET /api/statistics/filter-options 经 WebController、LogService、LogRepository 合并请求明细与日聚合中的用户、请求模型、映射目标模型、响应模型和 IP，映射目标候选字段为 `target_models`。全部统计、请求明细与导出沿相同分层传递多选条件；`target_model_id` 与 `response_model` 按最终请求记录筛选，该请求的所有上游重试仍参与成功率计算。架构未变化。

### 功能设置与数据面准入

`FeatureSettings` 与 `useFeatureSettings` 共用当前页面的设置快照和串行提交队列。API Key 总开关控制既有下游鉴权流程；OAuth 总开关由 Codex / Claude 代理服务在模型枚举、路由匹配和转发入口逐次读取。关闭时不发布 OAuth 文本或图片模型，转发入口返回 `oauth_disabled`，不触发上游请求；已有请求继续完成。账号管理、凭据刷新和网络配置保持独立。模型映射始终启用，仍尊重映射及目标自身的启停状态。

```mermaid
flowchart LR
    Page[API Key / OAuth 页面] --> Save[SettingsService / 配置写锁]
    Save --> Snapshot[ConfigManager 快照]
    Request[新模型请求] --> Key[既有 API Key 鉴权]
    Snapshot -.->|api_keys.enabled| Key
    Key --> Route[Provider / 模型映射 / OAuth 路由]
    Snapshot -.->|oauth.enabled| Gate[OAuth 目录与转发入口]
    Route --> Gate
    Gate -->|启用| Upstream[OAuth 上游请求]
    Gate -->|关闭| Skip[不发布模型 / 不转发]
    Page --> Manage[认证文件 / 模型目录 / 网络弹窗]
```
