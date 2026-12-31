# Interfaces

`interfaces/` 是交互层与前端宿主的集合。它决定进程何时启动、Bridge 如何附着、协议消息如何呈现，但不装配 Runtime、不运行 Agent Loop，也不执行会改变 Workspace 或 Session 的 Tool。

```text
TUI ──────────────────────────┐
GUI ── HTTP / WebSocket ──────┼── Bridge ── agent_runtime ── agent_core
飞书 ── IM 适配器 ────────────┘

nosis-server 承载 GUI / IM 适配器、Session Host 与共享 Bridge；
无常驻宿主时 TUI 直接持有 Bridge。
```

`interfaces/*` 只依赖 `agent_runtime` 与 `agent_core`，不反向被依赖；两个 Python 层都不得 import `interfaces`。

## 共享模块

| 模块 | 职责 |
| --- | --- |
| `launch.py` | `nosis` 启动器：定位 Node 与 TUI bundle、处理 `--temporary`（配置缺失时一并初始化配置目录）、以子进程运行 Ink UI |
| `application_host.py` | 常驻应用宿主：配置目录进程锁、共享 Session Host、并列 HTTP / IM 适配器与整体生命周期 |
| `bridge_process.py` | 一个前端持有的 Bridge 子进程及其通道收发 |
| `local_bridge.py` | TUI 与常驻宿主之间的本地 Bridge 协议 |
| `session_host.py` | 活动 Session 注册表、页面附着与事件续传缓存 |
| `bridge/`、`protocol/`、`client/` | 协议适配、TS 类型、公开 SDK |
| `tui/`、`gui/`、`mobile/` | 三个前端的实现 |

## 启动入口

| 命令 | 入口 | 进程归属 |
| --- | --- | --- |
| `nosis` | `launch.py:main()` | 启动 TUI；Bridge 探测同一配置目录的常驻宿主，存在则附着，否则运行独立 Bridge |
| `nosis-server` | `application_host.main()` | 常驻应用宿主，拥有共享 Session Host、Bridge、HTTP 与 IM；`--no-http` 仅关闭 HTTP 适配器 |

`launch.py` 之所以用 `subprocess.call` 等待而不是 `execvp`，是因为 Windows 上 `execvp` 会另起进程并结束自己，终端提示符会先回来并与 UI 争抢控制台输入。它同时通过 `NOSIS_PYTHON` 把当前解释器交给前端，Bridge 因此运行在拥有 `agent_core` 的那个 Python 环境里。

`--temporary` 由启动器在 `scratch_workspace_root` 下创建 Nosis 管理的持久 Workspace，再把解析后的 `--workspace` 交给 TUI；二者不能同时使用。

## 应用宿主与单实例

`run_application_host()` 解析配置目录后，先在该目录的 `server.lock` 上取得非阻塞操作系统文件锁，再初始化配置并启动宿主。同一配置目录的第二个进程明确报错，不启动 Bridge、IM 或 HTTP，也不通过 HTTP 请求识别已有实例。锁随句柄关闭或进程退出释放，锁文件保留；不同配置目录的锁互不影响。

`ApplicationHost` 持有 `JsonlSessionStore`、`SettingsStore` 和 `ActiveSessionRegistry`。它先启动共享 Bridge，再并行运行 HTTP 与 IM 适配器，慢速 IM 连接不阻止 HTTP 启动。适配器启动失败会记录错误并释放自身资源，其余适配器继续运行；最后一个适配器失败时服务报错退出，不自动重试。宿主停止时先等待适配器关闭，再关闭 Session 与 Bridge。

常驻宿主通过 Windows 命名管道或 Unix domain socket 接受同一配置目录的本地 Bridge 连接。`bridge.lock` 保证配置目录只有一个执行进程。如果先打开了独立 TUI，启动常驻宿主前需退出该 TUI。

HTTP 适配器优先监听 `127.0.0.1:8737`。若端口被占用，操作系统会分配一个空闲端口，宿主会打印实际的 GUI 地址。HTTP 不参与单实例判断，FastAPI lifespan 不负责启动或关闭共享资源。

`nosis-server --no-http` 不导入 FastAPI、Uvicorn 或 GUI 路由，不需要 `[server]` HTTP 可选依赖，也不监听本地端口。飞书收发使用出站长连接。未启用 IM 通道时不创建收发进程，共享 Bridge 及其 Automation 仍保持运行。Ctrl+C、SIGTERM 和 Windows Ctrl+Break 都由宿主管理关闭。

## Bridge 进程与通道

`BridgeProcess` 持有一个常驻 Bridge 子进程，`BridgeChannel` 表示其中一个通道：发送 `channel_command`、缓存收到的 `channel_event` 并跟着它维护事件序号。宿主只决定何时创建、附着与关闭通道，协议语义、事件转换和执行仍然属于 `interfaces/bridge` 与 Runtime。

宿主可以同时打开多个通道（GUI 每个活动 Session 一个，TUI 每个访问过的 Session 一个）。关闭通道不会结束进程；宿主退出时才关闭进程及全部通道。

## 活动 Session

`ActiveSession` 是生命周期与 WebSocket 无关的运行时通道：它缓存 Bridge 的权威 `runtime_state` 与 transcript 检查点，按 `event_sequence` 支持断线续传，并记录当前控制附着。页面切换或临时断线不会取消 Turn；一个 Session 同时只有一个控制页面，只有显式的 takeover 才替换现有附着。

`ActiveSessionRegistry` 按 Session 保存这些对象，供 GUI、IM 和连接常驻宿主的 TUI 共用。Automation 先打开的 Session 也会注册到宿主，因此客户端可以附着到正在运行的同一个会话。

打开通道时宿主不预先加载 Journal；Bridge 取得写入权并恢复 Session 后，通过 `session_ready` 的 transcript 检查点及后续运行状态初始化宿主缓存，页面附着等待该检查点。GUI fork 的日志读写与响应序列化在工作线程执行，不占用 HTTP / WebSocket 事件循环。

## Core 复用边界

GUI 宿主的 `/api/automations` 读取任务和运行记录，PUT 可写入任务定义和启停状态。宿主不启动触发器，不执行 Probe，不建立事件订阅，也不修改目标 Session 权限。共享 Bridge 进程中的 RuntimeServices 负责这些任务的执行。

前端宿主允许直接复用 Core 的只读能力：`JsonlSessionStore` 的 Session 读取与列表、`Workspace` 路径解析与包含校验、`SettingsStore` 的配置快照与写入。前端只有两处直接写 Session，都不经过 Bridge：GUI 的 fork 复制锚点所在 Turn 之前的 Journal 生成新 Session，不改写源 Session；GUI 的 delete 删除已有 Session，并在该 scratch Workspace 只剩它时一并回收。

宿主通过 `JsonlSessionStore` 读取和搜索会话时，Core 可以根据现有 JSON 与 Journal 补齐或重建 `directory.sqlite`。目录恢复只写派生数据，不改写 Session、Workspace 元数据或 Journal。GUI 搜索使用其中的对话文本与原始消息位置。前端不直接操作 SQLite。

其余会改变 Session 或 Workspace 执行状态的 Agent 操作必须经 Bridge 协议完成；前端不得自行创建 Agent、执行 Tool 或维护另一套授权状态。

## 前端文档

- [Bridge](bridge/README.md) · [协议类型](protocol/README.md) · [Node SDK](client/README.md)
- [TUI](tui/README.md) · [GUI](gui/README.md) · [移动端 / IM](mobile/README.md)
