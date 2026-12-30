"""Definitions shared by all trigger sources."""

from __future__ import annotations

from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, tzinfo
from typing import Callable, Literal, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_AUTOMATION_TITLE_CHARS = 80


@dataclass(frozen=True)
class OneShotTrigger:
    at: datetime
    type: Literal["once"] = "once"

    def __post_init__(self) -> None:
        _require_aware(self.at, "once trigger at")


@dataclass(frozen=True)
class CronTrigger:
    expression: str
    timezone: str = "UTC"
    type: Literal["cron"] = "cron"

    def __post_init__(self) -> None:
        _timezone(self.timezone)


@dataclass(frozen=True)
class IntervalTrigger:
    """A fixed elapsed-time duration between successive runs."""

    seconds: int
    start_at: datetime | None = None
    type: Literal["interval"] = "interval"

    def __post_init__(self) -> None:
        if isinstance(self.seconds, bool) or not isinstance(self.seconds, int) or self.seconds < 1:
            raise ValueError("interval seconds must be a positive integer")
        if self.start_at is not None:
            _require_aware(self.start_at, "interval trigger start_at")


@dataclass(frozen=True)
class McpEventTrigger:
    server: str
    name: str
    arguments: dict[str, object] = field(default_factory=dict)
    type: Literal["mcp_event"] = "mcp_event"

    def __post_init__(self) -> None:
        for key in ("server", "name"):
            value = getattr(self, key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"mcp_event requires a non-empty {key}")
        if not isinstance(self.arguments, dict):
            raise ValueError("mcp_event arguments must be an object")


@dataclass(frozen=True)
class ProbeTrigger:
    script: str
    seconds: int
    type: Literal["probe"] = "probe"

    def __post_init__(self) -> None:
        if not isinstance(self.script, str) or not self.script.endswith(".py"):
            raise ValueError("probe requires a workspace-relative Python script (.py)")
        if type(self.seconds) is not int or self.seconds < 1:
            raise ValueError("probe seconds must be a positive integer")


TimeTrigger = OneShotTrigger | CronTrigger | IntervalTrigger
Trigger = TimeTrigger | McpEventTrigger | ProbeTrigger


