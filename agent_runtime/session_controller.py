"""Session binding, model selection and persisted permission state."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, Iterator
from agent_core import JsonlSessionStore, Session, Workspace, PlanManager, PermissionController, CompositeToolPolicy, JobManager
from agent_core.session_paths import workspace_directory
from agent_core.workspace_metadata import touch_workspace_metadata
from .config import load_default_permission_preset, load_model_options
from .settings import EnvironmentReloader
from .callbacks import RuntimeCallbacks


class SessionRuntimeController:
    def __init__(self, config_directory: Path, environment: EnvironmentReloader,
                 callbacks: RuntimeCallbacks, approval_policy: CompositeToolPolicy,
                 on_result_available: Callable[[Session], None]) -> None:
        self._config_directory = config_directory
        self._config_path = config_directory / "provider_config.json"
        self._environment = environment
        self.callbacks = callbacks
        self.approval_policy = approval_policy
        self._on_result_available = on_result_available
        self.session: Session | None = None
        self.store: JsonlSessionStore | None = None
        self.workspace: Workspace | None = None
        self.model_ref: str | None = None
        self.permissions: PermissionController | None = None
        self.plan: PlanManager | None = None
        self.jobs: JobManager | None = None
        self.sessions_directory = config_directory / "sessions"
        self._journal = ExitStack()

    def close(self) -> None:
        if self.jobs is not None:
            self.jobs.close()
            self.jobs = None
        if self.session is not None:
            self.session.attach_journal_sink(None)
        self._journal.close()

    @contextmanager
    def open_session(self, workspace: Path, session_id: str | None = None,
                     model_ref: str | None = None) -> Iterator[bool]:
        """Prepare the target writer, then replace the binding after yielding."""
        config_path = self._config_path
        self._environment.reload()
        sessions_directory = self._config_directory / "sessions"
        store = JsonlSessionStore(sessions_directory)
        if self.session is None:
            self.store = store
        resumed = isinstance(session_id, str) and bool(session_id)
        bound_workspace = store.workspace_for(session_id) if resumed else None
        initial_permission = (
            load_default_permission_preset(self._config_directory / "agent_config.json")
            if bound_workspace is None else None
        )
        workspace = Workspace(Path(bound_workspace) if bound_workspace else workspace)
        default_model, models = load_model_options(config_path)
        stored_model = (
            store.model_ref_for(str(session_id))
            if isinstance(session_id, str) and session_id
            else None
        )
        if model_ref is not None and (not isinstance(model_ref, str) or not model_ref):
            raise ValueError("model_ref must be a non-empty string")
        main_model_ref = model_ref if model_ref is not None else stored_model or default_model
        if main_model_ref not in models:
            raise ValueError(f"model '{main_model_ref}' is not configured")

        if self.session is None:
            self.workspace = workspace
        current_session = self.session
        reuse_writer = current_session is not None and session_id == current_session.session_id
        # Keep the current writer and execution state until the target is ready.
        # Reopening the current Session reuses the writer we already own.
        with ExitStack() as journal:
            if reuse_writer:
                session = current_session
            else:
                session = Session(str(session_id)) if resumed else Session()
                opening_id = session.session_id
                sink = journal.enter_context(store.open_journal(opening_id, workspace.path))
                if resumed:
                    session = store.load(opening_id, recover=False)
                store.bind_workspace(opening_id, workspace.path)
                session.workspace = str(workspace.path)
                session.attach_journal_sink(sink)
                if initial_permission is not None:
                    session.set_permission_preset(initial_permission)
                session.recover()
            yield resumed
            if main_model_ref != stored_model:
                store.set_model_ref(session.session_id, main_model_ref, workspace.path)
            store.record_activity(session.session_id, workspace.path)
            touch_workspace_metadata(workspace_directory(store.directory, workspace.path))
            if not reuse_writer:
                self.close()
                self._journal = journal.pop_all()
            self.session = session
            if self.jobs is None:
                self.jobs = JobManager(session, on_result_available=self._on_result_available)
            self.store = store
            self.workspace = workspace
            self.sessions_directory = sessions_directory
        self.plan = PlanManager(
            self.session,
            self.callbacks.on_plan,
        )

        self.model_ref = main_model_ref
        self.permissions = PermissionController(
            self.session,
            self.approval_policy,
        )

    def record_activity(self) -> None:
        if self.session is not None and self.workspace is not None and self.store is not None:
            self.store.record_activity(self.session.session_id, self.workspace.path)
            touch_workspace_metadata(
                workspace_directory(self.sessions_directory, self.workspace.path)
            )

    @contextmanager
    def session_permissions(self, session_id: str) -> Iterator[PermissionController]:
        if self.session is None or self.store is None or self.permissions is None:
            raise RuntimeError("session is not initialized")
        if session_id == self.session.session_id:
            yield self.permissions
            return
        with self.store.open_journal(session_id) as sink:
            session = self.store.load(session_id, recover=False)
            session.attach_journal_sink(sink)
            try:
                yield PermissionController(
                    session,
                    self.approval_policy,
                )
            finally:
                session.attach_journal_sink(None)


    def change_model(self, model_ref: str) -> None:
        assert self.session is not None and self.store is not None and self.workspace is not None
        self.store.set_model_ref(self.session.session_id, model_ref, self.workspace.path)
        self.model_ref = model_ref

    def change_workspace(self, workspace: Workspace) -> None:
        assert self.session is not None and self.store is not None
        self.close()
        try:
            self.store.bind_workspace(self.session.session_id, workspace.path)
            self.workspace = workspace
            self.session.workspace = str(workspace.path)
        finally:
            self.session.attach_journal_sink(
                self._journal.enter_context(
                    self.store.open_journal(self.session.session_id)
                )
            )
        self.jobs = JobManager(self.session, on_result_available=self._on_result_available)
        self.record_activity()
