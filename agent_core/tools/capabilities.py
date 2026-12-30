"""Project Agent services into the values used by tool selection and schemas."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from ..execution.authority import ExecutionAuthority, WORKSPACE_ACCESS_AUTHORITY
from ..automation import AutomationService

if TYPE_CHECKING:
    from .context import ToolRuntimeServices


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
    automation_service: bool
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

    @classmethod
    def from_services(cls, services: "ToolRuntimeServices") -> "ToolCapabilityFacts":
        """Capture stable capabilities and the initial authority for one Agent."""
        router = services.execution_router
        vision: Literal["native", "auxiliary"] | None = None
        if "image" in services.input_modalities:
            vision = "native"
        elif services.vision_provider is not None:
            vision = "auxiliary"
        return cls(
            is_main=services.is_main,
            vision=vision,
            skill_names=services.skills.names if services.skills else (),
            roles=tuple(
                (role.name, role.description) for role in services.subagents.roles
            ) if services.subagents is not None else (),
            memory=services.memory is not None,
            image_generation=services.image_generator is not None,
            mcp=services.mcp is not None,
            jobs=services.jobs is not None,
            plan=services.plan is not None,
            ask_user=services.ask_user is not None and services.jobs is not None,
            automation_service=isinstance(services.automation_service, AutomationService),
            screenshot=services.screenshot is not None,
            computer=services.computer is not None,
            computer_windows=services.computer_windows,
            web_search_provider=services.tool_settings.web_search.provider,
            web_fetch_provider=services.tool_settings.web_fetch.provider,
            execution=router is not None,
            workspace_write_restricted=router is not None and router.workspace_write_restricted,
            workspace_network=router is not None and router.workspace_network_allowed,
            authority=router.authority if router is not None else WORKSPACE_ACCESS_AUTHORITY,
        )
