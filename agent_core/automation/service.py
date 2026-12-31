"""Shared automation lifecycle. Only the elected process runs triggers."""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Callable, TYPE_CHECKING
from uuid import uuid4

from ..file_lock import acquire_file_lock
from . import schedule
from .models import (
    AgentTurnAction, Automation, AutomationRun, AutomationRunner,
    IntervalTrigger, McpEventTrigger, OneShotTrigger, ProbeTrigger, TimeTrigger, Trigger,
    _require_aware, parse_automation_enabled_input, parse_automation_id_input,
    parse_automation_prompt_input, parse_automation_title_input, parse_max_runs_input,
)
from .store import AutomationStore, automation_to_dict, run_to_dict

if TYPE_CHECKING:
    from ..mcp.events import McpEvents

logger = logging.getLogger(__name__)


class _Unset:
    pass


_UNSET = _Unset()


def _initial_time(trigger: Trigger, end_at: datetime | None, now: datetime) -> datetime | None:
    after = now if isinstance(trigger, (IntervalTrigger, ProbeTrigger)) else now - timedelta(seconds=1)
    return schedule.next_occurrence(trigger, end_at, after)


def _scheduled_view(task: Automation, now: datetime) -> Automation:
    # Readers outside the scheduler only have the last persisted schedule. Never skip
    # an overdue check by advancing the actual task during a read.
    if isinstance(task.trigger, ProbeTrigger) and task.next_run_at is not None and task.next_run_at < now:
        upcoming = schedule.next_probe_time(task.trigger, task.next_run_at, now, task.end_at)
        return replace(task, next_run_at=upcoming)
    return task


