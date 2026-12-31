# Floo MCP example

This optional Plugin connects Nosis to Floo through the existing Streamable HTTP MCP client. Floo - build and run production web apps with your agent: hosting, Postgres, auth, scheduled jobs and storage, managed through MCP. Its remote MCP server exposes tools such as `list_orgs`, `list_apps`, `create_app`, `plan_deploy`, `list_deploys`, `get_logs` and `set_env_var`, so the main agent can create, deploy and inspect production apps instead of stopping at a local prototype. See the [Floo MCP guide](https://getfloo.com/docs/guides/mcp).

This example is not installed automatically and does not change any built-in tool, provider routing or default configuration.

## Install

Start Nosis once so `~/.nosis/` exists, then quit. From the repository root, copy the example into a new Plugin directory (check the directory first if it already exists):

```bash
mkdir -p ~/.nosis/plugins/floo
cp examples/floo/plugin.json examples/floo/.mcp.json ~/.nosis/plugins/floo/
```

Floo authenticates with an `Authorization: Bearer <key>` header. Nosis only expands a header value that is exactly `${NAME}` (see `agent_core/mcp/config.py`), so store the whole header value, prefix included, in `FLOO_KEY` in `~/.nosis/.env`:

```dotenv
FLOO_KEY=Bearer your-floo-api-key
```

The shipped `.mcp.json` then sends it unchanged:

```json
{
  "floo": {
    "type": "http",
    "url": "https://api.getfloo.com/mcp",
    "headers": {
      "Authorization": "${FLOO_KEY}"
    },
    "tools": {
      "approval": "always"
    }
  }
}
```

Keep `"mcp": {"enabled": true}` in `~/.nosis/agent_config.json` (the shipped default). You do not need to add anything to `mcp.servers`; the Plugin server loads alongside standalone servers and registers as `floo:floo`.

The same server object can instead be used standalone, without the Plugin: put it under `mcp.servers.floo` in `~/.nosis/agent_config.json`, using `"transport": "streamable_http"` instead of `"type": "http"`.

## Use

Restart `nosis` or `nosis-server`, then ask, for example:

> Use Floo to list my organizations and apps, then show the recent deploys and logs for one app.

Tool calls follow the current session permission preset. `tools.approval` is `always`, so check each call's arguments before approving: Floo tools can create apps, change environment variables and deploy to production.

## Disable and remove

- Temporarily disable: add `"enabled": false` to the `floo` entry in the copied `.mcp.json`.
- Restrict tools: add a `tools.enabled` array in the copied `.mcp.json` naming only the remote tools to expose, for example `["list_orgs", "list_apps", "list_deploys", "get_logs"]` for a read-only setup. Approval names must be listed in `tools.enabled` when an allowlist is present.
- Disable all MCP servers: set `mcp.enabled` to `false` in `agent_config.json`.
- Remove completely: delete the installed `~/.nosis/plugins/floo/` directory and the `FLOO_KEY` line from `~/.nosis/.env`.

Restart Nosis after any change. If the tools do not appear, check the MCP status and runtime warnings, the JSON syntax, the `mcp.enabled` switch, that `FLOO_KEY` is set, and that `https://api.getfloo.com/mcp` is reachable.
