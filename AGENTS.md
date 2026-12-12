# AGENTS.md
## 1. 总体原则

* 保持架构简单、清晰、可扩展，优先解决当前明确需求。
* 不进行未经要求的功能扩展、兼容处理或过度抽象。
* 不因潜在需求提前增加复杂的框架、配置层、防御逻辑或中间层。
* 修改应聚焦任务本身，不顺带重构无关代码。
* 优先复用现有实现，避免重复实现相同能力。
* 重构过程无需考虑旧数据兼容，禁止为了旧实现刻意加兼容层。

## 2. 架构要求

```text
TUI (Ink + React) ────────────────── Bridge ── agent_runtime ── Agent Core
nosis-server（常驻宿主）
├─ HTTP / WebSocket（可选）── GUI (React)
├─ IM（飞书等）
└─ Session Host ── Bridge ── agent_runtime ── Agent Core
```

`agent_runtime` 是共享的应用 Runtime；Bridge 以 `python -m interfaces.bridge` 作为独立进程运行，由前端宿主启动，是前端与 Runtime 之间的唯一通道，两端用 newline-delimited JSON 交换协议消息。

* 依赖方向单向：`interfaces/* → agent_runtime → agent_core`；`agent_core` 不得 import `interfaces` 或 `agent_runtime`，`agent_runtime` 不得 import `interfaces`。
* 驱动 Agent、执行 Tool、发起审批只能经由 Bridge 协议；前端不得运行 Agent Loop，也不得执行会改变 Workspace 或 Session 的 Tool。
* 前端可直接复用的共享能力限于只读能力（Session 读取、Workspace 路径解析、只读 Tool 的列举）与明确列举的宿主级写操作：Session fork / delete、附件落盘、配置与定时任务写入、scratch Workspace 创建。新增此类写操作必须同步更新 `interfaces/README.md` 的复用边界；不得复制执行语义（Agent Loop、Tool 执行、授权判定、Turn 状态），不得改写正在被 Runtime 使用的 Session。
* TUI、GUI 和移动端仅作为交互层，共享同一套 Runtime 装配与 Bridge 协议：TUI 自持 Bridge，GUI 与 IM 经 `nosis-server` 的 Session Host 附着。宿主可复用 `interfaces/session_host.py` 管理 Bridge 进程和控制附着，不得在其中实现执行语义；新前端复用 `@nosis/client`，不另写子进程管理与分帧。
* GUI 与 IM 统一由 `nosis-server`（`interfaces/application_host.py`）管理，作为并列适配器共享 Session Host 与 Bridge；宿主生命周期独立于 FastAPI，`--no-http` 不加载 HTTP 依赖或监听端口。
* 常驻宿主在初始化配置和启动 Bridge / IM 前取得配置目录级进程锁，不得通过 HTTP 端口或身份接口判断单实例；同一配置目录不得启动重复的 IM 接收连接或 Session Runtime。
* Bridge 进程归属：常驻宿主以 `--managed` 启动 Bridge 并持有 `bridge.lock`；独立 Bridge 先尝试取得 `server.lock`，失败时经 `interfaces/local_bridge.py` 代理到常驻宿主，成功后才取得 `bridge.lock`。同一配置目录只允许一个进程持有 Runtime 执行权。
* 授权、取消、Session 与 Tool 执行语义只实现一次，不得由两个前端各维护一套。
* 保持清晰的依赖方向，避免模块间循环依赖。

## 3. Agent Core 与 Bridge

新增能力的落点由职责决定：

* 影响所有前端共享的执行语义 → `agent_core`。
* 只决定选择、装配与协议 → `agent_runtime` 与 `interfaces/bridge`（Bridge 进程自身的生命周期由前端宿主管理，见 §2）。
* 只影响单个前端的呈现与交互 → 对应前端；不得反向进入 Core。

### 3.1 Agent Core：提供与前端无关、可被复用的机制；它不知道前端存在，也不知道配置与进程从何而来

* Agent Loop、模型调用、错误处理与终止条件
* 上下文管理与上下文压缩
* Tool 调用与结果回灌；超出预算的输出由 Core 的 `ToolResultNormalizer` 落盘为 Session Artifact
* Session 状态与 append-only JSONL Journal，含权限 preset、Provider 与当前计划
* 执行事件输出
* Tool 抽象、Tool Catalog 与调用时依赖注入
* Shell 执行的超时、输出上限与 spool；实际进程与平台沙箱由 Rust helper `nosis-sandbox` 承担，Python 侧只构造策略并解析结果；helper 协议版本在 Rust 与 `agent_core/execution/process.py` 的 `HELPER_PROTOCOL_VERSION` 之间必须同步
* Skill 加载（`SkillSource` 与 Registry；Core 不决定 Skill 目录来源）
* 计划状态与跨 Turn 的计划恢复
* 后台 Jobs 与 Turn 控制（steer、cancel 的语义与终止条件）
* 媒体与附件处理（图片探测、降级分析）
* Workspace Instruction 的数据类型与 fingerprint（读取时机与来源顺序由 `agent_runtime` 决定）
* 子 Agent Runtime 与角色注册表
* 执行检查点与 command Hook（`InputSubmitted`、`PreToolUse`、`PostToolUse`、`Stop`；决策在 Core，来源与装配在 Runtime）
* Provider 抽象、MCP 客户端机制

约束：

