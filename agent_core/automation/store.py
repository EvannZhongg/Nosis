"""Append-only definitions, event inboxes and run transitions."""

import json
import os
from collections import defaultdict, deque
from dataclasses import asdict
from pathlib import Path

from ..jsonl import prepare_append
from .models import (
    AgentTurnAction, Automation, AutomationRun, ProbeTrigger, _dt, _parse_dt, parse_trigger_input, trigger_to_dict,
)


def automation_to_dict(task: Automation) -> dict:
    return {
        **asdict(task),
        "trigger": trigger_to_dict(task.trigger),
        "created_at": _dt(task.created_at),
        "end_at": _dt(task.end_at),
        "next_run_at": _dt(task.next_run_at),
    }


def run_to_dict(run: AutomationRun) -> dict:
    result = asdict(run)
    # The dispatch record already contains the action alongside the run.
    result.pop("queued_action")
    for key in ("scheduled_for", "started_at", "finished_at"):
        result[key] = _dt(getattr(run, key))
    if run.status != "queued" and not (run.status == "failed" and run.started_at is None):
        result.pop("events")
    return result


class AutomationStore:
    """Replay only the new tail. Writers hold the service's file lock across sync and append."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.tasks: dict[str, Automation] = {}
        self.runs: dict[str, AutomationRun] = {}
        self.inbox: dict[str, deque[dict]] = defaultdict(deque)
        self.pending_ids: dict[str, set[str]] = defaultdict(set)
        self.recent: dict[str, deque[str]] = defaultdict(lambda: deque(maxlen=256))
        self._offset = 0
        self.sync()

    def sync(self) -> None:
        if not self.path.is_file():
            return
        with self.path.open("rb") as handle:
            handle.seek(self._offset)
            for line in handle:
                try:
                    if line.strip():
                        self._apply(json.loads(line))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    if line.endswith(b"\n"):
                        raise
                    break
                self._offset += len(line)

    def append(self, record: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+b") as handle:
            prepare_append(handle)
            handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False).encode() + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
            self._offset = handle.tell()
        self._apply(record)

    def _apply(self, record: dict) -> None:
        if record["op"] == "delete":
            key = record["automation_id"]
            self.tasks.pop(key, None)
            self.inbox.pop(key, None)
            self.pending_ids.pop(key, None)
            self.recent.pop(key, None)
            return
        if "automation" in record:
            data = dict(record["automation"])
            data["trigger"] = parse_trigger_input(data["trigger"])
            data["action"] = AgentTurnAction(**data["action"])
            for field in ("created_at", "end_at", "next_run_at"):
                data[field] = _parse_dt(data[field])
            task = Automation(**data)
            key = task.automation_id
            previous = self.tasks.get(key)
            if previous and previous.trigger != task.trigger:
                self.inbox.pop(key, None)
                self.pending_ids.pop(key, None)
                self.recent.pop(key, None)
            # Another process editing the prompt cannot see the scheduler's in-memory progress.
            if (record["op"] == "update" and previous and isinstance(task.trigger, ProbeTrigger)
                    and not task.needs_rescheduling(previous)):
                task.next_run_at = previous.next_run_at
            self.tasks[key] = task
        if record["op"] == "receive":
            key = record["automation_id"]
            task = self.tasks[key]
            state = record["state"]
            for name in ("matched", "trigger_error", "cursor", "truncated"):
                if name in state:
                    setattr(task, name, state[name])
            for event in record["events"]:
                self.inbox[key].append(event)
                if "eventId" in event:
                    self.pending_ids[key].add(event["eventId"])
        if "run" in record:
            data = dict(record["run"])
            for field in ("scheduled_for", "started_at", "finished_at"):
                data[field] = _parse_dt(data.get(field))
            run = AutomationRun(**data)
            self.runs[run.run_id] = run
            if record["op"] == "dispatch":
                key = run.automation_id
                if run.status == "queued" and run.events:
                    run.queued_action = self.tasks[key].action
                for _ in run.events:
                    event = self.inbox[key].popleft()
                    if "eventId" in event:
                        self.pending_ids[key].remove(event["eventId"])
                        self.recent[key].append(event["eventId"])
