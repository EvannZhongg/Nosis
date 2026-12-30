# TUI

`interfaces/tui` 是使用 TypeScript、Ink 和 React 实现的终端交互层，通过 Bridge 协议渲染事件并提交操作。

## 启动

```bash
nosis
nosis --workspace ~/projects/my-project
nosis --temporary
```

未传 `--workspace` 时使用当前目录。`--temporary` 由 Python 启动器在配置的 `scratch_workspace_root` 下创建持久保留的 Nosis-managed Workspace，再把解析后的路径交给 TUI；它不能与 `--workspace` 同时使用。

`interfaces/launch.py` 定位 Node、TUI bundle 和 Bridge 使用的 Python 解释器。`--config-directory` 选择配置目录，默认使用 `~/.nosis/`。

## 交互模型

TUI 在启动或切换 Session 时先发送 `open_session`，收到首个 `runtime_state` 后才允许提交命令。普通消息通过 `user_turn` 发送；Turn 执行中提交的新输入转为 `user_steer`。

同一配置目录启动了 `nosis-server` 时，TUI 通过本地协议附着已有会话，退出时解除自己的附着，会话和自动化任务继续运行。没有常驻宿主时，TUI 启动独立 Bridge，退出时一并关闭。TUI 为访问过的 Session 保留通道，切回时使用 `session_snapshot`，界面渲染当前通道的事件。

界面由结构化协议状态驱动，展示：

- assistant 文本与 reasoning 流
- Tool 调用、结果和错误
- Context Window 占用、token 用量、缓存命中率、计划及后台 Job
- Provider、权限和 Runtime phase
- 授权请求与结构化用户提问（每次显示并提交一题，同组共用一个 Job，并显示后端提供的题号与总题数）：空格或 Enter 勾选，切换到文字项填写补充，选择“确认本题”或在文字框回车提交当前题；Escape 只取消当前题，不取消 Turn
- 历史 Session 列表和恢复结果

主要命令：

| 命令 | 作用 |
| --- | --- |
| `/permissions` | 切换当前 Session 的权限 preset |
| `/sessions` | 列出并切换当前 Workspace 的历史 Session |
| `/workspaces` | 列出有历史会话的 Workspace，选择后在目标工作区新建 Session，可直接开始对话 |
| `/model` | 先选 Provider，再选会话模型，Esc 返回上一级 |
| `/provider` | 查看 Provider、Skill、Plugin 与 MCP 配置概览 |
| `/refresh` | 空闲时重新加载当前会话的配置、Prompt、Skill、Plugin 与 MCP 连接，保留对话和计划 |

目标会话被其他窗口占用或打开失败时，保留当前会话；按 `Esc` 关闭选择列表后可继续原会话。首次打开失败时仍需选择可用的会话或工作区。

常用按键：

| 操作 | 作用 |
| --- | --- |
| `Enter` | 提交输入或确认选项 |
| `Ctrl+J` | 输入换行 |
| `Shift+Enter` | 支持 kitty keyboard protocol 时输入换行 |
| `↑` / `↓` | 在候选列表中上下选择（输入光标用 `←` / `→` 移动） |
| `Esc` | 关闭列表、拒绝授权或取消当前 Turn |
| `Ctrl+C` | 取消当前 Turn；空闲时清空草稿，空输入时退出 |
| `Ctrl+D` | 空输入且空闲时退出 |

TUI 只在已知支持的终端环境启用 kitty keyboard protocol，不进行可能把探测响应写入输入框的主动探测。

## 模块索引

| 模块 | 职责 |
| --- | --- |
| `src/cli.tsx` | Node CLI 参数和 Ink 根节点 |
| `src/app.tsx` | Bridge 生命周期、界面组合和用户操作路由 |
| [`@nosis/client`](../client/README.md) | Bridge 子进程与 NDJSON 收发 |
| `src/state.ts` | 协议消息驱动的 TUI 状态归约 |
| `src/input.tsx` | 多行输入、光标和键盘行为 |
| `src/commands.ts` | slash command 定义与匹配 |
| `src/renderer.tsx` | transcript、Tool、状态和交互卡片渲染 |
| `build.mjs` | esbuild bundle |

共享协议来自 [`interfaces/protocol`](../protocol/README.md)，Bridge 行为见 [`interfaces/bridge`](../bridge/README.md)。

## 开发

先在仓库根目录执行 `npm run build --workspace @nosis/protocol` 与
`npm run build --workspace @nosis/client`，或直接使用根目录的 `npm run build`。

```bash
npm run build --workspace interfaces/tui
npm run typecheck --workspace interfaces/tui
npm test --workspace interfaces/tui
```

构建入口为 `src/cli.tsx`，产物为 `dist/app.js`，并作为 Python package data 随 Nosis 安装。
