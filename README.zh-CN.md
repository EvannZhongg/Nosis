<div align="center">
  <img src="docs/nosis-banner.png" alt="Nosis" width="560">
  <br><br>
  <a href="README.md">English</a> &middot; <b>简体中文</b>
  <br><br>
  <a href="https://deepwiki.com/EvannZhongg/Nosis"><img src="https://img.shields.io/badge/Ask_DeepWiki-007ec6" alt="Ask DeepWiki"></a>
</div>

Nosis 是一个开源的轻量级个人 Agent 应用。它提供本地 Workspace 操作、人工授权、会话持久化、上下文管理、长期记忆、计划、子 Agent、定时任务，以及 Skill、Plugin、MCP 扩展能力，并提供 TUI、GUI 和飞书移动端接入。

```text
TUI ──────────────────────────┐
GUI ── HTTP / WebSocket ──────┼── Bridge ── agent_runtime ── agent_core
飞书 ── IM 适配器 ─────────────┘
```

- `agent_core` 提供与前端无关的 Agent 机制。
- `agent_runtime` 读取应用配置并把 Core 组装成可运行实例。
- Bridge 作为独立进程，是前端驱动 Runtime 的唯一通道。
- TUI、GUI 与飞书适配器通过共享 Session Host 与 Bridge 协议共享执行状态和交互语义；Bridge 子进程通道使用 newline-delimited JSON。

## 主要能力