* Agent Loop 应保持显式、可理解和可测试，不隐藏关键执行流程。
* 机制通过已有稳定接口暴露；不引入只服务某个前端的参数、事件或分支。
* Core 不感知 TUI/GUI、终端、浏览器或协议消息。

### 3.2 agent_runtime：唯一把 Core 拼装成可运行 Runtime 的地方

* 选择 Provider，读取 `provider_config.json` 与 `agent_config.json`，并处理配置写入
* 初始化配置目录、安装内置 Skill 与 Plugin、读取 Prompt 模板与 Workspace Instructions
* 组装 Tool Catalog、按角色 select、安装 `ToolPolicy`
* MCP Server 生命周期
* 桌面能力（截图、输入、窗口定位）由 `agent_runtime/desktop/` 提供，Core 只定义 `computer_screenshot` / `computer_action` 并接受注入
* 发现 Plugin：把其声明的 Skill、MCP、Agent 与 Hook 组件加 namespace 后交给对应子系统
* 子 Agent 角色注册表
* Workspace 绑定、Session 存储位置、取消与持久化时机
* 一次装配由一个 `ExecutionPlaneManager` 原子持有；Provider、Workspace、配置或 Instructions 变化时整体重建
* Turn 生命周期（含取消与 steer）与定时任务的执行入口

约束：

* `agent_runtime` 不含 Agent 决策逻辑：Agent Loop、上下文压缩、结果回灌都属于 Core。
* Runtime 装配只有一处实现；TUI 与 GUI 不得各建一套。前端只决定进程与附着（何时启动、接管或释放 Bridge），不参与 Runtime 装配。

### 3.3 Bridge：把 `AgentEvent` 与运行状态翻译为协议消息，并转发用户输入、授权、提问与取消，不持有装配工厂

* 协议消息的增改必须同时更新：`interfaces/bridge/protocol.py`（含 `COMMAND_TYPES`）、实际发送点（多数在 `protocol.py`，其余在 `bridge.py`、`server.py` 的包络消息、`__main__.py` 的启动失败）、`interfaces/protocol/src/protocol.ts` 或第一方内部面 `internal.ts`，以及 `PROTOCOL_VERSION`；破坏公共面时递增主版本并更新 `docs/bridge-protocol.md` 与 `docs/bridge-api-design.md`。
* 只服务单个前端的消息必须落在第一方内部面（`internal.ts` 或宿主内部消息，如 `attach_only`、`takeover`、`attachment_replaced`、`settings_*`），不承诺稳定，也不得绕开 Bridge 建立执行路径；公共面只放第三方可依赖的消息。

## 4. Tool 系统

* 所有工具使用统一接口和注册机制。
* Tool 本身只负责自身能力，不包含 Agent 决策逻辑。
* Shell、文件修改等高风险能力必须经过权限控制层。
* 不允许模型绕过 Tool 系统直接执行系统操作。
* Tool 的输入、输出和错误应使用结构化数据。
* 输出超出预算的 Tool 由 Core 的 `ToolResultNormalizer` 落盘为 Session Artifact，前端不参与截断或存储决策。

## 5. TUI 与 GUI

* 前端只负责渲染协议消息与采集输入，不得在其中实现或改写 Agent 行为。
* Agent 状态必须由结构化事件驱动，不得从自由文本中解析；如何渲染由各前端自行决定。

## 6. Session 与状态

* 对话和执行过程应围绕 Session 管理。
* Session 以 append-only JSONL Journal 保存对话、执行事件与当前计划。
* Session 状态不得依赖某个具体前端。
* TUI 与 GUI 应能够读取和恢复同一类 Session。
* 持久化数据与运行时对象分离。

### 外部扩展与公开接口

- Core 定义可复用的机制与抽象，Runtime 提供扩展注册入口；不得为插件建立平行的 Agent Loop、Tool 执行或 Session 管理系统。
- 新能力优先复用现有 Skill、MCP、Agent 与 Tool 机制。无法满足明确的第三方开发需求时，允许在现有模块边界内增加最小必要的扩展接口。
- 区分公开扩展契约与内部实现。公开接口应保持明确、精简且稳定；内部接口不因插件需求而默认公开。
- 对外扩展契约的破坏性变更应明确说明和管理版本；内部重构仍遵循现有简化原则。
- 第三方工具与组件必须复用现有权限、生命周期和执行约束，不得绕过 Runtime 直接控制 Agent 或 Session。
- 现有 command Hook（`docs/plugin-hooks.md`）是唯一的 Hook 扩展点；不得另建事件总线、依赖注入框架或平行 Hook 系统。新增检查点须先在 Core 定义并同步公开契约。

## 7. 代码要求

* 优先小模块、明确职责和显式接口。如有更优的解决方案可以重构相关模块而不是只做最小补丁。
* 避免无必要的设计模式和层级包装。优先修改已有实现，而不是新增平行实现，重构功能时不必兼容旧实现。
* 不创建仅有一次调用、没有实际抽象价值的 wrapper。
* 不为了“未来可能使用”添加当前没有消费者的接口。
* 不保留无用兼容代码、废弃实现或重复逻辑。
* 删除功能时直接删除相关实现，不添加解释性残留代码。
* 注释解释必要的设计原因，不记录开发过程、争论过程或已删除方案。

除非明确要求，否则不要：

* 改变无关 UI 或文案。
* 增加新的配置项。
* 增加旧版本兼容逻辑。
* 增加 fallback、retry 或 defensive behavior。
* 新建额外服务或框架层。
* 扩大任务范围。
* 将开发要求、内部约束或实现说明展示给最终用户。
