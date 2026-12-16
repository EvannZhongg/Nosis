from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Literal, Protocol

from ..execution.authority import ExecutionAuthority, WORKSPACE_ACCESS_AUTHORITY
from ..execution.sandbox.base import FilesystemAccess, NetworkAccess
from ..scheduler import SchedulerService
from ..session_paths import default_sessions_directory
from ..turn_control import TurnControl
from ..workspace import Workspace
from .base import JSONValue
from .config import ToolSettings

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from ..hooks import HookRunner, HookInvocation, HookCompletedEvent
    from ..execution.router import ExecutionRouter, ResolvedExecution
    from ..cancellation import CancellationSignal
    from ..llm import LLMProvider
    from ..mcp.manager import McpClientManager
    from ..plan import PlanManager
    from ..permissions import PermissionController
    from ..session import Session
    from ..skills import SkillRegistry
    from ..subagent import SubagentRole, SubagentRuntime
    from ..jobs import JobContext, JobManager
    from ..memory import MemoryManager
    from ..image_generation import ImageGenerator


class AskUserCallback(Protocol):

    def __call__(
        self,
        questions: list[dict[str, JSONValue]],
        *,
        context: "ToolExecutionContext",
        on_answer: Callable[[dict[str, JSONValue]], None],
        on_cancel: Callable[[str], None],
    ) -> None:
        """Queue the group and deliver individual answers or cancellations through the callback."""
        ...


@dataclass(frozen=True)
class DesktopWindow:
    hwnd: int
    pid: int
    title: str
    process: str | None


@dataclass(frozen=True)
class DesktopResult:
    screenshot: Path | None = None
    window: DesktopWindow | None = None
    origin: tuple[int, int] | None = None
    window_at_point: DesktopWindow | None = None
    window_at_destination: DesktopWindow | None = None
    foreground_before: DesktopWindow | None = None
    foreground_after: DesktopWindow | None = None
    observation_changed: bool | None = None
    screen_changed: bool | None = None
    observation_error: str | None = None


@dataclass(frozen=True)
class ToolCapabilityFacts:
    """Immutable schema inputs. No service handles, callbacks or credentials."""

    is_main: bool
    vision: Literal["native", "auxiliary"] | None
    skill_names: tuple[str, ...]
    roles: tuple[tuple[str, str], ...]
    memory: bool
    image_generation: bool
    mcp: bool
    jobs: bool
    plan: bool
    ask_user: bool
    scheduler: bool
    screenshot: bool
    computer: bool
    computer_windows: bool
    web_search_provider: str
    web_fetch_provider: str
    execution: bool
    workspace_write_restricted: bool
    workspace_network: bool
    authority: ExecutionAuthority
    interactive: bool = True


@dataclass(frozen=True)
class ToolInvocation:
    """State scoped to one call, including its cancellation and approval route."""

    cancellation: "CancellationSignal | None" = None
    origin_turn_id: str | None = None
    job_id: str | None = None
    allow_interaction: bool = True
    execution: "ResolvedExecution | None" = None
    hook_invocation: "HookInvocation | None" = None

    @property
    def interactive(self) -> bool:
        return self.allow_interaction and (
            not isinstance(self.cancellation, TurnControl) or self.cancellation.interactive
        )


