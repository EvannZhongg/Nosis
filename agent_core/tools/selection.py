"""Compose configured and capability-derived Tool names in schema order."""

from .builtin import (
    AnalyzeImageTool,
    AskUserTool,
    PresentFileTool,
    ReadImageTool,
    ReadSkillTool,
    RememberTool,
    SearchHistoryTool,
    UpdatePlanTool,
)
from .capabilities import ToolCapabilityFacts


def compose_tool_names(
    facts: ToolCapabilityFacts,
    configured: tuple[str, ...] = (),
    *,
    dynamic_tools: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Preserve contributor order and first occurrence for prompt caching."""
    names = list(configured)
    if facts.vision == "native":
        names.append(ReadImageTool.name)
    elif facts.vision == "auxiliary":
        names.append(AnalyzeImageTool.name)
    if facts.skill_names:
        names.append(ReadSkillTool.name)
    if facts.is_main:
        names.extend((AskUserTool.name, PresentFileTool.name, UpdatePlanTool.name, SearchHistoryTool.name))
    names.extend(dynamic_tools)
    if facts.memory:
        names.append(RememberTool.name)
    return tuple(dict.fromkeys(names))