- **受控本地执行**：Session 支持 `Ask for approval`、`Workspace Access` 和 `Full Access` 三种权限 preset；Shell 根据 scope 进入 Workspace 沙箱或宿主环境，文件 Tool 始终限制在当前 Workspace。
- **桌面自动化**：主 Agent 可通过 `computer_screenshot` 与 `computer_action` 观察并操作可见桌面，覆盖截图、点击、拖拽、滚动、按键与文本输入；Windows 还支持按可见窗口限定操作范围。两项 Tool 默认开启且只对主 Agent 可见，调用时按当前权限 preset 确认。
- **Web 检索**：`web_fetch` 直接或通过 DeepSeek 读取公开网页；启用 `web_search` 后默认使用 DuckDuckGo 检索，也可切换为 Exa、DeepSeek 或 Keenable。
- **完整 Agent Loop**：支持流式响应、Tool 批次、上下文压缩、steer、取消、计划和后台 Job。
- **可恢复 Session**：对话和执行事件写入 append-only JSONL Journal，TUI 与 GUI 可读取同一类 Session。
- **记忆与定时任务**：维护全局及 Workspace 长期记忆，并可创建 one-shot、interval 和 cron 任务。
- **模型与媒体**：OpenAI-compatible 端点通过原生 OpenAI SDK 接入，其他路由及图片生成使用 LiteLLM；可为主 Agent、视觉、图片生成、辅助模型调用及不同子 Agent 角色独立路由 Provider。
- **扩展系统**：支持 standalone Skill、Plugin 提供的 Skill / Agent / [命令工具](agent_runtime/defaults/skills/plugin-creator/references/plugin-json-spec.md#command-tools) / MCP / [Hook](docs/plugin-hooks.md) 组件，以及独立 MCP Server。
- **多种前端**：TUI 适合终端工作流；GUI 提供多会话、附件、文件树、设置、记忆和定时任务管理；飞书支持工作区与会话选择、文本流式对话、提问和审批卡片。

## 快速开始

环境要求：Python >= 3.11、Node.js >= 22、[uv](https://docs.astral.sh/uv/)，从源码安装还需要 Rust stable。Linux 工作区执行还需要 bubblewrap（Debian / Ubuntu 可用 `sudo apt-get install bubblewrap` 安装）并启用非特权 user namespace；Windows Shell 需要 PowerShell 7；macOS 使用系统 sandbox-exec。

```bash
git clone https://github.com/EvannZhongg/Nosis.git
cd Nosis
npm ci
npm run build
cargo build --release --locked --manifest-path nosis-sandbox/Cargo.toml
python scripts/install.py --server
```

以上命令包含 HTTP / WebSocket 支持。仅使用 TUI 或不带 HTTP 的 IM 时，只安装运行依赖：

```bash
python scripts/install.py
```

安装脚本按 `uv.lock` 创建项目 `.venv`、安装所选依赖、注册全局 `nosis`、`nosis-server` 和 `nosis-bridge` 命令，并把命令目录加入 PATH；按提示重开终端。拉取后的 Python 源码修改直接生效；依赖变化后重新执行安装脚本，前端或原生 helper 修改后重新构建。脚本行为、移动源码目录以及替换旧 `uv tool install` 的说明见 [`scripts/README.md`](scripts/README.md#installpy)。

先在当前目录启动一次 TUI：

```bash
nosis
```

首次启动会初始化 `~/.nosis/`。退出 TUI 后，创建 `~/.nosis/.env` 并填入默认 Provider 所需的环境变量，例如：

```dotenv
OPENAI_KEY=your-api-key
```

配置完成后重新启动 TUI：

```bash
nosis
```

或启动 GUI / IM 共享服务：

```bash
nosis-server
```

GUI 默认监听 <http://127.0.0.1:8737>。

飞书接入的配置与启动见 [移动端接入](interfaces/mobile/README.md)。`nosis-server` 统一管理并列运行的 HTTP 与 IM 适配器，共享活动 Session 和 Bridge；`--no-http`、单实例与进程锁规则见 [`interfaces/README.md`](interfaces/README.md)。

## 模块文档

第三方前端可通过已安装的 `nosis-bridge` 命令使用
[公开 stdio 协议](docs/bridge-protocol.md)，或使用轻量的
[`@nosis/client` TypeScript SDK](interfaces/client/README.md)。

完整目录见 [文档索引](docs/README.md)，包含公开契约、两个 Runtime 层以及各前端与 SDK 文档。

## 配置与数据

`agent_runtime` 首次启动时创建配置目录，并负责读取与更新其中的应用配置。常用条目如下：

| 路径 | 内容 |
| --- | --- |
| `~/.nosis/provider_config.json` | Provider、模型和角色路由（含可选的 `fast_model`） |
| `~/.nosis/agent_config.json` | Tool、上下文、记忆、Skill 路径、子 Agent、MCP、Workspace Instructions 与 scratch Workspace 设置 |
| `~/.nosis/tool_config.json` | Web Search、Web Fetch 的 provider 选择与 API key |
| `~/.nosis/.env` | 配置引用的密钥和环境变量 |
| `~/.nosis/sessions/` | Session Journal、Workspace 记忆、Artifact 与子 Agent 记录 |

完整配置目录表、Prompt 列表与默认资源见 [`agent_runtime/README.md`](agent_runtime/README.md#配置与默认资源)；内置资源位于 [`agent_runtime/defaults/`](agent_runtime/defaults)。

`agent_config.json` 中的 `default_permission_preset` 控制新 Session 的初始权限，可选 `ask_for_approval`、`workspace_access`、`full_access`，出厂值为 `ask_for_approval`，字段缺失时同样取该值。也可在 GUI 的 Settings → Agent → 默认权限 中修改；保存后对新建 Session 生效，已有 Session 保留其保存的权限。

## 开发与测试

Python 测试使用 Mock Provider，不需要真实 API Key：

```bash
npm ci
npm run build
cargo build --release --locked --manifest-path nosis-sandbox/Cargo.toml
python scripts/install.py --server --dev
uv run --no-sync python -m pytest --durations=20
```

`--dev` 保留 `uv sync` 的 `dev` 依赖组，包含 pytest 与打包工具；全局命令与测试共用项目 `.venv`。测试使用 `uv run --no-sync`，以保留已选择的 extra。Pytest 默认用 4 个独立进程按测试类并行运行；串行调试使用 `-n 0`。完整测试包含安装包验证及真实本地 MCP/沙箱进程；日常迭代可用 `--ignore=tests/test_bridge_client.py` 跳过安装包验证。独立插件测试包的运行方式见 [tests/nosis-plugin-testkit/README.md](tests/nosis-plugin-testkit/README.md)。

前端构建、类型检查和测试：

```bash
npm run build
npm run typecheck
npm test
```

Linux 沙箱集成测试需要可用的 bubblewrap 和 user namespace；未满足运行条件时测试会明确 skip。

运行 `cargo test --locked --manifest-path nosis-sandbox/Cargo.toml` 检查原生 helper 协议及沙箱权限。平台 wheel 包含对应的 `nosis-sandbox` 可执行文件以及构建后的 TUI、GUI 和 IM 资源；源码环境通过 Cargo 构建 helper。

## 许可

[MIT](LICENSE)
