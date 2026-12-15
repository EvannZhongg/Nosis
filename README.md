<div align="center">
  <img src="docs/nosis-banner.png" alt="Nosis" width="560">
  <br><br>
  <b>English</b> &middot; <a href="README.zh-CN.md">简体中文</a>
  <br><br>
  <a href="https://deepwiki.com/EvannZhongg/Nosis"><img src="https://img.shields.io/badge/Ask_DeepWiki-007ec6" alt="Ask DeepWiki"></a>
</div>

Nosis is an open-source, lightweight personal agent application. It provides local workspace operations, human approval, session persistence, context management, long-term memory, plans, subagents, scheduled tasks, and Skill / Plugin / MCP extensibility — with a TUI, a GUI, and Feishu messaging access.

```text
TUI ──────────────────────────┐
GUI ── HTTP / WebSocket ──────┼── Bridge ── agent_runtime ── agent_core
Feishu ── IM adapter ─────────┘
```

- `agent_core` provides frontend-agnostic agent mechanisms.
- `agent_runtime` reads application configuration and assembles the Core into a runnable instance.
- Bridge runs as a standalone process and is the only channel through which a frontend drives the Runtime.
- The TUI, GUI, and Feishu adapter share execution state and interaction semantics through the shared Session Host and the Bridge protocol; the Bridge subprocess channel uses newline-delimited JSON.

## Key capabilities

