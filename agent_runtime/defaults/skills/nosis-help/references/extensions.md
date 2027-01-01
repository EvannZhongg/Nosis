# Missing extensions and stale configuration

## When to refresh

The tool catalog stays fixed during a turn. If an extension was enabled during that turn,
wait for the next turn before checking the catalog again.

- The next turn checks `agent_config.json`, `provider_config.json`, `tool_config.json`, `.env`,
  workspace instructions and effective MCP configuration. A change to an enabled server's
  command, arguments or environment in a plugin's `.mcp.json` can trigger a rebuild then.
- For Skill catalog changes, prompt edits, plugin roles or hooks, or updated stdio server
  code with unchanged configuration, suggest `/refresh` in the affected idle session.
  This also reconnects a stale MCP client after a server restart. Check warnings and the
  newly available tools before retrying a failed operation.

Rebuilding preserves the conversation, plan and permissions but cancels background jobs
owned by the old runtime. Let important jobs finish first. Each session closes its own MCP
connections and managed stdio processes. If Windows reports a plugin directory in use, check
other active sessions and automation event connections before assuming a process is orphaned.

## Skill absent from the catalog

- Inspect `agent_config.json` → `skills.global_paths` then `skills.workspace_paths`.
  Relative paths resolve against the config directory and workspace respectively.
  The shipped global path `~/.nosis/skills` expands from the user's home even with a custom
  `--config-directory`. A relative global path `skills` follows the selected config directory.
  Default workspace roots are `skills`, `.agents/skills` and `.nosis/skills`.
- The Settings snapshot used by the configuration overview lists global and Plugin Skills.
  Workspace Skills can still appear in the active session's catalog. Check that catalog before
  concluding discovery failed.
- Each root is scanned one level deep for `<folder>/SKILL.md`. Check UTF-8, YAML front matter,
  non-empty `name` and `description`, and whether `metadata.nosis.register` is false.
  The first matching identifier wins. Plugin Skills follow standalone sources as `plugin:skill`.
- Even in an editable install, startup copies missing resources from `agent_runtime/defaults/`
  into the config directory. It skips existing prompt files and entire existing Skill and
  Plugin directories, including incomplete ones. Compare the installed copy with the source
  before suggesting an update. Refresh reads the installed copy.

## Plugin or MCP tool missing

1. Check `plugins/<folder>/plugin.json`, the plugin's `enabled` state, component paths and
   discovery warnings. A disabled plugin can still appear in Settings. Check for stale
   `provider_config.json` role routes after removing a plugin that provided a role.
2. For MCP check `agent_config.json` → `mcp.enabled`, then the server's enabled state in
   `mcp.servers` or the plugin's declared MCP file. Plugin command tools (`plugin__<plugin>__<tool>`)
   are independent of the MCP switch.
3. If the server is unavailable, use the reported stage. Process launch or HTTP transport,
   `initialize` and all `tools/list` pages share `startup_timeout_seconds`. Later calls use
   `call_timeout_seconds`. For stdio check executable availability and relative working directory
   (workspace for standalone servers, plugin root for plugin servers).
4. If connected, check the server's `tools.enabled` allowlist and registration warnings.
   For a built-in sub-agent also check `subagent_roles.<role>.mcp`. Its keys use the server ID
   and original tool name. For example, server `demo:docs` and tool `lookup` appear to the
   model as `mcp__demo_docs__lookup`. An empty role map grants no MCP tools.
