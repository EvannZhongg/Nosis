"""Frontend-owned sessions and their Bridge attachment lifecycle."""

import asyncio
from collections import deque
from pathlib import Path
from typing import Awaitable, Callable

from agent_core import Workspace
from interfaces.bridge.protocol import attachment_replaced_message, inactive_runtime_state
from interfaces.bridge.event_stream import runtime_is_active

from interfaces.bridge_process import BridgeChannel, BridgeProcess


EVENT_REPLAY_LIMIT = 512
Event = dict[str, object]
SendEvent = Callable[[Event], Awaitable[None]]
FAILED_EVENTS = {"session_open_failed", "fatal"}


class SessionRunningError(RuntimeError):
    """Raised when an operation requires an idle active session."""


class ActiveSession:
    """One runtime channel whose lifetime is independent of a WebSocket."""

    def __init__(
        self,
        session_id: str,
        model_ref: str | None,
        workspace: str,
        bridge: BridgeChannel,
        *,
        on_list_change: Callable[[], None] | None = None,
    ) -> None:
        self.session_id = session_id
        self.bridge = bridge
        self._on_list_change = on_list_change
        self.state = inactive_runtime_state(model_ref=model_ref, workspace=workspace)
        self.ready: dict[str, object] | None = None
        self.transcript = {"items": [], "event_sequence": 0}
        self._pending_turn: str | None = None
        self._pending_refresh = False
        self._snapshot_ready = asyncio.Event()
        self._resume_after = 0
        self.done = False
        self._closed = False
        self._failure_pending = False
        self._attachment_id: str | None = None
        self._subscriber: asyncio.Queue[dict[str, object] | None] | None = None
        self._subscriber_detached: asyncio.Event | None = None
        self._events: deque[dict[str, object]] = deque(maxlen=EVENT_REPLAY_LIMIT)
        self._event_sequence = 0
        self._lock = asyncio.Lock()
        self._reader = asyncio.create_task(self._read_bridge())

    async def attach(
        self,
        after_event: int,
        attachment_id: str,
        *,
        takeover: bool,
    ) -> tuple[
        asyncio.Queue[dict[str, object] | None],
        list[dict[str, object]],
        dict[str, object],
    ] | None:
        claimed = False
        while True:
            await self._snapshot_ready.wait()
            async with self._lock:
                replacing = (
                    self._attachment_id is not None
                    and self._attachment_id != attachment_id
                )
                if replacing and (
                    claimed or (not takeover and self._subscriber is not None)
                ):
                    return None
                self._attachment_id = attachment_id
                claimed = True
                if self._subscriber is None:
                    queue: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
                    self._subscriber = queue
                    self._subscriber_detached = asyncio.Event()
                    events = [
                        event
                        for event in self._events
                        if event["event_sequence"] > after_event
                    ]
                    state = {**self.state, "event_sequence": self._resume_after}
                    if self.done:
                        queue.put_nowait(None)
                    return queue, events, state
                previous = self._subscriber
                detached = self._subscriber_detached
                if replacing:
                    previous.put_nowait(
                        attachment_replaced_message(
                            phase=self.state["phase"]
                        )
                    )
                previous.put_nowait(None)
            if detached is not None:
                await detached.wait()

    async def detach(
        self,
        queue: asyncio.Queue[dict[str, object] | None],
        attachment_id: str,
    ) -> None:
        async with self._lock:
            if self._subscriber is queue:
                self._subscriber = None
                if self._subscriber_detached is not None:
                    self._subscriber_detached.set()
                    self._subscriber_detached = None

    async def snapshot(self) -> tuple[list[dict[str, object]], dict[str, object]]:
        async with self._lock:
            return list(self._events), {**self.state, "event_sequence": self._resume_after}

    def send(self, message: dict[str, object]) -> None:
        if message.get("type") == "user_turn":
            self._pending_turn = str(message["turn_id"])
            self._snapshot_ready.clear()
        elif message.get("type") == "runtime_refresh":
            self._pending_refresh = True
            self._snapshot_ready.clear()
        self.bridge.send(message)

    def owns_attachment(self, attachment_id: str) -> bool:
        return self._attachment_id == attachment_id

    @property
    def attachable(self) -> bool:
        return not self.done or self._failure_pending

    @property
    def running(self) -> bool:
        return not self.done and (
            self._pending_turn is not None or self._pending_refresh
            or runtime_is_active(self.state["phase"])
        )

    @property
    def busy(self) -> bool:
        return self.running or (not self.done and bool(self.state["jobs"]))

    @property
    def turn_id(self) -> str | None:
        return self._pending_turn or self.state.get("turn_id")

    @property
    def failure_pending(self) -> bool:
        return self._failure_pending

    @property
    def event_sequence(self) -> int:
        return self._event_sequence

    def mark_failure_delivered(self) -> None:
        self._failure_pending = False

    async def close(self, *, idle_only: bool = False) -> bool:
        if not self._closed:
            if idle_only:
                if not await self.bridge.close(idle_only=True):
                    return False
            else:
                await self.bridge.close()
            self._closed = True
            self.done = True
        if not self._reader.done() and self._reader is not asyncio.current_task():
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        async with self._lock:
            if self._subscriber is not None:
                self._subscriber.put_nowait(None)
        return True

    async def _read_bridge(self) -> None:
        try:
            while True:
                message = await self.bridge.read()
                if message is None:
                    break
                async with self._lock:
                    self._event_sequence = message["event_sequence"]
                    self._resume_after = message["resume_after"]
                    state = (
                        message if message["type"] == "runtime_state"
                        else message.get("runtime")
                    )
                    if message["type"] == "fatal" and state is None:
                        state = {**self.state, "phase": "failed", "turn_id": None,
                                 "approval": None, "question": None, "jobs": []}
                        message = {**message, "runtime": state}
                    if state is not None:
                        self.state = {
                            key: value for key, value in state.items()
                            if key not in {"event_sequence", "resume_after", "transcript"}
                        }
                        if self._pending_turn is None or self.state["turn_id"] == self._pending_turn:
                            self._pending_turn = None
                            self._snapshot_ready.set()
                    if message["type"] == "session_ready":
                        self.ready = message
                    if message["type"] in {"model_changed", "runtime_refreshed"} and self.ready is not None:
                        self.ready = {**self.ready, "model": message["model"]}
                    if "transcript" in message:
                        self.transcript = message["transcript"]
                    # The first context checkpoint follows journal persistence.
                    # A channel opening or automation_turn_started can precede it.
                    if self._on_list_change is not None and (
                        message["type"] in {
                            "session_title_updated", "workspace_changed",
                            "turn_completed", "turn_cancelled", "turn_failed", "fatal",
                        }
                        or (message["type"] == "context_window" and "transcript" in message)
                    ):
                        self._on_list_change()
                    if message["type"] in {"turn_completed", "turn_cancelled", "turn_failed", "fatal", "session_open_failed"}:
                        if (
                            self._pending_turn is None
                            or message.get("turn_id") == self._pending_turn
                            or message["type"] in {"fatal", "session_open_failed"}
                        ):
                            self._pending_turn = None
                            self._snapshot_ready.set()
                    if message["type"] in {"runtime_refreshed", "runtime_refresh_failed", "fatal", "session_open_failed"}:
                        self._pending_refresh = False
                    if message["type"] in {"fatal", "session_open_failed"}:
                        self._failure_pending = True
                    self._events.append(message)
                    if self._subscriber is not None:
                        self._subscriber.put_nowait(message)
                if message.get("type") in {"fatal", "session_open_failed"}:
                    break
        finally:
            unexpected_exit = not self._closed
            if self.running and self._on_list_change is not None:
                self._on_list_change()
            self.done = True
            self._snapshot_ready.set()
            if unexpected_exit:
                self._closed = True
                await self.bridge.close()
            async with self._lock:
                if self._subscriber is not None:
                    self._subscriber.put_nowait(None)


