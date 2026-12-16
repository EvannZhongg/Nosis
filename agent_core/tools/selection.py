"""Compose configured and capability-derived Tool names in schema order."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..llm import LLMProvider
from ..skills import SkillRegistry
from .builtin import (
    AnalyzeImageTool,
    AskUserTool,
    PresentFileTool,
    ReadImageTool,
    ReadSkillTool,
    RememberTool,
    UpdatePlanTool,
)

if TYPE_CHECKING:
    from ..memory import MemoryManager


@dataclass(frozen=True)
class ToolSelectionContext:
    """Resolved inputs for one Agent; ``role=None`` denotes the main Agent.

    A child's configured names already include its role-selected MCP and
    plugin tools. ``dynamic_tools`` contains additional names supplied by
    the host, never an implicit inheritance from the parent Agent.
    """

    configured: tuple[str, ...]
    provider: LLMProvider
    vision_provider: LLMProvider | None = None
    skills: SkillRegistry | None = None
    memory: MemoryManager | None = None
    dynamic_tools: tuple[str, ...] = ()
    role: str | None = None


ToolSelectionContributor = Callable[[ToolSelectionContext], tuple[str, ...]]


def _configured(context: ToolSelectionContext) -> tuple[str, ...]:
    return context.configured


def _vision_image_tool(context: ToolSelectionContext) -> tuple[str, ...]:
    # Native image input takes precedence over the auxiliary vision route.
    if "image" in context.provider.capabilities.input_modalities:
        return (ReadImageTool.name,)
    if context.vision_provider is not None:
        return (AnalyzeImageTool.name,)
    return ()


def _skill_loader(context: ToolSelectionContext) -> tuple[str, ...]:
    return (ReadSkillTool.name,) if context.skills else ()


def _runtime_core_tools(context: ToolSelectionContext) -> tuple[str, ...]:
    if context.role is not None:
        return ()
    return (AskUserTool.name, PresentFileTool.name, UpdatePlanTool.name)


def _memory_tools(context: ToolSelectionContext) -> tuple[str, ...]:
    return (RememberTool.name,) if context.memory is not None else ()


def _dynamic_tools(context: ToolSelectionContext) -> tuple[str, ...]:
    return context.dynamic_tools


# Contributor order and each source's name order form the prompt-cache prefix.
# Keep this declaration fixed; callers supply ordered names, never sets.
_CONTRIBUTORS: tuple[ToolSelectionContributor, ...] = (
    _configured,
    _vision_image_tool,
    _skill_loader,
    _runtime_core_tools,
    _dynamic_tools,
    _memory_tools,
)


def compose_tool_names(context: ToolSelectionContext) -> tuple[str, ...]:
    """Keep the first occurrence of each name in contributor order.

    Availability and authorization remain the Catalog and Policy's job.
    """
    return tuple(dict.fromkeys(
        name for contribute in _CONTRIBUTORS for name in contribute(context)
    ))