@dataclass(frozen=True)
class ToolRuntimeServices:
    """Stable dependencies and ownership of one Agent's tools."""

    workspace: Workspace
    session: "Session"
    sessions_directory: Path = field(default_factory=default_sessions_directory)
    agent_role: str = "main"
    parent_session_id: str | None = None
    artifact_directory: Path | None = None
    execution_router: "ExecutionRouter | None" = None
    max_generation_tokens: int | None = None
    input_modalities: frozenset[str] = frozenset({"text"})
    vision_provider: "LLMProvider | None" = None
    image_generator: "ImageGenerator | None" = None
    mcp: "McpClientManager | None" = None
    subagents: "SubagentRuntime | None" = None
    jobs: "JobManager | None" = None
    skills: "SkillRegistry | None" = None
    plan: "PlanManager | None" = None
    ask_user: AskUserCallback | None = None
    scheduler: SchedulerService | None = None
    session_permissions: Callable[[str], "AbstractContextManager[PermissionController]"] | None = None
    memory: "MemoryManager | None" = None
    hooks: "HookRunner | None" = None
    on_hook_event: "Callable[[HookCompletedEvent, ToolExecutionContext], None] | None" = None
    tool_settings: ToolSettings = field(default_factory=ToolSettings)
    screenshot: Callable[[dict[str, JSONValue]], DesktopResult] | None = None
    computer: Callable[[dict[str, JSONValue]], DesktopResult] | None = None
    computer_windows: bool = False
    _facts: ToolCapabilityFacts = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "sessions_directory", self.sessions_directory.expanduser().resolve())
        router = self.execution_router
        policy = router.workspace_policy if router is not None else None
        native = "image" in self.input_modalities
        object.__setattr__(self, "_facts", ToolCapabilityFacts(
            is_main=self.parent_session_id is None,
            vision="native" if native else "auxiliary" if self.vision_provider is not None else None,
            skill_names=self.skills.names if self.skills else (),
            roles=tuple(
                (role.name, role.description) for role in self.subagents.roles
            ) if self.subagents is not None else (),
            memory=self.memory is not None,
            image_generation=self.image_generator is not None,
            mcp=self.mcp is not None,
            jobs=self.jobs is not None,
            plan=self.plan is not None,
            ask_user=self.ask_user is not None and self.jobs is not None,
            scheduler=isinstance(self.scheduler, SchedulerService),
            screenshot=self.screenshot is not None,
            computer=self.computer is not None,
            computer_windows=self.computer_windows,
            web_search_provider=self.tool_settings.web_search.provider,
            web_fetch_provider=self.tool_settings.web_fetch.provider,
            execution=router is not None,
            workspace_write_restricted=(
                getattr(policy, "host_filesystem", None) is FilesystemAccess.WRITE_RESTRICTED
            ),
            workspace_network=getattr(policy, "network", None) is NetworkAccess.ALLOW,
            authority=router.authority if router is not None else WORKSPACE_ACCESS_AUTHORITY,
        ))


@dataclass(frozen=True)
class ToolExecutionContext:
    """Bind an immutable invocation to its Agent's shared services."""

    services: ToolRuntimeServices
    invocation: ToolInvocation = ToolInvocation()

    @property
    def facts(self) -> ToolCapabilityFacts:
        # Permission presets may change between requests in the same Session.
        facts = self.services._facts
        router = self.services.execution_router
        if self.invocation.execution is not None:
            authority = self.invocation.execution.authority
        else:
            authority = router.authority if router is not None else facts.authority
        interactive = self.invocation.interactive
        if authority == facts.authority and interactive == facts.interactive:
            return facts
        return replace(facts, authority=authority, interactive=interactive)

    def for_job(self, job: "JobContext") -> "ToolExecutionContext":
        return ToolExecutionContext(self.services, ToolInvocation(
            job_id=job.job_id, origin_turn_id=job.origin_turn_id,
            cancellation=job.cancellation, allow_interaction=self.invocation.interactive,
        ))

    def for_child(
        self, role: "SubagentRole", session: "Session", memory: "MemoryManager | None",
        artifact_directory: Path,
    ) -> "ToolExecutionContext":
        """Only explicitly shared services cross a Session boundary."""
        parent = self.services
        services = ToolRuntimeServices(
            workspace=parent.workspace, sessions_directory=parent.sessions_directory,
            session=session, agent_role=role.name, parent_session_id=parent.session.session_id,
            artifact_directory=artifact_directory, memory=memory,
            input_modalities=role.provider.capabilities.input_modalities,
            vision_provider=role.vision_provider, max_generation_tokens=parent.max_generation_tokens,
            execution_router=parent.execution_router, mcp=parent.mcp, skills=parent.skills,
            scheduler=parent.scheduler, session_permissions=parent.session_permissions,
            hooks=parent.hooks, on_hook_event=parent.on_hook_event, tool_settings=parent.tool_settings,
        )
        return ToolExecutionContext(services, ToolInvocation(
            cancellation=self.invocation.cancellation,
            allow_interaction=self.invocation.interactive,
            origin_turn_id=self.invocation.origin_turn_id,
            job_id=self.invocation.job_id,
        ))
