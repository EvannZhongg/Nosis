# Startup and sessions

## Which process failed?

- `nosis` starts the TUI in the current directory unless given `--workspace`.
  `--temporary` creates a persistent scratch workspace under `scratch_workspace_root`.
  If the TUI fails before connecting, check Node.js 22+ on PATH and the built TUI bundle.
  For a source checkout, `python scripts/install.py --server` builds and installs the clients,
  sandbox helper and HTTP dependencies. Run it from the repository root.
- For missing Python modules, identify which launcher started the Bridge. A standalone TUI
  passes its launcher's interpreter via `NOSIS_PYTHON`. A resident Bridge uses the server's
  interpreter even when a TUI attaches. The current shell's `python` may point elsewhere.
- `nosis-server` normally serves the GUI on `http://127.0.0.1:8737`. Use the address printed
  after `Nosis GUI` because an occupied port can change it. `--no-http` keeps IM and automation
  running without a GUI listener. If IM works but the page fails, check HTTP startup errors.
- `already running for config directory` points to another resident host. A standalone Bridge
  can also block server startup. For shared use, finish active work, exit the standalone client,
  start the server first, then open the TUI with the same config directory. Lock file existence
  alone cannot establish ownership. Never delete lock files to resolve contention.
- Opening a session can succeed before the first model call. If only the first turn fails,
  check the reported model, tool configuration or MCP startup stage.

## Feishu receives no reply

Check the host's IM startup output and the relevant `im_channels.json` channel.
It must be enabled, with app credentials and the sender's app-specific `open_id` in
`allowed_users`. An empty list denies everyone. Test in a direct chat with the bot.
The adapter ignores group messages and bot senders.
Check long-connection delivery for `im.message.receive_v1` and, for card actions,
`card.action.trigger`, plus the published app's user scope.

If `/help` works, check `/status`. Select `/workspaces`, then `/sessions` or `/new`.
The first ordinary message does not automatically bind a session.

## Missing history

- Compare the config directory and resolved workspace path. In the TUI, `/workspaces` starts a
  new session in a selected workspace. Use `/sessions` there to resume an existing one.
- For a requested history lookup, use `search_history` with a literal query and the narrowest
  scope. Use `global` only for an explicit cross-workspace search. Read around a hit with its
  session ID and sequence number. Tool results are omitted from this view.
- Under `sessions/<URL-encoded absolute workspace path>/`, `workspace.json` identifies the
  workspace and `<session-id>/` contains `session.json` and the append-only `<session-id>.jsonl`.
  `directory.sqlite` indexes listings and searches. A missing search hit alone does not prove
  that a journal is gone. Do not edit the journal or delete the index during diagnosis.

## Memory missing or out of date

Check `agent_config.json` → `memory.enabled` and the intended scope. Global memory lives in
`MEMORY.md` under the config directory. Workspace memory lives in
`sessions/<URL-encoded absolute workspace path>/MEMORY.md` and is shared across that workspace's sessions.

- **The file changed but the agent recalls the old value.** The agent reads a snapshot when
  the runtime binds the session. Editing memory alone does not trigger a reload on the next turn.
  Verify the relevant entry on disk, then suggest `/refresh` when idle to reload it in the same
  session. Earlier conversation messages remain in history.
- **The agent remembered something but the file did not change.** `remember` returning
  `accepted: true` queues a candidate. After a successful turn the model merges candidates
  with the latest stored entries. It can omit or combine them. Failed or cancelled turns
  discard pending candidates. Check for a `Long-term memory update failed` warning even
  when the answer completed. A successful `memory_completed` event tracks the model call
  only. Verify the saved entry separately.
- **A manual edit caused a parse error.** Check the exact first line (`# Nosis Global Memory`
  or `# Nosis Workspace Memory`). Use each of `## Preferences`, `## Facts`, `## Decisions`
  at most once, with one nonempty `- ` bullet per entry on a single line.

For conflicting instructions, the current user request and workspace instructions take priority
over historical memory. The global `AGENTS.md` precedes `workspace_instruction_files` at the
workspace root (default order `CLAUDE.md`, `AGENTS.md`). Nested instruction files are not scanned.

## Automation did not run

Use `automation` action `get` for a known `automation_id`, or `list` with `include_inactive: true`
to find a stopped task. Use `get` to check its target session. Check enabled state, trigger,
timezone (cron defaults to UTC), end time, run limit and `trigger_error`. Task definitions and
run records live in `automation.jsonl`. Avoid quoting private task prompts.

Check whether a Bridge was running at the expected time. Exiting a standalone TUI stops its
scheduler. A resident server keeps it running. Distinguish a queued turn from a skipped overlap
or a failed execution. The default dedicated session has its own history and permissions.
Unattended turns cannot ask questions or obtain interactive approval.
