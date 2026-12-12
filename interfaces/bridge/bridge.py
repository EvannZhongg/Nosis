"""One session channel's protocol adapter for the shared application runtime."""

from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from itertools import count
from pathlib import Path
from queue import Queue
from threading import RLock
from typing import Callable, TYPE_CHECKING

from agent_core import AgentCancelled as Cancelled, AgentEvent, PermissionPreset, ToolExecutionContext, SessionInUseError, message_to_dict, runtime_error_info
from agent_core.user_questions import validate_answer
from agent_core.usage import cache_usage_to_dict, usage_to_dict
from agent_core.tools.base import JSONValue
if TYPE_CHECKING:
    from agent_core.mcp.manager import McpServerStatus
from agent_runtime.host import RuntimeHost
from agent_runtime.callbacks import RuntimeCallbacks
from agent_runtime.attachments import parse_attachments
from agent_runtime.config import load_model_options
from agent_runtime.services import RuntimeServices
from agent_runtime.turn_runner import TurnResult
from .protocol import (
    ProtocolError,
    SessionAlreadyOpenError,
    event_to_message,
    context_window_to_dict,
    runtime_state_message,
    runtime_failure_to_dict,
    plan_updated_message,
    session_ready_message,
    session_open_failed_message,
    session_items_message,
    sessions_listed_message,
    workspaces_listed_message,
    session_title_updated_message,
    settings_snapshot_message,
    settings_update_failed_message,
    scheduled_turn_started_message,
    user_turn_received_message,
)
from .event_stream import EventStream


@dataclass
class _Interaction:
    message: dict[str, object]
    context: ToolExecutionContext
    on_answer: Callable[[dict[str, JSONValue]], None]
    on_cancel: Callable[[], None] | None = None
    on_skip: Callable[[], None] | None = None
    unsubscribe: Callable[[], None] | None = None


