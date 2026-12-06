import errno
import tempfile
import time
import unittest
from concurrent.futures import Future
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from agent_core.file_lock import acquire_file_lock

from agent_core.scheduler import (
    AgentTurnAction,
    CronTrigger,
    IntervalTrigger,
    OneShotTrigger,
    Schedule,
    SchedulerService,
    _schedule_to_dict,
    parse_schedule_update_input,
)


class SchedulerServiceTest(unittest.TestCase):
    def test_parse_schedule_update_input_validates_the_complete_payload(self) -> None:
        changes = parse_schedule_update_input(
            {
                "title": "  New title  ",
                "prompt": "  updated prompt  ",
                "trigger": {"type": "interval", "seconds": 60},
                "enabled": False,
                "end_at": "2099-12-31T23:59:00+00:00",
            }
        )

        self.assertEqual(changes["title"], "New title")
        self.assertEqual(changes["prompt"], "updated prompt")
        self.assertEqual(changes["trigger"], IntervalTrigger(60))
        self.assertIs(changes["enabled"], False)
        self.assertEqual(
            changes["end_at"],
            datetime(2099, 12, 31, 23, 59, tzinfo=timezone.utc),
        )
        with self.assertRaisesRegex(
            ValueError, "unsupported schedule update field"
        ):
            parse_schedule_update_input({"unknown": True})

    def test_update_rejects_unknown_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            schedule = service.create_schedule(
                title="Scheduled task",
                trigger=IntervalTrigger(60),
                prompt="scheduled prompt",
                workspace=directory,
                origin_session_id="origin",
                schedule_session_id="scheduled-session",
            )

            with self.assertRaises(TypeError):
                service.update_schedule(schedule.schedule_id, unknown=True)

    def test_title_persists_and_updates_without_rescheduling(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "schedule.jsonl"
            service = SchedulerService(path)
            schedule = service.create_schedule(
                title="  Daily check  ", trigger=IntervalTrigger(60), prompt="full prompt",
                workspace=directory, origin_session_id="origin", schedule_session_id="scheduled-session",
            )
            self.assertEqual(SchedulerService(path).get_schedule(schedule.schedule_id).title, "Daily check")
            updated = service.update_schedule(schedule.schedule_id, title="  Renamed  ")
            self.assertEqual(updated.title, "Renamed")
            self.assertEqual(updated.next_run_at, schedule.next_run_at)
            self.assertEqual(updated.schedule_session_id, schedule.schedule_session_id)
            self.assertEqual(updated.action.prompt, schedule.action.prompt)
            for title in (None, 1, True, "", "  ", "x" * 81):
                with self.subTest(title=title), self.assertRaisesRegex(ValueError, "title must be"):
                    service.update_schedule(schedule.schedule_id, title=title)
            self.assertEqual(SchedulerService(path).get_schedule(schedule.schedule_id).title, "Renamed")

    def test_list_filters_inactive_plans_but_keeps_queued_and_running_work(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "schedule.jsonl"
            completions = []
            starts = []
            def runner(schedule, run, started):
                completion = Future()
                completions.append(completion)
                starts.append(started)
                return completion
            service = SchedulerService(path, runner=runner)
            now = datetime.now(timezone.utc)
            ids = {}
            for title, trigger, end_at in (
                ("upcoming", IntervalTrigger(60), None),
                ("paused", IntervalTrigger(60), None),
                ("exhausted", IntervalTrigger(60), now),
                ("expired", IntervalTrigger(60, now - timedelta(days=2)), now - timedelta(days=1)),
                ("once", OneShotTrigger(now), None),
            ):
                schedule = service.create_schedule(
                    title=title, trigger=trigger, end_at=end_at, prompt="work",
                    workspace=directory, origin_session_id="origin", schedule_session_id=title,
                )
                ids[title] = schedule.schedule_id
            service.update_schedule(ids["paused"], enabled=False)
            self.assertEqual({s.title for s in service.list_schedules()}, {"upcoming", "once"})
            self.assertEqual(len(service.list_schedules(include_inactive=True)), 5)
            service.poll_once(now + timedelta(milliseconds=10))
            self.assertFalse(service.get_schedule(ids["once"]).enabled)
            self.assertEqual(service.runs[0].status, "queued")
            # A reader in another process must observe active work from the Journal.
            reader = SchedulerService(path)
            self.assertEqual({s.title for s in reader.list_schedules()}, {"upcoming", "once"})
            starts[0]()
            self.assertEqual(reader.runs[0].status, "running")
            self.assertEqual({s.title for s in reader.list_schedules()}, {"upcoming", "once"})
            completions[0].set_result(None)
            self.assertEqual({s.title for s in reader.list_schedules()}, {"upcoming"})
            self.assertEqual(reader.get_schedule(ids["once"]).action.prompt, "work")
            self.assertEqual(len(reader.list_schedules(include_inactive=True)), 5)

    def test_list_uses_a_deterministic_order_for_tied_times(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            at = datetime(2099, 1, 1, tzinfo=timezone.utc)
            ids = []
            for index in range(3):
                schedule = service.create_schedule(
                    title=f"Task {index}", trigger=OneShotTrigger(at), prompt="work",
                    workspace=directory, origin_session_id="origin", schedule_session_id=str(index),
                )
                schedule.created_at = at - timedelta(days=1)
                service._append({"op": "update", "schedule": _schedule_to_dict(schedule)})
                ids.append(schedule.schedule_id)
            self.assertEqual([s.schedule_id for s in service.list_schedules()], sorted(ids))

    def test_update_normalizes_prompt_and_rejects_invalid_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            schedule = service.create_schedule(
                title="Scheduled task",
                trigger=IntervalTrigger(60),
                prompt="scheduled prompt",
                workspace=directory,
                origin_session_id="origin",
                schedule_session_id="scheduled-session",
            )

            updated = service.update_schedule(
                schedule.schedule_id, prompt="  updated prompt  "
            )
            self.assertEqual(updated.action.prompt, "updated prompt")
            with self.assertRaisesRegex(ValueError, "prompt must be"):
                service.update_schedule(schedule.schedule_id, prompt=" ")
            with self.assertRaisesRegex(ValueError, "enabled must be"):
                service.update_schedule(schedule.schedule_id, enabled=1)
            with self.assertRaisesRegex(ValueError, "schedule_id must be"):
                service.update_schedule(123, prompt="updated")  # type: ignore[arg-type]

    def test_create_normalizes_prompt_and_rejects_invalid_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")

            schedule = service.create_schedule(
                title="Scheduled task",
                trigger=IntervalTrigger(60),
                prompt="  scheduled prompt  ",
                workspace=directory,
                origin_session_id="origin",
                schedule_session_id="scheduled-session",
            )
            self.assertEqual(schedule.action.prompt, "scheduled prompt")
            with self.assertRaisesRegex(ValueError, "prompt must be"):
                service.create_schedule(
                    title="Scheduled task",
                    trigger=IntervalTrigger(60),
                    prompt=" ",
                    workspace=directory,
                    origin_session_id="origin",
                    schedule_session_id="other-session",
                )

    def test_cron_rejects_unknown_timezone_instead_of_falling_back_to_utc(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown IANA timezone"):
            CronTrigger("0 9 * * *", "Asia/Shangai")

    def test_absolute_times_require_an_explicit_timezone(self) -> None:
        with self.assertRaisesRegex(ValueError, "timezone offset"):
            OneShotTrigger(datetime(2099, 1, 1))

    def test_interval_supports_elapsed_seconds_and_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            start = datetime(2099, 1, 1, tzinfo=timezone.utc)
            for seconds in (30, 90, 90 * 60):
                schedule = service.create_schedule(
                    title="Scheduled task",
                    trigger=IntervalTrigger(seconds, start),
                    prompt="scheduled prompt",
                    workspace=directory,
                    origin_session_id="origin",
                    schedule_session_id="scheduled-session",
                )
                self.assertEqual(service.next_occurrence(schedule, start), start + timedelta(seconds=seconds))

    def test_cron_field_steps_are_anchored_to_each_hour(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            schedule = Schedule(
                title="Scheduled task",
                schedule_id="cron",
                trigger=CronTrigger("*/7 * * * *", "UTC"),
                action=AgentTurnAction("scheduled prompt"),
                workspace=directory,
                origin_session_id="origin",
                schedule_session_id="scheduled-session",
            )
            after = datetime(2099, 1, 1, 12, 1, tzinfo=timezone.utc)
            self.assertEqual(
                service.next_occurrence(schedule, after),
                datetime(2099, 1, 1, 12, 7, tzinfo=timezone.utc),
            )
            self.assertEqual(
                service.next_occurrence(
                    schedule, datetime(2099, 1, 1, 12, 55, tzinfo=timezone.utc)
                ),
                datetime(2099, 1, 1, 12, 56, tzinfo=timezone.utc),
            )
            self.assertEqual(
                service.next_occurrence(
                    schedule, datetime(2099, 1, 1, 12, 56, tzinfo=timezone.utc)
                ),
                datetime(2099, 1, 1, 13, 0, tzinfo=timezone.utc),
            )

    def test_utc_cron_does_not_require_tzdata(self) -> None:
        with patch("agent_core.scheduler.ZoneInfo", side_effect=ZoneInfoNotFoundError("tzdata unavailable")):
            trigger = CronTrigger("0 9 * * *")
            self.assertEqual(trigger.timezone, "UTC")

    def test_invalid_timezone_names_have_stable_errors(self) -> None:
        for name in ("", "../UTC"):
            with self.assertRaisesRegex(ValueError, "unknown IANA timezone"):
                CronTrigger("0 9 * * *", name)

    def test_missed_interval_skips_to_next_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(
                Path(directory) / "schedule.jsonl", runner=lambda schedule, run: None
            )
            start = datetime(2099, 1, 1, tzinfo=timezone.utc)
            schedule = service.create_schedule(
                title="Scheduled task",
                trigger=IntervalTrigger(1, start),
                prompt="scheduled prompt",
                workspace=directory,
                origin_session_id="origin",
                schedule_session_id="scheduled-session",
            )
            schedule.next_run_at = start
            service._append({"op": "update", "schedule": _schedule_to_dict(schedule)})
            now = start + timedelta(seconds=12)
            runs = service.poll_once(now)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0].status, "skipped")
            self.assertEqual(runs[0].error, "missed interval occurrence")
            self.assertEqual(service.schedules[0].next_run_at, start + timedelta(seconds=13))

    def test_cron_next_occurrence_uses_declared_timezone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            schedule = Schedule(
                title="Scheduled task",
                schedule_id="cron",
                trigger=CronTrigger("0 9 * * *", "Asia/Shanghai"),
                action=AgentTurnAction("scheduled prompt"),
                workspace=directory,
                origin_session_id="origin",
                schedule_session_id="scheduled-session",
            )

            self.assertEqual(
                service.next_occurrence(
                    schedule, datetime(2099, 1, 1, 0, 0, tzinfo=timezone.utc)
                ),
                datetime(2099, 1, 1, 1, 0, tzinfo=timezone.utc),
            )

    def test_due_schedule_without_a_runner_fails_instead_of_staying_running(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            now = datetime.now(timezone.utc)
            service.create_schedule(
                title="Scheduled task",
                trigger=OneShotTrigger(now),
                prompt="scheduled prompt",
                workspace=directory,
                origin_session_id="origin",
                schedule_session_id="scheduled-session",
            )

            run = service.poll_once(now)[0]

            self.assertEqual(run.status, "failed")
            self.assertEqual(run.error, "scheduled task runner is unavailable")
            self.assertIsNotNone(run.finished_at)

    def test_restart_marks_queued_and_running_runs_interrupted_without_replaying(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "schedule.jsonl"
            now = datetime.now(timezone.utc)

            def runner(schedule, run, started):
                if schedule.action.prompt == "started":
                    started()
                return Future()

            first = SchedulerService(path, runner=runner)
            for prompt in ("queued", "started"):
                first.create_schedule(
                    title="Scheduled task",
                    trigger=OneShotTrigger(now), prompt=prompt, workspace=directory,
                    origin_session_id="origin", schedule_session_id=prompt,
                )
            self.assertEqual({run.status for run in first.poll_once(now)}, {"queued", "running"})
            with path.open("ab") as file:
                file.write(b'{"op":"run","broken":"\xe4\xbd')

            calls = []
            second = SchedulerService(path, runner=lambda *args: calls.append(args))
            second.start(interval=0.01)
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if {run.status for run in second.runs} == {"interrupted"}:
                        break
                    time.sleep(0.01)
            finally:
                second.close()
            runs = {run.session_id: run for run in second.runs}
            self.assertEqual({run.status for run in runs.values()}, {"interrupted"})
            self.assertTrue(all(run.finished_at for run in runs.values()))
            self.assertIsNone(runs["queued"].started_at)
            self.assertIsNotNone(runs["started"].started_at)
            self.assertEqual(calls, [])

    def test_multiple_services_observe_new_schedules_but_only_one_polls(self) -> None:
        def runner(schedule, run, started):
            started()
            finished = Future()
            finished.set_result(None)
            return finished

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "schedule.jsonl"
            first = SchedulerService(path, runner=runner)
            second = SchedulerService(path, runner=runner)
            first_thread = first.start(interval=0.01)
            second_thread = second.start(interval=0.01)
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            now = datetime.now(timezone.utc)

            second.create_schedule(
                title="Scheduled task",
                trigger=OneShotTrigger(now),
                prompt="scheduled prompt",
                workspace=directory,
                origin_session_id="origin",
                schedule_session_id="scheduled-session",
            )

            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                runs = first.runs
                if runs:
                    break
                time.sleep(0.01)
            first.close()
            second.close()
            first_thread.join(1)
            second_thread.join(1)

            self.assertEqual(len(first.runs), 1)

    def test_leadership_can_transfer_after_the_owner_releases_its_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "schedule.jsonl"
            first, second = SchedulerService(path), SchedulerService(path)
            try:
                self.assertTrue(first._acquire_leader_lock())
                self.assertFalse(second._acquire_leader_lock())
                first._release_leader_lock()
                self.assertTrue(second._acquire_leader_lock())
            finally:
                first._release_leader_lock()
                second._release_leader_lock()

    def test_lock_filesystem_errors_propagate_without_claiming_leadership(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            with patch("agent_core.scheduler.acquire_file_lock", side_effect=PermissionError("denied")):
                with self.assertRaises(PermissionError):
                    service._acquire_leader_lock()
            self.assertIsNone(service._leader_lock)

    def test_lock_contention_is_silent_and_does_not_claim_leadership(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            with (
                patch("agent_core.scheduler.acquire_file_lock", side_effect=BlockingIOError("locked")),
                self.assertNoLogs("agent_core.scheduler", level="WARNING"),
            ):
                self.assertFalse(service._acquire_leader_lock())
            self.assertIsNone(service._leader_lock)

    def test_lock_filesystem_error_logs_once_and_stops_the_scheduler_thread(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            lock_path = service.path.with_suffix(service.path.suffix + ".lock")
            error = PermissionError(errno.EACCES, "denied", str(lock_path))
            with (
                patch("agent_core.scheduler.acquire_file_lock", side_effect=error) as acquire,
                patch.object(service, "poll_once") as poll,
                self.assertLogs("agent_core.scheduler", level="ERROR") as logs,
            ):
                thread = service.start(interval=0.01)
                try:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
                finally:
                    service.close()
                    thread.join(2)
            acquire.assert_called_once()
            poll.assert_not_called()
            self.assertEqual(len(logs.records), 1)
            self.assertIs(logs.records[0].exc_info[1], error)
            self.assertIn(str(service.path), logs.records[0].getMessage())
            self.assertEqual(logs.records[0].exc_info[1].filename, str(lock_path))
            self.assertIsNone(service._leader_lock)

    def test_poll_filesystem_error_releases_leadership_before_the_thread_exits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = SchedulerService(Path(directory) / "schedule.jsonl")
            with (
                patch.object(service, "poll_once", side_effect=OSError(errno.EIO, "write failed")) as poll,
                self.assertLogs("agent_core.scheduler", level="ERROR") as logs,
            ):
                thread = service.start(interval=0.01)
                try:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
                finally:
                    service.close()
                    thread.join(2)
            poll.assert_called_once()
            self.assertEqual(len(logs.records), 1)
            self.assertIn(str(service.path), logs.output[0])
            self.assertIsNone(service._leader_lock)
            with acquire_file_lock(service.path.with_suffix(service.path.suffix + ".lock")):
                pass


if __name__ == "__main__":
    unittest.main()