class ActiveSessionRegistry:
    """Own active bridge sessions and their cross-request invariants."""

    def __init__(
        self,
        workspace: Workspace,
        config_directory: Path,
    ) -> None:
        self._sessions: dict[str, ActiveSession] = {}
        self._lock = asyncio.Lock()
        self._workspace = workspace
        self._config_directory = config_directory
        self._bridge: BridgeProcess | None = None
        self._closing: dict[str, asyncio.Task[bool]] = {}
        self.session_list_changed = asyncio.Event()

    def notify_session_list_changed(self) -> None:
        # Each reader captures the current event before reading the index.
        # A change during that read wakes all readers without queuing updates.
        self.session_list_changed.set()
        self.session_list_changed = asyncio.Event()

    async def start(self) -> None:
        if self._bridge is not None and not self._bridge.available:
            await self._bridge.close()
            self._bridge = None
        if self._bridge is None:
            self._bridge = await BridgeProcess.spawn(
                self._workspace, self._config_directory, on_session=self._adopt_session,
            )

    def _adopt_session(self, channel: BridgeChannel) -> None:
        session_id = channel.channel_id
        self._sessions[session_id] = ActiveSession(
            session_id, None, str(self._workspace.path), channel,
            on_list_change=self.notify_session_list_changed,
        )

    async def open_or_attach(
        self,
        session_id: str,
        opening_message: dict[str, object],
        workspace: Path,
        *,
        attach_only: bool,
    ) -> tuple[ActiveSession | None, bool]:
        while True:
            async with self._lock:
                closing = self._closing.get(session_id)
                if closing is None:
                    current = self._sessions.get(session_id)
                    if current is not None and current.done and current.failure_pending:
                        return current, False
                    model_ref = opening_message.get("model_ref")
                    selected_model = model_ref if isinstance(model_ref, str) else None
                    if current is not None and not current.done:
                        # Opening a view attaches to its existing Runtime. Explicit
                        # model_ref/workspace messages change that Runtime's settings.
                        return current, False
                    if current is not None:
                        self._sessions.pop(session_id, None)
                    if attach_only:
                        return None, False
                    # Attaching does not require the Runtime's directory to still exist.
                    selected_workspace = str(Workspace(workspace).path)
                    await self.start()
                    assert self._bridge is not None
                    bridge = self._bridge.open_channel(session_id)
                    runtime = ActiveSession(
                        session_id,
                        selected_model,
                        selected_workspace,
                        bridge,
                        on_list_change=self.notify_session_list_changed,
                    )
                    self._sessions[session_id] = runtime
                    bridge.send({**opening_message, "workspace": selected_workspace})
                    return runtime, True
            await asyncio.shield(closing)

    async def subscribe(
        self,
        runtime: ActiveSession,
        attachment_id: str,
        *,
        created: bool,
        after_event: int = 0,
        takeover: bool = False,
    ) -> "SessionAttachment | None":
        attached = await runtime.attach(0 if created else after_event, attachment_id, takeover=takeover)
        if attached is None:
            return None
        queue, events, state = attached
        return SessionAttachment(self, runtime, attachment_id, queue, events, state, created)


    async def get(self, session_id: str) -> ActiveSession | None:
        async with self._lock:
            return self._sessions.get(session_id)

    async def list_attachable(self) -> list[ActiveSession]:
        async with self._lock:
            return [
                runtime
                for runtime in self._sessions.values()
                if runtime.attachable
            ]

    async def release_idle(
        self,
        session_id: str,
        *,
        model_ref: str | None = None,
        attachment_id: str | None = None,
    ) -> bool:
        async with self._lock:
            runtime = self._sessions.get(session_id)
            if runtime is None:
                return False
            if model_ref is not None and runtime.state["model_ref"] != model_ref:
                return False
            if (
                attachment_id is not None
                and not runtime.owns_attachment(attachment_id)
            ):
                return False
            if runtime.busy:
                raise SessionRunningError("session is running")
            closing = self._closing.get(session_id)
            if closing is None:
                closing = asyncio.create_task(self._release(runtime))
                self._closing[session_id] = closing
        if not await asyncio.shield(closing):
            raise SessionRunningError("session is running")
        return True

    async def _release(self, runtime: ActiveSession) -> bool:
        released = False
        try:
            released = await runtime.close(idle_only=True)
            return released
        finally:
            async with self._lock:
                if released and self._sessions.get(runtime.session_id) is runtime:
                    self._sessions.pop(runtime.session_id)
                self._closing.pop(runtime.session_id, None)

    async def remove_if_finished(self, runtime: ActiveSession) -> None:
        if runtime.attachable:
            return
        async with self._lock:
            if self._sessions.get(runtime.session_id) is runtime:
                self._sessions.pop(runtime.session_id, None)

    async def close_all(self) -> None:
        async with self._lock:
            sessions = tuple(self._sessions.values())
            self._sessions.clear()
            closing = tuple(self._closing.values())
        if self._bridge is not None:
            await self._bridge.close()
            self._bridge = None
        await asyncio.gather(*(runtime.close() for runtime in sessions), *closing)


