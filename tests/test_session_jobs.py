import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agent_core import (
    Agent, AgentCancelled, AskUserTool, JobControlTool, JobManager, JsonlSessionStore,
    LLMResponse, Session, ToolCall, ToolCatalog, ToolExecutionContext, TurnControl, Workspace,
)
from tests.test_jobs import CONFIG, CONSOLIDATOR_PROMPT, JobGetWaiter, SequencedProvider
from tests.bridge_fixtures import BridgeTestCase, emitted, open_session_message
from agent_runtime.turn_runner import TurnResult


class SessionJobsTest(unittest.TestCase):
    def setUp(self):
        self.session = Session("session")
        self.jobs = JobManager(self.session, max_workers=1)
        self.release = threading.Event()
        self.entered = threading.Event()
        self.context = ToolExecutionContext(
            workspace=Workspace(Path(__file__).parent), session=self.session, jobs=self.jobs,
        )
        self.addCleanup(self.jobs.close)
        self.addCleanup(self.release.set)

    def submit(self, turn="first"):
        def run(job):
            self.entered.set()
            self.release.wait(5)
            job.cancellation.raise_if_cancelled()
            return "report from " + turn

        handle = self.jobs.submit("test", turn, run, details={})
        self.assertTrue(self.entered.wait(2))
        return handle

    def drain(self):
        return self.jobs.drain_terminal_state(datetime.now(timezone.utc))

    def replay(self):
        restored = Session(self.session.session_id)
        restored.journal = list(self.session.journal)
        for event in restored.journal:
            restored.apply_event(event)
        return restored

    def test_illegal_transitions_never_reach_the_sink_or_change_projection(self):
        writes = []
        self.session.attach_journal_sink(writes.extend)
        self.session.begin_turn("origin")
        self.session.job_submitted("job", "shell", "origin", details={})

        def finish(status):
            self.session.job_finished(
                "job", "shell", status, turn_id="origin", elapsed_seconds=1,
                progress=None, result_summary=None, result_content="output",
            )

        for invalid in (
            lambda: self.session.begin_turn("overlap"),
            lambda: self.session.finish_turn("completed", "missing"),
            lambda: self.session.finish_turn("running"),
            lambda: self.session.job_submitted("job", "shell", "origin", details={}),
            lambda: self.session.job_started("missing", "shell", "origin"),
            lambda: self.session.job_started("job", "other", "origin"),
            lambda: self.session.job_result_available("job", "early", {}, "origin"),
            lambda: finish("completed"),
        ):
            with self.assertRaises(ValueError):
                invalid()
        self.assertEqual(len(writes), 2)
        self.assertEqual(self.session.journal, writes)
        self.assertEqual(self.session.current_turn_id, "origin")
        self.assertEqual(self.session.jobs["job"].status, "submitted")

        self.session.finish_turn("completed")
        self.session.begin_turn("recipient")
        with self.assertRaises(ValueError):
            self.session.job_started("job", "shell", "recipient")
        self.session.job_started("job", "shell", "origin")
        finish("completed")
        self.assertTrue(self.drain())
        before = len(writes)
        for invalid in (
            lambda: self.session.finish_turn("failed", "origin"),
            lambda: self.session.job_started("job", "shell", "origin"),
            lambda: finish("failed"),
            lambda: self.session.job_result_available("job", "late", {}, "origin"),
            lambda: self.session.add_item("user", "duplicate", job_ids=("job",)),
        ):
            with self.assertRaises(ValueError):
                invalid()
        self.assertEqual(len(writes), before)
        self.assertEqual(self.session.journal, writes)
        self.assertEqual(self.session.turns["origin"].status, "completed")
        self.assertEqual(self.session.jobs["job"].status, "completed")
        self.assertTrue(self.session.jobs["job"].delivered)

    def test_replay_rejects_illegal_edges_and_repeated_delivery(self):
        self.session.begin_turn("origin")
        self.session.job_submitted("job", "test", "origin", details={})
        self.session.job_started("job", "test", "origin")
        self.session.job_result_available("job", "one", "part", "origin")
        start, submit, running, result = self.session.journal
        self.assertTrue(self.drain())
        replayed = self.replay()
        for event in (
            start, submit, running, result, self.session.journal[-1],
            replace(start, event_type="turn_failed", payload={"status": "completed"}),
            replace(running, event_type="job_failed", payload={**running.payload, "status": "completed"}),
        ):
            with self.assertRaises(ValueError):
                replayed.apply_event(event)
        self.assertEqual(len(replayed.items), 1)
        self.assertFalse(replayed.pending_job_results())
        self.assertEqual(replayed.jobs["job"].status, "running")
        self.assertEqual(replayed.current_turn_id, "origin")

    def test_recovery_commit_failure_leaves_running_state_intact(self):
        self.session.begin_turn("origin")
        self.session.job_submitted("job", "test", "origin", details={})
        with patch.object(self.session, "_sink", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.session.recover()
        self.assertEqual(self.session.current_turn_id, "origin")
        self.assertEqual(self.session.jobs["job"].status, "submitted")
        self.assertEqual(len(self.session.recover()), 2)
        self.assertIsNone(self.session.current_turn_id)
        self.assertFalse(self.session.recover())
        self.assertEqual(self.replay().pending_job_results(), self.session.pending_job_results())

    def test_job_runs_across_turns_and_cancelled_turn_does_not_cancel_it(self):
        self.session.begin_turn("first")
        handle = self.submit()
        self.session.finish_turn("completed")
        control = TurnControl()
        provider = SequencedProvider((LLMResponse("cancelled reply"), LLMResponse("collected")))
        agent = Agent(
            provider, self.session, "system", CONSOLIDATOR_PROMPT, CONFIG,
            ToolCatalog(()).select((), self.context), self.context,
        )
        with self.assertRaises(AgentCancelled):
            agent.run("another request", turn_id="second", turn_control=control,
                      on_event=lambda event: control.cancel())
        self.assertEqual(self.session.turns["second"].status, "cancelled")
        self.assertEqual(self.jobs.get(handle.job_id).status, "running")
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        agent.run("collect", turn_id="third")
        messages = [item for item in self.session.items if item.origin == "job_result"]
        self.assertEqual(len(messages), 1)
        self.assertIn("origin_turn_id: first", messages[0].content)
        self.assertIn("report from first", str(provider.requests[-1]))
        self.assertTrue(self.session.jobs[handle.job_id].delivered)

    def test_model_failure_preserves_background_execution(self):
        self.session.begin_turn("first")
        handle = self.submit()
        self.session.finish_turn("completed")
        provider = SequencedProvider(())
        agent = Agent(
            provider, self.session, "system", CONSOLIDATOR_PROMPT, CONFIG,
            ToolCatalog(()).select((), self.context), self.context,
        )
        with patch.object(provider, "stream", side_effect=RuntimeError("provider failed")):
            with self.assertRaises(Exception):
                agent.run("next", turn_id="second")
        self.assertEqual(self.session.turns["second"].status, "failed")
        self.assertEqual(self.jobs.get(handle.job_id).status, "running")

    def test_completed_result_survives_restart_and_is_delivered_once(self):
        self.session.begin_turn("first")
        handle = self.submit()
        self.session.finish_turn("completed")
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        self.assertFalse(any(item.origin == "job_result" for item in self.session.items))
        with tempfile.TemporaryDirectory() as directory:
            store = JsonlSessionStore(Path(directory), group_by_workspace=False)
            store.append_events(self.session.session_id, self.session.journal)
            restored = store.load(self.session.session_id)
            jobs = JobManager(restored)
            try:
                restored.begin_turn("second")
                self.assertTrue(jobs.drain_terminal_state(datetime.now(timezone.utc)))
                self.assertFalse(jobs.drain_terminal_state(datetime.now(timezone.utc)))
                delivery = restored.journal[-1]
                self.assertEqual(delivery.event_type, "message_appended")
                self.assertEqual(delivery.turn_id, "second")
                self.assertEqual(delivery.payload["job_ids"], [handle.job_id])
                self.assertFalse(restored.items[-1].is_user_authored)
                self.assertTrue(restored.jobs[handle.job_id].delivered)
                self.assertIsNone(restored.jobs[handle.job_id].result_content)
                store.append_events(restored.session_id, restored.journal[len(self.session.journal):])
            finally:
                jobs.close()
            replayed = store.load(self.session.session_id)
            self.assertTrue(replayed.jobs[handle.job_id].delivered)
            replayed.begin_turn("third")
            self.assertFalse(replayed.deliver_job_results(datetime.now(timezone.utc)))
            self.assertEqual(len([item for item in replayed.items if item.origin == "job_result"]), 1)

    def test_failed_delivery_leaves_result_pending_for_retry(self):
        self.session.begin_turn("first")
        handle = self.submit()
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        with patch.object(self.session, "_sink", side_effect=OSError("journal unavailable")):
            with self.assertRaises(OSError):
                self.drain()
        self.assertFalse(self.session.jobs[handle.job_id].delivered)
        self.assertFalse(any(item.origin == "job_result" for item in self.session.items))
        self.assertTrue(self.drain())
        self.assertFalse(self.drain())

    def test_restart_after_partial_delivery_only_appends_missing_results(self):
        self.session.begin_turn("origin")
        self.session.job_submitted("job", "test", "origin", details={})
        self.session.job_started("job", "test", "origin")
        for result_id in ("one", "two"):
            self.session.job_result_available("job", result_id, result_id, "origin")
        self.session.job_finished(
            "job", "test", "completed", turn_id="origin", result_content="done",
            progress=None, elapsed_seconds=1, result_summary=None,
        )
        self.session.finish_turn("completed")
        self.session.begin_turn("delivery", source="job_result")
        with tempfile.TemporaryDirectory() as directory:
            store = JsonlSessionStore(Path(directory), group_by_workspace=False)
            store.append_events("session", self.session.journal)
            with store.open_journal("session") as append:
                def crash_on_second_update(events):
                    if len(self.session.items) == 2:
                        raise OSError("delivery interrupted")
                    append(events)

                self.session.attach_journal_sink(crash_on_second_update)
                with self.assertRaises(OSError):
                    self.drain()
            restored = store.load("session")
            self.assertEqual(len(restored.items), 2)
            self.assertEqual(restored.jobs["job"].pending_results, {"two": "two"})
            self.assertIsNone(restored.jobs["job"].result_content)
            restored.begin_turn("resumed", source="job_result")
            self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
            self.assertEqual(len(restored.items), 3)
            self.assertEqual(restored.jobs["job"].delivered_result_ids, {"one", "two"})
            self.assertTrue(restored.jobs["job"].delivered)

    def test_result_finishing_after_last_safe_point_waits_for_next_turn(self):
        self.session.begin_turn("first")
        handle = self.submit()
        self.assertFalse(self.drain())
        self.session.finish_turn("completed")
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        self.session.begin_turn("second")
        self.assertTrue(self.drain())
        self.assertTrue(self.session.jobs[handle.job_id].delivered)

    def test_worker_journal_failure_is_surfaced_before_another_turn(self):
        self.session.begin_turn("first")
        self.submit()

        def write(events):
            if any(event.event_type == "job_completed" for event in events):
                raise OSError("terminal state could not be saved")

        self.session.attach_journal_sink(write)
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        with self.assertRaisesRegex(OSError, "terminal state"):
            self.jobs.ensure_available()
        with self.assertRaises(OSError):
            self.jobs.close()
        self.session.attach_journal_sink(None)

    def test_drain_without_an_active_turn_does_not_change_history(self):
        self.session.begin_turn("first")
        handle = self.submit()
        self.session.finish_turn("completed")
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        self.assertFalse(self.drain())
        self.assertFalse(self.session.jobs[handle.job_id].delivered)
        self.assertFalse(any(item.origin == "job_result" for item in self.session.items))

    def test_interrupted_job_is_delivered_once_after_recovery(self):
        self.session.begin_turn("first")
        self.session.job_submitted("lost", "shell", "first", details={})
        restored = self.replay()
        restored.recover()
        restored.begin_turn("second")
        self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
        self.assertIn("status: interrupted", restored.items[-1].content)
        self.assertFalse(restored.deliver_job_results(datetime.now(timezone.utc)))

    def test_get_timeout_returns_running_snapshot_without_cancelling(self):
        self.session.begin_turn("first")
        handle = self.submit()
        arguments = {"action": "get", "job_id": handle.job_id}
        with patch("agent_core.jobs.Event") as event:
            for options in ({}, {"timeout_ms": 0}):
                result = JobControlTool().execute(arguments | options, self.context)
                self.assertEqual(result["job"]["status"], "running")
            event.assert_not_called()
        result = JobControlTool().execute(arguments | {"timeout_ms": 20}, self.context)
        self.assertEqual(result["job"]["status"], "running")
        self.assertFalse(result["job"]["cancel_requested"])
        self.assertGreaterEqual(result["job"]["elapsed_seconds"], 0.015)

    def test_steering_interrupts_get_and_reaches_next_model_request_once(self):
        self.session.begin_turn("first")
        handle = self.submit()
        self.session.finish_turn("completed")
        control = TurnControl()
        call = ToolCall("get", "job_control", {"action": "get", "job_id": handle.job_id, "timeout_ms": 900_000})
        provider = SequencedProvider((LLMResponse(None, tool_calls=(call,)), LLMResponse("updated")))
        agent = Agent(
            provider, self.session, "system", CONSOLIDATOR_PROMPT, CONFIG,
            ToolCatalog((JobControlTool(),)).select(("job_control",), self.context), self.context,
        )
        waiter = JobGetWaiter()
        with patch("agent_core.jobs.Event", return_value=waiter), ThreadPoolExecutor(1) as pool:
            result = pool.submit(agent.run, "start", turn_id="second", turn_control=control)
            self.assertTrue(waiter.entered.wait(2))
            self.assertTrue(control.steer("new", "change direction"))
            result.result(timeout=2)
        self.assertIn("change direction", str(provider.requests[1]))
        self.assertEqual(
            [anchor.content for anchor in self.session.user_anchors if anchor.source == "steering"],
            ["change direction"],
        )
        snapshot = self.jobs.get(handle.job_id)
        self.assertEqual(snapshot.status, "running")
        self.assertFalse(snapshot.cancel_requested)

    def test_already_pending_steering_short_circuits_get_without_draining(self):
        self.session.begin_turn("first")
        handle = self.submit()
        control = TurnControl()
        self.assertTrue(control.steer("new", "change direction"))
        snapshot = self.jobs.get(handle.job_id, timeout_ms=900_000, cancellation=control)
        self.assertEqual(snapshot.status, "running")
        self.assertEqual([steer.steer_id for steer in control.drain_steering()], ["new"])

    def test_cancelling_bounded_get_leaves_job_running(self):
        self.session.begin_turn("first")
        handle = self.submit()
        control = TurnControl()
        waiter = JobGetWaiter()
        with patch("agent_core.jobs.Event", return_value=waiter), ThreadPoolExecutor(1) as pool:
            result = pool.submit(
                JobControlTool().execute,
                {"action": "get", "job_id": handle.job_id, "timeout_ms": 5000},
                replace(self.context, cancellation=control),
            )
            self.assertTrue(waiter.entered.wait(2))
            control.cancel()
            with self.assertRaises(AgentCancelled):
                result.result(timeout=2)
        self.assertEqual(self.jobs.get(handle.job_id).status, "running")

    def test_bounded_get_returns_snapshot_and_result_remains_for_safe_point(self):
        self.session.begin_turn("first")
        handle = self.submit()
        self.release.set()
        result = JobControlTool().execute({"action": "get", "job_id": handle.job_id, "timeout_ms": 2000}, self.context)
        self.assertEqual(result["job"]["status"], "completed")
        self.assertNotIn("report from", str(result))
        self.assertTrue(self.drain())
        self.assertIn("report from first", self.session.items[-1].content)


class SessionJobRuntimeTest(BridgeTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bridge, self.output = self.make_bridge([], root)
        self.enterContext(patch.object(self.bridge, "_start_reader"))
        self.bridge.open_session(open_session_message(root, session_id="session"))
        self.plane = self.bridge.host.planes.ensure(self.bridge.host.sessions)
        self.session = self.bridge.host.sessions.session
        self.jobs = self.bridge.host.sessions.jobs
        self.context = self.plane.agent._execution_context
        self.requested = threading.Event()
        send = self.bridge._send

        def observe(message):
            send(message)
            if message["type"] in {"approval_request", "user_question"}:
                self.requested.set()

        self.bridge._send = observe

    def submit_interaction(self, kind="approval"):
        turn_id = self.session.begin_turn("first")

        def run(job):
            context = replace(self.context, job_id=job.job_id,
                              origin_turn_id=job.origin_turn_id, cancellation=job.cancellation)
            return self.bridge.request_permission("background command", context=context)

        if kind == "question":
            result = AskUserTool().execute(
                {"questions": [{
                    "id": "q1", "question": "Continue?",
                    "options": [{"id": "yes", "label": "Yes"}],
                }]},
                self.context,
            )
            handle = self.jobs.get(result["job_id"])
        else:
            handle = self.jobs.submit("subagent", turn_id, run, details={})
        self.assertTrue(self.requested.wait(2))
        self.session.finish_turn("completed")
        return handle

    def test_background_approval_survives_origin_turn_finish_and_next_turn_cancel(self):
        handle = self.submit_interaction()
        self.bridge._on_turn_finish("first", TurnResult("completed"))
        request = self.bridge._approval
        self.assertIsNotNone(request)
        self.assertEqual(request["turn_id"], "first")
        self.assertEqual(request["job_id"], handle.job_id)
        self.assertEqual(request["session_id"], self.session.session_id)
        self.assertIsNone(self.bridge.host.turns.turn_id)
        self.assertTrue(self.bridge.host.busy)
        self.assertEqual(emitted(self.output)[-1]["runtime"]["jobs"][0]["job_id"], handle.job_id)
        control = TurnControl()
        self.bridge.host.turns.turn_id = "second"
        self.bridge.host.turns.control = control
        self.bridge.submit({"type": "cancel", "turn_id": "second"})
        self.assertTrue(control.cancelled)
        self.assertEqual(self.jobs.get(handle.job_id).status, "running")
        self.bridge.submit({"type": "approval_response", "request_id": request["request_id"], "approved": True})
        self.jobs.wait_for_idle(timeout=2)
        self.assertEqual(self.jobs.get(handle.job_id).status, "completed")
        self.assertIsNone(self.bridge._approval)
        self.bridge.host.turns.turn_id = None
        self.bridge.host.turns.control = None
        # The completed result wakes a queued Turn that will consume it.
        self.assertTrue(self.bridge.host.busy)
        self.assertEqual([job.job_id for job in self.session.pending_job_results()], [handle.job_id])

    def test_background_interaction_preserves_runtime_phase(self):
        for phase in ("starting", "failed"):
            with self.subTest(phase=phase):
                self.bridge._phase = phase
                self.requested.clear()
                handle = self.submit_interaction()
                self.assertEqual(self.bridge._phase, phase)
                self.jobs.cancel(handle.job_id)
                self.jobs.wait_for_idle(timeout=2)
                self.assertEqual(self.bridge._phase, phase)

    def test_job_cancellation_releases_its_approval_or_question(self):
        for kind in ("approval", "question"):
            with self.subTest(kind=kind):
                self.requested.clear()
                handle = self.submit_interaction(kind)
                self.jobs.cancel(handle.job_id)
                self.jobs.wait_for_idle(timeout=2)
                self.assertEqual(self.jobs.get(handle.job_id).status, "cancelled")
                self.assertIsNone(self.bridge._approval)
                self.assertIsNone(self.bridge._question)
                self.assertEqual(self.bridge._interactions, {})

    def test_cancelled_queued_interaction_does_not_wait_for_another_jobs_approval(self):
        first = self.submit_interaction()

        def run(job):
            return self.bridge.request_permission(
                "queued command", context=replace(self.context, job_id=job.job_id,
                origin_turn_id=job.origin_turn_id, cancellation=job.cancellation),
            )

        queued = self.jobs.submit("subagent", "first", run, details={})
        self.jobs.cancel(queued.job_id)
        self.assertEqual(self.jobs.get(queued.job_id, timeout_ms=2000).status, "cancelled")
        self.assertEqual(self.jobs.get(first.job_id).status, "running")
        self.assertEqual(self.bridge._approval["job_id"], first.job_id)
        self.assertEqual(len([event for event in emitted(self.output) if event["type"] == "approval_request"]), 1)

    def test_plane_rebuild_stops_old_jobs_and_retains_session_delivery(self):
        self.session.begin_turn("first")
        entered = threading.Event()
        release = threading.Event()

        def run(job):
            job.cancellation.subscribe(release.set)
            entered.set()
            release.wait(5)
            job.cancellation.raise_if_cancelled()
            return "unused"

        handle = self.jobs.submit("test", "first", run, details={})
        self.assertTrue(entered.wait(2))
        self.session.finish_turn("completed")
        new_plane = self.bridge.host.planes.ensure(self.bridge.host.sessions, force=True)
        self.assertIsNot(new_plane, self.plane)
        self.assertIs(new_plane.jobs, self.jobs)
        self.assertEqual(self.jobs.get(handle.job_id).status, "cancelled")
        self.assertFalse(self.bridge.host.busy)
        self.session.begin_turn("second")
        self.assertTrue(self.jobs.drain_terminal_state(datetime.now(timezone.utc)))
        self.assertIn(handle.job_id, self.session.items[-1].content)

    def test_shutdown_persists_cancellation_for_delivery_after_restart(self):
        self.session.begin_turn("first")
        entered = threading.Event()
        released = threading.Event()

        def run(job):
            job.cancellation.subscribe(released.set)
            entered.set()
            released.wait(5)
            job.cancellation.raise_if_cancelled()

        handle = self.jobs.submit("test", "first", run, details={})
        self.assertTrue(entered.wait(2))
        self.session.finish_turn("completed")
        store = self.bridge.host.sessions.store
        self.bridge.close()
        restored = store.load(self.session.session_id)
        self.assertEqual(restored.jobs[handle.job_id].status, "cancelled")
        self.assertFalse(restored.jobs[handle.job_id].delivered)
        restored.begin_turn("second")
        self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
        self.assertIn(handle.job_id, restored.items[-1].content)


class ResultWakeupTest(BridgeTestCase):
    """Results arriving after the last safe point wake one Turn to consume them."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bridge, self.output = self.make_bridge([], root)
        self.enterContext(patch.object(self.bridge, "_start_reader"))
        self.bridge.open_session(open_session_message(root, session_id="session"))
        self.session = self.bridge.host.sessions.session
        self.jobs = self.bridge.host.sessions.jobs
        self.release = threading.Event()
        self.entered = threading.Event()
        self.addCleanup(self.release.set)
        self.session.begin_turn("first")

    def submit(self, name):
        def run(job):
            self.entered.set()
            self.release.wait(5)
            return "report from " + name

        return self.jobs.submit("test", "first", run, details={})

    def run_queued_wakeup(self):
        checks = []

        def record(*args, **kwargs):
            checks.append((args, kwargs))
            return TurnResult("completed")

        with patch.object(self.bridge.host, "run_turn", side_effect=record):
            self.bridge.host._work.get_nowait()()
        return checks

    def test_queued_results_start_one_turn_without_user_input(self):
        first = self.submit("first")
        self.assertTrue(self.entered.wait(2))
        self.session.finish_turn("completed")
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        self.assertTrue(self.bridge.host.busy)
        checks = self.run_queued_wakeup()
        self.assertEqual(len(checks), 1)
        (_, text), options = checks[0]
        self.assertIsNone(text)
        self.assertEqual(options["input_source"], "job_result")
        # The result Turn inherits interactivity from its origin Turn.
        self.assertTrue(options["interactive"])
        self.assertEqual(
            [job.job_id for job in self.session.pending_job_results()],
            [first.job_id],
        )
        self.assertTrue(self.bridge.host._work.empty())

    def test_session_switch_discards_stale_check_and_reopening_reschedules_it(self):
        self.submit("first")
        self.session.finish_turn("completed")
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        host = self.bridge.host
        workspace = host.sessions.workspace.path
        host.open_session(workspace, "other")
        self.assertFalse(host.busy)
        self.assertFalse(self.run_queued_wakeup())
        host.open_session(workspace, "session")
        host.open_session(workspace, "session")
        self.assertTrue(host.busy)
        self.assertEqual(len(self.run_queued_wakeup()), 1)
        self.assertTrue(host._work.empty())

    def test_failed_start_does_not_acknowledge_pending_results_or_spin(self):
        handle = self.submit("first")
        self.session.finish_turn("completed")
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        host = self.bridge.host
        with patch.object(host.planes, "ensure", side_effect=RuntimeError("startup failed")):
            host._work.get_nowait()()
        self.assertEqual(emitted(self.output)[-1]["type"], "turn_failed")
        self.assertFalse(host.busy)
        self.assertTrue(host._work.empty())
        workspace = host.sessions.workspace.path
        host.open_session(workspace, "other")
        host.open_session(workspace, "session")
        self.assertEqual([job.job_id for job in host.sessions.session.pending_job_results()], [handle.job_id])
        self.assertEqual(len(self.run_queued_wakeup()), 1)

    def test_active_turn_consumption_makes_queued_check_a_noop(self):
        self.submit("first")
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        self.assertTrue(self.jobs.drain_terminal_state(datetime.now(timezone.utc)))
        self.session.finish_turn("completed")
        self.assertFalse(self.run_queued_wakeup())
        self.assertFalse(self.bridge.host.busy)

    def test_one_wakeup_collects_every_pending_result(self):
        first = self.submit("first")
        second = self.submit("second")
        self.assertTrue(self.entered.wait(2))
        self.session.finish_turn("completed")
        self.release.set()
        self.jobs.wait_for_idle(timeout=2)
        checks = self.run_queued_wakeup()
        self.assertEqual(len(checks), 1)
        self.assertEqual(
            [job.job_id for job in self.session.pending_job_results()],
            [first.job_id, second.job_id],
        )
        self.assertTrue(self.bridge.host._work.empty())
