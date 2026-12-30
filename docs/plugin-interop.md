# Plugin 组件互通与校验边界

## 调用链与修改范围

现有调用链为 `Bridge → RuntimeHost → ExecutionPlaneManager.ensure()`。
装配时，`PluginLoader` 解析 `plugin.json`，`PluginManager` 发现启用的包并路由五类能力。

1. `PluginSkillSource → SkillLoader → SkillRegistry`，注册 `<plugin>:<skill>`。
2. MCP server map 经 Core 配置解析与 namespace 处理，合并进执行面的 `McpClientManager`；
   Manager 持有进程与连接，`wait_ready()` 返回过滤后的 `McpTool`。
3. Agent Markdown 解析为 `PluginAgent`，Runtime 选 Provider 并创建 `SubagentRoleRegistry`。
4. Hook 声明解析为 `HookDefinition`，由 Core 在输入、工具执行前后和正常结束前应用决策。
5. 顶层 `tools` 声明解析为 Core 的 `CommandTool`，和内置工具、`McpTool` 一起进入共享的 `ToolCatalog`。

## 直接声明命令工具

顶层 `tools` 直接声明命令工具，由 Core 的 `CommandTool` 执行，不依赖 MCP。manifest 字段、参数 schema、`${PLUGIN_ROOT}`、执行 scope、超时和返回字段见 [Plugin manifest spec](../agent_runtime/defaults/skills/plugin-creator/references/plugin-json-spec.md#command-tools)。

模型名称为 `plugin__<plugin>__<tool>`，插件名和工具名中每个不在 `[A-Za-z0-9_-]` 的字符替换为 `_`。同一清单内规范化后重名会使该清单无效；多个启用插件声明同一个规范化名称时，跳过该名称的全部声明并报告相关清单路径；其他名称按字典序注册。

## 子 Agent 的工具选择

Plugin Agent 的 `tools` 声明遵循 [manifest spec 的 Agent 规则](../agent_runtime/defaults/skills/plugin-creator/references/plugin-json-spec.md#agents)：保留原有内置角色工具范围及顺序，允许附加完整的插件工具名和 MCP 工具名；省略仍选择原有内置角色工具，空数组不选择声明工具；Skill 和图片工具仍由既有能力推导机制添加。不增加别名、通配符或隐式授权，可以显式引用其他启用插件或 standalone MCP Server 的工具。

解析器检查数组类型、重复项和引用语法，Runtime 在 MCP 发现、allowlist 过滤和 Catalog 扩展后检查工具是否存在。缺失引用跳过该角色，warning 包含角色名、文件和工具名；Provider 路由先对声明角色校验，因 MCP 暂不可用而跳过的角色不会被误报为配置中的未知角色。真正不存在的配置角色仍保留原有报错行为。

调用沿用 `SubagentTool → SubagentRuntime → catalog.select → ToolSet.execute → ToolPolicy → Tool.execute`。子 Agent 使用同一 Catalog、权限控制器及 MCP Manager，不获得 Runtime 内部对象，也不能再次委派。声明工具仅选择可见能力，不能绕过 MCP allowlist、审批或执行权限。

## 组件执行范围

Plugin 组件的命令执行与普通 Tool 共用 ExecutionRouter、PermissionController、沙箱与进程回收。默认 `scope` 为 `workspace`：Linux 和 macOS 沙箱将插件目录作为只读路径；Windows 使用受限令牌，需确保该令牌可以读取插件目录、脚本和执行所需程序。显式 `host` 请求宿主执行；两种 scope 均受当前 Session 权限和审批策略约束，不能超出 Session preset。Hook 的独立审批与不可递归规则见 [Plugin Hooks](plugin-hooks.md#authority-and-lifecycle)。

## 契约与错误隔离

`capabilities` 仅描述包，不启用组件。命令工具直接声明在顶层 `tools`，文件引用仍放在 `components`。
Loader 的包级错误跳过整个包；组件加载错误保留其他组件。重复 Agent、MCP Server 或 Hook
保留第一项并列出冲突来源。规范化后 MCP 工具名冲突通过既有 `mcp_server_status`
报告，仅使冲突 Server 的工具视图不可用；一次 Server 工具注册失败不会留下部分工具。
MCP 调用、服务断开和拒绝审批继续沿用现有 ToolResult 与服务生命周期处理。

Creator 的脚手架生成相同 manifest。独立校验器不 import Nosis：它检查静态结构、
组件文件、Agent 工具语法、MCP transport/字段/类型/allowlist/approval 和重复注册。
它不启动 MCP、不解析凭据、不判断动态工具是否存在；这些由 Runtime 完成。
契约矩阵测试将其接受结果与 Loader/Manager 对照，防止两份静态校验漂移。

## 文件变更与重新装配

Skill/Agent 文件变化不会单独触发自动重建，重新打开 Session 也可能复用 Plane。
配置、Workspace、Provider、Instructions 或有效 MCP 配置变化会按
[Execution Plane](../agent_runtime/README.md#execution-plane) 的规则在下一次 Turn 整体重建，
重建时重新发现并装配所有组件。安装、更新、禁用和删除插件后，可在当前会话空闲时
使用 GUI 或 TUI 的 `/refresh` 强制重新装配，无需重启应用。不增加文件监听或配置项。

Plane 的 MCP 连接与 stdio 子进程生命周期见
[MCP 生命周期](../agent_runtime/README.md#mcp-生命周期)，重新装配不影响其他 Runtime。

## 验证

`tests/test_plugin_contract.py` 检查独立校验器与 Runtime 契约；
`tests/test_plugin_interop.py` 复用 unittest、MockProvider、Fake MCP Server 与 Bridge，
覆盖 Skill → Reviewer → MCP、子 Agent 工具选择与审批、禁用/过滤、冲突隔离和重新装配；
MCP Server 启动失败时的可用性处理见 `tests/test_bridge.py`。
Hook 决策、审批、取消、Journal、子 Agent、自动化执行与重新装配的测试见
[Plugin Hooks 的验证](plugin-hooks.md#validation)。
第三方示例包位于 [`tests/nosis-plugin-testkit/`](../tests/nosis-plugin-testkit/README.md)，
统一验证 Skill、Agent、MCP 与 Hook，不导入 Nosis 内部模块，也不作为默认插件安装；
独立测试命令与覆盖范围见该目录 README。