class Bridge:
    def __init__(self, *, services: RuntimeServices,
                 send: Callable[[dict[str, object]], None] | None = None,
                 session_id: str | None = None) -> None:
        self._send = send
        self._bound_session_id = session_id
        self._event_lock = RLock()
        self._interactions: dict[str, _Interaction] = {}
        self._input_closed = False
        self._shutdown_requested = False
        self._session_opened = False
        self._interaction_ids = count(1)
        self._approval: dict[str, object] | None = None
        self._question: dict[str, object] | None = None
        self._stream = EventStream()
        self._phase = "inactive"
        self._runtime_warnings: tuple[str, ...] = ()
        self._jobs: dict[str, dict[str, object]] = {}
        self._checkpoint_turn: str | None = None
        self.host = RuntimeHost(
            services.config_directory,
            services=services,
            callbacks=RuntimeCallbacks(
                on_event=self._emit_agent_event,
                on_phase=lambda phase, warnings: self._emit_runtime_state(phase, runtime_warnings=warnings),
                on_plan=lambda snapshot: self.emit(**plan_updated_message(snapshot)),
                on_session_title=lambda session_id, title, source: self.emit(
                    **session_title_updated_message(session_id, title, source),
                ),
                on_mcp_status=self._emit_mcp_status,
                on_session_opened=self._on_session_opened,
                on_session_open_failed=lambda session_id, error: self.emit(
                    **session_open_failed_message(session_id, error)
                ),
                on_turn_start=self._on_turn_start,
                on_turn_finish=self._on_turn_finish,
                request_permission=self.request_permission,
                ask_user=self.request_user_choice,
            ),
        )

    def attach(self, send: Callable[[dict[str, object]], None]) -> bool:
        with self._event_lock:
            if self._send is not None:
                return False
            self._send = send
            if self._session_opened:
                self._emit_session_snapshot(resumed=True)
            return True

    @property
    def attached(self) -> bool:
        return self._send is not None

    def emit(self, type: str, **fields: object) -> None:
        with self._event_lock:
            message = {"type": type, **fields}
            if type == "job_status":
                job_id = str(fields["job_id"])
                if fields["status"] in {"submitted", "running"}:
                    self._jobs[job_id] = {
                        key: fields[key] for key in ("job_id", "kind", "status", "details")
                    }
                else:
                    self._jobs.pop(job_id, None)
            if type == "fatal":
                self._phase = "failed"
                self._approval = self._question = None
                self._jobs.clear()
            state = None
            if type == "runtime_state":
                state = message
            elif type == "session_open_failed" and self.host.sessions.session is not None:
                state = self._runtime_snapshot()
            elif type in {
                "permission_changed", "provider_changed", "workspace_changed",
                "plan_updated", "context_window", "model_completed", "compression_completed", "job_status", "fatal",
                "turn_completed", "turn_cancelled", "turn_failed",
                "runtime_refreshed", "runtime_refresh_failed",
            }:
                state = self._runtime_snapshot()
            items = None
            if type == "session_ready" or type in {
                "turn_completed", "turn_cancelled", "turn_failed",
            } or (type == "context_window" and self._checkpoint_turn == fields.get("turn_id")):
                session = self.host.sessions.session
                if session is not None:
                    items = [message_to_dict(item, include_provider_data=False) for item in session.items]
                self._checkpoint_turn = None
            published = self._stream.publish(
                message, state=state, items=items,
            )
            if self._send is not None:
                self._send(published)

    def submit(self, message: dict[str, object], *, allow_existing_open: bool = False) -> None:
        """Route one decoded command without blocking the process transport."""
        message_type = message["type"]
        if message_type == "open_session":
            if self._bound_session_id is not None and self._session_opened and not allow_existing_open:
                self.emit(**session_open_failed_message(message.get("session_id"), SessionAlreadyOpenError()))
            else:
                self.host.submit(partial(self._handle_command, message, allow_existing_open=allow_existing_open))
            return
        if message_type in {"approval_response", "user_question_response"}:
            self._answer_interaction(message)
            return
        if message_type == "user_question_cancel":
            self._cancel_question(message)
            return
        if message_type == "permission_set":
            if self._session_opened:
                self._set_permission_preset(message)
            else:
                self.host.submit(partial(self._handle_command, message))
            return
        if message_type == "user_steer":
            self._route_steer(message)
            return
        if message_type == "cancel":
            self._route_cancel(message)
            return
        if message_type == "user_turn":
            turn_id = message.get("turn_id")
            if isinstance(turn_id, str):
                self.host.turns.enqueue(turn_id)
                self.emit(**user_turn_received_message(turn_id))
        self.host.submit(partial(self._handle_command, message))

    def stop(self) -> None:
        self._route_shutdown()


    def _route_steer(self, message: dict[str, object]) -> None:
        steer_id = message.get("steer_id")
        turn_id = message.get("turn_id")
        text = message.get("text")
        if not isinstance(steer_id, str) or not steer_id:
            return
        accepted = (
            isinstance(turn_id, str) and isinstance(text, str) and bool(text.strip())
            and self.host.turns.steer(turn_id, steer_id, text.strip())
        )
        self.emit(
            "user_steer_received" if accepted else "user_steer_rejected",
            turn_id=turn_id,
            steer_id=steer_id,
            text=text if isinstance(text, str) else "",
        )


    def _route_cancel(self, message: dict[str, object]) -> None:
        turn_id = message.get("turn_id")
        if isinstance(turn_id, str):
            self.host.turns.cancel(turn_id)

    def _cancel_question(self, message: dict[str, object]) -> None:
        request_id = message.get("request_id")
        if not isinstance(request_id, str):
            return
        with self._event_lock:
            interaction = self._interactions.get(request_id)
            if interaction is None or interaction.message["type"] != "user_question":
                return
            self._remove_interaction(request_id)
        if interaction.on_skip is not None:
            interaction.on_skip()

    def _route_shutdown(self) -> None:
        with self._event_lock:
            self._input_closed = True
            self._shutdown_requested = True
            request_ids = tuple(self._interactions)
        self.host.stop()
        for request_id in request_ids:
            self._cancel_interaction(request_id)


    @contextmanager
    def _interaction(self, context: ToolExecutionContext, message: dict[str, object]):
        waiter: Queue[dict[str, object] | BaseException] = Queue()
        interaction = self._enqueue_interaction(
            context, message, on_answer=waiter.put,
            on_cancel=lambda: waiter.put(Cancelled()),
        )
        try:
            yield interaction.message, waiter
        finally:
            self._cancel_interaction(str(interaction.message["request_id"]))

    def _enqueue_interaction(
        self,
        context: ToolExecutionContext,
        message: dict[str, object],
        on_answer: Callable[[dict[str, JSONValue]], None],
        *,
        on_cancel: Callable[[], None] | None = None,
        on_skip: Callable[[], None] | None = None,
    ) -> _Interaction:
        cancellation = context.cancellation
        with self._event_lock:
            if self._input_closed or (cancellation is not None and cancellation.cancelled):
                raise Cancelled()
            turn_id = context.origin_turn_id or context.session.current_turn_id
            request_id = f"{context.job_id or turn_id}:{next(self._interaction_ids)}"
            interaction = _Interaction(
                {
                    **message,
                    "request_id": request_id,
                    "turn_id": turn_id,
                    "job_id": context.job_id,
                    "session_id": context.parent_session_id
                    or context.session.session_id,
                },
                context,
                on_answer,
                on_cancel,
                on_skip,
            )
            self._interactions[request_id] = interaction
            if cancellation is not None:
                interaction.unsubscribe = cancellation.subscribe(lambda: self._cancel_interaction(request_id))
            if request_id in self._interactions and len(self._interactions) == 1:
                self._show_interaction(interaction)
        return interaction

    def _show_interaction(self, interaction: _Interaction) -> None:
        approval = interaction.message["type"] == "approval_request"
        self._approval = interaction.message if approval else None
        self._question = None if approval else interaction.message
        self._interaction_phase(interaction.context, "waiting_approval" if approval else "waiting_user")
        self.emit(**interaction.message)

    def _remove_interaction(self, request_id: str) -> _Interaction | None:
        active = next(iter(self._interactions), None) == request_id
        interaction = self._interactions.pop(request_id, None)
        if interaction is None:
            return None
        if interaction.unsubscribe is not None:
            interaction.unsubscribe()
        if active:
            self._approval = self._question = None
            self._interaction_phase(interaction.context)
            if self._interactions and not self._input_closed:
                self._show_interaction(next(iter(self._interactions.values())))
        return interaction

    def _cancel_interaction(self, request_id: str) -> None:
        with self._event_lock:
            interaction = self._remove_interaction(request_id)
            if interaction is not None and interaction.on_cancel is not None:
                interaction.on_cancel()

    def _answer_interaction(self, message: dict[str, object]) -> None:
        with self._event_lock:
            request_id = message.get("request_id")
            if not isinstance(request_id, str) or request_id != next(iter(self._interactions), None):
                return
            interaction = self._interactions[request_id]
            request = interaction.message
            if request["type"] == "approval_request":
                if message["type"] != "approval_response" or not isinstance(message.get("approved"), bool):
                    return
                answer = {"approved": message["approved"]}
            else:
                if message["type"] != "user_question_response":
                    return
                try:
                    answer = validate_answer(request["question"], message.get("answer"))
                except ValueError:
                    return
            self._remove_interaction(request_id)
        # Job completion acquires the JobManager lock, whose updates publish
        # through this adapter. Never call it while holding the event lock.
        interaction.on_answer(answer)

    @staticmethod
    def _wait_for_interaction(waiter: Queue[dict[str, object] | BaseException]) -> dict[str, object]:
        response = waiter.get()
        if isinstance(response, BaseException):
            raise response
        return response

    def _interaction_phase(self, context: ToolExecutionContext, waiting: str | None = None) -> None:
        if self.host.sessions.session is not None:
            if context.job_id is not None:
                phase = self._phase
            else:
                phase = waiting or ("running" if self.host.turns.turn_id is not None else "idle")
            self._emit_runtime_state(phase)

    def request_permission(
        self,
        command: str,
        *,
        context: ToolExecutionContext,
        kind: str = "shell",
        server: str | None = None,
        tool_name: str | None = None,
    ) -> bool:
        with self._interaction(context, {
            "type": "approval_request", "command": command, "kind": kind,
            "server": server, "tool_name": tool_name,
        }) as (_, waiter):
            return bool(self._wait_for_interaction(waiter)["approved"])

    def request_user_choice(
        self,
        questions: list[dict[str, JSONValue]],
        *,
        context: ToolExecutionContext,
        on_answer: Callable[[dict[str, JSONValue]], None],
        on_cancel: Callable[[str], None],
    ) -> None:
        for current, question in enumerate(questions, start=1):
            self._enqueue_interaction(
                context,
                {
                    "type": "user_question",
                    "question": question,
                    "progress": {"current": current, "total": len(questions)},
                },
                on_answer,
                on_skip=lambda question_id=question["id"]: on_cancel(question_id),
            )

    def _emit_runtime_state(
        self,
        phase: str,
        *,
        runtime_warnings: tuple[str, ...] = (),
    ) -> None:
        with self._event_lock:
            self._phase = phase
            self._runtime_warnings = runtime_warnings
            self.emit(**self._runtime_snapshot())

    def _runtime_snapshot(self) -> dict[str, object]:
        plane = self.host.planes.current
        session = self.host.sessions.session
        session_fields = {
            "permission_preset": session.permission_preset.value,
            "cache_usage": cache_usage_to_dict(session.cache_usage),
        } if session is not None else {}
        return runtime_state_message(
            phase=self._phase,
            turn_id=self.host.turns.turn_id,
            approval=self._approval,
            question=self._question,
            provider=self.host.sessions.provider_name,
            context_window=(
                context_window_to_dict(plane.context_window)
                if plane is not None and plane.context_window is not None
                else None
            ),
            jobs=list(self._jobs.values()),
            runtime_warnings=self._runtime_warnings,
            plan=self.host.sessions.plan.snapshot if self.host.sessions.plan is not None else None,
            workspace=str(self.host.sessions.workspace.path) if self.host.sessions.workspace is not None else None,
            **session_fields,
        )


    def _emit_agent_event(self, event: AgentEvent, turn_id: str) -> None:
        self.emit(**event_to_message(event, turn_id))


    def _emit_sessions(self) -> None:
        """Answer ``list_sessions`` with this Workspace's stored Sessions."""
        if self.host.sessions.store is None or self.host.sessions.workspace is None:
            raise RuntimeError("received 'list_sessions' before 'open_session'")
        self.emit(
            **sessions_listed_message(
                self.host.sessions.store.list_workspace_sessions(self.host.sessions.workspace.path)
            )
        )


    def _emit_workspaces(self) -> None:
        if self.host.sessions.store is None:
            raise RuntimeError("received 'list_workspaces' before 'open_session'")
        self.emit(**workspaces_listed_message([
            str(group["workspace"])
            for group in self.host.sessions.store.list_sessions()
        ]))


    def _emit_session_items(self) -> None:
        """Answer ``load_session`` with the conversation to render."""
        if self.host.sessions.session is None:
            raise RuntimeError("received 'load_session' before 'open_session'")
        self.emit(
            **session_items_message(
                [message_to_dict(item, include_provider_data=False) for item in self.host.sessions.session.items]
            )
        )


    def _settings_request_id(
        self, message: dict[str, object]
    ) -> str | None:
        value = message.get("request_id")
        return value if isinstance(value, str) and value else None


    def _emit_settings(self, message: dict[str, object]) -> None:
        request_id = self._settings_request_id(message)
        try:
            self.emit(**settings_snapshot_message(
                self.host.settings.snapshot(), request_id
            ))
        except (OSError, ValueError) as error:
            self.emit(**settings_update_failed_message(error, request_id))


    def _save_provider_settings(self, message: dict[str, object]) -> None:
        request_id = self._settings_request_id(message)
        provider = message.get("provider")
        settings = message.get("settings")
        try:
            if not isinstance(provider, str) or not provider:
                raise ValueError("provider must be a non-empty string")
            revision = message.get("expected_revision")
            snapshot = self.host.settings.save_provider(
                provider,
                settings,
                revision if isinstance(revision, str) else None,
            )
            self.host.environment.reload()
            self.emit(**settings_snapshot_message(snapshot, request_id))
        except (OSError, ValueError) as error:
            self.emit(**settings_update_failed_message(error, request_id))


    def _save_agent_settings(self, message: dict[str, object]) -> None:
        request_id = self._settings_request_id(message)
        try:
            revision = message.get("expected_revision")
            snapshot = self.host.settings.save_agent(
                message.get("settings"),
                revision if isinstance(revision, str) else None,
            )
            self.emit(**settings_snapshot_message(snapshot, request_id))
        except (OSError, ValueError) as error:
            self.emit(**settings_update_failed_message(error, request_id))


    def _save_routing_settings(self, message: dict[str, object]) -> None:
        request_id = self._settings_request_id(message)
        try:
            revision = message.get("expected_revision")
            snapshot = self.host.settings.save_routing(
                message.get("settings"),
                revision if isinstance(revision, str) else None,
            )
            self.emit(**settings_snapshot_message(snapshot, request_id))
        except (OSError, ValueError) as error:
            self.emit(**settings_update_failed_message(error, request_id))


    def _emit_mcp_status(self, status: "McpServerStatus") -> None:
        fields: dict[str, object] = {
            "server": status.server,
            "status": status.status,
        }
        if status.tool_count is not None:
            fields["tool_count"] = status.tool_count
        if status.error is not None:
            fields["error"] = status.error
        self.emit("mcp_server_status", **fields)


    def serve(self) -> None:
        self.host.serve()

    def _handle_command(self, message: dict[str, object], *, allow_existing_open: bool = False) -> None:
        kind = message["type"]
        if kind == "list_workspaces" and self.host.sessions.store is not None:
            self._emit_workspaces()
        elif kind == "open_session":
            try:
                self.open_session(message, allow_existing=allow_existing_open)
            except (SessionInUseError, ValueError, OSError) as error:
                self.emit(**session_open_failed_message(message.get("session_id"), error))
        elif kind == "list_sessions" and self.host.sessions.workspace is not None:
            self._emit_sessions()
        elif not self._session_opened:
            raise ProtocolError("first message must be 'open_session'")
        elif kind == "user_turn":
            self.run_turn(message)
        elif kind == "permission_set":
            self._set_permission_preset(message)
        elif kind == "provider_set":
            self._set_provider(message)
        elif kind == "workspace_set":
            self._set_workspace(message)
        elif kind == "runtime_refresh":
            self._refresh_runtime()
        elif kind == "load_session":
            self._emit_session_items()
        elif kind == "session_snapshot":
            self._emit_session_snapshot(resumed=True)
        elif kind == "settings_get":
            self._emit_settings(message)
        elif kind == "settings_provider_save":
            self._save_provider_settings(message)
        elif kind == "settings_agent_save":
            self._save_agent_settings(message)
        elif kind == "settings_routing_save":
            self._save_routing_settings(message)

    def open_session(self, message: dict[str, object], *, allow_existing: bool = False) -> None:
        session_id = message.get("session_id")
        if self._bound_session_id is not None and self._session_opened:
            if allow_existing:
                return
            raise SessionAlreadyOpenError()
        resumed = self.host.open_session(
            Path(str(message["workspace"])),
            session_id=self._bound_session_id or session_id,
            provider=message.get("provider"),
        )
        self._on_session_opened(resumed and bool(session_id))

    def _on_session_opened(self, resumed: bool) -> None:
        with self._event_lock:
            self._phase = "inactive"
            self._approval = self._question = None
            self._runtime_warnings = ()
            self._jobs.clear()
            self._checkpoint_turn = None
            self._session_opened = True
            self._emit_session_snapshot(resumed=resumed)

    def _emit_session_snapshot(self, *, resumed: bool) -> None:
        state = self.host.sessions
        self.emit(**session_ready_message(
            session_id=state.session.session_id,
            workspace=str(state.workspace.path),
            provider=state.provider_name,
            model=load_model_options(self.host.config_directory / "provider_config.json")[1][state.provider_name],
            resumed=resumed,
            message_count=len(state.session.items),
            permission_preset=state.session.permission_preset.value,
        ))
        self.emit(**self._runtime_snapshot())

    def _set_permission_preset(self, message: dict[str, object]) -> None:
        preset = PermissionPreset(str(message.get("preset")))
        self.host.set_permission_preset(preset)
        self.emit("permission_changed", preset=preset.value)

    def _set_provider(self, message: dict[str, object]) -> None:
        provider = message.get("provider")
        if not isinstance(provider, str) or not provider:
            raise ValueError("provider must be a non-empty string")
        changed, model = self.host.change_provider(provider)
        self.emit("provider_changed", provider=provider, model=model)
        if changed:
            self._emit_runtime_state("inactive")

    def _set_workspace(self, message: dict[str, object]) -> None:
        value = message.get("workspace")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("workspace must be a non-empty path")
        changed = self.host.change_workspace(Path(value.strip()))
        self.emit("workspace_changed", workspace=str(self.host.sessions.workspace.path))
        if changed:
            self._emit_runtime_state("inactive")

    def _refresh_runtime(self) -> None:
        try:
            provider, model = self.host.refresh_runtime()
        except Exception as error:
            self.emit(
                "runtime_refresh_failed",
                error=runtime_failure_to_dict(runtime_error_info(error)),
            )
        else:
            self.emit("runtime_refreshed", provider=provider, model=model)

    def run_turn(self, message: dict[str, object]) -> None:
        self.host.run_turn(
            str(message["turn_id"]), str(message["text"]),
            attachments=lambda: parse_attachments(message.get("attachments"), self.host.sessions.workspace),
        )

    def _on_turn_start(self, turn_id: str, text: str, source: str) -> None:
        self._checkpoint_turn = turn_id
        if source == "scheduled":
            self.emit(**scheduled_turn_started_message(turn_id, text))

    def _on_turn_finish(self, turn_id: str, result: TurnResult) -> None:
        with self._event_lock:
            if self._approval is not None and self._approval.get("job_id") is None:
                self._approval = None
            if self._question is not None and self._question.get("job_id") is None:
                self._question = None
            self._emit_runtime_state(
                "failed" if result.startup_failed else "idle",
                runtime_warnings=result.runtime_warnings,
            )
            if result.status == "failed":
                self.emit("turn_failed", turn_id=turn_id, error=runtime_failure_to_dict(result.error))
            elif result.status == "cancelled":
                self.emit("turn_cancelled", turn_id=turn_id)
            elif not self._shutdown_requested:
                self.emit("turn_completed", turn_id=turn_id, usage=usage_to_dict(result.usage))

    def close(self) -> None:
        self.stop()
        self.host.close()
