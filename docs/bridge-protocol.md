# Public Bridge protocol, major 13

This is the local client API for third-party frontends. Install `nosis-agent`,
start **`nosis-bridge`** as a child process, and exchange UTF-8 newline-delimited
JSON on stdin/stdout. The executable is installed beside the Python environment's
other console scripts; use its absolute path when that directory is not on PATH.
No Node, browser, HTTP server, GUI, or repository working directory is required.
The executable uses the same Runtime as Nosis's first-party frontends.

Each nonblank line is one JSON object with a string `type`. Lines end in `\n`
(`\r\n` is accepted). Chunk boundaries are arbitrary, including inside UTF-8
characters. Flush each command; stdout is flushed per event. Stdout contains
protocol messages only; stderr contains diagnostics and must be drained separately.
There is no fixed small line limit: checkpoints can contain the full transcript.

## Contents

- [Stability and scope](#stability-and-scope)
- [Process transport](#process-transport)
- [Session initialization and Runtime synchronization](#session-initialization-and-runtime-synchronization)
- [Explicit Runtime refresh](#explicit-runtime-refresh)
- [Runtime state](#runtime-state)
- [Commands and responses](#commands-and-responses)
- [Turn and interaction lifecycle](#turn-and-interaction-lifecycle)
- [Session jobs and turn boundaries](#session-jobs-and-turn-boundaries)
- [Events, order and transcript checkpoints](#events-order-and-transcript-checkpoints)
- [Errors and close](#errors-and-close)
- [Minimal client sequence](#minimal-client-sequence)

## Stability and scope

Every `session_ready` advertises `protocol_version: 13`. Clients must check this
before using the session. A breaking change to documented public fields or
semantics increments this major; major history is recorded in the
[design note](bridge-api-design.md#version-history). Additive fields and event
kinds may appear within a major; ignore unknown fields/events. This is version
identification, without version negotiation or a compatibility layer.
The channel ID is the Session ID. Use a new ID, preferably a UUID,
for a new Session. Use the stored Session ID to resume one.

## Process transport

A standalone owner initializes configuration and warms the default provider SDK,
tokenizer and TLS trust context once, without resolving credentials or calling a
model, then emits `{"type":"bridge_ready","protocol_version":13}`. With a resident
`nosis-server` for the same configuration directory, the process instead relays
protocol messages to that host over its authenticated local endpoint; the host owns
configuration initialization, warmup and `bridge_ready`.

Create a channel by sending its first command:

```json
{"type":"channel_command","channel_id":"chat-1","command":{"type":"open_session","workspace":"/absolute/workspace","session_id":null}}
```

All subsequent session commands use that same `channel_command` envelope. Session
events are returned as:

```json
{"type":"channel_event","channel_id":"chat-1","event":{"type":"runtime_state","event_sequence":2,"phase":"inactive"}}
```

The event above is abbreviated; actual snapshots carry all fields defined by
`Incoming`. Each Session has one RuntimeHost, Journal writer, execution plane
and queue. Interactive and automation turns execute in the order accepted by that
Session. Different Sessions can execute concurrently. Generate a fresh turn ID
for every submission, including when a different client previously controlled
the Session. `session_snapshot` returns the ready pair and transcript checkpoint
for the channel's existing Session.

Send `{"type":"close_channel","channel_id":"chat-1"}` to close that channel.
Wait for `{"type":"channel_closed","channel_id":"chat-1"}` before reusing its ID.
For a standalone Bridge this cancels and releases that Session Runtime. With a
resident host it detaches the client. Send `idle_only: true` to release the
Runtime only when idle. If work is queued or running, `channel_busy` leaves
the attachment open. Other channels remain active.

Send `{"type":"shutdown"}` or close stdin to end the stdio connection. A
standalone Bridge also cancels and closes all its Session Runtimes.
`BridgeRequest` / `BridgeEvent` define these process envelopes. The
`Outgoing` / `Incoming` definitions below describe the nested channel payloads.
All JSON examples in the remaining sections are channel payloads unless stated
otherwise; raw stdio clients must wrap them.

The normative field definitions are `Incoming`, `Outgoing` and their referenced
types in [`@nosis/protocol`](../interfaces/protocol/src/protocol.ts). Directions
are from the client's perspective: Outgoing commands, Incoming events. Optional
fields can be absent; explicit `null` is distinct from absence. IDs are opaque,
case-sensitive strings. Allocate a new nonempty `turn_id` for each submission and
a new `steer_id` per steering input; IDs are not retry/idempotency keys.

The following are **internal**, with no public stability promise:

- `@nosis/protocol/internal`, all `settings_*` messages, their configuration
  editor schemas, Python classes/module layout and session journal storage format.
- GUI Host `open_session` fields `attach_only`, `after_event`, `attachment_id`,
  `takeover`, and the `attachment_replaced` event.
- `resume_after` delivery metadata, GUI HTTP/WebSocket routes, attachment
  ownership and host event caches.
- Concrete Tool argument/output schemas, Job `details`, error `details` keys,
  provider-specific errors and diagnostic text. Their envelopes remain public.

Resident host attachments are exclusive. An existing GUI, TUI or IM controller
can prevent a second controller from attaching to the same Session.

## Session initialization and Runtime synchronization

Send the opening command first:

```json
{"type":"open_session","workspace":"/absolute/workspace","session_id":null}
```

`session_id: null` opens a new session using the envelope's `channel_id`.
To resume a stored Session, use its ID for both fields.
Use an existing workspace directory accessible to the Bridge. Prefer absolute
paths; relative paths resolve in the Bridge's cwd. A resumed session's stored
workspace takes precedence. Optional `model_ref` selects a configured profile,
for example `gateway/fast`. The Runtime persists the chosen reference. If omitted,
the saved Session reference takes precedence over `main_agent.model`.
A reference combines the provider ID and its local profile ID with a slash.
The separate `model` field reports the configured model name, which may itself
contain slashes. Credentials stay in the Runtime.

Successful open emits, in order:

1. `session_ready`: protocol major, actual `session_id`, `workspace`, `model_ref`,
   `model`, `resumed`, `message_count`, and `permission_preset`. Its `transcript`
   contains the restored conversation.
2. `runtime_state`: the authoritative snapshot, including any Turn already
   running in the Session.

`session_ready` confirms the control plane only. Apply the first standalone
`runtime_state` before dispatching follow-up commands. Provider/Tool/MCP/Agent
construction is lazy and happens on the first turn or an explicit refresh. The
Runtime initializes missing default files under `~/.nosis` while preserving
existing files; see [Runtime configuration](../agent_runtime/README.md#配置与默认资源).
A session can open without provider credentials. Configure credentials before a
model turn; this API does not prompt interactively or invent credentials.

Opening failures caused by a writer conflict, invalid workspace/configuration,
or filesystem error emit `session_open_failed` with the requested `session_id`
(null when creating a session) and `error: {type, message}`. Writer conflicts
use `type: "SessionInUseError"`. No ready/sync pair follows that failure.
Another channel can be used to select a different Session after an opening
failure. Repeating `open_session` on an open channel emits `session_open_failed`
with `SessionAlreadyOpenError` and preserves the current binding. Use
`session_snapshot` to refresh the ready/snapshot pair.

`automation_turn_started` carries `turn_id` and `text` before ordinary turn events.
The text contains the local task prompt and, for event-driven work, a labeled
untrusted JSON batch. Transcript items use `role: "user"` with
`origin: "automation"`. Display these as automation activity. The Session queue
serializes the Turn with interactive work. The Turn runs unattended with the
target Session's permissions. Clients can cancel it. Steering is rejected.

Opening a Session with undelivered Job results can start a model
turn immediately after the initial `session_ready` and `runtime_state` pair.
Clients must be ready to handle this event even before sending any user input.
`{"type":"job_result_turn_started","turn_id":"…"}` announces a fresh ID
before ordinary turn events. It carries no prompt. Use this ID for steering and
cancellation. Clients should neither send a follow-up command to trigger processing
nor insert a user message. The first context checkpoint includes the actual results.

## Explicit Runtime refresh

After opening and synchronizing an idle session, send:

```json
{"type":"runtime_refresh"}
```

This forces a new execution plane even when configuration is unchanged. It
reloads configuration, prompts, Skills and Plugin Agents, reconnects MCP and
discovers tools again. The same Session, journal, permission preset and plan
remain bound. No model request or conversation turn is created.

Clients must disable refresh during an active turn; ordinary commands are
processed serially by the Bridge. Runtime also enforces the idle requirement.
Wait for `runtime_refreshed` (with `model_ref` and `model`) or
`runtime_refresh_failed` (with a structured `error`). These events carry the
current `runtime` snapshot. Assembly publishes `starting`, then `idle` on
success or `failed` on failure. A failed refresh keeps the Bridge alive so the
client can correct configuration and refresh again. It does not restore resources
already closed. Individual unavailable MCP servers are reported through
`mcp_server_status` and do not necessarily fail the entire assembly.

Normal turns still check configuration changes automatically before executing.

## Runtime state

| phase | Meaning |
| --- | --- |
| `inactive` | Session open; execution plane not yet started or was invalidated. |
| `starting` | Runtime assembly in progress. |
| `idle` | No active turn. |
| `running` | Executing a turn. |
| `waiting_approval` | Waiting for permission response. |
| `waiting_user` | Waiting for structured user response. |
| `failed` | Execution plane startup failed, or a fatal process error occurred. |

The snapshot also includes `turn_id`, `model_ref`, `permission_preset`,
`context_window`, `cache_usage`, `jobs`, `approval`, `question`, `plan`, optional
`workspace` and `runtime_warnings`. A standalone `runtime_state` or embedded
`runtime` replaces the prior snapshot. Embedded snapshots are complete, not
patches. Render state from these snapshots; do not infer it from model text,
Tool messages, commands sent or terminal events. `idle` alone does not complete a
turn: it is emitted before the terminal event. The process may have queued input.

## Commands and responses

| Command | Payload / response |
| --- | --- |
| `open_session` | Above; `session_ready` then `runtime_state`, or opening failure. |
| `user_turn` | `turn_id`, `text`, optional `attachments`; receipt and execution events below. |
| `user_steer` | Target `turn_id`, `steer_id`, `text`; received/rejected then applied if consumed. |
| `cancel` | Target `turn_id`; matching queued/active turn is cancelled cooperatively. No immediate acknowledgment. |
| `approval_response` | Outstanding `request_id`, boolean `approved`. |
| `user_question_cancel` | Outstanding `request_id`; cancel only the displayed question; its group Job continues with the remaining questions. |
| `user_question_response` | Outstanding `request_id` and `answer: {question_id, option_ids?, text?}` for the displayed question. |
| `permission_set` | `preset`; `permission_changed` with complete `runtime`. Can run during a turn. |
| `model_set` | Configured `model_ref`; `model_changed` with `model_ref`, `model`, `runtime`. |
| `workspace_set` | `workspace`; `workspace_changed` with actual path and `runtime`. |
| `list_sessions` | `sessions_listed.sessions`: current workspace session summaries. |
| `list_workspaces` | `workspaces_listed.workspaces`: absolute workspace paths with stored conversation history, most recently active first. |
| `load_session` | `session_items.items`: currently bound conversation. |
| `session_snapshot` | `session_ready` then `runtime_state` for the existing Runtime; preserves its execution plane, Jobs, MCP and Journal writer. |
| `runtime_refresh` | Idle-only forced re-assembly; `runtime_refreshed` or `runtime_refresh_failed` carrying the current `runtime` snapshot. |

Permission presets are `ask_for_approval`, `workspace_access`, `full_access`.
Responses confirm the Runtime's actual changes. Changing model/workspace may
also emit `runtime_state: inactive`. Send these changes while idle. Commands other
than steer/cancel/interactions/permission are serialized behind an active
turn within that channel. There is no generic RPC or universal request ID. Serialize listing/history requests if matching responses matters.
Use the opening checkpoint to display initial history; `load_session` is an
explicit refresh, not a stream replay or cursor acknowledgment.
The session listing contains stored conversations; a newly opened empty Session
can be absent from that list.
The workspace listing uses the same stored conversation groups; empty sessions
do not register a workspace. Listing does not change the current binding. To
start chatting in a listed workspace, send `open_session` with its path and
`session_id: null`, then wait for the ready/sync pair before sending `user_turn`.
`workspace_set` instead moves the current session into the specified workspace.

Automatic naming may emit `session_title_updated` after the first completed
assistant/Tool unit, independently of turn completion. It carries `session_id`,
`title` and `title_source` (`initial`, `generated`, or `manual`). Apply it to the
matching list row without changing turn state; subsequent listings return the
persisted title.

Attachments are local descriptors `{type: "image" | "file", path, filename,
mime_type, size_bytes}`. Paths reference files readable by the Runtime under its
existing workspace/permission rules; there is no binary upload transport. Runtime
validates actual files and normalizes media metadata. Tool media events reference
local images by the same convention.

## Turn and interaction lifecycle

```text
client → user_turn(turn_id)
       ← user_turn_received(turn_id)
       ← runtime_state(starting/running), context/model/tool/... events
       ← [runtime_state(waiting_approval), approval_request(request_id)]
client → [approval_response(request_id, approved)]
       ← [runtime_state(running)]
       ← runtime_state(idle or failed)
       ← turn_completed | turn_cancelled | turn_failed  + transcript
```

`user_turn_received` acknowledges enqueueing, not model startup or persistence.
Clients should submit one turn at a time and use `user_steer` for new input during
execution. The transport does not convert `user_turn` into steering. Steering
receipt is `user_steer_received` or `user_steer_rejected`, identified by both IDs;
only `user_steer_applied` means Core consumed it. Accepted steering can remain
unapplied when the turn ends. Stale cancellation/interaction IDs have no effect.
Do not resubmit after an ambiguous disconnect as though IDs made it idempotent.

Approval requests include `request_id`, `turn_id`, human-readable `command`, and
optional `kind` (`shell`, `file`, `computer`, `mcp`), `server` and `tool_name` (some optional
values may be `null`). Display the request and submit the user's boolean decision.
The same request is in `runtime.approval`; avoid rendering it twice.

One `ask_user` call creates one Job for its group of questions. Bridge queues each
question separately and projects just the current question in `runtime.question`.
`question` is the single current question. `progress.current` is its one-based
position within the group identified by `job_id`; `progress.total` is the original
number of questions in that group:

```json
{"type":"user_question","request_id":"job-1:1","job_id":"job-1","turn_id":"turn-1","question":{"id":"storage","question":"Which store?","options":[{"id":"sqlite","label":"SQLite","recommended":true}],"multiple":false,"allow_free_text":true},"progress":{"current":2,"total":3}}
```

Answer the current question immediately, keyed by its question ID:

```json
{"type":"user_question_response","request_id":"job-1:1","answer":{"question_id":"storage","option_ids":["sqlite"],"text":"Use a local database file"}}
```

`option_ids` and `text` may be provided together and are validated independently.
Option IDs must be unique and listed, with at most one when `multiple` is false.
`text` must be a string and is only allowed when `allow_free_text` is true. Each
answer needs at least one selected option or nonblank text; empty values are
omitted from the normalized result. An invalid answer leaves the current question
outstanding. There is no validation error response.

Send `user_question_cancel` with the current `request_id` to cancel just that
question. Core records that cancellation as an individual outcome and leaves the
remaining questions available. Answering or cancelling advances the shared FIFO;
the next question has a new `request_id`, even when its `job_id` is unchanged.
Clients must reset their draft by request ID and render the supplied progress.
Answering or cancelling a question advances the position without reducing the
total. Different Jobs have independent progress; reconnect snapshots include the
current question and its progress so clients do not count events locally. Both commands
ignore unknown, queued, finished and approval request IDs. Attachment ownership applies to both commands.

Each question's outcome is recorded independently and can be delivered while the
group Job is still running. Delivery is committed with the context message, so
replay and repeated safe points do not duplicate answers. Each answer or
single-question cancellation wakes an idle Runtime immediately, even while other
questions in the Job remain open. Internal Journal rules are documented in
[Core Job and automation mechanisms](../agent_core/README.md#memoryjob-与-automation).

The group Job completes after every question has been answered or cancelled. Its
summary counts `answered`, `cancelled` and `total`. Completion emits no additional
result or delivery marker. `job_control.cancel` still cancels the
entire Job and withdraws all remaining questions. Ending a Turn leaves the Job alive;
shutdown or a runtime rebuild cancels its remaining interactions.

The `ask_user` Tool input and the Job's internal result use a `questions` array;
neither appears on the wire. No runtime compatibility layer is provided.

Workspace file writes (`apply_patch`, `edit_file`, `write_file`) request approval
under `ask_for_approval`; `workspace_access` and `full_access` allow them without
a prompt. File tools stay confined to the current workspace under every preset.
Approval descriptions are bounded summaries; exact limits and preview contents are
defined in the [Core execution rules](../agent_core/README.md#命令执行与权限).
Approval responses record the same summary in history; full arguments remain in the
original Tool Call instead of being duplicated in the user interaction. Tool errors
can include optional structured `details`. An `apply_patch` commit failure reports
`completed`, `failed`, `pending`, and `cause` there; completed operations remain
applied. The same details are retained in Session tool results.

`cancel` addresses exactly the supplied queued/active turn. It can race completion;
a completed terminal outcome remains valid. It has no separate response. On an
ordinary continuing connection each processed turn produces one terminal outcome:
`turn_completed` with last-call `usage`, `turn_cancelled`, or `turn_failed` with a
structured `error`. During shutdown/EOF or process failure a terminal event is not
guaranteed; observe process exit and resume stored history if needed.

## Session jobs and turn boundaries

Background jobs belong to the Session Runtime and can outlive their originating
turn. `turn_completed` does not imply that `runtime.jobs` is empty. `cancel` stops
only the addressed turn and its foreground work. Background jobs are cancelled
through the existing `job_control` Tool or by closing the Session Runtime.
`user_question_cancel` resolves only the current question within its Job.

`job_control` Tool arguments and wait conditions are documented with the
[Core Job mechanisms](../agent_core/README.md#memoryjob-与-automation); the tool never
cancels the job or consumes input or results. These are Tool arguments, not Bridge
commands.

Job completion does not change conversation history from the worker thread.
Results are delivered at the next Agent safe point, including in a later turn,
and delivery is committed with the conversation message. Each newly available
result queues a check on the Session worker. Results already consumed by an
active turn require no further work. If results remain, the worker starts one turn
to consume them together, including arrivals after the last safe point of the
previous turn. A batch containing results from an unattended turn runs unattended.
On open, the Runtime recovers unfinished jobs as `interrupted` and queues the same
check for all undelivered results, including question outcomes. An empty check
never starts a turn. A committed delivery is not repeated, even if the process
exited before the model replied.

For `job_status`, `turn_id` identifies the originating turn even after that turn
has ended. Background approvals and questions carry `job_id` and `session_id`;
their `turn_id` also identifies the originating turn. They survive turn completion
and cancellation of unrelated turns. Cancel their owning job or answer their
`request_id` to release them. A background interaction does not change the current
turn's phase. Keep interactions and jobs synchronized from `runtime_state` rather
than clearing them on terminal turn events.

`idle` means no active turn; jobs can remain active. Idle-only channel release is
rejected while jobs run or a result check is queued. Rebuilding an ExecutionPlane
first cancels and joins its jobs. These teardown cancellations remain available
for delivery at the next safe point or Session reopen. Model and Workspace changes use
this same resource boundary.

## Events, order and transcript checkpoints

Each channel numbers its own events with a positive `event_sequence`, strictly
increasing within that channel's stdout stream. It starts at 1 at the channel's
first event, and channels in one process count independently, so the number is
neither a process-wide order nor a journal offset or Session cursor. Replayed
events keep their original numbers; an opening failure delivered before the channel
has any event can report `0`. Nested Runtime snapshots need not carry a sequence of
their own.

| Event family | Meaning / correlation |
| --- | --- |
| `assistant_delta`, `reasoning_delta` | Streamed `text`, keyed by `turn_id` and `model_call_index`. |
| `assistant_message` | Complete assistant `content`, timestamp and model-call index; replaces that call's displayed deltas. |
| `model_completed` | Per-call `usage`, Session cumulative `cache_usage`, and `response_error` (null for a usable response). |
| `compression_completed` | Session cumulative cache usage after a compression attempt. |
| `context_window` | Current token limits and compression metrics. |
| `tool_batch_started` | Tool declarations for a model call, with IDs/names/arguments. |
| `tool_call`, `tool_result` | Call execution/status keyed by Tool call ID; indices are 1-based. Result has `ok` and nullable structured `error`. |
| `tool_media` | Image or file attachment descriptors (`type`, `path`, `filename`, `mime_type`, `size_bytes`), with `present_to_user` distinguishing explicit delivery from model observations. Only `true` requests external attachment delivery. |
| `plan_updated` | Full plan snapshot and revision. |
| `job_status` | Background job ID, kind, status, opaque details. |
| `hook_completed` | Hook invocation ID, Plugin-qualified hook ID, checkpoint, Session ID, outcome, decision, reason, timing and optional Tool call ID. See [Plugin Hooks](plugin-hooks.md). |
| `mcp_server_status` | Startup/status diagnostics for a named server. |
| `user_steer_*`, interaction requests, terminal events | Lifecycle described above. |

Model deltas precede the complete message for that call; Tool calls can execute
concurrently and their results can interleave. Preserve actual wire order and
correlate IDs, without imposing a fixed order between unrelated event families.
`model_completed` can precede Tool execution; it does not end the turn.
An invalid response carries `response_error` (`empty_response` or
`missing_tool_calls`). Close its open text/reasoning stream before processing
later deltas. A normally stopped response with no usable text or Tool calls is
retried once by the Agent, with a new `model_call_index`; each attempt reports
its own usage. Invalid responses are not appended as assistant messages.
`cache_usage` is a complete Session total; replace it instead of summing repeated
snapshots. Unknown token counts are `null`. `turn_completed.usage` is the last
model call, not the sum of the turn.

`transcript: {items: SessionItem[], event_sequence: N}` is an authoritative
checkpoint replacing the entire conversation through event N. It is attached to
`session_ready`, the first context-window event after accepting turn input (when
one is emitted), and terminal events. Apply the event's non-transcript state, then
replace transcript with the checkpoint; do not append that event's conversation
content again. Apply subsequent conversation events only after N. Session items
contain normalized user/assistant/tool content and Artifact references; they do
not expose the append-only journal format or provider payloads. Tool-result live
events deliberately omit output; read normalized content from checkpoints.

The resident host marks cached events with `replayed: true` and preserves
their original Bridge sequence numbers. A replayed `session_ready` can carry
a newer transcript checkpoint. Use its checkpoint cursor for the transcript
and the authoritative `runtime_state` for live controls.

## Errors and close

`turn_failed` and `fatal` contain `error: {type, message, details}`. Error class
names and detail keys are diagnostic; branch on the event kind. `turn_failed`
ends a turn and permits further valid commands; a startup failure has phase
`failed`, while an execution failure can leave phase `idle`. A channel `fatal` makes that channel unusable and closes its Runtime, while other
channels continue. A top-level `fatal` closes the client connection. A standalone
Bridge exits with code 1. This error may occur before any session opens or before
a protocol major is available. Malformed JSON/envelopes, unknown
command kinds and out-of-order Session commands produce fatal `ProtocolError`;
invalid command arguments can produce other fatal error types. Interaction
responses, steer and cancel require an opened Session; sending them before opening
has no error-response guarantee. Only the documented commands are supported.

`session_open_failed` is the recoverable opening failure described
above. SDK process errors (missing executable, broken pipe), framing errors,
stderr and abnormal exit are transport diagnostics, not synthetic Agent events.
An abrupt exit may occur without `fatal`; do not assume terminal events will arrive.

To close, send `shutdown`, close stdin and continue draining stdout/stderr until
process close. EOF requests shutdown on the same connection. There is no
`shutdown_complete` event. The SDK allows 2 seconds of cooperative cleanup before
terminating the process group/tree; `await client.shutdown()` resolves on drained
process close. Any events still emitted during cleanup are delivered normally.
Forced termination cannot guarantee completed persistence.

## Minimal client sequence

```text
spawn nosis-bridge (pipes)
receive bridge_ready; check protocol_version == 13
send channel_command(chat-1, open_session)
receive channel_event(chat-1, session_ready); check protocol_version == 13; apply checkpoint
receive channel_event(chat-1, runtime_state); apply snapshot
send channel_command(chat-1, user_turn) with a fresh turn_id
receive/render events; answer interactions by request_id
receive terminal event; apply checkpoint
send close_channel(chat-1); receive channel_closed(chat-1)
send shutdown; close stdin; drain output; await process close
```

See the [TypeScript client](../interfaces/client/README.md) and
[implementation review](bridge-api-design.md).