def parse_max_runs_input(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 1:
        raise ValueError("max_runs must be a positive integer or null")
    return value


class AutomationUpdateInput(TypedDict, total=False):
    title: str
    prompt: str
    trigger: Trigger
    enabled: bool
    end_at: datetime | None
    max_runs: int | None


@dataclass(frozen=True)
class AgentTurnAction:
    prompt: str
    type: Literal["agent_turn"] = "agent_turn"


@dataclass
class Automation:
    automation_id: str
    trigger: Trigger
    action: AgentTurnAction
    workspace: str
    origin_session_id: str
    target_session_id: str
    title: str
    enabled: bool = True
    end_at: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    next_run_at: datetime | None = None
    max_runs: int | None = None
    run_count: int = 0
    matched: bool = False
    cursor: str | None = None
    truncated: bool = False
    trigger_error: str | None = None

    @property
    def session(self) -> str:
        return "current" if self.target_session_id == self.origin_session_id else "dedicated"

    @property
    def exhausted(self) -> bool:
        return self.max_runs is not None and self.run_count >= self.max_runs

    def active(self, now: datetime) -> bool:
        return self.enabled and not self.exhausted and (self.end_at is None or now <= self.end_at)

    def needs_rescheduling(self, previous: Automation) -> bool:
        return (
            self.trigger != previous.trigger or self.end_at != previous.end_at
            or self.exhausted != previous.exhausted or (self.enabled and not previous.enabled)
        )

    def __post_init__(self) -> None:
        parse_max_runs_input(self.max_runs)
        if self.end_at is not None:
            _require_aware(self.end_at, "automation end_at")
        _require_aware(self.created_at, "automation created_at")
        if self.next_run_at is not None:
            _require_aware(self.next_run_at, "automation next_run_at")


@dataclass
class AutomationRun:
    run_id: str
    automation_id: str
    session_id: str
    turn_id: str
    scheduled_for: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    status: str = "queued"
    error: str | None = None
    events: list[dict] = field(default_factory=list)
    queued_action: AgentTurnAction | None = None


AutomationRunner = Callable[[Automation, AutomationRun, Callable[[], None]], Future[None]]


def _dt(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone offset")


def parse_automation_title_input(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("title must be a non-empty string")
    title = value.strip()
    if len(title) > MAX_AUTOMATION_TITLE_CHARS:
        raise ValueError(f"title must be at most {MAX_AUTOMATION_TITLE_CHARS} characters")
    return title


def parse_automation_prompt_input(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("prompt must be a non-empty string")
    return value.strip()


def parse_automation_id_input(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("automation_id must be a non-empty string")
    return value


def parse_automation_enabled_input(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("enabled must be a boolean")
    return value


def _timezone(name: str) -> tzinfo:
    if name == "UTC":
        return timezone.utc
    if not isinstance(name, str) or not name:
        raise ValueError(f"unknown IANA timezone: {name}")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as error:
        raise ValueError(f"unknown IANA timezone: {name}") from error


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    parsed = datetime.fromisoformat(value)
    _require_aware(parsed, "datetime value")
    return parsed


def trigger_to_dict(trigger: Trigger) -> dict[str, object]:
    if isinstance(trigger, OneShotTrigger):
        return {"type": "once", "at": _dt(trigger.at)}
    if isinstance(trigger, CronTrigger):
        return {"type": "cron", "expression": trigger.expression, "timezone": trigger.timezone}
    if isinstance(trigger, (McpEventTrigger, ProbeTrigger)):
        return asdict(trigger)
    return {"type": "interval", "seconds": trigger.seconds, "start_at": _dt(trigger.start_at)}


def parse_end_at_input(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError("end_at must be an ISO-8601 string or null")
    parsed = datetime.fromisoformat(value)
    _require_aware(parsed, "automation end_at")
    return parsed


def parse_trigger_input(value: object) -> Trigger:
    if not isinstance(value, dict):
        raise ValueError("trigger must be an object")
    kind = value.get("type")
    if kind == "once":
        unknown = set(value) - {"type", "at"}
        if unknown:
            raise ValueError(
                f"once trigger has unsupported field(s): {', '.join(sorted(unknown))}"
            )
        at = value.get("at")
        if not isinstance(at, str) or not at:
            raise ValueError(
                'Error: once trigger requires \'at\'. Retry with at="<ISO-8601 with UTC offset>".'
            )
        return OneShotTrigger(datetime.fromisoformat(at))
    if kind == "cron":
        unknown = set(value) - {"type", "expression", "timezone"}
        if unknown:
            raise ValueError(
                f"cron trigger has unsupported field(s): {', '.join(sorted(unknown))}"
            )
        expression = value.get("expression")
        if not isinstance(expression, str) or not expression:
            raise ValueError(
                'Error: cron trigger requires \'expression\'. Retry with expression="<five-field cron>".'
            )
        timezone_name = value.get("timezone", "UTC")
        if not isinstance(timezone_name, str) or not timezone_name:
            raise ValueError("cron trigger timezone must be an IANA timezone name")
        return CronTrigger(expression, timezone_name)
    if kind == "interval":
        unknown = set(value) - {"type", "seconds", "start_at"}
        if unknown:
            raise ValueError(
                f"interval trigger has unsupported field(s): {', '.join(sorted(unknown))}"
            )
        seconds = value.get("seconds")
        if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 1:
            raise ValueError(
                "Error: interval trigger requires positive integer 'seconds'. Retry with seconds=<positive integer>."
            )
        start_at = value.get("start_at")
        if start_at is not None and (not isinstance(start_at, str) or not start_at):
            raise ValueError(
                "interval trigger start_at must be an ISO-8601 string or null"
            )
        return IntervalTrigger(
            seconds,
            datetime.fromisoformat(start_at) if start_at is not None else None,
        )
    if kind == "mcp_event":
        if set(value) - {"type", "server", "name", "arguments"}:
            raise ValueError("unsupported mcp_event trigger fields")
        return McpEventTrigger(value.get("server"), value.get("name"), value.get("arguments", {}))
    if kind == "probe":
        if set(value) - {"type", "script", "seconds"}:
            raise ValueError("unsupported probe trigger fields")
        return ProbeTrigger(value.get("script"), value.get("seconds"))
    raise ValueError("trigger.type must be once, cron, interval, mcp_event or probe")


def parse_automation_update_input(value: object) -> AutomationUpdateInput:
    if not isinstance(value, dict):
        raise ValueError("automation update must be an object")
    unknown = set(value) - {"title", "prompt", "trigger", "enabled", "end_at", "max_runs"}
    if unknown:
        names = ", ".join(sorted(str(name) for name in unknown))
        raise ValueError(f"unsupported automation update field(s): {names}")
    changes: AutomationUpdateInput = {}
    if "title" in value:
        changes["title"] = parse_automation_title_input(value["title"])
    if "prompt" in value:
        changes["prompt"] = parse_automation_prompt_input(value["prompt"])
    if "trigger" in value:
        changes["trigger"] = parse_trigger_input(value["trigger"])
    if "enabled" in value:
        changes["enabled"] = parse_automation_enabled_input(value["enabled"])
    if "end_at" in value:
        changes["end_at"] = parse_end_at_input(value["end_at"])
    if "max_runs" in value:
        changes["max_runs"] = parse_max_runs_input(value["max_runs"])
    return changes
