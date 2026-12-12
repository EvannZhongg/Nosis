from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Protocol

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
    from ..subagent import SubagentRuntime
    from ..jobs import JobManager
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
class ToolExecutionContext:
    """The Runtime dependencies handed to every Tool call.

    The Runtime builds one context per Agent: the heavy dependencies are
    the Runtime's own singletons, while ``session`` names the Agent the
    call belongs to. Everything here is read-only for the duration of a
    call, so parallel invocations of one shared Tool stay isolated.

    A dependency left as ``None`` makes the tools that need it unavailable
    rather than failing at call time; see :meth:`Tool.available`.
    """

    workspace: Workspace
    session: "Session"
    sessions_directory: Path = field(
        default_factory=default_sessions_directory
    )
    execution_router: "ExecutionRouter | None" = None
    execution: "ResolvedExecution | None" = None
    max_generation_tokens: int | None = None
    # Whether the Agent's own model accepts image input.  It decides
    # which of the two image tools this Agent gets: the model either sees
    # images itself via ``read_image``, or delegates to the vision
    # provider via ``analyze_image``.
    vision_input: bool = False
    vision_provider: "LLMProvider | None" = None
    image_generator: "ImageGenerator | None" = None
    mcp: "McpClientManager | None" = None
    subagents: "SubagentRuntime | None" = None
    jobs: "JobManager | None" = None
    cancellation: "CancellationSignal | None" = None
    origin_turn_id: str | None = None
    job_id: str | None = None
    allow_interaction: bool = True
    skills: "SkillRegistry | None" = None
    plan: "PlanManager | None" = None
    ask_user: AskUserCallback | None = None
    scheduler: object | None = None
    session_permissions: Callable[[str], "AbstractContextManager[PermissionController]"] | None = None
    memory: "MemoryManager | None" = None
    hooks: "HookRunner | None" = None
    hook_invocation: "HookInvocation | None" = None
    on_hook_event: "Callable[[HookCompletedEvent, ToolExecutionContext], None] | None" = None
    agent_role: str = "main"
    parent_session_id: str | None = None
    artifact_directory: Path | None = None
    tool_settings: ToolSettings = field(default_factory=ToolSettings)
    # Runtime-provided screenshot capture. Core owns the tool contract while
    # the Runtime chooses the platform-specific capture implementation.
    screenshot: Callable[[dict[str, JSONValue]], DesktopResult] | None = None
    computer: Callable[[dict[str, JSONValue]], DesktopResult] | None = None
    computer_windows: bool = False

    @property
    def interactive(self) -> bool:
        return self.allow_interaction and (not isinstance(self.cancellation, TurnControl) or self.cancellation.interactive)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "sessions_directory",
            self.sessions_directory.expanduser().resolve(),
        )