class SessionAttachment:
    """Deliver one Session's cached checkpoint and live events to its controller."""

    def __init__(
        self, registry: ActiveSessionRegistry, runtime: ActiveSession, attachment_id: str,
        queue: asyncio.Queue[Event | None], events: list[Event], state: Event, created: bool,
    ) -> None:
        self._registry = registry
        self.runtime = runtime
        self.attachment_id = attachment_id
        self._queue = queue
        self._events = events
        self.state = state
        self._created = created
        self._cursor = runtime.event_sequence
        self._delivery = asyncio.Lock()

    @property
    def failure(self) -> Event | None:
        return next((event for event in reversed(self._events) if event["type"] in FAILED_EVENTS), None)

    def acknowledge(self, event: Event) -> None:
        if event["type"] in FAILED_EVENTS:
            self.runtime.mark_failure_delivered()

    def send(self, command: Event) -> None:
        if self.runtime.owns_attachment(self.attachment_id):
            self.runtime.send(command)

    async def close(self) -> None:
        await self.runtime.detach(self._queue, self.attachment_id)
        await self._registry.remove_if_finished(self.runtime)

    async def _deliver(self, event: Event, send: SendEvent, *, replayed: bool = False) -> None:
        await send({**event, "replayed": True} if replayed else event)
        self.acknowledge(event)

    async def replay(self, send: SendEvent, *, checkpoint: bool = False) -> bool:
        failure = self.failure
        if failure is not None and failure["type"] == "session_open_failed":
            await self._deliver(failure, send, replayed=not self._created)
            return False
        if checkpoint:
            await self._checkpoint(send, self._events, self.state, replayed=not self._created)
        else:
            replayed = not self._created
            fatal = failure is not None and failure["type"] == "fatal"
            if replayed and fatal:
                await send(self.state)
            for event in self._events:
                await self._deliver(event, send, replayed=replayed)
            if replayed and not fatal:
                await send(self.state)
        return True

    async def snapshot(self, send: SendEvent) -> None:
        async with self._delivery:
            events, state = await self.runtime.snapshot()
            self._cursor = self.runtime.event_sequence
            await self._checkpoint(send, events, state, replayed=True)

    async def _checkpoint(
        self, send: SendEvent, events: list[Event], state: Event, *, replayed: bool,
    ) -> None:
        ready = self.runtime.ready
        transcript = self.runtime.transcript
        if ready is not None:
            await self._deliver({
                **ready, "resumed": replayed or ready["resumed"],
                "model_ref": state["model_ref"], "workspace": state["workspace"],
                "permission_preset": state["permission_preset"],
                "message_count": len(transcript["items"]), "transcript": transcript,
            }, send, replayed=replayed)
        for event in events:
            if event["event_sequence"] > transcript["event_sequence"] and event["type"] != "runtime_state":
                await self._deliver(event, send, replayed=replayed)
        if ready is not None:
            await send(state)

    async def relay(self, send: SendEvent) -> None:
        while (event := await self._queue.get()) is not None:
            async with self._delivery:
                sequence = event.get("event_sequence")
                if sequence is None or sequence > self._cursor:
                    await self._deliver(event, send)
