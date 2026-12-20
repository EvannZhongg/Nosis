import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_core import Agent, AskUserTool, JobControlTool, JobManager, JobResult, LLMResponse, Session, ToolCall, ToolCatalog, TurnControl
from agent_runtime.turn_runner import TurnResult
from agent_core.tool_result import ToolResultNormalizer
from tests.bridge_fixtures import BridgeTestCase, emitted, open_session_message
from tests.test_jobs import CONFIG, CONSOLIDATOR_PROMPT, JobGetWaiter, SequencedProvider


class BackgroundQuestionsTest(BridgeTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bridge, self.output = self.make_bridge([], root)
        self.enterContext(patch.object(self.bridge, "_start_reader"))
        self.bridge.open_session(open_session_message(root, session_id="questions"))
        plane = self.bridge.host.planes.ensure(self.bridge.host.sessions)
        self.session = self.bridge.host.sessions.session
        self.jobs = self.bridge.host.sessions.jobs
        self.session.begin_turn("first")
        self.control = TurnControl()
        base = plane.agent._tools.context
        self.context = replace(base, invocation=replace(base.invocation, cancellation=self.control))

    def ask(self, question="Choose?"):
        return AskUserTool().execute(
            {
                "questions": [
                    {
                        "id": "q1",
                        "multiple": False,
                        "question": question,
                        "options": [{"id": "yes", "label": "Yes"}],
                        "allow_free_text": True,
                    }
                ]
            },
            self.context,
        )

    def answer(self, **answer):
        request = self.bridge._question
        self.bridge.submit(
            {
                "type": "user_question_response",
                "request_id": request["request_id"],
                "answer": {
                    "question_id": "q1",
                    **(
                        {"option_ids": [answer["option_id"]]}
                        if "option_id" in answer
                        else {"text": answer["text"]}
                    ),
                },
            }
        )

    def drain(self):
        return self.jobs.drain_terminal_state(datetime.now(timezone.utc))

    def test_one_job_delivers_answers_and_single_question_cancellation_incrementally(
        self,
    ):
        questions = [
            {
                "id": name,
                "question": f"{name}?",
                "allow_free_text": True,
                "options": [{"id": "a", "label": name}],
            }
            for name in ("first", "second", "third")
        ]
        handle = AskUserTool().execute({"questions": questions}, self.context)
        self.assertEqual(len(self.jobs.list()), 1)
        self.assertEqual(
            {item.context.invocation.job_id for item in self.bridge._interactions.values()},
            {handle["job_id"]},
        )
        self.assertEqual(self.bridge._question["progress"], {"current": 1, "total": 3})
        first_request = self.bridge._question["request_id"]
        self.bridge.submit(
            {
                "type": "user_question_response",
                "request_id": first_request,
                "answer": {"question_id": "first", "option_ids": ["a"]},
            }
        )
        self.assertEqual(self.jobs.get(handle["job_id"], timeout_ms=2000).status, "running")
        self.assertTrue(self.drain())
        self.assertFalse(self.session.jobs[handle["job_id"]].delivered)
        self.assertEqual(len(self.session.user_anchors), 1)
        self.assertIn("first?", self.session.user_anchors[0].content)
        self.assertNotIn("second?", self.session.user_anchors[0].content)
        self.assertEqual(self.bridge._question["question"]["id"], "second")
        self.assertEqual(
            self.bridge._runtime_snapshot()["question"]["progress"],
            {"current": 2, "total": 3},
        )
        self.assertEqual(self.bridge._question["job_id"], handle["job_id"])
        second_request = self.bridge._question["request_id"]
        self.bridge.submit(
            {"type": "user_question_cancel", "request_id": second_request}
        )
        self.assertEqual(self.jobs.get(handle["job_id"]).status, "running")
        self.assertTrue(self.drain())
        self.assertIn(
            "User cancelled this question", self.session.user_anchors[-1].content
        )
        self.assertEqual(self.bridge._question["question"]["id"], "third")
        self.assertEqual(self.bridge._question["progress"], {"current": 3, "total": 3})
        self.bridge.submit(
            {
                "type": "user_question_response",
                "request_id": first_request,
                "answer": {"question_id": "first", "text": "duplicate"},
            }
        )
        self.bridge.submit(
            {"type": "user_question_cancel", "request_id": second_request}
        )
        self.assertEqual(self.jobs.get(handle["job_id"]).status, "running")
        self.bridge.submit(
            {
                "type": "user_question_response",
                "request_id": self.bridge._question["request_id"],
                "answer": {
                    "question_id": "third",
                    "option_ids": ["a"],
                    "text": "details",
                },
            }
        )
        self.assertEqual(self.jobs.get(handle["job_id"]).status, "completed")
        self.assertEqual(
            self.jobs.get(handle["job_id"]).result_summary,
            {"answered": 2, "cancelled": 1, "total": 3},
        )
        self.assertIsNone(self.bridge._question)
        self.assertTrue(self.drain())
        self.assertFalse(self.drain())
        self.assertTrue(self.session.jobs[handle["job_id"]].delivered)
        self.assertEqual(len(self.session.user_anchors), 3)
        self.assertEqual(
            sum(
                "User selected: a (first)" in str(item.content)
                for item in self.session.items
            ),
            1,
        )
        self.assertIn("User answer: details", self.session.user_anchors[-1].content)

    def test_partial_answer_survives_restart_before_the_remaining_questions_finish(
        self,
    ):
        handle = AskUserTool().execute(
            {
                "questions": [
                    {
                        "id": name,
                        "question": name,
                        "options": [{"id": "a", "label": "A"}],
                    }
                    for name in ("first", "second")
                ]
            },
            self.context,
        )
        self.bridge.submit(
            {
                "type": "user_question_response",
                "request_id": self.bridge._question["request_id"],
                "answer": {"question_id": "first", "option_ids": ["a"]},
            }
        )
        restored = Session(self.session.session_id)
        for event in self.session.journal:
            restored.apply_event(event)
            restored.journal.append(event)
        restored.recover()
        restored.begin_turn("resumed")
        self.assertEqual(restored.jobs[handle["job_id"]].status, "interrupted")
        self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
        self.assertEqual(len(restored.user_anchors), 1)
        self.assertIn("Question [first]", restored.user_anchors[0].content)
        self.assertFalse(restored.deliver_job_results(datetime.now(timezone.utc)))

    def test_cancel_cannot_skip_a_question_before_it_is_displayed(self):
        handle = AskUserTool().execute(
            {"questions": [
                {"id": name, "question": name, "options": [{"id": "a", "label": "A"}]}
                for name in ("first", "second")
            ]},
            self.context,
        )
        first, second = self.bridge._interactions
        self.bridge.submit({"type": "user_question_cancel", "request_id": second})
        self.assertEqual(self.bridge._question["request_id"], first)
        self.assertFalse(self.drain())
        self.bridge.submit({"type": "user_question_cancel", "request_id": first})
        self.assertEqual(self.bridge._question["request_id"], second)
        self.assertEqual(self.jobs.get(handle["job_id"]).progress["cancelled"], 1)

    def test_user_can_cancel_a_question_without_cancelling_the_turn(self):
        first, second = self.ask("first"), self.ask("second")
        request_id = self.bridge._question["request_id"]
        self.bridge.host.turns.turn_id = "first"
        self.bridge.host.turns.control = self.control
        self.bridge.submit({"type": "user_question_cancel", "request_id": request_id})
        self.assertEqual(self.jobs.get(first["job_id"]).status, "completed")
        self.assertEqual(self.jobs.get(second["job_id"]).status, "running")
        self.assertEqual(self.bridge._question["progress"], {"current": 1, "total": 1})
        self.assertEqual(self.bridge._question["job_id"], second["job_id"])
        self.assertFalse(self.bridge.host.turns.control.cancelled)
        self.bridge.submit({"type": "user_question_cancel", "request_id": request_id})
        self.bridge.submit({"type": "user_question_cancel", "request_id": "unknown"})
        self.assertEqual(self.jobs.get(second["job_id"]).status, "running")
        self.assertTrue(self.drain())
        self.assertEqual(len(self.session.user_anchors), 1)
        self.assertIn(
            "User cancelled this question", self.session.user_anchors[0].content
        )

    def test_combined_answer_is_persisted_and_both_parts_reach_the_agent(self):
        handle = self.ask()
        self.bridge.submit(
            {
                "type": "user_question_response",
                "request_id": self.bridge._question["request_id"],
                "answer": {
                    "question_id": "q1",
                    "option_ids": ["yes"],
                    "text": "with details",
                },
            }
        )
        self.assertEqual(self.jobs.get(handle["job_id"]).status, "completed")
        restored = Session(self.session.session_id)
        for event in self.session.journal:
            restored.apply_event(event)
        restored.recover()
        restored.begin_turn("next")
        self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
        self.assertIn(
            "User selected: yes (Yes)\nUser answer: with details",
            restored.user_anchors[0].content,
        )

    def test_fifo_answers_use_no_workers_and_are_delivered_once_as_user_anchors(self):
        with patch.object(self.jobs._executor, "submit", side_effect=AssertionError("question occupied a worker")):
            handles = [self.ask(f"Question {index}?") for index in range(12)]
        shell = self.jobs.submit("shell", "first", lambda job: "independent work", details={})
        self.assertEqual(self.jobs.get(shell.job_id, timeout_ms=2000).status, "completed")
        self.assertEqual(len([event for event in emitted(self.output) if event["type"] == "user_question"]), 1)
        for index, handle in enumerate(handles):
            self.assertEqual(
                self.bridge._question["question"]["question"], f"Question {index}?"
            )
            request_id = self.bridge._question["request_id"]
            self.answer(option_id="invalid")
            self.assertEqual(self.bridge._question["request_id"], request_id)
            self.answer(text=f"  answer {index}  ")
            self.bridge.submit(
                {
                    "type": "user_question_response",
                    "request_id": request_id,
                    "answer": {"question_id": "q1", "text": "duplicate"},
                }
            )
            snapshot = JobControlTool().execute({"action": "get", "job_id": handle["job_id"]}, self.context)
            self.assertEqual(
                snapshot["job"]["result_summary"],
                {"answered": 1, "cancelled": 0, "total": 1},
            )
        self.assertIsNone(self.bridge._question)
        self.assertEqual(self.session.user_anchors, [])
        self.assertFalse(any(item.origin == "user_interaction" for item in self.session.items))
        self.session.finish_turn("completed")
        self.assertFalse(self.drain())
        restored = Session(self.session.session_id)
        for event in self.session.journal:
            restored.apply_event(event)
        restored.begin_turn("second")
        self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
        self.assertFalse(restored.deliver_job_results(datetime.now(timezone.utc)))
        self.assertEqual(len(restored.user_anchors), 12)
        for index, anchor in enumerate(restored.user_anchors):
            self.assertEqual(anchor.source, "question_response")
            self.assertEqual(anchor.turn_id, "second")
            self.assertIn(f"Question {index}?", anchor.content)
            self.assertIn(f"answer {index}", anchor.content)
            self.assertIn("origin_turn_id: first", anchor.content)
            self.assertTrue(anchor.content.startswith("[Background job result]\n"))
            self.assertIn("kind: ask_user\nstatus: completed", anchor.content)
        self.assertTrue(all(restored.jobs[handle["job_id"]].delivered for handle in handles))

    def test_cancelling_queued_and_visible_questions_advances_without_cancelling_others(self):
        first, second, third = [self.ask(str(index)) for index in range(3)]
        self.jobs.cancel(second["job_id"])
        self.assertEqual(self.bridge._question["job_id"], first["job_id"])
        self.jobs.cancel(first["job_id"])
        self.assertEqual(self.bridge._question["job_id"], third["job_id"])
        self.control.cancel()
        self.session.finish_turn("cancelled")
        self.bridge._on_turn_finish("first", TurnResult("cancelled"))
        self.assertEqual(self.jobs.get(third["job_id"]).status, "running")
        self.assertEqual(self.bridge._phase, "idle")
        self.answer(option_id="yes")
        self.session.begin_turn("second")
        self.assertTrue(self.drain())
        self.assertEqual(len(self.session.user_anchors), 1)
        self.assertIn("User selected: yes (Yes)", self.session.user_anchors[0].content)

    def test_background_answers_and_cancellations_do_not_allocate_waiter_queues(self):
        with patch("interfaces.bridge.bridge.Queue", side_effect=AssertionError("background interaction created a waiter")):
            first, second, third = [self.ask(str(index)) for index in range(3)]
            self.jobs.cancel(second["job_id"])
            self.answer(text="answer")
            self.assertEqual(self.bridge._question["job_id"], third["job_id"])
            self.jobs.cancel(third["job_id"])
        self.assertEqual(self.jobs.get(first["job_id"]).status, "completed")
        self.assertEqual(self.jobs.get(second["job_id"]).status, "cancelled")
        self.assertEqual(self.jobs.get(third["job_id"]).status, "cancelled")
        self.assertEqual(self.bridge._interactions, {})
        self.assertIsNone(self.bridge._question)

    def test_approvals_and_questions_share_fifo_and_require_the_right_response_type(self):
        first = self.ask("first")
        queued = threading.Event()
        enqueue = self.bridge._enqueue_interaction

        def observe(*args, **kwargs):
            interaction = enqueue(*args, **kwargs)
            queued.set()
            return interaction

        approvals = []
        with patch.object(self.bridge, "_enqueue_interaction", observe):
            thread = threading.Thread(target=lambda: approvals.append(
                self.bridge.request_permission("command", context=self.context)), daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(self.control.cancel)
            self.assertTrue(queued.wait(2))
        second = self.ask("second")
        self.answer(option_id="yes")
        approval = self.bridge._approval
        self.assertIsNotNone(approval)
        self.assertIsNone(self.bridge._question)
        self.bridge.submit(
            {"type": "user_question_cancel", "request_id": approval["request_id"]}
        )
        self.assertIsNotNone(self.bridge._approval)
        self.bridge.submit(
            {
                "type": "user_question_response",
                "request_id": approval["request_id"],
                "answer": {"question_id": "q1", "text": "yes"},
            }
        )
        self.assertIsNotNone(self.bridge._approval)
        self.bridge.submit({"type": "approval_response", "request_id": approval["request_id"], "approved": True})
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(approvals, [True])
        self.assertEqual(self.bridge._question["job_id"], second["job_id"])
        self.assertEqual(self.jobs.get(first["job_id"]).status, "completed")

    def test_answer_racing_cancellation_has_one_terminal_event_and_at_most_one_delivery(self):
        for _ in range(10):
            handle = self.ask()
            request_id = self.bridge._question["request_id"]
            gate = threading.Barrier(3)
            errors = []

            def race(action):
                try:
                    gate.wait(2)
                    action()
                except BaseException as error:
                    errors.append(error)

            threads = [
                threading.Thread(
                    target=race, args=(lambda: self.jobs.cancel(handle["job_id"]),)
                ),
                threading.Thread(
                    target=race,
                    args=(
                        lambda: self.bridge.submit(
                            {
                                "type": "user_question_response",
                                "request_id": request_id,
                                "answer": {"question_id": "q1", "option_ids": ["yes"]},
                            }
                        ),
                    ),
                ),
            ]
            for thread in threads:
                thread.start()
            gate.wait(2)
            for thread in threads:
                thread.join(2)
                self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            terminal = [event for event in self.session.journal
                        if event.event_type in {"job_completed", "job_cancelled"}
                        and event.payload["job_id"] == handle["job_id"]]
            self.assertEqual(len(terminal), 1)
            self.assertTrue(self.drain())
            self.assertFalse(self.drain())

    def test_shutdown_with_pending_questions_cancels_jobs_and_clears_requests(self):
        handles = [self.ask(str(index)) for index in range(3)]
        self.bridge.close()
        self.assertEqual(self.bridge._interactions, {})
        for handle in handles:
            self.assertEqual(self.session.jobs[handle["job_id"]].status, "cancelled")

    def test_agent_continues_then_consumes_an_answer_at_the_response_safe_point(self):
        test = self

        class AnsweringProvider(SequencedProvider):
            def stream(self, request, on_text_delta, on_reasoning_delta=None):
                if len(self.requests) == 1:
                    test.assertIn("<active_jobs>", str(request))
                    test.answer(text="use SQLite")
                    test.assertFalse(any(anchor.source == "question_response" for anchor in test.session.user_anchors))
                return super().stream(request, on_text_delta, on_reasoning_delta)

        provider = AnsweringProvider(
            (
                LLMResponse(
                    content=None,
                    tool_calls=(
                        ToolCall(
                            "ask",
                            "ask_user",
                            {
                                "questions": [
                                    {
                                        "id": "q1",
                                        "multiple": False,
                                        "question": "Storage?",
                                        "options": [
                                            {"id": "sqlite", "label": "SQLite"}
                                        ],
                                        "allow_free_text": True,
                                    }
                                ]
                            },
                        ),
                    ),
                ),
                LLMResponse(content="Independent work finished."),
                LLMResponse(content="I will use SQLite."),
            )
        )
        tools = ToolCatalog((AskUserTool(),)).select(("ask_user",), self.context)
        self.session.finish_turn("completed")
        agent = Agent(provider, "system", CONSOLIDATOR_PROMPT, CONFIG, tools)
        result = agent.run("start", turn_id="agent")
        self.assertEqual(result.content, "I will use SQLite.")
        self.assertEqual(len(provider.requests), 3)
        self.assertNotIn("use SQLite", str(provider.requests[1]))
        self.assertIn("use SQLite", str(provider.requests[2]))
        self.assertEqual(len([anchor for anchor in self.session.user_anchors if anchor.source == "question_response"]), 1)

    def test_failed_answer_delivery_leaves_the_user_anchor_pending(self):
        handle = self.ask()
        self.answer(text="durable answer")
        with patch.object(self.session, "_sink", side_effect=OSError("disk unavailable")):
            with self.assertRaises(OSError):
                self.drain()
        self.assertFalse(self.session.jobs[handle["job_id"]].delivered)
        self.assertEqual(self.session.user_anchors, [])
        self.assertTrue(self.drain())
        self.assertFalse(self.drain())
        self.assertEqual(len(self.session.user_anchors), 1)

    def test_answer_interrupts_get_for_another_job_but_unrelated_completion_does_not(self):
        self.ask()
        target = self.jobs.submit_external("shell", "first", lambda job, complete: None, details={})
        waiter = JobGetWaiter()
        with patch("agent_core.jobs.Event", return_value=waiter), ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.jobs.get, target.job_id, timeout_ms=5000)
            self.assertTrue(waiter.entered.wait(2))
            self.jobs.submit_external("shell", "first", lambda job, complete: complete(JobResult("ok", {})), details={})
            self.assertFalse(waiter.is_set())
            self.answer(text="new choice")
            snapshot = result.result(timeout=2)
        self.assertEqual(snapshot.status, "running")
        self.assertFalse(snapshot.cancel_requested)
        self.assertTrue(self.drain())
        self.assertIn("new choice", self.session.user_anchors[-1].content)

    def test_bounded_get_returns_on_first_answer_before_the_group_finishes(self):
        get_arguments = {"action": "get", "job_id": "", "timeout_ms": 5000}
        test = self

        class WaitingProvider(SequencedProvider):
            def stream(self, request, on_text_delta, on_reasoning_delta=None):
                if len(self.requests) == 1:
                    get_arguments["job_id"] = test.bridge._question["job_id"]
                return super().stream(request, on_text_delta, on_reasoning_delta)

        provider = WaitingProvider(
            (
                LLMResponse(
                    None,
                    tool_calls=(
                        ToolCall(
                            "ask",
                            "ask_user",
                            {
                                "questions": [
                                    {
                                        "id": "q1",
                                        "multiple": False,
                                        "question": "Storage?",
                                        "options": [{"id": "yes", "label": "Yes"}],
                                        "allow_free_text": True,
                                    },
                                    {
                                        "id": "followup",
                                        "question": "Other preference?",
                                        "options": [{"id": "a", "label": "A"}],
                                    },
                                ]
                            },
                        ),
                    ),
                ),
                LLMResponse(
                    None, tool_calls=(ToolCall("get", "job_control", get_arguments),)
                ),
                LLMResponse("I will use SQLite."),
            )
        )
        tools = ToolCatalog((AskUserTool(), JobControlTool())).select(("ask_user", "job_control"), self.context)
        waiter = JobGetWaiter()
        self.session.finish_turn("completed")
        agent = Agent(provider, "system", CONSOLIDATOR_PROMPT, CONFIG, tools)
        with patch("agent_core.jobs.Event", return_value=waiter), ThreadPoolExecutor(1) as pool:
            result = pool.submit(agent.run, "start", turn_id="agent")
            self.assertTrue(waiter.entered.wait(2))
            self.answer(text="use SQLite")
            self.assertEqual(result.result(timeout=2).content, "I will use SQLite.")
        self.assertEqual(self.jobs.get(get_arguments["job_id"]).status, "running")
        self.assertEqual(self.bridge._question["question"]["id"], "followup")
        self.assertEqual(len(provider.requests), 3)
        self.assertNotIn("use SQLite", str(provider.requests[1]))
        self.assertIn("User answer: use SQLite", str(provider.requests[2]))
        self.assertEqual(len([anchor for anchor in self.session.user_anchors if anchor.source == "question_response"]), 1)

    def test_long_answer_is_only_stored_per_question_and_survives_compression(self):
        from tests.test_user_anchor_window import UserAnchorWindowTest

        self.jobs.set_result_normalizer(ToolResultNormalizer(
            self.context.services.workspace, self.session.session_id,
            max_chars=256, sessions_directory=self.context.services.sessions_directory,
        ))
        handle = self.ask("Detailed preference?")
        answer = "完整回答\n" * 3000
        self.answer(text=answer)
        job = self.session.jobs[handle["job_id"]]
        self.assertEqual(job.pending_results["q1"]["answers"][0]["text"], answer.strip())
        terminal = next(event for event in self.session.journal if event.event_type == "job_completed")
        self.assertNotIn("result_content", terminal.payload)
        self.assertFalse(job.delivered)
        self.assertTrue(self.drain())
        self.assertTrue(job.delivered)
        self.assertFalse(job.pending_results)
        self.assertEqual(self.session.journal[-1].event_type, "message_appended")
        self.session.set_archived_summary("checkpoint", len(self.session.items))
        context, _ = UserAnchorWindowTest().context(self.session)
        rendered = "\n".join(message.content or "" for message in context.build_request().messages)
        self.assertIn(f"User answer: {answer.strip()}", rendered)

    def test_failed_question_is_delivered_as_a_job_result_without_a_user_anchor(self):
        with patch.object(self.bridge, "_enqueue_interaction", side_effect=RuntimeError("unavailable")):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                self.ask()
        self.assertTrue(self.drain())
        self.assertEqual(self.session.user_anchors, [])
        self.assertEqual(self.session.items[-1].origin, "job_result")
        self.assertIn("kind: ask_user\nstatus: failed", self.session.items[-1].content)

    def test_unanswered_questions_recover_as_interrupted_jobs(self):
        handles = [self.ask(str(index)) for index in range(2)]
        restored = Session(self.session.session_id)
        restored.journal = list(self.session.journal)
        for event in restored.journal:
            restored.apply_event(event)
        restored.recover()
        self.assertEqual([restored.jobs[handle["job_id"]].status for handle in handles], ["interrupted"] * 2)
        restored.begin_turn("recovered")
        self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
        self.assertFalse(restored.deliver_job_results(datetime.now(timezone.utc)))
        self.assertEqual(restored.user_anchors, [])


class ExternalJobFailureTest(unittest.TestCase):

    def test_late_job_completion_does_not_repeat_a_delivered_question_result(self):
        session = Session()
        session.begin_turn("first")
        jobs = JobManager(session)
        self.addCleanup(jobs.close)
        registered = []
        handle = jobs.submit_external(
            "ask_user",
            "first",
            lambda context, complete: registered.append((context, complete)),
            details={},
        )
        context, complete = registered[0]
        output = {
            "questions": [{"id": "q1", "question": "Choice?"}],
            "answers": [{"question_id": "q1", "text": "A"}],
        }
        self.assertTrue(context.publish_result("q1", output))
        self.assertFalse(context.publish_result("q1", output))
        self.assertEqual(jobs.get(handle.job_id, timeout_ms=2000).status, "running")
        self.assertTrue(jobs.drain_terminal_state(datetime.now(timezone.utc)))
        self.assertFalse(context.publish_result("q1", output))
        complete(JobResult(None, {"answered": 1, "cancelled": 0, "total": 1}))
        event_count = len(session.journal)
        self.assertFalse(jobs.drain_terminal_state(datetime.now(timezone.utc)))
        self.assertEqual(len(session.journal), event_count)
        self.assertTrue(session.jobs[handle.job_id].delivered)
        self.assertEqual(len(session.user_anchors), 1)
        replayed = Session()
        for event in session.journal:
            replayed.apply_event(event)
        replayed.recover()
        replayed.begin_turn("next")
        self.assertFalse(replayed.deliver_job_results(datetime.now(timezone.utc)))
        self.assertEqual(len(replayed.user_anchors), 1)

    def test_incremental_journal_failure_invalidates_the_job_without_publishing_input(
        self,
    ):
        session = Session()
        session.begin_turn("first")
        jobs = JobManager(session)
        self.addCleanup(jobs.close)
        contexts = []
        jobs.submit_external(
            "ask_user", "first", lambda job, complete: contexts.append(job), details={}
        )
        with patch.object(session, "_sink", side_effect=OSError("journal unavailable")):
            with self.assertRaisesRegex(OSError, "journal unavailable"):
                contexts[0].publish_result("q1", {"text": "answer"})
        self.assertFalse(next(iter(session.jobs.values())).pending_results)
        self.assertFalse(session.user_anchors)
        with self.assertRaisesRegex(OSError, "journal unavailable"):
            jobs.ensure_available()
        with self.assertRaisesRegex(OSError, "journal unavailable"):
            jobs.close()

    def test_terminal_journal_failure_invalidates_external_jobs_too(self):
        session = Session()
        session.begin_turn("first")
        jobs = JobManager(session)
        self.addCleanup(jobs.close)
        completions = []
        jobs.submit_external("ask_user", "first", lambda job, complete: completions.append(complete), details={})
        with patch.object(session, "job_finished", side_effect=OSError("journal unavailable")):
            with self.assertRaisesRegex(OSError, "journal unavailable"):
                completions[0](JobResult(None, {"answered": 1, "cancelled": 0, "total": 1}))
        with self.assertRaisesRegex(OSError, "journal unavailable"):
            jobs.ensure_available()
        with self.assertRaisesRegex(OSError, "journal unavailable"):
            jobs.close()
        self.assertFalse(jobs.busy)
