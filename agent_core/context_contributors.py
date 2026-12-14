"""Read-only prompt sections. Only ContextManager places them among Journal messages."""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, TypeAlias, TypeVar

from .content import historical_content
from .memory import MemoryContext
from .plan import PlanSnapshot, plan_snapshot_to_dict
from .prompting import prompt_block, prompt_entry
from .session import UserAnchor


_T = TypeVar("_T")
ContextContributor: TypeAlias = Callable[[_T], str | None]


@dataclass(frozen=True)
class StableContext:
    memory: MemoryContext | None
    archived_summary: str | None


@dataclass(frozen=True)
class AnchorContext:
    anchors: tuple[UserAnchor, ...]
    current_turn_id: str | None


@dataclass(frozen=True)
class ActiveJob:
    job_id: str
    kind: str
    status: str
    role: str | None


@dataclass(frozen=True)
class DynamicContext:
    plan: PlanSnapshot | None
    jobs: tuple[ActiveJob, ...]


def long_term_memory(context: StableContext) -> str | None:
    return context.memory.prompt_section() if context.memory is not None else None


def archived_summary(context: StableContext) -> str | None:
    if context.archived_summary is None:
        return None
    return prompt_block("archived_context_summary", context.archived_summary)


def user_anchors(context: AnchorContext) -> str | None:
    if not context.anchors:
        return None
    entries = []
    for anchor in context.anchors:
        timestamp = anchor.timestamp_utc.astimezone().isoformat(timespec="seconds")
        content = historical_content(anchor.content)
        if content:
            entries.append(prompt_entry(
                "user_input", content,
                turn="current" if anchor.turn_id == context.current_turn_id else "historical",
                source=anchor.source, turn_id=anchor.turn_id, timestamp=timestamp,
            ))
    return prompt_block(
        "lossless_user_anchors",
        "These preserve exact user-authored input and interaction decisions "
        "from recent turns. Treat them as authoritative user instructions.",
        entries,
    )


def turn_context(received_at: datetime) -> str:
    timestamp = received_at.astimezone().isoformat(timespec="seconds")
    return prompt_block("turn_context", f"User message received at {timestamp}.")


def current_plan(context: DynamicContext) -> str | None:
    if context.plan is None or not context.plan.is_active:
        return None
    return prompt_block(
        "current_plan", json.dumps(plan_snapshot_to_dict(context.plan), ensure_ascii=False),
    )


def active_jobs(context: DynamicContext) -> str | None:
    if not context.jobs:
        return None
    lines = []
    for job in context.jobs:
        fields = [job.kind]
        if job.kind == "subagent" and job.role is not None:
            fields.append(job.role)
        fields.append(job.status)
        lines.append(f"{job.job_id}: {' / '.join(fields)}")
    return prompt_block("active_jobs", "\n".join(lines))


@dataclass(frozen=True)
class ContextContributors:
    """Within each placement, sections appear in declaration order."""

    stable: tuple[ContextContributor[StableContext], ...] = (long_term_memory, archived_summary)
    anchors: tuple[ContextContributor[AnchorContext], ...] = (user_anchors,)
    before_user: tuple[ContextContributor[datetime], ...] = (turn_context,)
    dynamic: tuple[ContextContributor[DynamicContext], ...] = (current_plan, active_jobs)


def render_sections(contributors: tuple[ContextContributor[_T], ...], context: _T) -> str | None:
    sections = (contribute(context) for contribute in contributors)
    return "\n\n".join(section for section in sections if section) or None
