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

下面的 `plugin.json` 在主模型中注册 `plugin__text_kit__count_chars`。它不依赖 MCP。

```json
{
  "name": "text.kit",
  "tools": [
    {
      "name": "count.chars",
      "description": "统计文本的 Unicode 码点数。",
      "parameters": {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": false
      },
      "command": "python",
      "args": ["${PLUGIN_ROOT}/count.py"]
    }
  ]
}
```

在同一目录创建 `count.py`，安装后执行 `/refresh`。

```python
import json
import sys

arguments = json.load(sys.stdin.buffer)
print(len(arguments["text"]))
```

- 必填字段为非空字符串 `name`、`description`、`command` 和根类型为 `object` 的 JSON Schema
  `parameters`（Draft 2020-12）。调用前校验参数，引用请使用本地定义。运行时不会下载外部 Schema。
- `args` 为字符串数组，默认 `[]`。程序和参数按固定 argv 启动，支持在两者中使用
  `${PLUGIN_ROOT}`。进程工作目录为当前 Workspace，模型提供的参数对象只通过 UTF-8 JSON stdin 传入。
- `scope` 默认为 `workspace`。Linux 和 macOS 沙箱将插件目录作为只读路径。Windows 沿用受限令牌，
  需确保该令牌可以读取插件目录及脚本、执行所需程序。显式指定 `host` 会请求宿主执行。
  两种范围均受当前执行权限和审批策略约束。可选 `timeout_seconds` 为 1 到 86400 的整数，默认 60。
- 结果沿用 Shell 的 `command`、`exit_code`、`stdout`、`stderr`、`timed_out`、`timeout_seconds`。
  stdout 为文本，脚本可直接打印结果。非零退出码和超时可从上述字段判断。大输出由 Core 转为 Session Artifact。
- 模型名称为 `plugin__<plugin>__<tool>`。插件名和工具名中每个不在 `[A-Za-z0-9_-]` 的字符都替换为
  `_`。同一清单内规范化后重名会使该清单无效。多个启用插件声明同一个规范化名称时，跳过该名称的
  全部声明并报告相关清单路径。其他名称按字典序注册。

## 子 Agent 的工具选择

```yaml
---
name: reviewer
description: Review source code
tools:
  - read_file
  - search_files
  - plugin__text_kit__count_chars
  - mcp__repo-review-kit_analyzer__analyze_code
---
Read the requested source, analyze it, and report concrete findings.
```

`tools` 保持原有内置角色工具范围及顺序，允许附加完整的插件工具名和 MCP 工具名。省略仍选择原有
内置角色工具，空数组不选择声明工具；Skill 和图片工具仍由既有能力推导机制添加。
不增加别名、通配符或隐式授权。可以显式引用其他启用插件或 standalone MCP Server 的工具。

解析器检查数组类型、重复项和引用语法，Runtime 在 MCP 发现、allowlist 过滤和 Catalog
扩展后检查工具是否存在。缺失引用跳过该角色，warning 包含角色名、文件和工具名；
Provider 路由先对声明角色校验，因 MCP 暂不可用而跳过的角色不会被误报为配置中的未知角色。
真正不存在的配置角色仍保留原有报错行为。

调用沿用 `SubagentTool → SubagentRuntime → catalog.select → ToolSet.execute → ToolPolicy → Tool.execute`。
子 Agent 使用同一 Catalog、权限控制器及 MCP Manager，不获得 Runtime 内部对象，也不能再次委派。
声明工具仅选择可见能力，不能绕过 MCP allowlist、审批或执行权限。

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
配置、Workspace、Provider、Instructions 或有效 MCP 配置变化会在下一次 Turn 整体重建；
重建时重新发现并装配所有组件。安装、更新、禁用和删除插件后，可在当前会话空闲时
使用 GUI 或 TUI 的 `/refresh` 强制重新装配，无需重启应用。不增加文件监听或配置项。

Plane 持有独立的 MCP Manager；关闭或重新装配时关闭其连接与 stdio 子进程。
重新装配会重新启动 MCP Server 并发现工具，其他 Runtime 的连接不受影响。
删除角色（含卸载提供该角色的插件）后，`provider_config.json` 中指向它的显式路由会成为未知角色并在装配时报错，需一并删除；禁用角色不影响路由解析。

## 验证

`tests/test_plugin_contract.py` 检查独立校验器与 Runtime 契约；
`tests/test_plugin_interop.py` 复用 unittest、MockProvider、Fake MCP Server 与 Bridge，
覆盖 Skill → Reviewer → MCP、子 Agent 工具选择与审批、禁用/过滤、冲突隔离和重新装配；
MCP Server 启动失败时的可用性处理见 `tests/test_bridge.py`。
`tests/test_hooks.py` 与 `tests/test_hook_interop.py` 覆盖 Hook 决策、审批、取消、Journal、
子 Agent、定时执行和重新装配。
第三方示例包位于 `tests/nosis-plugin-testkit/`，统一验证 Skill、Agent、MCP 与 Hook，
不导入 Nosis 内部模块，也不作为默认插件安装。
从仓库根目录运行其独立测试：

```powershell
python -m unittest discover -s tests/nosis-plugin-testkit/tests -v
```
