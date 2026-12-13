"""Application notifications and optional interactive capabilities."""

from dataclasses import dataclass
from typing import Callable, TYPE_CHECKING

from agent_core import AgentEvent, PlanSnapshot
from agent_core.session import TurnSource
from agent_core.tools.context import AskUserCallback
if TYPE_CHECKING:
    from agent_core.mcp.manager import McpServerStatus
    from .turn_runner import TurnResult


@dataclass(frozen=True)
class RuntimeCallbacks:
    on_event: Callable[[AgentEvent, str], None] = lambda event, turn_id: None
    on_phase: Callable[[str, tuple[str, ...]], None] = lambda phase, warnings: None
    on_plan: Callable[[PlanSnapshot], None] = lambda snapshot: None
    on_session_title: Callable[[str, str, str], None] = lambda session_id, title, source: None
    on_mcp_status: Callable[["McpServerStatus"], None] = lambda status: None
    on_session_opened: Callable[[bool], None] = lambda resumed: None
    on_session_open_failed: Callable[[str, Exception], None] = lambda session_id, error: None
    on_turn_start: Callable[[str, str | None, TurnSource], None] = lambda turn_id, text, source: None
    on_turn_finish: Callable[[str, "TurnResult"], None] = lambda turn_id, result: None
    request_permission: Callable[..., bool] = lambda command, **kwargs: False
    ask_user: AskUserCallback | None = None
