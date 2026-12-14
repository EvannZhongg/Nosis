# Plugin manifest spec

`plugin.json` sits at the plugin root and is the only file Bridge needs to discover the package.
Declare command tools inline and reference component files from `components`.

```json
{
  "name": "example-plugin",
  "version": "0.1.0",
  "description": "Example capability package with skills, agents, MCP and hooks",
  "enabled": true,
  "capabilities": ["skills", "agents", "mcp", "hooks"],
  "components": {
    "skills": ["skills"],
    "agents": ["agents/reviewer.md"],
    "mcp": ["mcp/servers.json"],
    "hooks": ["hooks/hooks.json"]
  }
}
```

## Field guide

- `name` (string, required): Plugin identifier and the namespace prefix of every component. Must
  match `[A-Za-z0-9][A-Za-z0-9._-]*`.
- `version` (string, optional): Free-form version string shown in Plugin settings.
- `description` (string, optional): Non-empty string shown in Plugin settings.
- `enabled` (boolean, optional, default `true`): When `false`, the plugin is still discovered but
  none of its components are routed to the Runtime.
- `capabilities` (array of strings, optional): Declaration of what the package provides, shown in
  Plugin settings. Keep it consistent with `components` and `tools`.
- `tools` (array, optional) contains [command tool declarations](#command-tools).
- `components` (object, optional): Maps a component kind to an array of paths, relative to the
  plugin root. Keys are limited to `skills`, `mcp`, `agents`, and `hooks`.

Capabilities and component paths must be unique, non-empty strings. An unknown manifest field makes the
whole plugin invalid, and the plugin is then skipped at discovery with a warning instead of
partially loading.

## Command tools

Use a top-level `tools` array for commands that run once per call. No MCP server is required.

```json
{
  "name": "text.kit",
  "tools": [{
    "name": "count.chars",
    "description": "Count Unicode code points in the supplied text.",
    "parameters": {
      "type": "object",
      "properties": {"text": {"type": "string"}},
      "required": ["text"],
      "additionalProperties": false
    },
    "command": "python",
    "args": ["${PLUGIN_ROOT}/count.py"]
  }]
}
```

Place `count.py` next to `plugin.json`.

```python
import json
import sys

print(len(json.load(sys.stdin.buffer)["text"]))
```

- Required fields are non-empty strings `name`, `description`, `command` and an object
  schema `parameters` with `"type": "object"`. Arguments are validated against JSON Schema
  Draft 2020-12 before launch. Use local references. External schemas are never fetched.
- `args` defaults to `[]`. Each string is a separate argument. The executable and arguments
  support `${PLUGIN_ROOT}`. The program starts in the workspace with fixed argv and reads
  the model's argument object as UTF-8 JSON from stdin.
- `scope` defaults to `workspace`. Linux and macOS expose the plugin root as a read-only path.
  On Windows the restricted token needs read access to the scripts and permission to run the executable.
  `host` requests host execution. Both follow session permissions and approval.
  `timeout_seconds` accepts integers from 1 to 86400 and defaults to 60.
- Return text on stdout. The model receives the shell result fields `command`, `exit_code`,
  `stdout`, `stderr`, `timed_out` and `timeout_seconds`. Large results use Session Artifacts.
- The main model sees `plugin__text_kit__count_chars`. Each character outside
  `[A-Za-z0-9_-]` in the plugin or tool name becomes `_`. Duplicate normalized names invalidate
  the manifest. A collision across enabled packages removes that name from the catalog and
  produces a warning listing the manifests.

## Component kinds

### `skills`

Each entry is a **directory**. Every direct child directory that contains a `SKILL.md` is
registered as `<plugin>:<skill-name from front matter>`. Children without a `SKILL.md` are ignored,
and a declared directory that does not exist produces a discovery warning.

```text
skills/
`-- release-notes/
    |-- SKILL.md          Required; front matter needs `name` and `description`
    `-- references/       Optional resources loaded on demand
```

Skill front matter follows the Skill contract: `name` and `description` are required, and
`metadata.nosis.register: false` hides an entrypoint from the skill catalog. Author skill content
with the `skill-creator` skill.

### `agents`

Each entry is a **file**, not a directory. The file is Markdown with YAML front matter; the body is
the role's standing instructions and must not be empty. The role registers as `<plugin>:<name>`.

```markdown
---
name: reviewer
description: Review changed files and report concrete findings.
tools:
  - read_file
  - search_files
  - mcp__example-plugin_analyzer__analyze_code
model: inherit
---

Read the requested files, then report findings ordered by severity.
```

- `name` (required), `description` (required): Non-empty strings; `name` must match
  `[A-Za-z0-9][A-Za-z0-9._-]*`. `description` is the text the parent model reads when it chooses
  a role, so state when the role applies, not only what it does.
- `tools` (optional): Array of tool names, without duplicates. Omitted means every built-in role
  tool, without implicitly granting MCP or command tools. `[]` selects no declared tools. Image and Skill
  tools remain derived from Runtime capabilities. Allowed built-in values: `read_file`,
  `apply_patch`, `edit_file`, `write_file`, `search_files`, `list_directory`,
  `shell`, `web_search`, `web_fetch`, `scheduled_task`.
  Select command tools by their full name, such as `plugin__text_kit__count_chars`.
  Explicit MCP references use the full model-facing name, for example
  `mcp__example-plugin_analyzer__analyze_code`. Each character outside `[A-Za-z0-9_-]`
  in `<plugin>:<server>` and the remote tool name is replaced with `_`.
  References may name tools from another enabled plugin or standalone MCP server.
  Referenced tools must be available after MCP discovery and `tools.enabled` filtering;
  unavailable references prevent that role from loading.
  `subagent` and other main-agent-only tools remain disallowed.
- `model` (optional, string): `inherit`, or a provider name from `provider_config.json`. A name that
  is not a configured provider falls back to the role's configured provider.

Enable `main_agent.tools.subagent` in `agent_config.json` to use Plugin roles.

### `mcp`

Each entry is a **file** holding a server map. Keys are server names and register as
`<plugin>:<server-name>`; stdio servers default their working directory to the plugin root.

```json
{
  "analyzer": {
    "type": "stdio",
    "command": "python",
    "args": ["mcp/server.py"]
  },
  "remote": {
    "type": "http",
    "url": "https://example.com/mcp"
  }
}
```

- Server names may contain letters, numbers, `_`, and `-`; a server's tools reach the model as
  `mcp__<plugin>_<server>__<tool>`.
- `type` accepts `stdio` or `http`; `transport` accepts `stdio` or `streamable_http`. Do not set
  both.
- stdio fields: `command` (required), `args`, `cwd`, `env`.
- http fields: `url` (required), `headers`.
- `env` and `headers` values written as `${NAME}` are resolved from the environment.
- Common fields: `enabled`, `tools`, `startup_timeout_seconds`, `call_timeout_seconds`.
- Each execution plane owns its MCP connections and stdio subprocesses. Rebuilding or closing
  the plane closes them; another Runtime creates independent connections.
- `tools.enabled` is an optional array of remote tool names (omitted exposes all; `[]`
  exposes none). `tools.approval` is `always` by default, `never`, or
  `{"always": ["analyze_code"]}`. Approval names must be included in `tools.enabled`
  when that allowlist is present. Selecting an MCP tool in an Agent does not bypass approval.
- Timeouts are positive integers; `enabled` is a boolean. `args` is an array of strings;
  `env` and `headers` are maps of strings.

MCP components are only loaded when `"mcp": {"enabled": true}` is set in `agent_config.json`.

### `hooks`

Each entry is a **file** declaring command hooks, for example `"hooks": ["hooks/hooks.json"]`.
Names register as `<plugin>:<hook>`. Read [the Hook authoring contract](hooks.md) for the
versioned schema, event-specific inputs, decisions, executable example and runtime checks.

## Path rules

- Paths are relative to the plugin root and must resolve inside it. Absolute paths and `../` escapes
  are rejected when the manifest is parsed.
- Duplicate entries inside one component array are rejected.
- File and directory components must be listed in `components` to load.
- The plugin's own directory name is not part of the manifest contract; keeping it equal to `name`
  is a convention that makes installed plugins easy to identify.
