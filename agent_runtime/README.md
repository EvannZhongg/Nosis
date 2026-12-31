# Agent Runtime

`agent_runtime` 是 Nosis 唯一的应用 Runtime 装配层。它读取应用配置和 Workspace 状态，把 [`agent_core`](../agent_core/README.md) 的机制组装成 Bridge 与自动化任务可调用的运行实例，但不实现 Agent 决策逻辑。

## 目录

- [Runtime 入口](#runtime-入口)
- [Execution Plane](#execution-plane)
- [MCP 生命周期](#mcp-生命周期)
  - [子 Agent 的 MCP 选择](#子-agent-的-mcp-选择)
- [Session 与 Turn 生命周期](#session-与-turn-生命周期)
- [配置与默认资源](#配置与默认资源)
- [Provider 路由与协议](#provider-路由与协议)
- [设置服务](#设置服务)
- [Workspace Instructions](#workspace-instructions)
- [Plugin 与扩展发现](#plugin-与扩展发现)
  - [Plugin Hooks](#plugin-hooks)
- [附件与自动化任务](#附件与自动化任务)
- [模块索引](#模块索引)

## Runtime 入口

`RuntimeHost` 是共享入口，由会话控制、执行面、Turn 控制和队列组成。

```text
RuntimeHost
├── SessionRuntimeController   Session、Workspace、Provider、权限与计划
├── ExecutionPlaneManager     Agent、Tool、MCP 连接、Memory、Job 等原子装配
├── TurnRunner                Turn、steer、cancel 与结束结果
└── 工作队列                   串行处理用户输入、自动化任务和结果通知
```

用户输入、自动化任务和异步结果共用同一 Session Runtime 的串行队列。不同 Session 独立执行。

`RuntimeServices` 持有一个进程内共享的 EnvironmentReloader、SettingsStore 和
AutomationService。每个打开的 Session 由一个 RuntimeHost 持有。RuntimeServices 也按 Session 查找其权限控制器，供自动化任务在另一会话中更新权限。
Bridge 退出时先停止 Automation 接收新触发，再取消并关闭各 Runtime。
默认 Provider 的代码、tokenizer 与 TLS 信任上下文在进程启动时预热，不发送模型请求。

## Execution Plane

`ExecutionPlane` 持有一次完整执行所需的对象：

- Workspace 与选定的模型引用
- 已解析的 Agent 配置及配置 fingerprint
- Workspace Instructions 及其 fingerprint
- 已装配的 Agent（含其 Tool）与执行路由
- Memory、MCP Client Manager、桌面能力、后台 Job 和上下文窗口

`ExecutionPlaneManager.ensure()` 在首个 `user_turn` 到来时延迟装配。复用条件是 Workspace、模型引用、解析后的 Agent 配置、配置 fingerprint、Instructions fingerprint 与有效 MCP 配置全部一致；任一变化时旧 plane 整体关闭并在下一次使用时重新创建。关闭时由执行面关闭其 MCP 连接及 stdio 子进程。

空闲时可调用 `RuntimeHost.refresh_runtime()` 显式强制重新装配，即使上述输入未变化也会重建执行面，重新读取 Prompt、Skill、Plugin Agent，并重连 MCP、重新发现工具。该操作保留当前 Session、Journal、权限和 Plan，不调用模型、不创建 Turn；结果通过 `starting → idle/failed` 反馈。装配失败不会发布半成品，可修正后再次刷新；旧执行面关闭后的失败不恢复旧资源。正常 Turn 仍沿用原有变更检测。

装配阶段负责：

- 创建主 Provider、`fast_model` 对应的辅助模型 Provider、视觉 Provider 和图片生成 Provider
- 按选中的协议与模型路由导入对应适配器；原生 OpenAI 和 DeepSeek 模型的装配和视觉校验不导入 LiteLLM
- 建立宿主与平台沙箱执行器，并按 Session 的权限 preset 决定执行路由授权
- 装配桌面截图与输入能力；Windows 输入使用原生 SendInput，其他平台的 PyAutoGUI、PyScreeze、OpenCV、NumPy 等原生依赖在首次使用桌面 Tool 时才加载
- 从内置 Catalog 按主 Agent 和子 Agent 角色选择 Tool
- 注入 Session、Plan、Memory、Automation、权限、图片和用户交互能力
- 加载 standalone Skill、Plugin Skill、Plugin Agent 与 MCP Server
- 构造子 Agent 角色注册表和后台 Job Manager
- 启动 MCP Server 并汇总非致命 Runtime warning

## MCP 生命周期

每个 Execution Plane 创建自己的 Core `McpClientManager`，直接连接 stdio 或 streamable HTTP Server。工具连接随执行面关闭。RuntimeServices 独立管理长期 MCP Events 连接。二者共享配置和插件发现逻辑。

宿主通过 `RuntimeServices(event_capabilities=...)` 声明部署能力，交付方式由 MCP 客户端按事件协商。内置 Bridge 可以维持推流连接，没有 HTTPS 回调接收端。无法维持长连接的部署可声明 `McpEventCapabilities(streaming=False)`。模型和任务定义均不指定交付方式。

已接入 HTTPS 网关的部署可在 `McpEventCapabilities.webhooks` 中按已认证的 MCP 服务标识注入接收端。接收端以任务 ID 和临时签名密钥建立独立的回调地址，在订阅前完成验签准备。它负责验证原始请求签名与时效、处理验证挑战、去重并可靠接收投递，按服务端订阅 ID 通过 `WebhookInbox.receive` 提供已验证的事件、缺口和终止通知。MCP 客户端负责订阅、续期、游标和注销。接入约定见 [MCP Events 规范](https://github.com/modelcontextprotocol/ext-events/blob/main/specification/beta/events/events.mdx#webhook-based-delivery)。

有启用的 MCP Server 时，Manager 在后台线程加载 SDK，然后并发连接各 Server。SDK 导入时间不计入单台 Server 的启动时限和 Manager 的整体等待时限。Runtime 可同时装配其他依赖，随后通过 `wait_ready()` 获取经过 allowlist 过滤的 `McpTool`。

每台 Server 的进程启动或 HTTP 传输准备、初始化握手（`initialize`）和工具发现（`tools/list`，包括所有分页）共享一份 `startup_timeout_seconds`。超时信息标明 Server 名称、当时等待的阶段及超时原因。stdio 进程创建后，服务端加载自身依赖、等待返回初始化响应的时间计入握手阶段。启动失败只将对应 Server 标记为 unavailable。工具名冲突时拒绝冲突 Server 的整组工具，避免部分注册。

MCP Events 的初始化握手使用 `server/discover`。事件发现（`events/list`）保留每页独立的 `call_timeout_seconds`。

主 Agent 与子 Agent 通过同一执行面的 Tool Catalog 和上下文调用 MCP，审批与取消仍走既有 ToolPolicy 和 Turn 控制。执行面在相同装配输入下复用；失效条件见 [Execution Plane](#execution-plane)，旧执行面关闭时其 MCP 连接一并关闭，随后重新启动和发现工具。

Server 初始化返回的 `instructions` 由 Manager 在成功注册时保存为执行面内的固定快照。主 Agent 与子 Agent 按实际选出的 MCP ToolSet 取得相关 Server 的完整说明，在创建 Agent 时追加到 system prompt 的 Workspace Instructions 与 Skill 目录之后、Memory 和压缩摘要之前。说明保留 Server 身份及原文，不另行列举工具名，不覆盖执行、授权或任务约束；无可见工具、无说明或注册失败的 Server 不注入。说明顺序不受连接完成顺序影响，不随 Turn、计划或 Jobs 更新，也不由历史压缩摘要替代。

stdio 的相对 cwd 基于 Workspace 解析，未配置时使用当前 Workspace；Plugin Server 的 cwd 由 PluginLoader 解析到 Plugin 根目录。streamable HTTP 直接使用当前 Runtime 的环境与配置 headers。

### 子 Agent 的 MCP 选择

`agent_config.json` 的 `subagent_roles.<role>.tools` 声明内置工具，独立的 `mcp` 字段声明 MCP 引用，默认 `{}`，不授予任何 MCP 工具：

```json
{
  "description": "Search documentation.",
  "tools": {"read_file": true},
  "mcp": {
    "analyzer": true,
    "docs": {"search": true},
    "review-kit:writer": {"write": false}
  }
}
```

服务器键使用完整身份（Plugin Server 为 `plugin:server`），工具键使用服务器返回的原始名，不使用模型可见的 `mcp__...` 限定名。服务器值为 `true` 时允许当前全部可用工具；`false` 或未声明时不允许。工具映射全部为 `true` 时是白名单，只允许列出的工具；全部为 `false` 时是黑名单，允许除列出工具外的其他工具。单个服务器的空映射、混用 `true`/`false` 或非 boolean 值均为配置错误。

配置解析只检查上述结构；Runtime 在 MCP 发现、上游 `tools.enabled` 过滤和完整 Catalog 装配后统一验证引用并展开。未知服务器、不可用的显式工具引用（含黑名单项）会报告对应角色的配置错误。配置中已知但禁用或不可用的服务器以 `true` 选择时得到空工具集；任何选择都不能绕过服务器启用状态和上游 allowlist。

展开结果按内置工具固定顺序、MCP 限定名字典序保存为执行面快照，再交给 Core 生成 ToolSet。白名单不会自动授予新增工具；黑名单和 `true` 会在下一次执行面重建时纳入服务器新增且上游允许的工具。复用同一执行面时，切换 Session 或执行 Turn 不会重新展开。

## Session 与 Turn 生命周期

`SessionRuntimeController` 在 `open_session` 时完成轻量控制面初始化：

- 创建或恢复 Session，并绑定 Workspace
- 选择显式、Session 已保存或默认的模型引用，并将选择写入 Session
- 连接 append-only Journal sink
- 恢复计划和权限 preset

此时不会创建 Provider、MCP、Tool 或 Agent。真正的执行面由首个 Turn 延迟创建。

切换 Session 时先准备目标会话并取得 Journal 写入权，再由 `RuntimeHost` 释放原执行面的会话资源并提交新绑定。目标准备失败不会释放原会话的 Journal、权限、计划或执行状态；重新选择当前 Session 则复用已持有的 Journal 写者。

Workspace 与 Session 元数据的首次登记和 `updated` 刷新时机由 Core 持久化层定义（见 [Core 的 Session、计划与持久化](../agent_core/README.md#session计划与持久化)）；Runtime 在打开或重新选择 Session、切换 Workspace 与 Turn 生命周期节点调用对应操作。

后台 Job 发布可消费结果时，`RuntimeHost` 在该 Session 的队列中安排一次检查。每个 `ask_user` 答案或单题取消都触发通知，无需等整组完成。队列合并同时待处理的通知，出队时重新检查绑定和待消费结果。活动 Turn 已消费的结果不会启动新 Turn，最后一个安全点之后到达的结果会以新 `turn_id` 启动 `job_result` Turn。排队期间通道保持忙碌，停止后不再唤醒。

结果 Turn 继承来源 Turn 的交互限制。合并消费的结果中只要有无人值守来源，整轮就按无人值守执行。关闭或重建执行面所引起的批量取消只持久化结果。打开 Session 时，Runtime 在恢复 Journal 和提交绑定后检查待消费结果，包含恢复生成的中断结果。只要仍有待消费结果，就安排同样的队列检查。初始快照发出后，即使用户没有输入，也可能启动结果 Turn 并调用模型。队列仅用于合并通知，重启时可从 Journal 重新建立。

`TurnRunner` 保证一个 Host 同时只有一个活动 Turn，并统一处理：

- 尚在排队或已经运行的 steer
- 排队取消、活动取消和 Host shutdown
- Runtime phase 回调
- 成功、取消、失败以及启动阶段失败的结构化结果
- 成功 Turn 后的长期记忆 reconcile

`RuntimeCallbacks` 是 Runtime 对宿主的窄接口，用于发布事件、phase、计划与 MCP 状态，以及请求授权或向用户提问。

## 配置与默认资源

`config.py` 负责初始化和读取 `~/.nosis/`：

| 路径 | 用途 |
| --- | --- |
| `provider_config.json` | Provider 定义，主 Agent、视觉、图片生成、辅助模型 `fast_model` 和角色路由 |
| `agent_config.json` | Tool、上下文、记忆、Skill 路径、子 Agent、MCP、Instructions、新 Session 默认权限与 scratch Workspace |
| `tool_config.json` | Web Search、Web Fetch 的 provider 与密钥配置 |
| `im_channels.json` | 移动端 / IM 通道配置，默认提供禁用的飞书模板；由 `interfaces/mobile` 读取 |
| `.env` | `${ENV_NAME}` 引用的密钥，由 `settings.py` 读写 |
| `prompts/` | `Soul.md`、`SubAgent.md`、`Consolidator.md`、`GlobalMemory.md`、`WorkspaceMemory.md`、`SessionTitle.md`、`SessionSummary.md` |
| `skills/` | standalone Skill |
| `plugins/` | Plugin 安装目录 |
| `AGENTS.md` | 用户级全局 Workspace Instruction |
| `MEMORY.md` | 全局长期记忆 |

Session 与 Workspace 数据由 Core 持久化层写入 `sessions/` 和 `directory.sqlite`；自动化任务与运行记录位于 `automation.jsonl`；附件与生成图片位于 `<workspace>/.nosis/attachments/`。

仓库内的 [`defaults/`](defaults) 是首次初始化时的安装源。已有配置、Prompt、Skill 或 Plugin 目录不会被默认资源覆盖。

`tool_config.json` 提供 `web_search` 和 `web_fetch` 两个配置段。搜索默认使用无需密钥的 `duckduckgo`，也可选择 `exa`、`deepseek` 或 `keenable`（未配置密钥时请求按 IP 限速的公共端点，搜索内容按默认数据策略记录），也可选择 `firecrawl`（无需密钥即可使用，填写密钥后随请求发送）；抓取默认使用 `direct`，也可选择 `deepseek`：

```json
{
  "web_search": {
    "provider": "duckduckgo",
    "providers": {
      "exa": {"key": "${EXA_API_KEY}"},
      "deepseek": {"key": "${DEEPSEEK_API_KEY}"},
      "keenable": {"key": "${KEENABLE_API_KEY}"},
      "firecrawl": {"key": "${FIRECRAWL_API_KEY}"}
    }
  },
  "web_fetch": {
    "provider": "direct",
    "providers": {
      "deepseek": {"key": "${DEEPSEEK_API_KEY}"}
    }
  }
}
```

`key` 可以是明文或 `${ENV_NAME}` 引用，引用从进程环境（含 `~/.nosis/.env`）解析。Runtime 只解析选中 provider 的密钥，作为 `tool_settings` 注入 Tool 执行上下文；Core 不读取配置文件或环境变量。两个工具分别配置 provider 和 key，可引用同一个 `DEEPSEEK_API_KEY`。

`tool_config.json` 只选择 provider 与密钥，工具是否可用仍由 `agent_config.json` 的 `main_agent.tools` 和对应角色开关决定，两个配置段都必须存在。配置或 `.env` 变化会在下次 Turn 按 [Execution Plane](#execution-plane) 规则重建执行面，主 Agent 与子 Agent 共用同一份解析后的设置。

provider 的鉴权失败降级、403 处理以及查询与 URL 语义都属于 Tool 行为，由 Core 实现并记录在 [Core 的 Tool 系统](../agent_core/README.md#tool-系统)；本层只负责把选中的 provider 与密钥注入执行上下文。

`agent_config.json` 的 `skills.global_paths` 相对配置目录解析、`skills.workspace_paths` 相对当前 Workspace 解析。同名 Skill 保留最先注册的来源，Plugin Skill 排在配置来源之后。

## Provider 路由与协议

在 `provider_config.json` 中，每个 Provider 保存一组 `url` 和 `key`。其 `models` 至少包含一个配置。每个配置独立设置服务端模型 ID、API 协议、上下文上限和推理参数。下面两个模型共用连接和密钥。

```json
{
  "main_agent": {"model": "gateway/main", "vision_model": ""},
  "fast_model": {"model": "gateway/fast"},
  "subagent": {"model": "", "vision_model": ""},
  "subagent_roles": {},
  "providers": {
    "gateway": {
      "url": "https://api.openai.com/v1",
      "key": "${OPENAI_KEY}",
      "models": {
        "main": {"model": "gpt-5", "api": "responses", "reasoning_effort": "high"},
        "fast": {"model": "gpt-5-mini", "api": "responses"}
      }
    }
  }
}
```

路由与 Session 使用 `Provider ID/配置名`。两段均以字母或数字开头，可含字母、数字、点、下划线和连字符。服务端模型 ID 单独保存在 `model` 字段，可以包含斜杠。修改模型参数时保留配置名，即可保持已有引用。删除或重命名前先检查路由和会话引用。旧版单模型配置需要按新结构重写。

新会话默认使用 `main_agent.model`。GUI 输入栏和 TUI、IM 的 `/model` 都先选择 Provider，再选择模型。切换仅影响当前会话。子 Agent 的 `model` 按角色、子 Agent 默认值、当前会话选择的顺序解析。视觉模型 `vision_model` 按角色、子 Agent、主 Agent 的顺序查找显式配置。图片生成通过 `image_generation.provider` 复用连接，`image_generation.model` 单独指定图像模型。删除角色（含卸载提供该角色的插件）后，`provider_config.json` 中指向它的显式路由会成为未知角色并在装配时报错，需一并删除；禁用角色不影响路由解析。

空字符串表示继续继承。`fast_model` 用于长期记忆合并和 Session 标题，未配置时沿用当前选中的主模型。主 Agent 与子 Agent 的记忆合并共享这个 Provider。上下文压缩始终使用当前 Agent 自己的 LLM，复用原请求前缀。辅助调用在所属 Session 的 JSONL Journal 中记录实际模型、任务、状态、耗时和用量。图片生成使用独立 `image_generation` 配置，模型请求超时和额外重试次数来自 `agent_config.json` 的 `provider` 字段。

`agent_config.json` 中的 `generate_session_summary` 默认为 `true`，与标题开关相互独立。主 Session 的 Turn 成功结束后，若尚无路由摘要，Runtime 按 `SessionSummary.md` 在后台用当前 Agent 的主模型生成，沿用主请求的系统提示、工具定义和完整上下文前缀。摘要写入 `session.json`，不进入后续对话，也不改变压缩检查点。生成失败、取消或响应无效时在后续 Turn 重试，写入后不再重新生成。

图片生成的尺寸按 `image_generation.model` 的 LiteLLM 路由映射：OpenRouter 使用 `image_config.aspect_ratio/image_size`，Gemini（含 Vertex AI Gemini）使用 `imageConfig.aspectRatio/imageSize`，OpenAI 与 Azure 使用原生 `size`。OpenAI 的 `1K/2K/4K` 分别以最长边 `1024/2048/3840` 像素为目标，在 16 像素网格上保持精确比例；`1K` 在必要时增大到满足最小像素数。例如 GPT Image 2 的 `1K + 16:9` 为 `1280x720`，`2K + 16:9` 为 `2048x1152`，`4K + 16:9` 为 `3840x2160`。也可直接指定 `image_size: "1536x864"` 或 `"auto"`；显式尺寸须与所配置的比例一致，`auto` 不可同时指定固定比例。超出模型像素或边长限制的组合直接报错（例如 `4K + 1:1`），不会自动降低尺寸；分辨率不映射到 `quality`。OpenRouter 的文本生图和参考图生图统一通过 LiteLLM Chat Completions 传递尺寸与图片，避免图片编辑适配器丢弃尺寸配置。

每个 `providers.<name>.models.<配置名>` 条目可以配置 `api: "responses"` 或 `api: "chat_completions"`，按协议选择原生 OpenAI SDK；与中转域名无关，也不在失败后切换协议。显式选择协议时，除 `deepseek/` 路由前缀会移除外，`model` 是原样发送的服务端模型 ID，例如 `gpt-6-astra` 或 `openai/gpt-5`（后者适用于要求该 ID 的网关）。

省略 `api` 时，无路由前缀（已知 DeepSeek 模型名除外）或使用 `openai/` 前缀的模型默认使用 Responses，并移除 `openai/` 前缀；`deepseek/` 路由和已知的 DeepSeek 无前缀模型名默认使用原生 Chat Completions，并移除 `deepseek/` 前缀；其他带前缀的服务商路由使用 LiteLLM。协议选择不依赖联网模型目录，DeepSeek Flash 与 V4 Pro 使用本地发布资料而不查询 LiteLLM 元数据，未知 DeepSeek 模型要求显式上下文上限且不映射旧别名。主 Agent、视觉和子 Agent 共用同一装配入口。

可选的 `reasoning_effort` 值为 `none`、`minimal`、`low`、`medium`、`high`、`xhigh` 或 `max`；具体模型只支持其中的子集。原生 Responses 发送 `reasoning.effort`，原生 Chat Completions 发送 `reasoning_effort`，其他路由保留其参数映射。省略该字段时使用上游默认值。`reasoning_parameters` 可以覆盖推理参数，`extra_body` 用于网关扩展字段，例如 `{"extra_body": {"enable_thinking": true}}`；原生 Chat 的额外推理字段也通过 SDK 的扩展 body 发送。

## 设置服务

`SettingsStore` 是配置读取和写入的统一应用服务：

- 生成已脱敏的 Provider、路由、Agent、Skill、Plugin、Agent component 和 MCP 快照
- 校验并原子写入 Provider、路由和 Agent 配置
- 把 API key 写入 `.env`，不在快照中返回正文
- 使用 revision 防止基于旧快照覆盖新配置
- 计算配置 fingerprint，供 Execution Plane 判断是否失效

GUI HTTP API 和 Bridge 设置消息都复用该服务。

## Workspace Instructions

`instructions.py` 在每个执行面检查点读取：

1. `~/.nosis/AGENTS.md`
2. `agent_config.json.workspace_instruction_files` 指定的 Workspace 根目录文件

默认 Workspace 文件为 `CLAUDE.md` 和 `AGENTS.md`。来源按上述顺序从高到低排列；只读取 Workspace 根目录，不递归子目录，也不向父目录搜索。

内容进入主 Agent 与子 Agent 的 system context，不写入会话 transcript，也不参与历史压缩。文件内容或配置列表变化会改变 fingerprint，并触发 Execution Plane 重建。

## Plugin 与扩展发现

`PluginManager` 从 `~/.nosis/plugins/<plugin-name>/plugin.json` 发现 Plugin。Runtime 为各项能力添加命名空间，交给已有 Skill、Tool、MCP、子 Agent 和 Hook 子系统。

```json
{
  "name": "example",
  "version": "1.0.0",
  "description": "Example capability package",
  "capabilities": ["skills", "mcp", "agents", "hooks"],
  "components": {
    "skills": ["skills"],
    "mcp": [".mcp.json"],
    "agents": ["agents/reviewer.md"],
    "hooks": ["hooks/hooks.json"]
  }
}
```

- Skill 注册为 `<plugin>:<skill>`，每个直接子目录使用标准 `SKILL.md`。
- MCP Server 保存为 `<plugin>:<server>`；是否加载仍受 `agent_config.json.mcp.enabled` 总开关控制。
- Agent component 使用 YAML frontmatter 声明 `name`、`description`，可选 `tools` 和 `model`；注册为 `<plugin>:<agent>`。
- 顶层 [`tools`](../docs/plugin-interop.md#直接声明命令工具) 直接声明命令工具，注册为 `plugin__<plugin>__<tool>`，独立于 MCP 开关。
- Agent 的 `tools` 可显式选择完整的插件工具名和 MCP 工具名。省略时仅使用内置角色工具。
  校验与缺失引用的处理见 [Plugin 组件互通](../docs/plugin-interop.md#子-agent-的工具选择)。
- Hook component 声明命令检查点，注册为 `<plugin>:<hook>`，见下节。

standalone Skill 与 MCP 使用同一套 Core registry / manager，不存在 Plugin 专用执行路径。
装配、静态校验、错误隔离与文件变更的完整边界见 [Plugin 组件互通](../docs/plugin-interop.md)。

### Plugin Hooks

`components.hooks` 声明版本化的 command Hook 文件。Runtime 解析与装配，Core 在输入、工具执行前后和正常结束前应用决策，复用现有 Tool、权限和进程执行链。声明变更通过 `/refresh` 生效。公开契约和测试边界见 [Plugin Hooks](../docs/plugin-hooks.md)。

## 附件与自动化任务

`attachments.py` 为 GUI 和 IM 共用上传落盘、文件命名与真实图片格式探测，并验证提交的附件位于当前 Workspace，转换为 Core 的 `ImagePart` 或 `FilePart`。主 Agent 的 `present_file` Tool 将交付文件快照保存为附件，沿用 Tool 执行、Journal 与 `tool_media` 事件链路。Tool 附件默认只用于模型观察，`present_file` 显式设置 `present_to_user=true`；Core 将观察附件写入 `tool_media` 消息，将交付附件写入 `tool_delivery` 消息，后者从模型上下文投影中排除，不受模型图片输入的字节限制。Core 按交付标记分开发出媒体事件，IM 仅发送显式交付的附件。`.nosis/attachments/` 是存储目录，不表达交付意图。

Automation 使用任务的 `target_session_id` 提交 Turn，Runtime 使用该 Session 当前的 Workspace、Provider 和权限 preset。自动化 Turn 的来源为 `automation`，人工审批按无人值守规则拒绝，工具列表隐藏 `ask_user`。通过 Bridge 附着的客户端可以看到自动化 Turn 的事件和结果。

触发先记录为 `queued`，取出执行时才记录 `started_at` 和 `running`。同一个时间任务重叠时记录 `skipped`。事件在收件箱中合并，重启后继续投递仍在排队的事件批次。执行中的 Turn 中断后不重放。详见[自动化任务](../docs/automation.md)。

## 模块索引

| 模块 | 职责 |
| --- | --- |
| `host.py` | RuntimeHost 公共入口和控制器协调 |
| `services.py` | 进程内共享的配置服务、环境重载、Settings 与 Automation |
| `execution_plane.py` | 一次原子装配的资源容器 |
| `plane_manager.py` | Execution Plane 创建、复用、失效与关闭 |
| `session_controller.py` | Session、Workspace、Provider、权限与计划绑定 |
| `turn_runner.py` | Turn、steer、cancel 和结果 |
| `automation_turn.py` | 自动化 Turn 请求与完成结果 |
| `role_tools.py` | 把角色声明在装配完成的 Catalog 与 MCP 选择上展开为 ToolSet |
| `session_metadata.py` | 执行面持有的 Session 标题和路由摘要任务 |
| `config.py` | 配置目录初始化、Provider 与 Prompt 读取 |
| `settings.py` | 配置快照、校验、写入和 fingerprint |
| `plugins.py` | Plugin manifest、命令工具、Skill、MCP、Agent 与 Hook component 发现 |
| `instructions.py` | Workspace Instructions 来源读取与 fingerprint |
| `attachments.py` | 入站附件解析 |
| `desktop/` | 桌面截图、输入、应用与网址启动、动作后画面比较和 Windows 窗口定位 |
| `callbacks.py` | Runtime 对宿主的回调接口 |
