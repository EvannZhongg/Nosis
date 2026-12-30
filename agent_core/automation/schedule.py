"""Time-based trigger calculation and overlap boundaries."""

from datetime import datetime, timedelta, timezone

from .models import (
    CronTrigger, IntervalTrigger, McpEventTrigger, OneShotTrigger, ProbeTrigger, Trigger, _timezone,
)


def next_occurrence(
    trigger: Trigger, end_at: datetime | None, after: datetime
) -> datetime | None:
    if isinstance(trigger, McpEventTrigger):
        return None
    if isinstance(trigger, ProbeTrigger):
        trigger = IntervalTrigger(trigger.seconds)
    if isinstance(trigger, OneShotTrigger):
        candidate = trigger.at if trigger.at > after else None
    elif isinstance(trigger, IntervalTrigger):
        delta = timedelta(seconds=trigger.seconds)
        candidate = trigger.start_at or after + delta
        if candidate <= after:
            candidate += ((after - candidate) // delta + 1) * delta
    else:
        zone = _timezone(trigger.timezone)
        cursor = after.astimezone(zone).replace(second=0, microsecond=0) + timedelta(minutes=1)
        candidate = None
        for _ in range(60 * 24 * 370):
            if _cron_matches(trigger.expression, cursor):
                candidate = cursor.astimezone(timezone.utc)
                break
            cursor += timedelta(minutes=1)
    if candidate is None or (end_at is not None and candidate > end_at):
        return None
    return candidate


def next_probe_time(trigger: ProbeTrigger, due: datetime, now: datetime, end_at: datetime | None) -> datetime | None:
    """Advance at least one interval without drifting when a check finishes between ticks."""
    period = timedelta(seconds=trigger.seconds)
    upcoming = due + max(1, (now - due) // period) * period
    if upcoming < now:
        upcoming += period
    return upcoming if end_at is None or upcoming <= end_at else None


def missed(trigger: Trigger, scheduled_for: datetime, now: datetime) -> str | None:
    if isinstance(trigger, CronTrigger) and scheduled_for < now - timedelta(minutes=1):
        return "missed cron occurrence"
    if isinstance(trigger, IntervalTrigger):
        delta = timedelta(seconds=trigger.seconds)
        # Permit normal poll jitter at the exact one-period boundary.
        if now - scheduled_for > delta + timedelta(milliseconds=100):
            return "missed interval occurrence"
    return None


def next_after_missed_interval(
    trigger: IntervalTrigger, scheduled_for: datetime, now: datetime
) -> datetime:
    delta = timedelta(seconds=trigger.seconds)
    return scheduled_for + ((now - scheduled_for) // delta + 1) * delta


def _cron_matches(expression: str, value: datetime) -> bool:
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("cron expression must have five fields")
    limits = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]
    actual = [value.minute, value.hour, value.day, value.month, (value.weekday() + 1) % 7]
    for field, number, (low, high) in zip(fields, actual, limits):
        allowed: set[int] = set()
        for token in field.split(","):
            if token == "*":
                allowed.update(range(low, high + 1))
                continue
            if token.startswith("*/"):
                allowed.update(range(low, high + 1, int(token[2:])))
                continue
            if "-" in token:
                start, end = token.split("-", 1)
                allowed.update(range(int(start), int(end) + 1))
                continue
            allowed.add(int(token))
        if number not in allowed:
            return False
    return True
