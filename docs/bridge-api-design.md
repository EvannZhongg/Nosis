# Bridge public API: surfaces and decisions

Which Bridge messages third-party clients may depend on, who owns each of them,
and the rules that keep the public surface stable. Transport details, command
semantics and event ordering are documented in the
[protocol reference](bridge-protocol.md).

## Call chain

Shared host architecture and process ownership are described in
[`interfaces/README.md`](../interfaces/README.md). `BridgeServer` allocates one
worker per Session; user input, automations and asynchronous results share its
Runtime queue, and the Bridge projects Runtime callbacks onto attached channels. A
standalone TUI can own the Bridge when the resident host is absent.

| Surface | Current owner | Lifecycle / decision |
| --- | --- | --- |
| `bridge_ready`, `channel_command`, `channel_event`, `channel_closed`, `close_channel`, `shutdown` | BridgeServer | Process envelopes. Public; see [process transport](bridge-protocol.md#process-transport). |
| `open_session`, `session_ready`, `session_open_failed` | Channel Bridge + SessionRuntimeController | Lightweight control plane; recoverable opening failures. Public. |
| `session_snapshot` | Channel Bridge | Re-publishes the ready/snapshot pair without rebinding the Session or rebuilding the Agent. Public. |
| `runtime_state`, embedded `runtime` | Channel Bridge projection of Runtime callbacks | Authoritative state; the initial standalone snapshot is the synchronization barrier. Public. |
| `user_turn`, `user_turn_received`, `automation_turn_started`, `job_result_turn_started`, model/tool/context/plan/job events, terminal events | Channel Bridge + TurnRunner/Core | One Session queue serializes turns; Session jobs survive turn boundaries. Public. |
| `session_channel` | Managed Bridge and Session Host | Registers a Session opened by Automation. Internal. |
| `idle_only`, `channel_busy` | BridgeServer and resident Session Host | Idle-only release gating. Public. |
| `user_steer`, `cancel`, interaction responses, `permission_set` | Channel Bridge routing → existing Runtime controls | Routed while a turn runs; IDs are unique only within their channel. Public. |
| `model_set`, `workspace_set`, session listing/history | Channel serve loop → Runtime | Serialized with turns. Public. |
| `settings_*` | Channel Bridge → Runtime SettingsStore | First-party configuration editor schema. Internal; not a stable configuration API. |
| event sequence and transcript checkpoint | Channel Bridge EventStream | Per-channel sequence and authoritative transcript replacement. Public. |
| `resume_after` | Channel Bridge EventStream → GUI ActiveSession | Host delivery cursor; not a stdio reconnect API. Internal metadata. |
| `attach_only`, `after_event`, `attachment_id`, `takeover` | GUI WebSocket route + ActiveSessionRegistry/ActiveSession | Host attachment ownership and cached event replay. Removed before forwarding `open_session` to the channel. Internal. |
| `attachment_replaced`, `replayed` | GUI host | Browser ownership notification / replay annotation. Never emitted by the Bridge process. Internal. |

The transport thread routes interactive commands immediately while turn work
queues behind the Session serve loop, so one channel waiting on HTTP, MCP startup
or user input does not block another. The protocol reference defines observable
ordering, fatal scope and shutdown rules.

## Version history

- Major 13 replaces `scheduled_turn_started` with `automation_turn_started`.
  The same envelope covers time, MCP events and probe conditions. Clients
  must preserve `origin: "automation"` in transcript checkpoints. There is no
  client command for submitting automation turns.
- Major 12 selects a model by `model_ref` (`provider/profile`) in `open_session`,
  `model_set`, ready events and runtime snapshots. `model_changed` and
  `runtime_refreshed` carry both the reference and the configured `model`.
  The reference identifies the Session choice even when several profiles use the
  same service model. The Runtime resolves connection details and rebuilds the
  execution plane on profile changes. Clients must update to this major.
- Major 11 changed the effect of opening a Session. After the ready/snapshot pair,
  pending Job results can trigger a model call without new user input. Core records
  results in the Journal and acknowledges each delivery in the same event as the
  conversation message. Runtime rebuilds pending work from those records on open.
  Live notifications and recovery share one queued check, which rechecks the
  binding and pending results before allocating a turn ID. Clients observe
  `job_result_turn_started` and use the usual turn controls and checkpoints.
- Major 9 replaced the single-item `questions` / `answers` protocol arrays with
  `question` / `answer` objects and requires Job-scoped `progress`. The `ask_user`
  Tool input and the Job's internal result still use a real `questions` array;
  neither appears on the wire. No runtime compatibility layer is provided.
- Major 8 introduced individual outcomes within the same Job.
- Major 6 made background jobs belong to the Session Runtime and outlive their
  originating turn, so `turn_completed` no longer implies an empty `runtime.jobs`.
  `cancel` stops only the addressed turn and its foreground work;
  `user_question_cancel` resolves only the current question within its Job.

## Contract decisions

1. Publish a stdio protocol major, advertised on `bridge_ready` and on every
   `session_ready`. Additive fields/events can be ignored; breaking public changes
   increment the major. There is no negotiation or compatibility implementation;
   see [stability rules](bridge-protocol.md#stability-and-scope).
2. `@nosis/protocol` exports the stable message/data surface and decoder;
   `@nosis/protocol/internal` holds first-party settings and GUI extensions.
   Extra on-wire metadata is allowed but does not acquire public stability.
3. `@nosis/client` owns framing, ordered delivery, diagnostics, process failures,
   channel-addressed commands and bounded shutdown. Its non-goals are documented in
   [`interfaces/client/README.md`](../interfaces/client/README.md).
4. Install `nosis-bridge` pointing at the existing entry function; owner selection,
   default initialization, provider warmup and execution locking follow
   [`interfaces/README.md`](../interfaces/README.md) and the
   [process transport](bridge-protocol.md#process-transport).
5. Publish ESM JavaScript and declarations for both TS packages so an external
   Node client does not need a TS loader or repository paths.
6. Process-wide resources stay in `agent_runtime.RuntimeServices`; a channel owns
   only its Runtime, journal writer, event sequence and interaction waiters. See
   [`agent_runtime/README.md`](../agent_runtime/README.md#runtime-入口).

## Boundaries

- The resident host's Session registry arbitrates control attachment across GUI,
  IM and local TUI; the local transport is described in
  [`interfaces/README.md`](../interfaces/README.md).
- `BridgeRequest` / `BridgeEvent` are the process envelope; `Incoming` /
  `Outgoing` are the nested channel payloads. Both are defined in
  [`@nosis/protocol`](../interfaces/protocol/src/protocol.ts).
