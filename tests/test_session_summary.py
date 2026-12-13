import json
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

from agent_core import LLMRequest, LLMResponse, ToolCall
from agent_core.session_paths import session_directory
from agent_core.session_summary import generate_session_summary
from agent_runtime.plane_manager import ExecutionPlaneManager
from tests.agent_fixtures import EchoTool, MockProvider, make_agent
from tests.bridge_fixtures import BridgeTestCase, open_session_message


class SessionSummaryTest(BridgeTestCase):
    def open(self, main, *, fast=None, enabled=True):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bridge, _ = self.make_bridge([], root)
        bridge.open_session(open_session_message(root, agent_config={
            "max_same_tool_calls": 5, "output_reserve_tokens": 100,
            "workspace_instruction_files": [], "main_agent": {"tools": {}},
            "memory": {"enabled": False}, "mcp": {"enabled": False},
            "generate_session_summary": enabled,
        }, provider_config={
            "main_agent": {"provider": "main"},
            "fast_model": {"provider": "fast" if fast else ""},
            "providers": {"main": {"model": "openai/main"}, "fast": {"model": "openai/fast"}},
        }))
        self.enterContext(patch.object(
            ExecutionPlaneManager, "_provider_for",
            side_effect=lambda config, *_: None if config is None else (
                fast if config.model == "openai/fast" else main
            ),
        ))
        self.host = bridge.host
        self.session = self.host.sessions.session
        self.path = session_directory(root / "sessions", root, self.session.session_id) / "session.json"
        return self.host.planes.ensure(self.host.sessions)

    def metadata(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_inherited_provider_reuses_tool_context_and_includes_final_answer(self):
        main = MockProvider([
            LLMResponse(None, tool_calls=(ToolCall("c", "echo", {"text": "ok"}),)),
            "检查完成", "  已检查加载流程。\r\n\n\t等待确认测试结果。\n", "第二轮",
        ])
        plane = self.open(main)
        plane.agent = make_agent(main, self.session, tools=(EchoTool(),))
        self.assertEqual(self.host.run_turn("first", "检查加载").status, "completed")
        plane.summary_task._thread.join(3)
        _, answer, summary = main.requests
        self.assertEqual(summary.system_prompt, answer.system_prompt)
        self.assertEqual(summary.tools, answer.tools)
        self.assertEqual(summary.media_root, answer.media_root)
        self.assertEqual(summary.messages[:-2], answer.messages)
        self.assertEqual(summary.messages[-2].content, "检查完成")
        self.assertEqual(summary.messages[-1].content, plane.prompts.session_summary)
        self.assertEqual(self.metadata()["routing_summary"], "已检查加载流程。 等待确认测试结果。")
        self.assertEqual(self.metadata()["routing_summary_item_cursor"], 4)
        self.assertEqual(len(self.session.items), 4)
        self.assertIsNone(self.session.archived_summary)
        self.assertEqual(self.session.archived_item_cursor, 0)
        self.host.open_session(self.host.sessions.workspace.path, self.session.session_id)
        self.assertEqual(self.host.run_turn("next", "继续").status, "completed")
        self.assertIsNone(plane.summary_task)
        self.assertEqual(len(main.requests), 4)
        self.assertEqual(self.metadata()["item_cursor"], 6)
        self.assertEqual(self.metadata()["routing_summary_item_cursor"], 4)

    def test_summary_truncates_after_normalization_without_a_generation_limit(self):
        provider = MockProvider(["  进展\r\n\t" + "甲" * 598], input_tokens=600, max_context_tokens=1000)
        summary = generate_session_summary(
            provider, "summary", LLMRequest("", (), max_generation_tokens=128),
            lambda: None, lambda _call: None,
        )
        self.assertIsNone(provider.requests[0].max_generation_tokens)
        self.assertEqual(summary, "进展 " + "甲" * 597)

    def test_summary_rejects_input_that_fills_the_context_window(self):
        provider = MockProvider([], input_tokens=1000, max_context_tokens=1000)
        with self.assertRaisesRegex(ValueError, "context budget"):
            generate_session_summary(
                provider, "summary", LLMRequest("", ()), lambda: None, lambda _call: None,
            )
        self.assertFalse(provider.requests)

    def test_fast_provider_finishes_after_next_turn_without_advancing_summary(self):
        started, release = threading.Event(), threading.Event()

        class SlowProvider(MockProvider):
            def stream(self, request, *args):
                started.set()
                if not release.wait(5):
                    raise TimeoutError()
                return super().stream(request, *args)

        fast = SlowProvider(["已完成首轮分析。"])
        main = MockProvider([LLMResponse("首轮完成", reasoning="private"), "第二轮完成"])
        plane = self.open(main, fast=fast)
        self.addCleanup(release.set)
        self.assertEqual(self.host.run_turn("first", "分析").status, "completed")
        self.assertTrue(started.wait(3))
        self.assertEqual(self.metadata()["item_cursor"], 2)
        self.assertIsNone(self.metadata()["routing_summary"])
        self.assertEqual(self.host.run_turn("next", "继续").status, "completed")
        release.set()
        plane.summary_task._thread.join(3)
        self.assertEqual(len(fast.requests), 1)
        request = fast.requests[0]
        self.assertEqual([m.content for m in request.messages[:-1]], ["分析", "首轮完成"])
        self.assertFalse(request.tools)
        self.assertIsNone(request.messages[1].reasoning)
        self.assertEqual(self.metadata()["item_cursor"], 4)
        self.assertEqual(self.metadata()["routing_summary_item_cursor"], 2)
        self.assertEqual(self.metadata()["routing_summary"], "已完成首轮分析。")
        calls = [e for e in self.session.journal if e.event_type == "session_summary_completed"]
        self.assertEqual([(e.turn_id, e.payload["status"]) for e in calls], [("first", "completed")])

    def test_disabled_still_tracks_turns(self):
        main = MockProvider(["done"])
        plane = self.open(main, enabled=False)
        self.assertEqual(self.host.run_turn("first", "hello").status, "completed")
        self.assertIsNone(plane.summary_task)
        self.assertEqual(len(main.requests), 1)
        self.assertEqual(self.metadata()["item_cursor"], 2)
        self.assertEqual(self.metadata()["routing_summary_item_cursor"], 0)

    def test_failed_first_turn_is_not_summarized_on_a_later_success(self):
        main = MockProvider(["done"])
        fast = MockProvider([])
        plane = self.open(main, fast=fast)
        with patch.object(main, "stream", side_effect=RuntimeError("failed")):
            self.assertEqual(self.host.run_turn("first", "hello").status, "failed")
        self.assertEqual(self.metadata()["item_cursor"], 1)
        self.assertEqual(self.host.run_turn("second", "continue").status, "completed")
        self.assertEqual(self.metadata()["item_cursor"], 3)
        self.assertIsNone(plane.summary_task._thread)
        self.assertFalse(fast.requests)

    def test_closing_session_cancels_pending_summary(self):
        started, cancelled = threading.Event(), threading.Event()

        class CancellableProvider(MockProvider):
            def stream_cancellable(self, request, on_text, on_reasoning, check_cancelled):
                started.set()
                if not cancelled.wait(3):
                    raise TimeoutError("summary was not cancelled")
                check_cancelled()

        plane = self.open(MockProvider(["done"]), fast=CancellableProvider([]))
        plane.summary_task._control.subscribe(cancelled.set)
        self.assertEqual(self.host.run_turn("first", "hello").status, "completed")
        self.assertTrue(started.wait(3))
        self.host.planes.unbind_session()
        self.assertIsNone(plane.summary_task)
        self.assertEqual(self.session.journal[-1].payload["status"], "cancelled")
        self.assertIsNone(self.metadata()["routing_summary"])
        self.assertEqual(self.metadata()["routing_summary_item_cursor"], 0)

    def test_invalid_response_does_not_fail_turn_or_retry(self):
        fast = MockProvider(["   "])
        plane = self.open(MockProvider(["done", "next"]), fast=fast)
        with self.assertLogs("agent_runtime.session_metadata", level="ERROR"):
            self.assertEqual(self.host.run_turn("first", "hello").status, "completed")
            plane.summary_task._thread.join(3)
        self.assertEqual(self.host.run_turn("second", "more").status, "completed")
        self.assertEqual(len(fast.requests), 1)
        self.assertIsNone(self.metadata()["routing_summary"])
        self.assertEqual(self.metadata()["routing_summary_item_cursor"], 0)

    def test_rejects_unusable_or_tool_responses(self):
        for response in (
            "", " \n ", LLMResponse(None),
            LLMResponse("检查已完成。", tool_calls=(ToolCall("c", "echo", {}),)),
        ):
            calls = []
            with self.subTest(response=response), self.assertRaises(ValueError):
                generate_session_summary(
                    MockProvider([response]), "summary", LLMRequest("", ()), lambda: None, calls.append,
                )
            self.assertEqual(calls[0].status, "invalid_response")