class AutomationService:
    def __init__(self, path: Path | None = None, runner: AutomationRunner | None = None, *,
                 probe: Callable[[Automation], tuple[bool, object]] | None = None,
                 events: McpEvents | None = None) -> None:
        self.path = (path or (Path.home() / ".nosis" / "automation.jsonl")).expanduser().resolve()
        self.store = AutomationStore(self.path)
        self.runner = runner
        self.events = events
        self._probe = probe
        self._workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="nosis-probe")
        self._checks: dict[str, tuple[Automation, Future]] = {}
        self._pending: set[str] = set()
        self._lock = threading.RLock()
        self._write_lock = self.path.with_suffix(self.path.suffix + ".write.lock")
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._leader_lock: BinaryIO | None = None
        self._thread: threading.Thread | None = None

    @property
    def automations(self) -> list[Automation]:
        with self._lock:
            self.store.sync()
            now = datetime.now(timezone.utc)
            return [_scheduled_view(task, now) for task in self.store.tasks.values()]

    @property
    def runs(self) -> list[AutomationRun]:
        with self._lock:
            self.store.sync()
            return list(self.store.runs.values())

    def get_automation(self, automation_id: str) -> Automation:
        automation_id = parse_automation_id_input(automation_id)
        with self._lock:
            self.store.sync()
            automation = self.store.tasks.get(automation_id)
            if automation is None:
                raise ValueError("automation not found")
            return _scheduled_view(automation, datetime.now(timezone.utc))

    def list_automations(self, *, include_inactive: bool = False) -> list[Automation]:
        with self._lock:
            tasks = self.automations
            active_ids = {
                run.automation_id for run in self.store.runs.values()
                if run.status in {"queued", "running"}
            }
            now = datetime.now(timezone.utc)
            automations = [
                automation for automation in tasks
                if include_inactive or automation.automation_id in active_ids or (
                    automation.active(now)
                    and (automation.next_run_at is not None or isinstance(automation.trigger, McpEventTrigger))
                )
            ]
            return sorted(automations, key=lambda automation: (
                automation.next_run_at is None,
                automation.next_run_at or datetime.max.replace(tzinfo=timezone.utc),
                automation.created_at,
                automation.automation_id,
            ))

    def create_automation(
        self, *, title: str, trigger: Trigger, prompt: str, workspace: str,
        origin_session_id: str, target_session_id: str, end_at: datetime | None = None,
        max_runs: int | None = None,
    ) -> Automation:
        task = Automation(
            str(uuid4()), trigger, AgentTurnAction(parse_automation_prompt_input(prompt)),
            str(Path(workspace).expanduser().resolve()), origin_session_id, target_session_id,
            parse_automation_title_input(title), end_at=end_at, max_runs=max_runs,
        )
        task.next_run_at = _initial_time(trigger, end_at, task.created_at)
        with self._lock, acquire_file_lock(self._write_lock, blocking=True):
            self.store.sync()
            self.store.append({"op": "create", "automation": automation_to_dict(task)})
        self._wake.set()
        return task

    def update_automation(
        self, automation_id: str, *,
        title: str | _Unset = _UNSET, prompt: str | _Unset = _UNSET,
        trigger: Trigger | _Unset = _UNSET, enabled: bool | _Unset = _UNSET,
        end_at: datetime | None | _Unset = _UNSET,
        max_runs: int | None | _Unset = _UNSET,
    ) -> Automation:
        with self._lock, acquire_file_lock(self._write_lock, blocking=True):
            task = self.get_automation(automation_id)
            updated = replace(task)
            if not isinstance(title, _Unset):
                updated.title = parse_automation_title_input(title)
            if not isinstance(prompt, _Unset):
                updated.action = AgentTurnAction(parse_automation_prompt_input(prompt))
            if not isinstance(trigger, _Unset) and trigger != task.trigger:
                if not isinstance(trigger, Trigger):
                    raise ValueError("trigger must be a supported trigger")
                updated.trigger = trigger
                updated.matched, updated.cursor, updated.truncated = False, None, False
                updated.trigger_error = None
            if not isinstance(enabled, _Unset):
                updated.enabled = parse_automation_enabled_input(enabled)
                if updated.enabled and not task.enabled and isinstance(updated.trigger, McpEventTrigger):
                    updated.trigger_error = None
            if not isinstance(end_at, _Unset):
                if end_at is not None:
                    if not isinstance(end_at, datetime):
                        raise ValueError("end_at must be a datetime or null")
                    _require_aware(end_at, "automation end_at")
                updated.end_at = end_at
            if not isinstance(max_runs, _Unset):
                updated.max_runs = parse_max_runs_input(max_runs)
            if updated.exhausted:
                updated.next_run_at = None
            elif updated.needs_rescheduling(task):
                updated.next_run_at = _initial_time(updated.trigger, updated.end_at, datetime.now(timezone.utc))
            self.store.append({"op": "update", "automation": automation_to_dict(updated)})
            self._wake.set()
            return updated

    def delete_automation(self, automation_id: str) -> None:
        with self._lock, acquire_file_lock(self._write_lock, blocking=True):
            self.get_automation(automation_id)
            self.store.append({"op": "delete", "automation_id": automation_id})
            self._wake.set()

    def next_occurrence(self, automation: Automation, after: datetime) -> datetime | None:
        _require_aware(after, "next occurrence after")
        return schedule.next_occurrence(automation.trigger, automation.end_at, after)

    def receive_events(self, subscription: Automation, events: list[dict], cursor: str | None,
                       truncated: bool = False, error: str | None = None) -> bool:
        """Commit an MCP batch and its cursor together before advancing the subscription."""
        key = subscription.automation_id
        with self._lock, acquire_file_lock(self._write_lock, blocking=True):
            self.store.sync()
            task = self.store.tasks.get(key)
            if not task or task.trigger != subscription.trigger or not task.active(datetime.now(timezone.utc)):
                return False
            # Keep the deduplication window for dispatched events independent of inbox depth.
            seen = set(self.store.recent[key])
            batch = []
            for event in events:
                if event["eventId"] not in seen and event["eventId"] not in self.store.pending_ids[key]:
                    seen.add(event["eventId"])
                    batch.append(event)
            state = {
                "cursor": task.cursor if error is not None else cursor,
                "truncated": truncated or task.truncated,
                "trigger_error": error,
            }
            if batch or any(getattr(task, name) != value for name, value in state.items()):
                self.store.append({"op": "receive", "automation_id": key, "state": state, "events": batch})
                if batch and key not in self._pending:
                    self._wake.set()
            return True

    def _check_probe(self, task: Automation, now: datetime) -> None:
        key = task.automation_id
        if key in self._checks or task.next_run_at is None or task.next_run_at > now:
            return
        if self._probe is not None and len(self._checks) < 2:
            future = self._workers.submit(self._probe, task)
            self._checks[key] = task, future
            future.add_done_callback(lambda _: self._wake.set())

    def _collect_probes(self, now: datetime) -> None:
        for key, (previous, future) in list(self._checks.items()):
            if not future.done():
                continue
            del self._checks[key]
            task = self.store.tasks.get(key)
            if not task or not task.active(now) or task.trigger != previous.trigger or task.next_run_at != previous.next_run_at:
                continue
            due = task.next_run_at
            assert due is not None and isinstance(task.trigger, ProbeTrigger)
            events = []
            try:
                matched, data = future.result()
            except Exception as exc:
                matched, error = task.matched, str(exc)
            else:
                error = None
                if matched and not task.matched:
                    events.append({"data": data, "timestamp": now.isoformat()})
            if matched != task.matched or error != task.trigger_error:
                state = {"matched": matched, "trigger_error": error}
                self.store.append({"op": "receive", "automation_id": key, "state": state, "events": events})
            task.next_run_at = schedule.next_probe_time(task.trigger, due, now, task.end_at)

    def _due(self, task: Automation, now: datetime) -> AutomationRun | None:
        key = task.automation_id
        upcoming = task.next_run_at
        missed = None
        events = []
        if isinstance(task.trigger, TimeTrigger):
            if upcoming is None or upcoming > now:
                return None
            due = upcoming
            missed = schedule.missed(task.trigger, due, now)
            if missed and isinstance(task.trigger, IntervalTrigger):
                candidate = schedule.next_after_missed_interval(task.trigger, due, now)
                upcoming = candidate if task.end_at is None or candidate <= task.end_at else None
            else:
                upcoming = self.next_occurrence(task, now if missed else due)
        else:
            if isinstance(task.trigger, ProbeTrigger):
                self._check_probe(task, now)
            if key in self._pending or not self.store.inbox.get(key):
                return None
            size = 0
            for event in self.store.inbox[key]:
                size += len(json.dumps(event, ensure_ascii=False))
                if events and (size > 32768 or len(events) >= 16):
                    break
                events.append(event)
            due = now

        run = AutomationRun(str(uuid4()), key, task.target_session_id, str(uuid4()), due, events=events)
        updated = replace(task, next_run_at=upcoming)
        if isinstance(task.trigger, OneShotTrigger):
            updated.enabled = False
        if missed or key in self._pending:
            run.status = "skipped"
            run.error = missed or "previous automation run is queued or running"
            run.finished_at = now
        elif self.runner is None:
            run.status, run.error, run.finished_at = "failed", "automation runner is unavailable", now
        else:
            updated.run_count += 1
            if updated.exhausted:
                updated.next_run_at = None
            if events:
                run.queued_action = task.action
            self._pending.add(key)
        self.store.append({"op": "dispatch", "automation": automation_to_dict(updated), "run": run_to_dict(run)})
        return run

    def poll_once(self, now: datetime | None = None) -> list[AutomationRun]:
        now = now or datetime.now(timezone.utc)
        _require_aware(now, "automation poll time")
        created = []
        subscriptions = []
        with self._lock, acquire_file_lock(self._write_lock, blocking=True):
            self.store.sync()
            self._collect_probes(now)
            for task in self.store.tasks.values():
                # A time occurrence exactly at end_at remains due across ordinary poll jitter.
                cutoff = task.next_run_at if isinstance(task.trigger, TimeTrigger) and task.next_run_at else now
                if not task.active(cutoff):
                    continue
                run = self._due(task, now)
                if run is not None:
                    created.append((task, run))
                current = self.store.tasks[task.automation_id]
                if isinstance(current.trigger, McpEventTrigger) and current.active(now):
                    subscriptions.append(current)
        if self.events is not None:
            self.events.sync(subscriptions, self.receive_events)
        for task, run in created:
            if run.status == "queued":
                self._submit(task, run)
        return [run for _, run in created]

    def _save_run(self, run: AutomationRun) -> None:
        self.store.sync()
        self.store.append({"op": "run", "run": run_to_dict(run)})

    def _submit(self, automation: Automation, run: AutomationRun) -> None:
        def started() -> None:
            with self._lock, acquire_file_lock(self._write_lock, blocking=True):
                run.status = "running"
                run.started_at = datetime.now(timezone.utc)
                self._save_run(run)

        def finished(future: Future[None]) -> None:
            with self._lock, acquire_file_lock(self._write_lock, blocking=True):
                if self._stop.is_set() and run.events and not run.started_at and future.cancelled():
                    # The queue belongs to this process. Resume undelivered events on restart.
                    self._pending.discard(automation.automation_id)
                    return
                try:
                    future.result()
                    run.status = "completed"
                except CancelledError:
                    run.status = "cancelled"
                except Exception as error:
                    run.status, run.error = "failed", str(error)
                run.finished_at = datetime.now(timezone.utc)
                self._pending.discard(automation.automation_id)
                self._save_run(run)
                if self.store.inbox.get(automation.automation_id):
                    self._wake.set()

        assert self.runner is not None
        try:
            future = self.runner(automation, run, started)
        except Exception as error:
            future = Future()
            future.set_exception(error)
        future.add_done_callback(finished)

    def _recover(self) -> None:
        queued = []
        with self._lock, acquire_file_lock(self._write_lock, blocking=True):
            self.store.sync()
            for run in self.store.runs.values():
                if run.status not in {"queued", "running"}:
                    continue
                task = self.store.tasks.get(run.automation_id)
                if run.status == "queued" and run.events and task and task.enabled and self.runner:
                    assert run.queued_action is not None
                    self._pending.add(task.automation_id)
                    queued.append((replace(task, action=run.queued_action), run))
                    continue
                run.status = "interrupted"
                run.error = "automation service stopped before the run finished"
                run.finished_at = datetime.now(timezone.utc)
                self._save_run(run)
        for task, run in queued:
            self._submit(task, run)

    def start(self, interval: float = 1.0) -> threading.Thread:
        def loop() -> None:
            try:
                while not self._stop.is_set():
                    if self._leader_lock is None and self._acquire_leader_lock():
                        self._recover()
                    if self._leader_lock is not None and not self._stop.is_set():
                        self.poll_once()
                    self._wake.wait(interval)
                    self._wake.clear()
            except OSError:
                logger.exception("AutomationService stopped due to a filesystem error for %s", self.path)
            finally:
                try:
                    if self.events is not None:
                        self.events.close()
                finally:
                    self._release_leader_lock()
        self._thread = threading.Thread(target=loop, name="nosis-automation", daemon=True)
        self._thread.start()
        return self._thread

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join()
        elif self.events is not None:
            self.events.close()
        self._workers.shutdown(cancel_futures=True)

    def _acquire_leader_lock(self) -> bool:
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        try:
            self._leader_lock = acquire_file_lock(lock_path)
        except BlockingIOError:
            return False
        return True

    def _release_leader_lock(self) -> None:
        handle = self._leader_lock
        self._leader_lock = None
        if handle is not None:
            handle.close()
