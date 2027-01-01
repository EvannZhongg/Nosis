# Models and tools

## Wrong model, missing key or failed request

1. Identify the affected call. The GUI composer and TUI or Feishu `/model` select the current
   session model. On open, an explicit selection takes priority over the saved session model,
   then `provider_config.json` → `main_agent.model`. Changing the default leaves existing
   selections intact.
2. Resolve `provider/profile` through `providers.<provider>.models.<profile>`. The profile's
   `model` is the service model ID. For `model '…' is not configured`, check for a renamed
   profile or a stale saved reference. For endpoint errors check the provider's base URL and
   profile's `api` against the endpoint. Explicit `responses` and `chat_completions` select
   different protocols with no automatic switch on failure.
3. For a missing environment variable, check the selected provider's `key` reference.
   The bundled OpenAI profile uses `${OPENAI_KEY}`. The config directory's `.env` takes
   precedence over inherited variables. Workspace shell processes exclude names loaded from
   that file. An empty shell lookup cannot establish that the runtime lacks the credential.
   TUI `/provider` and GUI Settings show whether a key is configured. This does not prove
   that the service accepts it.
4. For a timeout, distinguish model requests (`agent_config.json` → `provider.request_timeout_seconds`,
   `provider.max_retries`) from MCP startup, tool calls and shell command timeouts.

Sub-agent model selection checks the role, then `subagent.model`, then the current session.
Image generation has its own `image_generation` route.

## Unexpected model calls or token usage

An empty `fast_model.model` uses the session's main model. A configured fast model is loaded
even when memory is disabled. Check its profile and credentials if setup fails.

| Journal event | Model used |
| --- | --- |
| `memory_completed`, `session_title_completed` | Fast model for memory consolidation and session titles |
| `compression_completed` | Calling agent's own model, including for a sub-agent |
| `session_summary_completed` | Main model for the session's routing summary |

For a specific call, filter the owning session's journal by event type and time. Inspect
only the needed fields such as `model`, `scope`, `status`, `attempt`, `duration_ms` and `usage`.
Sub-agent calls are recorded in the child journal under the parent session's `subagents/`.
For premature context compression, check the calling model's window and the agent's
`context.compression` settings. Changing the fast model's window will not change that threshold.

## Tool missing or denied

First check if the tool appears in the affected agent's catalog. For built-ins compare
`agent_config.json` → `main_agent.tools` or `subagent_roles.<role>.tools` with that agent's
capabilities. A visible tool may still need approval or fail at execution.

- `web_search` is disabled and `web_fetch` enabled in the bundled main-agent defaults.
  `tool_config.json` selects providers and credentials independently for each. Both sections
  are required. Changing a search provider does not enable the tool.
- Desktop tools require image input on the main model. A separate vision route alone is
  insufficient. For `generate_image`, check its tool switch and image generation route.
- `default_permission_preset` affects new sessions. Check the current session's permission
  control in the GUI or `/permissions` in TUI and Feishu. File tools stay inside the workspace
  even with Full Access.

| Session preset | Default shell scope | Shell approval |
| --- | --- | --- |
| Ask for approval | workspace | Both scopes |
| Workspace Access | workspace | Host scope only |
| Full Access | host | Neither scope |

For shell failures, distinguish an approval denial, sandbox preparation error and command exit.
Windows uses PowerShell 7 in both scopes. Linux workspace execution requires bubblewrap and
unprivileged user namespaces. A helper protocol mismatch calls for matching the installed
`nosis-sandbox` build to the Python package. Avoid using broader permissions as a generic fix.