- **Controlled local execution**: A session supports three permission presets — `Ask for approval`, `Workspace Access`, and `Full Access`. Shell enters the workspace sandbox or the host environment according to scope, while file tools are always confined to the current workspace.
- **Desktop automation**: The main agent can observe and operate the visible desktop through `computer_screenshot` and `computer_action` — screenshots, clicks, drags, scrolling, key presses, and text input — optionally scoped to a visible window on Windows. Both tools are enabled by default, visible only to the main agent, and confirmed according to the current permission preset.
- **Web research**: `web_fetch` reads public pages directly or via DeepSeek; `web_search`, when enabled, queries DuckDuckGo by default and can switch to Exa, DeepSeek or Keenable.
- **A complete agent loop**: streaming responses, tool batches, context compaction, steer, cancel, plans, and background jobs.
- **Resumable sessions**: conversation and execution events are written to an append-only JSONL journal, and the TUI and GUI can read the same kind of session.
- **Memory and scheduled tasks**: global and workspace-scoped long-term memory, plus one-shot, interval, and cron tasks.
- **Models and media**: OpenAI-compatible endpoints use the native OpenAI SDK; other routes and image generation use LiteLLM. Providers can be routed independently for the main agent, vision, image generation, auxiliary model calls, and each subagent role.
- **Extension system**: standalone skills, skills / agents / [command tools](agent_runtime/defaults/skills/plugin-creator/references/plugin-json-spec.md#command-tools) / MCP / [command hooks](docs/plugin-hooks.md) provided by plugins, and standalone MCP servers.
- **Multiple frontends**: the TUI suits terminal workflows; the GUI offers multi-session management, attachments, a file tree, settings, memory, and scheduled tasks; Feishu supports workspace and session selection, streaming text, questions, and approval cards.

## Quick start

Requirements: Python >= 3.11, Node.js >= 22, [uv](https://docs.astral.sh/uv/), and Rust stable when installing from source. Linux workspace execution also requires bubblewrap (`sudo apt-get install bubblewrap` on Debian / Ubuntu) and enabled unprivileged user namespaces. Windows shell execution requires PowerShell 7; macOS uses the system sandbox-exec.

```bash
git clone https://github.com/EvannZhongg/Nosis.git
cd Nosis
npm ci
npm run build
cargo build --release --locked --manifest-path nosis-sandbox/Cargo.toml
python scripts/install.py --server
```

The commands above install HTTP / WebSocket support. For the TUI or IM without HTTP, install only the runtime dependencies:

```bash
python scripts/install.py
```

The installer creates the project `.venv` from `uv.lock`, installs the requested extras, registers global `nosis`, `nosis-server`, and `nosis-bridge` commands, and adds the command directory to PATH. Reopen your terminal if prompted. Python source changes take effect after pulling; rerun the installer when dependencies change, and rebuild the frontend or native helper when their sources change. See [scripts/README.md](scripts/README.md#installpy) for installer behavior, moving checkouts, and replacing an older `uv tool install`.

Start the TUI once in the current directory:

```bash
nosis
```

The first launch initializes `~/.nosis/`. After quitting the TUI, create `~/.nosis/.env` and fill in the environment variables required by the default provider, for example:

```dotenv
OPENAI_KEY=your-api-key
```

Then restart the TUI:

```bash
nosis
```

Or start the shared GUI / IM server:

```bash
nosis-server
```

The GUI listens on <http://127.0.0.1:8737> by default.

Feishu messaging access is configured in `~/.nosis/im_channels.json`; see [Mobile / IM setup](interfaces/mobile/README.md). `nosis-server` runs HTTP and IM adapters alongside a shared Session Host and Bridge; see [interfaces/README.md](interfaces/README.md) for `--no-http`, single-instance, and process-lock rules.

## Module documentation

Third-party frontends can launch the installed `nosis-bridge` command and use the
[public stdio protocol](docs/bridge-protocol.md) or the lightweight
[`@nosis/client` TypeScript SDK](interfaces/client/README.md).

All documentation is indexed in [docs/README.md](docs/README.md), including the
public contracts, the two runtime layers, and every frontend / SDK document.

## Configuration and data

`agent_runtime` creates the configuration directory on first launch and is responsible for reading and updating the application configuration inside it. The most-used entries are:

| Path | Contents |
| --- | --- |
| `~/.nosis/provider_config.json` | Providers, models, and role routing, including the optional `fast_model` |
| `~/.nosis/agent_config.json` | Tools, context, memory, skill paths, subagents, MCP, workspace instructions, and scratch workspace settings |
| `~/.nosis/tool_config.json` | Web Search and Web Fetch provider selection and API keys |
| `~/.nosis/.env` | The secrets and environment variables referenced by the configuration |
| `~/.nosis/sessions/` | Session journals, workspace memory, artifacts, and subagent records |

The full configuration-directory table, prompt list, and default resources are in [`agent_runtime/README.md`](agent_runtime/README.md#配置与默认资源); built-in resources live in [`agent_runtime/defaults/`](agent_runtime/defaults).

`default_permission_preset` in `agent_config.json` sets initial permissions for new sessions: `ask_for_approval`, `workspace_access`, or `full_access`. It ships as `ask_for_approval`, falls back to it when the field is absent, and can also be changed under Settings → Agent → 默认权限 in the GUI. Changes apply to new sessions; existing sessions retain their saved permissions.

## Development and testing

Python tests use a mock provider and need no real API key:

```bash
npm ci
npm run build
cargo build --release --locked --manifest-path nosis-sandbox/Cargo.toml
python scripts/install.py --server --dev
uv run --no-sync python -m pytest --durations=20
```

`--dev` keeps the `uv sync` development dependency group, including pytest and package build tools; global commands and tests share the project `.venv`. Run tests with `uv run --no-sync` to preserve the selected extras. Pytest distributes test classes across four isolated worker processes; use `-n 0` for a serial run. The full suite includes package installation and real local MCP/sandbox processes; `--ignore=tests/test_bridge_client.py` omits the package installation check during iteration. The standalone plugin testkit has its own command in [tests/nosis-plugin-testkit/README.md](tests/nosis-plugin-testkit/README.md).

Frontend build, type checking, and tests:

```bash
npm run build
npm run typecheck
npm test
```

The Linux sandbox integration tests require a working bubblewrap and user namespaces; when the runtime conditions are not met, the tests explicitly skip.

Run the native helper and sandbox permission tests with `cargo test --locked --manifest-path nosis-sandbox/Cargo.toml`. Release wheels include the matching `nosis-sandbox` executable and built TUI, GUI, and IM assets; source checkouts build the helper with Cargo.

## License

[MIT](LICENSE)
