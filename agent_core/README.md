# Agent Core

`agent_core` 提供与应用界面无关的 Agent 执行机制。它不知道 TUI、GUI、Bridge、配置目录或进程来源，也不负责选择具体 Workspace 和 Provider。

依赖方向如下：

```text
interfaces → agent_runtime → agent_core
```

`agent_core` 不 import `agent_runtime` 或 `interfaces`。应用级配置读取、Plugin 发现和对象装配由 [`agent_runtime`](../agent_runtime/README.md) 完成。

## 目录

- [执行模型](#执行模型)
- [基础类型与配置](#基础类型与配置)
- [Session、计划与持久化](#session计划与持久化)
- [上下文与内容](#上下文与内容)
- [Tool 系统](#tool-系统)
- [命令执行与权限](#命令执行与权限)
- [Provider 与模型协议](#provider-与模型协议)
- [Memory、Job 与 Automation](#memoryjob-与-automation)
- [Workspace Instructions](#workspace-instructions)
- [Skill、MCP 与子 Agent](#skillmcp-与子-agent)
- [Hooks](#hooks)

## 执行模型

`Agent` 实现显式的 Agent Loop：构造模型请求、接收流式输出、组装 Tool Call、执行 Tool 批次、把结果回灌模型，并根据完成、错误、取消和调用上限结束当前 Turn。

`Agent.run()` 成功返回 `AgentRunResult`，包含最终回答 `content` 和最后一次普通模型调用的 `usage`。执行过程和 Provider 状态保存在 Session Journal 中。

执行过程通过结构化事件输出，包括文本与 reasoning 增量、完整消息、Tool 批次、Tool 调用与结果、媒体、上下文窗口、steer 应用和后台 Job 状态。Core 不决定这些事件在前端如何展示。

相关模块：

| 模块 | 职责 |
| --- | --- |
| `agent.py` | Agent Loop、执行事件和终止条件 |
| `tool_batch.py` | Tool 批次调度、结果回灌、Journal 记录与清理 |
| `turn_control.py` | Turn 取消和用户 steering mailbox |
| `loop_policy.py` | 调用上限、重复调用防护与 Turn 续跑策略 |
| `errors.py` | Runtime 错误的结构化表示 |
| `prompting.py` | 主 Agent 与子 Agent 的系统提示模板替换、位置排序和最终拼接 |
| `prompt_contributors.py` | 系统提示的只读事实、分段渲染函数及默认组合 |
| `prompt_sections.py` | 系统提示和运行时上下文共用的分段合并、标签和转义规则 |

## 基础类型与配置

与前端无关的基础类型，以及 Core 侧的配置结构定义和文件加载；配置目录的位置与来源仍由 `agent_runtime` 决定。

| 模块 | 职责 |
| --- | --- |
| `config.py` | `AgentConfig` 及上下文、记忆、Provider、Skill、子 Agent 角色等配置结构与 `load_agent_config` |
| `workspace.py` | `Workspace` 类型与路径包含校验 |
| `path_utils.py` | 路径比较与包含判断 |
| `atomic.py` | 文件原子写入 |
| `file_lock.py` | 阻塞与非阻塞独占文件锁机制；错误策略与持锁生命周期由调用方管理 |
| `time_utils.py` | UTC 时间序列化 |

## Session、计划与持久化

`Session` 是执行状态的事实来源。对话、Tool 执行、Job、计划和恢复所需状态以 append-only Journal Event 表示；`JsonlSessionStore` 负责 JSONL 持久化、元数据、Session 列表、跨 Session 对话全文搜索与恢复。

`session.py` 中的 `TURN_TRANSITIONS` 和 `JOB_TRANSITIONS` 按当前状态和事件类型列出合法目标状态。写入前与回放时使用同一套检查。一个 Session 同时只能有一个运行中的 Turn，已提交的 Job 可以跨 Turn 启动和结束。恢复会把运行中的 Turn 标为 `unknown`，把已提交或运行中的 Job 标为 `interrupted`。终态不可改写。

Session 根目录下，每个 Workspace 使用绝对路径的 URL 编码作为 `workspace_id`，目录为 `<sessions>/<workspace_id>/`。其中的 `workspace.json` 保存 `workspace_id`、绝对路径 `path`、目录名称 `name`（根目录使用路径 anchor，如 `F:\` 或 `/`）、UTC 时间 `created` 和 `updated`。首次创建 Session 时登记 Workspace；Core 的 Session 持久化操作只确保元数据存在，不刷新已有记录。Runtime 在成功打开或重新选择 Session、切换 Workspace，以及 Turn 开始和结束（含失败、取消）时刷新 `updated`，`created` 保持不变。中间消息、Tool、Job、权限与 Provider 记录，以及只读加载、列表和搜索不单独刷新时间。Workspace 元数据使用独立文件锁与原子写入，多个 Session 共用一份记录；嵌套的子 Agent Journal 不另建 Workspace 记录。已有目录缺少元数据或名称为空时，由 `scripts/backfill_metadata.py` 手动补全，Runtime 不自动迁移。

Runtime 在 `workspace.json` 和 `session.json` 中保存元数据。Core 在相同的文件锁内将字段同步到配置目录下的 `directory.sqlite`，默认路径为 `~/.nosis/directory.sqlite`，与 `sessions/` 同级。`workspaces` 和 `sessions` 保存目录，`documents` 保存可检索的 Journal 文本。子会话通过 `parent_session_id` 关联父会话，随父会话移动和删除。独立使用的无分组 Journal 不创建数据库。

Schema 版本为 4。版本不匹配时从 JSON 和 Journal 重建派生数据，表结构、版本和记录在同一事务中提交。首次重建会顺序读取所有会话的 Journal。JSONL 仍在每次追加后执行 fsync。

按 ID 定位主 Session、列举会话和搜索正文均查询 SQLite，执行恢复仍读取 JSONL。列表仅显示已有 Journal 且有活动的主会话。Workspace 按 `updated`、路径降序排列，组内按 `journal_mtime_ns`、Session ID 降序排列。首次活动初始化排序时间，此后只在 Turn 开始、结束（含失败、取消、中断）或恢复时刷新。索引正文、更新标题和权限均保留排序时间。删除 Session 不刷新 Workspace 时间，空组不显示。

按 ID 打开会话时，如果目录中缺少对应记录，Core 从磁盘定位该会话，用当前格式的 JSON 补入 Workspace、该 Session 及其子会话。没有对应文件的 ID 不会凭空生成记录。数据库缺失或缺表时，首次访问会从当前元数据重建完整目录。打开或查询时 SQLite 报告文件损坏或格式无效，Core 会在恢复锁内复查，确认损坏后先保存备份再重建。锁冲突和读写权限错误不会触发替换。

SQLite 事务和文件替换不能跨存储原子提交。若已有记录与文件内容不符，可停止 Nosis 并运行 [`scripts/rebuild_directory.py`](../scripts/README.md#rebuild_directorypy)。重建不改写 JSON 或 Journal，也不补齐旧格式字段。

`search_history` 只向主 Agent 提供，由 `agent_config.json` 中的 `main_agent.tools.search_history` 控制，默认开启。搜索和读取默认使用 `scope="workspace"`，限定当前 Workspace 的主会话。跨 Workspace 需要显式指定 `scope="global"`。这两种范围可用 `include_subagents=True` 包含子会话，搜索时可用 `session_id` 进一步筛选，读取时必须指定 `session_id`。

`scope="session"` 将搜索和读取固定到当前 Workspace 的当前会话，忽略传入的 `session_id`，也不会扩展到子会话。

```python
search_history(action="search", query="索引方案", limit=10)
search_history(action="read", scope="session", seq=42)
search_history(action="read", session_id="...", seq=42, context=3, include_tool_calls=True)
```

搜索按字面匹配，忽略大小写。标题直接取自 `sessions.title`。每次追加只把新增的可检索文本按 `(session_id, seq)` 写入 `documents`，同批元数据和正文共用一次事务。正文包括 `is_user_authored` 的四类输入、`conversation` 来源的助手文本和每次 `context_archived` 的摘要。路由摘要、推理、Provider 数据、工具调用参数与工具结果均不参与搜索。

跨会话搜索按会话轮流返回命中，每个会话最多 3 条，会话内优先返回较新的记录。`has_more` 表示还有未展示的命中，结果中的 `has_more_in_session` 指明该会话是否还有命中。指定 `session_id` 或使用 `scope="session"` 时只受总数 `limit` 限制。

读取时用命中的 `session_id` 和 Journal 序号 `seq` 定位，默认返回该条及前后各三条记录。标题命中没有 `seq`，省略时读取最近三条。显式请求 `include_tool_calls=True` 时才读取该会话的 Journal，将邻近的工具调用加入上下文。GUI 搜索沿用跨 Workspace 的主会话范围，只返回可以跳转到原消息的对话文本。

`read` 对每条正文和每次工具调用的参数分别保留前 4000 个字符。超长正文附带 `text_truncated` 和 `text_original_chars`。超长参数返回字符串预览并附带 `arguments_truncated` 和 `arguments_original_chars`，对象参数按 JSON 序列化后的长度计算，未截断时保留原类型。索引和 Journal 保留全文。

每个 Session 的 `session.json` 在原有标题、活动标记、模型引用 `model_ref`、权限与分叉字段之外，保存 `session_id`、`workspace_id`、`created` 和 `updated`。主 Session 的使用时间与 Workspace 在相同生命周期节点刷新；旧字段的更新语义不变。分叉 Session 使用新的 ID 与创建时间，不继承源 Session 的创建时间；移动 Workspace 时更新自身与嵌套子 Agent 的 Workspace ID。子 Agent 会话继承父会话的 Workspace ID，在创建与执行结束时记录时间；未绑定 Workspace 的独立库调用记录 `workspace_id: null`。旧记录缺少字段时，使用同一补全脚本迁移，运行时不补字段。

Runtime 通过 `JsonlSessionStore.open_journal()` 持有当前 Session 的写入句柄，Session 关闭或切换时释放；子 Agent 在执行期间持有自己的句柄。Windows 句柄仅共享读取，阻止同用户子进程删除、重命名或覆盖打开的 Journal，Runtime 继续通过原句柄追加并 fsync。保护不覆盖已关闭的 Session、其他 Session 文件、POSIX 删除语义或能够终止 Runtime 的进程，不等同于独立权限的审计存储。

`session.json` 和 SQLite 的 `sessions` 表同步记录以下字段。游标按原始 `Session.items` 计数，包含工具调用和工具结果。

| 字段 | 含义 |
| --- | --- |
| `item_cursor` | 最近一次 Turn 结束时的 `len(session.items)`，包含失败、取消和中断恢复，初始为 0 |
| `archived_item_cursor` | 最近一次 `context_archived` 的 `item_cursor`，表示已压缩的前缀 `items[:archived_item_cursor]`，初始为 0 |
| `compression_count` | 已生效的上下文压缩次数，初始为 0 |
| `routing_summary` | 主 Session 的路由摘要，合并换行和连续空白后保留前 600 个字符。未生成时为 `null` |
| `routing_summary_item_cursor` | 摘要输入快照的结束位置，未生成时为 0 |

每次追加 `context_archived` 时立即更新压缩游标和次数，无需等待 Turn 结束。`compression_completed` 记录模型调用尝试，不计入压缩次数。压缩正文和历史边界保存在 Journal 中。恢复执行时按 Journal 回放，GUI 从 Bridge 的 `context_window` 同时取得次数和当前压缩正文。只查询游标和次数时可直接读取元数据。

路由摘要与其游标原子写入。即使生成期间已有新 Turn 完成，摘要游标仍指向原快照边界。分叉时按保留的 Journal 前缀重建 Turn 游标、压缩游标与压缩次数，编辑首条消息会同时清空路由摘要和摘要游标。

`PlanManager` 从最新 `plan_updated` 事件恢复当前计划。计划可跨 Turn 延续，每个步骤记录状态以及不超过 500 字符的结果或阻塞原因。

较大的 Tool 输出由 `ToolResultNormalizer` 保存为 Session Artifact，只把可控大小的预览和 Artifact 引用送回模型。Artifact 是按行读取的文本阅读视图：结构化结果按字段路径展开，字符串保留正文换行，超长行分段写入；Shell spool 也经过同一落盘处理。该视图不作为原始 JSON 解析。

| 模块 | 职责 |
| --- | --- |
| `session.py` | Message、Turn、Tool / Job Execution 和 Journal Event |
| `session_store.py` | append-only JSONL、Session 元数据、列表与全文搜索、恢复 |
| `directory.py` | SQLite 元数据映射、会话定位与列表查询 |
| `session_paths.py` | Session 与 Workspace 存储路径规则 |
| `workspace_metadata.py` | Workspace 元数据、使用时间与并发写入 |
| `plan.py` | 计划状态、更新与序列化 |
| `session_title.py` | 首条输入生成初始标题、首个完成单元后异步生成标题 |
| `session_summary.py` | 生成并校验独立于上下文压缩的路由摘要 |
| `tool_result.py` | Tool 输出预算、预览和 Artifact 落盘 |

## 上下文与内容

消息内容统一表示为文本、图片和文件 part。图片可以进入支持视觉的 Provider；普通附件以 Workspace 文件引用进入上下文。

主 Agent 和子 Agent 共用 `prompting.py` 的组装逻辑。每次渲染都创建一份不可变的 `SystemPromptFacts`，包含 Workspace、工作区指令、按注册顺序排列的技能标识与描述、按可用工具筛选的 MCP 说明，以及子 Agent 的角色文本。渲染函数通过这份快照获取数据，无法通过参数访问 SkillRegistry、Provider 或 MCP 客户端。

`prompting.py` 先按原文替换一次 Markdown 模板变量，再依次拼接角色指令、工作区指令、技能目录和 MCP 说明。`PromptContributors` 为每个位置声明一组纯函数。每个函数返回一段文本或 `None`，同一位置按声明顺序合并，空段省略。主 Agent 默认省略角色指令。

系统提示和运行时上下文共用 `prompt_sections.py` 的 `prompt_block` 和 `prompt_entry`，用成对标签分隔注入的文本。标签名由对应的渲染函数指定。提示可以包含任意 Markdown 和代码，不能按整篇 XML 解析。

来源名称等属性值单独转义。正文只在遇到当前条目或外层块的闭合标签时，将起始的 `<` 写成 `&lt;`。引用、运算符、其他标签和已有实体保持原文，无需对正文统一解码。标签仅用于划分内容，权限仍由执行层判定。Journal 原消息、工具结果和 `MEMORY.md` 文件保持原样，预算按渲染后的请求计算。

`ContextContributors` 按位置组合只读函数。每个函数只接收该位置需要的不可变数据，返回一段文本或 `None`。同一位置的文本按声明顺序合并，全部为空时省略该消息。函数无法通过参数访问 Session、原始消息或 JobManager。

`ContextManager` 固定消息顺序，依次放置稳定前缀（长期记忆、归档摘要）、已归档的历史用户锚点、当前 Turn 中已归档的用户原文、未归档的历史单元和动态尾部（当前计划、后台任务）。带时间戳的用户原文前会插入时间提示。计划和任务变化只更新尾部，保留可缓存的请求前缀。

用户原文和历史单元直接复用 Journal 投影中的消息对象。压缩时，`ContextManager` 按完整单元确定 Journal 游标，用最后一条可见原消息定位主请求中的切分点。压缩使用当前 Agent 的模型，保留主请求的 system、工具定义和原始待归档消息前缀，在尾部追加压缩指令。近期单元和动态尾部不送入压缩，格式修复指令也追加在尾部。

阈值从可用输入预算推导：预算为模型窗口减去 `output_reserve_tokens`，小窗口与超大窗口使用不同的默认比例，配置 `trigger_ratio` 时以配置为准。用户锚点先保留最近两整轮，再按 `user_anchor_token_budget` 向前扩展连续 Turn，判断时计入已选中的全部输入，压缩不会改变保留范围。压缩结果验证后写回 Session，压缩返回的 Tool Call 不执行；超过硬上限时明确失败。默认比例与上限定义在 `context_manager.py`。

| 模块 | 职责 |
| --- | --- |
| `content.py` | 文本、图片、文件与附件数据类型 |
| `projection.py` | 从 Session Journal 投影模型上下文单元 |
| `context_contributors.py` | 各位置的只读输入、默认来源和文本渲染 |
| `context_manager.py` | 请求组装、token 预算、上下文压缩和窗口快照 |
| `media.py` | 图片格式探测、尺寸、编码与 token 估算 |
| `public_url.py` | Web 资源访问前的公网 URL 校验 |

## Tool 系统

`ToolCatalog` 保存跨 Agent、跨线程共享的无状态工具。`ToolSet` 绑定一个 Agent 的工具、上下文和授权策略，`Agent` 从中取得同一份 Session 和运行时服务。

- `ToolRuntimeServices` 保存 Agent 身份、Workspace、Session 和服务句柄。主 Agent 和子 Agent 在构造时显式指定 `is_main`。主 Agent 的 `parent_session_id` 必须为空，子 Agent 必须提供父 Session ID。角色名不参与身份判断。
- `ToolCapabilityFacts.from_services()` 在装配时生成一次不可变的 `base_facts`，包含模型输入能力、可用服务、技能名和角色描述等。沙箱的写入与网络限制由 `ExecutionRouter` 解释。
- `compose_tool_names(facts, configured, dynamic_tools=...)` 按固定顺序组合候选名称并保留首次出现的位置。`available(facts)` 和 `definition(facts)` 只读取能力事实。每次生成定义时按当前权限和交互模式更新快照，服务句柄与密钥留在执行层。
- `ToolInvocation` 保存单次调用的取消信号、Turn 和 Job 标识、交互限制、已解析的执行路由及 Hook 数据。`ToolExecutionContext` 组合 `services` 和 `invocation`，通过 `facts` 提供当前能力快照。`for_job()` 复用服务，`for_child()` 为子 Session 重新绑定角色、视觉能力和记忆，只传递明确共享的服务。

`ToolSet.execute` 统一处理 Hook、执行路由、`ToolPolicy` 授权和取消。普通 `Tool` 接收 `ToolExecutionContext`，插件命令和内部 Hook 命令作为 `InvocationTool` 只接收 `ToolInvocation`。参数不是合法的 JSON object 时，`ToolCall` 保留 Provider 的原文并直接得到 `invalid_tool_arguments` 错误结果，模型可据此重新调用，Turn 不中断。

内置 Tool 覆盖：

- Workspace 文件读取、搜索、列举、写入、编辑和 patch
- Shell 命令执行
- Web Search 与 Web Fetch
- 图片读取、分析与生成
- 桌面截图与输入
- Skill 读取和子 Agent 派发
- 后台 Shell 与子 Agent Job 的查询和取消
- 用户提问、计划更新与长期记忆写入
- 自动化任务创建、修改、查询和删除

`ask_user`、`update_plan`、`remember`、`job_control` 等 Tool 依赖注入的 Runtime 能力，不把应用决策复制到 Tool 内。图片生成与桌面自动化只面向主 Agent；`job_control` 只能查看和取消父 Session 的 Job，子 Agent 角色不可见；角色可见性由装配阶段选择。

桌面 Tool 默认在动作后返回截图，可用 `screenshot: false` 跳过；Windows 支持裁剪可见窗口与窗口相对坐标，窗口动作将最近一次截图路径作为 `observation`，并使用 `hwnd:<十进制>` 指定窗口。

`web_search` 从 `ToolRuntimeServices.tool_settings` 获取 Runtime 注入的 provider 与密钥，Core 不读取配置文件或环境变量。Runtime 在 `~/.nosis/tool_config.json` 中选择 `duckduckgo`（`ddgs` 库，无需密钥）、`exa`、`deepseek`、`keenable` 或 `firecrawl`，详见 [Runtime 配置](../agent_runtime/README.md#配置与默认资源)。

`web_fetch` 同样使用该上下文中的设置，可选择 `direct` 或 `deepseek`。`direct` 提取网页文本并逐次检查重定向；DeepSeek [Fetch API](https://api-docs.deepseek.com/zh-cn/api/fetch/) 返回标题与 Markdown 正文，保留 Markdown 格式并按工具预算截断，请求 URL 最长 8192 个字符。该 API 不返回目标网页的 HTTP 状态码或重定向后的地址，因此结果中的 `url` 是请求地址，不生成状态码与最终地址。两条路径都校验公开 URL 并限制响应字节数。DeepSeek 密钥缺失或返回 401 时降级到直接抓取，结果附带结构化的 `fallback` 原因与实际 `provider`；403 是安全策略拒绝，和其他错误一样直接返回，不重试，也不切换 provider。

后端同时决定 Tool schema 暴露的参数，例如 Exa 的 `include_domains`。DeepSeek 使用 [Search API](https://api-docs.deepseek.com/zh-cn/api/search/)（`POST https://api.deepseek.com/v1/tools/search`），将 `num_results` 映射为 `count`，沿用工具的 1～10 条结果上限；查询限制为 1～128 个 Unicode 字符且不能全为空白，支持 `site:`、`-site:`、引号、`lang:`、`after:`、`before:` 等语法。结果保持统一的 `title`、`url`、`published_date`、`highlights` 格式，其中 `summary` 用作摘要，不请求网页正文。Keenable 使用 [Search API](https://docs.keenable.ai/api-reference/search)：配置密钥时请求 `POST https://api.keenable.ai/v1/search`（`X-API-Key`），未配置密钥时请求按 IP 限流的 `POST https://api.keenable.ai/v1/search/public`（`X-Keenable-Title: Nosis`），因此密钥缺失不会降级；`num_results` 映射为 `max_results`，`snippet` 用作摘要，`published_at` 映射为 `published_date`。Exa、DeepSeek 和配置了密钥的 Keenable 使用 HTTP 状态码识别鉴权错误；Exa、DeepSeek 缺少密钥或返回 401，以及配置了密钥的 Keenable 返回 401 时，仅该次调用降级到 DuckDuckGo，并返回结构化的降级原因；其他错误通过现有 Tool 错误路径返回。Firecrawl 使用 [Search API](https://docs.firecrawl.dev/api-reference/endpoint/search)（`POST https://api.firecrawl.dev/v2/search`）；配置密钥时以 `Authorization: Bearer` 发送，未配置密钥时不带该请求头，同样不会因缺少密钥而降级；`num_results` 映射为 `limit`，`description` 用作摘要。配置了密钥的 Firecrawl 返回 401 时，仅该次调用降级到 DuckDuckGo。

`search_files` 与 `list_directory` 默认 60 秒超时并响应取消。`search_files` 跳过符号链接、junction 以及常见依赖、缓存和构建目录；两者都可传 `timeout_seconds`，`list_directory` 递归只进入真实目录，符号链接与 junction 只列出、不展开目标。

`tools/` 内的主要分工：

| 模块 | 职责 |
| --- | --- |
| `base.py` | Tool 抽象和结构化输入输出 |
| `catalog.py` | Catalog 与按名称选取的 ToolSet |
| `command.py` | 固定命令工具的参数校验，以及与 Hook 共享的 JSON 标准输入和执行结果处理 |
| `config.py` | Tool 开关配置与 Runtime 注入的参数结构 |
| `capabilities.py` | 从 Agent 服务提取工具选择和 Schema 所需的能力事实 |
| `context.py` | Agent 服务、单次调用状态及子 Agent 和 Job 的上下文派生 |
| `paths.py` | 读取路径解析与 Workspace 包含校验 |
| `globs.py` | 文件路径 glob 匹配 |
| `policy.py` | Shell、文件写入、桌面自动化与 MCP 的授权策略组合 |
| `selection.py` | 按配置、能力与 Runtime 注入组合每个 Agent 的 Tool 选择顺序 |
| `../files.py` | Workspace 写入的共享落盘与路径校验（模块位于 `agent_core/` 根，由内置 Tool 复用） |
| `budget.py` | Tool 结果大小预算 |
| `builtin/` | 内置 Tool 实现 |

## 命令执行与权限

Shell 通过 `ExecutionRouter` 根据 `ExecutionScope` 和当前 `ExecutionAuthority` 选择宿主执行器或 Workspace 沙箱执行器。`permissions.py` 的 `PermissionController` 把 Session 的权限 preset 转换为默认 scope、允许范围和人工确认规则。

| preset | 默认 scope | 授权行为 |
| --- | --- | --- |
| `Ask for approval` | `workspace` | 两种 scope 都请求确认 |
| `Workspace Access` | `workspace` | 仅 `host` 请求确认 |
| `Full Access` | `host` | 不请求确认 |

显式传入的 scope 始终生效，但仍受 Session 权限 preset 的授权范围约束。`apply_patch`、`edit_file`、`write_file` 解析为 Workspace scope，因此同样按 preset 决定是否确认：`Ask for approval` 请求确认，`Workspace Access` 与 `Full Access` 直接执行。文件 Tool 在任何 preset 下都限制在 Workspace 内，不使用宿主执行器。

`approval.py` 生成审批提示与审批历史的有界摘要：路径、字节与行数、每个文本字段的前 3 行预览，整体不超过 2048 字符，patch 最多列出 8 个文件操作并说明省略数量。完整参数保留在原始 Tool Call 中，不重复写入用户交互记录。

`execution/` 构造 `nosis-sandbox` 的策略 JSON 并解析结构化结果，分别监督握手（5 秒）、准备（30 秒）、命令运行和清理（30 秒）。命令超时由 Rust 在子进程启动后计时。Python 为运行阶段另留 2 秒上报宽限，helper 卡住时报告所在阶段的错误。取消通知不执行阻塞 I/O；helper 在 2 秒宽限期内未退出时强制终止进程树，进程与管道线程回收也有期限。Windows 的父级 kill-on-close Job Object 同时覆盖 host/workspace scope 的 helper 及其后代。Rust helper 负责子进程生命周期、超时、取消、输出 spool 和平台沙箱，独立取消监视器为初始化和清理提供退出边界：

- macOS 使用 Seatbelt；Linux 使用 bubblewrap，缺失或 namespace 初始化失败时保留错误，不回退宿主执行。
- Windows 使用 Restricted Token、受限 SID、目录 capability ACL 和 kill-on-close Job Object。沙箱后端按工作区持有租约，同一路径的后端共享一条授权，最后一个后端关闭时撤销。各规范路径独立加锁。helper 按 PID 和进程创建时间回收失效租约。私有临时目录随每次命令创建和清理。Shell 方言为 PowerShell 7。
- Windows 的 host/workspace Shell 统一启用 `ErrorActionPreference=Stop`、严格模式与原生命令错误处理；清理脚本须使用任务专用变量并先验证目标路径边界，不得吞掉初始化或删除错误。

平台授权行为由 Rust 集成测试启动 helper 并检查真实子进程的文件访问结果；Python 测试覆盖策略装配、结果解析、helper 监督、进程树回收与 Windows 沙箱初始化期间的取消。

helper 协议版本为 3。helper 先输出一行 JSON `protocol_version` 问候，再接收一条以换行结束的 JSON 请求。Python 在发送请求前校验问候，helper 在初始化前校验请求版本。命令请求后，helper 在 stdout 依次输出 `{"phase":"running"}`、`{"phase":"cleanup"}` 两行和携带版本号的结果。stdin 保持打开，写入字节 `0` 或 EOF 取消命令。Windows 策略的 `lease` 指定后端标识和所有者 PID。独立的 `release_windows_lease` 请求只释放对应工作区租约，成功时只返回版本号。修改契约时同步更新并递增 `agent_core/execution/process.py` 的 `HELPER_PROTOCOL_VERSION`、`nosis-sandbox/src/main.rs` 的 `PROTOCOL_VERSION` 与 `tests/smoke_wheel.py` 中的请求；Python 执行器只接受配套 helper，须一并重新构建或安装。

## Provider 与模型协议

`LLMProvider` 定义模型调用接口、能力信息、流式响应和 token usage。`OpenAIProvider` 使用原生 SDK 实现 Responses 与 Chat Completions 协议，官方服务和中转使用同一实现；其他服务商路由由 `LiteLLMProvider` 承担。

`usage.py` 统一定义 `TokenUsage` 和序列化：`input_tokens` 包含缓存部分，`cache_read_tokens` 与 `cache_write_tokens` 记录其读取、写入明细，未报告时为 `None`，明确报告无缓存活动时为 `0`。普通模型、压缩尝试和记忆调用分别以 `model_completed`、`compression_completed`、`memory_completed` 事件写入所属 Session 的同一份 Journal；辅助调用记录实际模型、scope、尝试次数、状态、耗时、用量和错误，不进入对话上下文。

Session 在应用普通模型和压缩事件时累计 `CacheUsage`，只计入同时报告输入和缓存读取 token 的调用，包括格式校验失败的压缩尝试；记忆调用单独记录，不计入该口径。会话缓存命中率为 `Σcache_read_tokens / Σinput_tokens`，Journal 重载时恢复，跨 Turn、模型与工作区切换保持累计。

每次调用落盘后，`ModelCompletedEvent` 经 Bridge 推送本次用量和会话累计快照，`CompressionCompletedEvent` 只推送会话累计缓存快照，两个前端立即更新，无需等待工具执行、压缩重试或 Turn 结束。`runtime_state.cache_usage` 与 GUI 历史读取提供相同累计快照，事件重放不会重复计数。Bridge 的 `turn_completed.usage` 表示最后一次普通模型调用的用量，不是整个 Turn 的累计用量。

`ModelProvider` 共享媒体序列化、模型信息缓存和可取消的流读取。原生 OpenAI 模型的输入上限、输出上限和视觉能力来自 `providers/openai_models.py` 的本地资料，只维护经官方模型页核验的规范模型名，不维护日期快照、chat 别名或预览条目。资料使用官方公布的总上下文窗口，输出预留由 Runtime 扣除；token 估算使用 `tiktoken` 与随包分发的词表，不联网下载或导入 LiteLLM。工具 schema 按完整 JSON 计入，图片沿用共享尺寸估算，加密推理沿用服务端 usage。清单外的模型（含日期快照和别名）必须显式配置 `max_context_tokens`，按文本模型处理且不提供自动输出上限；未知别名和上游尚未公布 tokenizer 映射的 GPT-6 使用 `cl100k_base` 做本地估算，不能视为服务端精确计数。资料表与词表随软件发布维护，条目清单以该模块为准。

原生文本计数器只缓存编码对象，每次对请求文本与完整 JSON 工具定义重新分词。ContextManager 使用最近一次成功普通模型调用的输入 usage，加上当前请求与锚点请求的本地估算差量；压缩判断和上下文展示共享这个值。锚点随 `model_completed` 写入 Journal，可恢复；压缩事件直接清除锚点，不将压缩状态重复写入指纹；端点、模型、协议、推理参数、系统提示、工具定义、计数策略或压缩状态变化时失效。缓存 token 已包含在输入 usage 中，不再相加；压缩、记忆和标题等辅助调用不替换普通请求锚点。首次请求及失效后的请求仍为本地估算，增量误差仍可能累积。DeepSeek 原生 Chat 在无工具时忽略历史 reasoning；Responses 只回传原生 reasoning 项，展示摘要不计入输入，加密 reasoning 按原生回传状态和 usage 计入。

DeepSeek Flash 与 V4 Pro 共用原生 OpenAI SDK 的 Chat Completions 传输，本地模型资料与文本计数不依赖 LiteLLM；其他服务商的具名前缀（如 `anthropic/`）继续使用 LiteLLM 元数据与计数，即使显式选择原生 OpenAI 兼容协议也保持这一路径。图片生成仍使用 LiteLLM。只有装配的主模型、辅助模型、视觉模型和子 Agent 模型都走原生 OpenAI 或 DeepSeek 模型路径，且未启用图片生成时，首个模型请求才完全不需要导入 LiteLLM。

图片在共享请求序列化阶段按 `providers/image_limits.py` 的内部策略处理，覆盖用户附件、Tool 图片及历史重发。已知服务的单边像素上限按整段对话的图片数量分档，数值随服务变化，以该模块为准；策略识别官方端点，未指定端点时使用模型路由，未知端点和未覆盖的服务保持原有发送行为。OpenAI、Gemini 等服务端的推理缩放尺寸不作为客户端上传限制。超限图片仅在内存中等比缩小，发送时附带原图尺寸和坐标换算；原始附件与 Journal 不变。编码缓存包含目标尺寸上限，token 估算使用发送尺寸且不解码图片。

所有视觉 Provider 在 token 估算和发送阶段都使用相同的格式探测和 5 MiB 字节上限检查。缺失图片以文本提示替代，不计图片 token；存在但为空、格式不可识别或超出字节上限的图片直接报错，不按 0 token 忽略，也不发送给上游。路径越界等调用错误同样直接报错。未知服务仅不应用尺寸缩放规则，仍受统一图片校验约束。

Responses 工具参数从 `response.completed` 的完整 output 读取，推理及加密状态通过消息的 `provider_data` 写入 Session Journal，后续请求原样回传；加密推理的 token 数使用服务端 usage 纳入上下文估算。Bridge 的呈现消息和 GUI 的会话读取响应不携带该状态。原生 SDK 流中断或协议异常会报错，不通过强制工具选择重新请求。

`ToolCallStreamAssembler` 负责把流式 Tool Call 分片组装为结构化参数，并在协议异常时提供不包含完整敏感参数的定位信息。

| 模块 | 职责 |
| --- | --- |
| `llm.py` | Provider 抽象、请求、响应与能力类型 |
| `providers/base.py` | 模型信息缓存、媒体与取消机制 |
| `providers/openai_models.py` | 原生 OpenAI 模型的本地上限与视觉能力 |
| `providers/deepseek_models.py` | DeepSeek 当前模型的本地上限与视觉能力 |
| `providers/openai_tokens.py` | 使用随包词表的本地请求 token 估算 |
| `providers/openai_provider.py` | 原生 Responses 与 Chat Completions 协议 |
| `providers/litellm_provider.py` | LiteLLM 文本和视觉适配 |
| `providers/image_limits.py` | 已知服务的图片上传尺寸限制 |
| `providers/reasoning.py` | `reasoning_effort` 与自定义推理参数的校验和路由映射 |
| `providers/tool_call_stream.py` | 流式 Tool Call 组装与校验 |
| `image_generation.py` | 图片生成抽象 |
| `providers/image_generation.py` | LiteLLM 图片生成实现 |
| `auxiliary.py` | 辅助模型调用的耗时、结果与用量统计 |

## Memory、Job 与 Automation

长期记忆分为全局和 Workspace 两层。`MemoryManager` 在 Turn 开始时提供记忆上下文，收集候选更新，并在成功结束后通过 `MemoryReconciler` 合并；失败或取消时丢弃待提交更新。

`JobManager` 管理可取消的后台任务和状态事件，供子 Agent 等长任务使用。Job 快照（原始详情、耗时、progress、错误与结果摘要）随 Journal 持久化，Turn 恢复后仍可由 `job_control` 查询；已恢复的中断 Job 不能再取消。

`job_control` 仅提供 `get` 和 `cancel`。`get` 默认立即返回快照；只有当前 Turn 需要等待结果时才传 `timeout_ms`（整数，0–900000 毫秒）。目标 Job 结束、有未投递的增量结果，或收到用户输入（steer、任意 `ask_user` 的回答或单题取消）时立即返回最新快照。超时也返回快照，不表示 Job 失败。查询不消费输入或结果，不取消 Job；Agent 在安全点处理它们。没有其他工作时可以直接结束 Turn，未投递的结果会唤醒空闲 Runtime。

`ask_user` 接收非空 `questions` 数组，每题具有唯一 `id`、`question`、`options`，独立声明 `multiple` 与 `allow_free_text`。一次调用仍注册一个 Job，立即返回句柄；Bridge 逐题展示，选项和文字可以同时提交。用户取消当前题只记录该题的取消结果，剩余题目继续；`job_control.cancel` 取消整个 Job，撤下所有未处理问题。

`JobContext.publish_result` 按结果 ID 写入 `job_result_available`，在 Job 运行期间提供持久化的增量结果。Agent 在既有安全点逐条投递为 `question_response` 用户输入锚点，并在同一个 `message_appended` 事件中记录交付的结果 ID。普通终态结果也在写入消息时记录 Job ID。两类结果均以该事件落盘为交付边界，回放可还原尚未交付的结果。交付后即使模型尚未应答，也不会重复写入消息。

全部题目处理后 Job 完成，`job_completed` 只记录完成状态与 `answered`、`cancelled`、`total` 汇总。Turn 结束或取消不撤销后台问题。每题回答或跳过都会在 `job_result_available` 写入成功后通知 Runtime，整组完成不会重复通知。重启前未完成的 Job 恢复为 interrupted，已经持久化的单题结果仍可独立交付。

普通后台 Job 的终态结果与逐题答案使用同一通知机制。工作线程只发布结果，Agent 在安全点消费。`Agent.run(None, input_source="job_result")` 要求 Session 有待消费结果，跳过 `InputSubmitted` 和普通用户消息写入，首轮模型请求前沿用相同的结果交付逻辑。`turn_started` 记录本轮来源 `source` 和交互能力 `interactive`。

Runtime 注入的 `AskUserCallback` 注册整组问题及逐题 `on_answer` / `on_cancel` 回调后立即返回。Job 的取消信号仅撤下未处理交互，不会把整组取消伪装成逐题回答。Jobs 或交互不可用时隐藏整个工具。

执行面重建和 JobManager 关闭最多等待 10 秒回收后台任务。任务未停止或进程回收失败时，执行面禁止继续执行、重建或切换 Session，须重启该 Session Runtime；不会把仍运行的任务伪装为已取消并放行下一轮。取消订阅者在管理器锁外调用；取消后才返回的普通结果不再作为成功结果交付。

任务由 `automation/` 的 `AutomationService` 管理。每个任务绑定一个触发器、一个本地 `AgentTurnAction` 和一个目标 Session。时间计算、Probe 执行、事件收件箱和 Journal 分别位于 `schedule.py`、`probe.py`、`store.py`。MCP 传输和订阅由 `mcp/events.py` 负责。只有持有领导权锁的进程运行触发器，文件锁保护定义、事件游标和运行状态的原子追加。所有来源通过注入的 runner 提交 Turn。

`automation` 工具支持创建、更新、启停、删除、查询和 MCP 事件发现。见[自动化任务](../docs/automation.md)。自动化输入的消息来源是 `automation`，不会作为用户原话进入历史锚点。

## Workspace Instructions

`workspace_instructions.py` 只定义 instruction 条目、合并结果和 fingerprint 数据结构。具体读取哪些文件、来源优先级以及何时触发 Runtime 重建，由 `agent_runtime` 决定。

## Skill、MCP 与子 Agent

Core 只定义扩展机制，不决定扩展从哪个目录加载：

- `SkillSource` 描述可枚举的 Skill 来源，`SkillLoader` 与 `SkillRegistry` 负责元数据加载、注册及按需读取正文。
- `McpClientManager` 管理 stdio 与 streamable HTTP Server 生命周期，将远程 Tool 适配为统一 `McpTool`。
- `SubagentRoleRegistry` 保存角色；`SubagentRuntime` 为每次调用创建独立 Session，并复用同一套 Agent、Tool 和上下文机制。

相关模块为 `skills.py`、`mcp/` 和 `subagent.py`。

## Hooks

`hooks.py` 定义与前端无关的执行检查点、不可变 Hook 声明和 command Hook 机制。Agent、ToolSet、ToolBatchExecutor 和 TurnContinuationPolicy 显式应用决策；内部命令 Tool 复用权限、执行路由、沙箱和取消。Plugin 来源解析与装配属于 Runtime。完整契约见 [Plugin Hooks](../docs/plugin-hooks.md)。
