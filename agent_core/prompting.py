"""Assemble main and delegated system prompts in a fixed cache-prefix order."""

import re
from typing import TYPE_CHECKING

from .prompt_contributors import PromptContributors, PromptRole, PromptSkill, SystemPromptFacts
from .prompt_sections import render_sections
from .workspace import Workspace

if TYPE_CHECKING:
    from .mcp.manager import McpServerInstructions
    from .skills import SkillRegistry
    from .subagent import SubagentRole
    from .workspace_instructions import WorkspaceInstructions


def _skill_facts(skills: "SkillRegistry | None") -> tuple[PromptSkill, ...]:
    return tuple(PromptSkill(skill.identifier, skill.description) for skill in skills or ())


def render_system_prompt(
    template: str,
    workspace: Workspace,
    skills: "SkillRegistry | None" = None,
    *,
    instructions: "WorkspaceInstructions | None" = None,
    mcp_instructions: "tuple[McpServerInstructions, ...]" = (),
    contributors: PromptContributors = PromptContributors(),
) -> str:
    facts = SystemPromptFacts(workspace, instructions, _skill_facts(skills), mcp_instructions)
    return _render_prompt(template, facts, contributors)


def render_subagent_prompt(
    template: str,
    workspace: Workspace,
    role: "SubagentRole",
    skills: "SkillRegistry | None" = None,
    *,
    instructions: "WorkspaceInstructions | None" = None,
    mcp_instructions: "tuple[McpServerInstructions, ...]" = (),
    contributors: PromptContributors = PromptContributors(),
) -> str:
    facts = SystemPromptFacts(
        workspace, instructions, _skill_facts(skills), mcp_instructions,
        role=PromptRole(role.name, role.description, role.instructions),
    )
    return _render_prompt(template, facts, contributors)


def _render_prompt(
    template: str, facts: SystemPromptFacts, contributors: PromptContributors,
) -> str:
    values = {"workspace": str(facts.workspace.path)}
    if facts.role is not None:
        values.update(role=facts.role.name, role_description=facts.role.description)
    # Substitute only placeholders in the template, never in an inserted value.
    prompt = re.sub(r"\{\{(\w+)\}\}", lambda m: values.get(m[1], m[0]), template).strip()
    sections = [prompt]
    for placement in (
        contributors.role,
        contributors.workspace_instructions,
        contributors.skills,
        contributors.mcp,
    ):
        section = render_sections(placement, facts)
        if section:
            sections.append(section)
    return "\n\n".join(sections)
