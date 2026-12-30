"""Application runtime used directly by Bridge and automation workers."""

from concurrent.futures import Future
from dataclasses import replace
from functools import partial
from pathlib import Path
from queue import Queue
from threading import Lock
from typing import Callable
from uuid import uuid4

from agent_core import (
    AgentEvent, AttachmentPart, CompositeToolPolicy, ContextWindowEvent,
    Session, McpApprovalPolicy,
    PermissionPreset, AutomationService, SessionInUseError, ShellApprovalPolicy,
    ComputerApprovalPolicy, Workspace,
    FileWriteApprovalPolicy,
    UnitCompletedEvent,
)
from agent_core.session import TurnSource

from .callbacks import RuntimeCallbacks
from .config import load_model_options
from .plane_manager import ExecutionPlaneManager
from .session_controller import SessionRuntimeController
from .automation_turn import AutomationTurn
from .services import RuntimeServices
from .turn_runner import TurnResult, TurnRunner


class RuntimeHost:
    def __init__(
        self,
        config_directory: Path,
        *,
        callbacks: RuntimeCallbacks | None = None,
        automation_service: AutomationService | None = None,
        services: RuntimeServices | None = None,
    ) -> None:
        self.config_directory = config_directory.resolve()
        self.callbacks = callbacks or RuntimeCallbacks()
        runtime_callbacks = replace(self.callbacks, on_event=self.publish_event)
        self._owns_services = services is None
        self.services = services or RuntimeServices(
            self.config_directory, automation_service=automation_service,
        )
        self.environment = self.services.environment
        self.settings = self.services.settings
        self.automation_service = self.services.automation_service
        self.planes = ExecutionPlaneManager(
            self.config_directory, self.environment, self.automation_service,
            runtime_callbacks,
            session_permissions=lambda session_id: self.services.session_permissions(session_id, self.sessions),
        )
        self.sessions = SessionRuntimeController(
            self.config_directory, self.environment, runtime_callbacks,
            CompositeToolPolicy(
                ShellApprovalPolicy(self.callbacks.request_permission),
                FileWriteApprovalPolicy(self.callbacks.request_permission),
                ComputerApprovalPolicy(self.callbacks.request_permission),
                McpApprovalPolicy(
                    self._request_mcp_permission,
                    lambda name: (
                        self.planes.current.mcp.requires_approval(name)
                        if self.planes.current is not None else False
                    ),
                ),
            ),
            on_result_available=self._wake_for_results,
        )
        self.turns = TurnRunner(runtime_callbacks)
        self._work: Queue[Callable[[], None] | None] = Queue()
        self._work_lock = Lock()
        self._automation_turns: set[Future[None]] = set()
        # Coalesce queue entries only. The journal owns the pending results.
        self._queued_result_check: Session | None = None

    def serve(self) -> None:
        while (work := self._work.get()) is not None:
            work()

    def submit(self, work: Callable[[], None]) -> None:
        with self._work_lock:
            if not self.turns.stopped:
                self._work.put(work)

    def _wake_for_results(self, session: Session) -> None:
        # Always queue, even during a Turn: its final safe point may have passed.
        with self._work_lock:
            if self.turns.stopped or self._queued_result_check is session:
                return
            self._queued_result_check = session
            self._work.put(partial(self._run_pending_results, session))

    def _run_pending_results(self, session: Session) -> None:
        with self._work_lock:
            if self._queued_result_check is not session:
                return
            self._queued_result_check = None
            if self.turns.stopped or self.sessions.session is not session:
                return
            pending = session.pending_job_results()
            if not pending:
                return
            turn_id = str(uuid4())
            self.turns.enqueue(turn_id)
        self.run_turn(
            turn_id, None, input_source="job_result",
            interactive=all(session.turns[job.origin_turn_id].interactive for job in pending),
        )

    def submit_automation(self, turn: AutomationTurn) -> None:
        with self._work_lock:
            stopping = self.turns.stopped
            if not stopping:
                self._automation_turns.add(turn.completion)
                self._work.put(partial(self.run_automation, turn))
        if stopping:
            turn.completion.cancel()
        else:
            turn.completion.add_done_callback(self._automation_done)

    def _automation_done(self, completion: Future[None]) -> None:
        with self._work_lock:
            self._automation_turns.discard(completion)

    @property
    def busy(self) -> bool:
        # Job callbacks hold the manager lock while enqueueing a wakeup.
        jobs = self.sessions.jobs
        if jobs is not None and jobs.busy:
            return True
        with self._work_lock:
            queued = self._queued_result_check
            return (
                bool(self._automation_turns) or self.turns.busy
                or (queued is not None and queued is self.sessions.session)
            )

    def stop(self) -> None:
        with self._work_lock:
            if not self.turns.stopped:
                self.turns.shutdown()
                self._work.put(None)

    def _require_idle(self) -> None:
        if self.turns.turn_id is not None:
            raise RuntimeError("cannot change runtime during a turn")
        if self.sessions.jobs is not None:
            self.sessions.jobs.ensure_available()

    def open_session(self, workspace: Path, session_id: str | None = None,
                     model_ref: str | None = None) -> bool:
        self._require_idle()
        # Observe an existing writer before opening or mutating session metadata.
        with self.services.session_lock:
            owner = self.services.sessions.get(session_id)
            if owner is not None and owner is not self.sessions:
                raise SessionInUseError(session_id)
            previous = self.sessions.session
            with self.sessions.open_session(workspace, session_id, model_ref) as resumed:
                self.planes.unbind_session()
            if previous is not None:
                self.services.sessions.pop(previous.session_id)
            session = self.sessions.session
            self.services.sessions[session.session_id] = self.sessions
        if session.pending_job_results():
            self._wake_for_results(session)
        return resumed

    def change_model(self, model_ref: str) -> tuple[bool, str]:
        self._require_idle()
        if self.sessions.session is None:
            raise RuntimeError("session is not initialized")
        _, models = load_model_options(self.config_directory / "provider_config.json")
        if model_ref not in models:
            raise ValueError(f"model '{model_ref}' is not configured")
        changed = model_ref != self.sessions.model_ref
        if changed:
            self.planes.close()
            self.sessions.change_model(model_ref)
        return changed, models[model_ref]

    def change_workspace(self, path: Path) -> bool:
        self._require_idle()
        if self.sessions.session is None:
            raise RuntimeError("session is not initialized")
        workspace = Workspace(path)
        changed = workspace != self.sessions.workspace
        if changed:
            self.planes.close()
            with self.services.session_lock:
                self.sessions.change_workspace(workspace)
        return changed

    def refresh_runtime(self) -> tuple[str, str]:
        self._require_idle()
        try:
            plane = self.planes.ensure(self.sessions, force=True)
        except Exception:
            self.callbacks.on_phase("failed", ())
            raise
        self.callbacks.on_phase("idle", plane.runtime_warnings)
        plane.runtime_warnings = ()
        return plane.model_ref, plane.provider.model_name

    def set_permission_preset(self, preset: PermissionPreset) -> None:
        if self.sessions.permissions is None:
            raise RuntimeError("session is not initialized")
        self.sessions.permissions.set_preset(preset)

    def _request_mcp_permission(self, call, context) -> bool:
        plane = self.planes.current
        identity = plane.mcp.tool_identity(call.name) if plane is not None else None
        server, tool_name = identity if identity is not None else (None, call.name)
        return self.callbacks.request_permission(
            f"{call.name}({call.arguments})", kind="mcp", server=server, tool_name=tool_name, context=context,
        )

    def publish_event(self, event: AgentEvent, turn_id: str) -> None:
        plane = self.planes.current
        if isinstance(event, UnitCompletedEvent):
            if plane is not None and plane.title_task is not None:
                plane.title_task.start(event.start, event.end, turn_id)
            return
        if isinstance(event, ContextWindowEvent) and plane is not None:
            plane.context_window = event.window
        self.callbacks.on_event(event, turn_id)

    def run_turn(
        self, turn_id: str, text: str | None, *,
        attachments: Callable[[], tuple[AttachmentPart, ...]] = lambda: (),
        input_source: TurnSource = "user",
        interactive: bool = True,
    ) -> TurnResult:
        automation = input_source == "automation"
        interactive = interactive and not automation
        self.sessions.record_activity()
        try:
            result = self.turns.run_turn(
                turn_id, text,
                lambda: self.planes.ensure(self.sessions, cancellation=self.turns.control),
                attachments, input_source, interactive=interactive,
            )
            if automation and result.startup_failed:
                session = self.sessions.session
                if session is not None and turn_id not in session.turns:
                    session.begin_turn(turn_id, source=input_source, interactive=interactive)
                    session.add_item("user", text, origin="automation")
                    session.finish_turn("failed", turn_id, error=result.error)
        finally:
            self.sessions.record_activity()
        self.callbacks.on_turn_finish(turn_id, result)
        return result

    def run_automation(self, turn: AutomationTurn) -> None:
        if self.turns.stopped:
            turn.completion.cancel()
            return
        if self.sessions.session is None:
            try:
                resumed = self.open_session(turn.workspace, turn.session_id)
            except (SessionInUseError, ValueError, OSError) as error:
                turn.completion.set_exception(error)
                self.callbacks.on_session_open_failed(turn.session_id, error)
                return
            self.callbacks.on_session_opened(resumed)
        try:
            if self.turns.stopped:
                turn.completion.cancel()
                return
            if self.sessions.session.session_id != turn.session_id:
                raise RuntimeError("automation turn belongs to another Session Runtime")
            turn.started()
            result = self.run_turn(turn.turn_id, turn.text, input_source="automation")
            if result.status == "cancelled":
                turn.completion.cancel()
            elif result.status == "failed":
                turn.completion.set_exception(RuntimeError(result.error.message))
            else:
                turn.completion.set_result(None)
        except Exception as error:
            turn.completion.set_exception(error)

    def close(self) -> None:
        self.stop()
        with self._work_lock:
            pending = tuple(self._automation_turns)
        for completion in pending:
            completion.cancel()
        try:
            self.planes.close()
        finally:
            try:
                with self.services.session_lock:
                    if self.sessions.session is not None:
                        session_id = self.sessions.session.session_id
                        if self.services.sessions.get(session_id) is self.sessions:
                            self.services.sessions.pop(session_id)
                    self.sessions.close()
            finally:
                if self._owns_services:
                    self.services.close()
