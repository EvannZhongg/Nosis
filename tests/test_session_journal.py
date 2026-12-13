from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agent_core import (
    CacheUsage,
    LLMResponse,
    FilePart,
    ImagePart,
    JsonlSessionStore,
    Message,
    PermissionPreset,
    RuntimeErrorInfo,
    Session,
    ToolCall,
    TokenUsage,
)
from agent_core.projection import project_context_units
from agent_core.content import historical_content
from agent_core.session import message_from_dict
from agent_core.llm import AuxiliaryModelCall


class SessionJournalTest(unittest.TestCase):
    def test_empty_response_attempts_and_diagnostics_survive_reload(self):
        from tests.agent_fixtures import MockProvider, make_agent

        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            session = Session("retry")
            provider = MockProvider([
                LLMResponse(None, reasoning="invalid", finish_reason="stop",
                            usage=TokenUsage(100, 211, 311, 80, None)),
                LLMResponse("done", finish_reason="stop", usage=TokenUsage(100, 5, 105, 100, None)),
            ])
            make_agent(provider, session).run("work", turn_id="t")
            store.append_events("retry", session.journal, workspace=root)
            restored = store.load("retry")

        self.assertEqual(restored.cache_usage, CacheUsage(200, 180))
        self.assertEqual([item.content for item in restored.items], ["work", "done"])
        calls = [event.payload for event in restored.journal if event.event_type == "model_completed"]
        self.assertEqual([call["model_call_index"] for call in calls], [1, 2])
        self.assertEqual([call["attempt"] for call in calls], [1, 2])
        self.assertEqual([call["response_error"] for call in calls], ["empty_response", None])
        self.assertEqual(calls[0]["reasoning_length"], 7)
        self.assertEqual(calls[0]["finish_reason"], "stop")
        self.assertEqual(restored.turns["t"].status, "completed")

    def test_compression_attempts_contribute_to_durable_session_cache_totals(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            session.begin_turn("t")
            session.model_completed(
                1, response=LLMResponse("done", usage=TokenUsage(100, 10, 110, 50, None)),
            )
            for attempt, (status, usage) in enumerate((
                ("invalid_response", TokenUsage(900, 10, 910, 800, None)),
                ("completed", TokenUsage(1000, 20, 1020, 0, 100)),
                ("completed", TokenUsage(10000, 10, 10010, None, None)),
                ("completed", TokenUsage(None, 10, None, 1000, None)),
                ("failed", None),
                ("cancelled", None),
            ), 1):
                session.auxiliary_model_completed(AuxiliaryModelCall(
                    task="compression", scope=None, attempt=attempt, status=status,
                    started_at_utc=datetime(2026, 10, 18, tzinfo=timezone.utc),
                    duration_ms=100, usage=usage,
                    error="invalid checkpoint" if attempt == 1 else None,
                ), model="test/main")
            session.finish_turn("failed")
            store.append_events("s", session.journal, workspace=root)
            restored = store.load("s")

        self.assertEqual(restored.cache_usage, CacheUsage(2000, 850))
        self.assertEqual(restored.cache_usage, session.cache_usage)
        calls = [event for event in restored.journal if event.event_type == "compression_completed"]
        self.assertEqual(len(calls), 6)
        self.assertEqual([event.turn_id for event in calls], ["t"] * 6)
        self.assertEqual(calls[0].payload, {
            "model": "test/main", "scope": None,
            "attempt": 1, "status": "invalid_response", "duration_ms": 100,
            "started_at_utc": "2026-10-18T00:00:00Z", "error": "invalid checkpoint",
            "usage": {"input_tokens": 900, "output_tokens": 10, "total_tokens": 910,
                      "cache_read_tokens": 800, "cache_write_tokens": None},
        })
        self.assertEqual(restored.compression_count, 0)

    def test_session_cache_totals_weight_tokens_across_turns_and_reload(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            self.assertIsNone(session.cache_usage)
            session.begin_turn("t1")
            session.add_item("user", "first")
            for index, usage in enumerate((
                TokenUsage(100, 10, 110, 80, 0),
                TokenUsage(900, 10, 910, 90, None),
                TokenUsage(100000, 10, 100010, None, None),
                TokenUsage(None, 10, None, 10000, None),
                None,
            ), 1):
                session.model_completed(
                    index, response=LLMResponse("done", usage=usage),
                )
            self.assertEqual(session.cache_usage, CacheUsage(1000, 170))
            session.finish_turn("failed")
            store.append_events("s", session.journal, workspace=root)
            resumed = store.load("s")
            self.assertEqual(resumed.cache_usage, CacheUsage(1000, 170))
            resumed.begin_turn("t2")
            resumed.add_item("user", "second")
            resumed.model_completed(
                1, response=LLMResponse("done", usage=TokenUsage(1000, 10, 1010, 0, None)),
            )
            resumed.finish_turn("completed")
            self.assertEqual(resumed.cache_usage, CacheUsage(2000, 170))
            store.append_events("s", resumed.journal[len(session.journal):], workspace=root)
            self.assertEqual(store.load("s").cache_usage, CacheUsage(2000, 170))
            anchor = store.editable_user_messages("s")[0]["anchor_id"]
            forked = store.fork_session("s", "fork", anchor)
            self.assertEqual(forked.cache_usage, CacheUsage(1000, 170))

    def test_model_cache_usage_survives_journal_reload_after_turn_failure(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            session.begin_turn("t")
            session.model_completed(1, response=LLMResponse(
                "done", usage=TokenUsage(12000, 300, 12300, 10000, 1000),
                tool_calls=(ToolCall("call", "probe", {}),),
            ))
            session.model_completed(
                2, response=LLMResponse("done", usage=TokenUsage(12000, 300, 12300, 0, None)),
            )
            session.model_completed(
                3, response=LLMResponse("done", usage=None),
            )
            session.finish_turn("failed")
            store.append_events("s", session.journal, workspace=root)

            restored = store.load("s")

        calls = [event for event in restored.journal if event.event_type == "model_completed"]
        self.assertEqual([event.turn_id for event in calls], ["t", "t", "t"])
        self.assertEqual(calls[0].payload, {
            "model_call_index": 1, "has_tool_calls": True,
            "input_token_anchor": None,
            "finish_reason": None, "attempt": 1, "response_error": None,
            "content_length": 4, "reasoning_length": 0,
            "usage": {
                "input_tokens": 12000, "output_tokens": 300, "total_tokens": 12300,
                "cache_read_tokens": 10000, "cache_write_tokens": 1000,
            },
        })
        self.assertEqual(calls[1].payload["usage"], {
            "input_tokens": 12000, "output_tokens": 300, "total_tokens": 12300,
            "cache_read_tokens": 0, "cache_write_tokens": None,
        })
        self.assertIsNone(calls[2].payload["usage"])

    def test_invalid_tool_call_and_matching_error_survive_journal_reload(self):
        raw = ' {"goal":"修正计划","steps" [ } '
        call = ToolCall.from_raw_arguments("invalid", "update_plan", raw)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            session.begin_turn("t")
            session.add_item("user", "work")
            session.add_item("assistant", None, tool_calls=(call,))
            session.tool_started(call)
            session.tool_finished(call, "failed", error=call.argument_error.message)
            session.add_item("tool", '{"ok":false}', tool_call_id=call.id)
            session.finish_turn("completed")
            store.append_events("s", session.journal, workspace=root)

            restored = store.load("s")

        self.assertEqual(restored.items[1].tool_calls, (call,))
        self.assertEqual(restored.tool_executions[call.id].arguments, raw)
        self.assertEqual(restored.tool_executions[call.id].status, "failed")
        projected = [item for unit in project_context_units(restored.items) for item in unit.messages]
        self.assertEqual(projected[1].tool_calls[0].arguments_json, raw)
        self.assertEqual(projected[2].tool_call_id, call.id)

    def test_attachment_replay_requires_current_metadata(self):
        for missing in ("filename", "size_bytes"):
            part = {
                "type": "file",
                "path": ".nosis/attachments/report.pdf",
                "filename": "report.pdf",
                "mime_type": "application/pdf",
                "size_bytes": 123,
            }
            del part[missing]

            with self.subTest(missing=missing):
                with self.assertRaises(ValueError):
                    message_from_dict({"role": "user", "content": [part]})

    def test_attachment_replay_does_not_coerce_metadata_types(self):
        for field, value in (
            ("filename", 123),
            ("size_bytes", "123"),
            ("size_bytes", True),
        ):
            part = {
                "type": "file",
                "path": ".nosis/attachments/report.pdf",
                "filename": "report.pdf",
                "mime_type": "application/pdf",
                "size_bytes": 123,
            }
            part[field] = value

            with self.subTest(field=field, value=value):
                with self.assertRaises(ValueError):
                    message_from_dict({"role": "user", "content": [part]})

    def test_file_attachment_is_journaled_and_replayed(self):
        session = Session("s")
        attachment = FilePart(
            path=".nosis/attachments/report.pdf",
            filename="report.pdf",
            mime_type="application/pdf",
            size_bytes=123,
        )
        session.begin_turn("turn-1")
        session.add_item("user", "summarize", attachments=(attachment,))

        replayed = Session("s")
        for event in session.journal:
            replayed.journal.append(event)
            replayed.apply_event(event)

        self.assertEqual(replayed.items[0].parts[1], attachment)
        self.assertEqual(
            session.journal[-1].payload["message"]["content"][1],
            {
                "type": "file",
                "path": ".nosis/attachments/report.pdf",
                "filename": "report.pdf",
                "mime_type": "application/pdf",
                "size_bytes": 123,
            },
        )
        self.assertEqual(
            historical_content(replayed.items[0].content),
            "summarize\nAttached files:\n"
            "- report.pdf (.nosis/attachments/report.pdf, application/pdf, "
            "123 bytes)",
        )

    def test_turn_failure_is_structured_and_replayed(self):
        session = Session("s")
        session.begin_turn("turn-1")
        error = RuntimeErrorInfo(
            type="ProviderProtocolError",
            message="invalid streamed arguments",
            details={"phase": "tool_call_assembly", "model_call_index": 2},
        )

        session.finish_turn("failed", error=error)

        self.assertEqual(
            session.journal[-1].payload,
            {
                "status": "failed",
                "item_cursor": 0,
                "error": {
                    "type": "ProviderProtocolError",
                    "message": "invalid streamed arguments",
                    "details": {
                        "phase": "tool_call_assembly",
                        "model_call_index": 2,
                    },
                },
            },
        )
        replayed = Session("s")
        for event in session.journal:
            replayed.journal.append(event)
            replayed.apply_event(event)
        self.assertEqual(replayed.turns["turn-1"].error, error)

    def test_permission_preset_is_journaled_and_replayed(self):
        session = Session("s")

        session.set_permission_preset(PermissionPreset.FULL_ACCESS)

        replayed = Session("s")
        for event in session.journal:
            replayed.journal.append(event)
            replayed.apply_event(event)
        self.assertEqual(replayed.permission_preset, PermissionPreset.FULL_ACCESS)
        self.assertEqual(session.journal[-1].event_type, "permission_preset_changed")
        self.assertEqual(session.journal[-1].payload, {"preset": "full_access"})

    def test_context_unit_keeps_parallel_tool_results_and_media_together(self):
        calls = (
            ToolCall("call-a", "read", {}),
            ToolCall("call-b", "read", {}),
        )
        items = [
            Message("assistant", None, tool_calls=calls),
            Message("tool", "B", tool_call_id="call-b"),
            Message("tool", "A", tool_call_id="call-a"),
            Message(
                "user",
                (ImagePart(path="result.png"),),
                origin="tool_media",
            ),
            Message("assistant", "next"),
        ]

        units = project_context_units(items, start_index=10)

        self.assertEqual([(unit.start, unit.end) for unit in units], [(10, 14), (14, 15)])
        self.assertEqual(
            [message.tool_call_id for message in units[0].messages
             if message.role == "tool"],
            ["call-a", "call-b"],
        )
        self.assertTrue(units[0].messages[-1].is_tool_media)

    def test_context_unit_places_interaction_after_its_tool_result(self):
        call = ToolCall("call-1", "ask_user", {})
        interaction = Message(
            "user",
            "Question: Which target?\nUser answer: api",
            origin="user_interaction",
        )
        items = [
            Message("assistant", None, tool_calls=(call,)),
            interaction,
            Message("tool", '{"answer":"api"}', tool_call_id="call-1"),
        ]

        units = project_context_units(items)

        self.assertEqual([(unit.start, unit.end) for unit in units], [(0, 3)])
        self.assertEqual(
            [message.role for message in units[0].messages],
            ["assistant", "tool", "user"],
        )
        self.assertIs(units[0].messages[-1], interaction)

    def test_reused_client_turn_id_does_not_replace_previous_turn(self):
        session = Session("s")
        first = session.begin_turn("turn-1")
        session.finish_turn("completed", first)
        second = session.begin_turn("turn-1")
        session.finish_turn("completed", second)

        self.assertEqual(first, "turn-1")
        self.assertNotEqual(second, first)
        self.assertEqual(len(session.turns), 2)
        self.assertEqual(session.turns[first].status, "completed")
        self.assertEqual(session.turns[second].status, "completed")

    def test_projection_does_not_delete_an_unanswered_tool_call(self):
        session = Session("s")
        session.begin_turn("turn-1")
        session.add_item("user", "run it")
        call = ToolCall("call-1", "danger", {})
        session.add_item("assistant", None, tool_calls=(call,))
        session.tool_started(call)

        self.assertEqual([item.role for item in session.items], ["user", "assistant"])
        # An unanswered call exposes no provider messages, but stays a unit.
        units = project_context_units(session.items)
        self.assertEqual([message.role for unit in units for message in unit.messages], ["user"])
        self.assertEqual(session.tool_executions["call-1"].status, "started")

    def test_journal_replays_a_cancelled_turn(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            session.attach_journal_sink(lambda events: store.append_events("s", events, workspace=root))
            session.begin_turn("turn-1")
            session.add_item("user", "hello")
            session.finish_turn("cancelled", "turn-1")

            loaded = store.load("s")
            self.assertEqual(loaded.turns["turn-1"].status, "cancelled")
            self.assertEqual([event.seq for event in loaded.journal], [1, 2, 3])

    def test_recovery_marks_started_work_unknown_without_replay(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            session.begin_turn("turn-1")
            call = ToolCall("call-1", "write", {})
            session.tool_started(call)
            store.append_events("s", session.journal, workspace=root)

            resumed = store.load("s", recover=False)
            resumed.attach_journal_sink(
                lambda events: store.append_events("s", events, workspace=root)
            )
            recovered = resumed.recover()

            replayed = store.load("s", recover=False)
            self.assertEqual(replayed.turns["turn-1"].status, "unknown")
            self.assertEqual(replayed.tool_executions["call-1"].status, "unknown")
            self.assertEqual(
                {event.event_type for event in recovered},
                {"turn_recovered", "tool_recovered"},
            )

    def test_parallel_completion_replays_in_call_order_for_provider(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            session.attach_journal_sink(lambda events: store.append_events("s", events, workspace=root))
            session.begin_turn("turn-1")
            calls = (ToolCall("call-a", "read", {}), ToolCall("call-b", "read", {}))
            session.add_item("assistant", None, tool_calls=calls)
            for call in calls:
                session.tool_started(call)
            for call in reversed(calls):
                session.tool_finished(call, "completed")
                session.add_item("tool", call.id, tool_call_id=call.id)
            session.finish_turn("completed")

            replayed = store.load("s")
            units = project_context_units(replayed.items)
            projected = [message for unit in units for message in unit.messages]
            self.assertEqual(
                [item.tool_call_id for item in projected if item.role == "tool"],
                ["call-a", "call-b"],
            )

    def test_context_archive_replays_the_raw_item_cursor(self):
        session = Session("s")
        session.add_item("user", "first")
        session.add_item("assistant", "answer")
        session.set_archived_summary("summary", 2)

        replayed = Session("s")
        for event in session.journal:
            replayed.journal.append(event)
            replayed.apply_event(event)

        self.assertEqual(replayed.archived_summary, "summary")
        self.assertEqual(replayed.archived_item_cursor, 2)
        self.assertEqual(replayed.compression_count, 1)
        self.assertEqual(
            session.journal[-1].payload,
            {"summary": "summary", "item_cursor": 2},
        )

    def test_replay_restores_user_anchors_with_turn_membership(self):
        session = Session("s")
        session.begin_turn("turn-1")
        session.add_item("user", "first command")
        session.record_user_interaction(
            "Question: Which target?\nUser answer: api",
            "question_response",
        )
        session.finish_turn("completed")
        session.begin_turn("turn-2")
        session.add_item("user", "second command")

        replayed = Session("s")
        for event in session.journal:
            replayed.journal.append(event)
            replayed.apply_event(event)

        self.assertEqual(
            [anchor.content for anchor in replayed.user_anchors],
            [
                "first command",
                "Question: Which target?\nUser answer: api",
                "second command",
            ],
        )
        interaction = replayed.items[1]
        self.assertEqual(interaction.origin, "user_interaction")
        self.assertEqual(replayed.user_anchors[1].item_index, 1)
        self.assertEqual(replayed.journal[2].event_type, "message_appended")

    def test_steering_replays_with_its_anchor_source(self):
        session = Session("s")
        session.begin_turn("turn-1")
        session.add_item(
            "user",
            "check tests first",
            user_source="steering",
        )

        replayed = Session("s")
        for event in session.journal:
            replayed.journal.append(event)
            replayed.apply_event(event)

        self.assertEqual(replayed.user_anchors[0].source, "steering")
        self.assertEqual(replayed.user_anchors[0].content, "check tests first")

    def test_job_result_origin_survives_without_becoming_a_user_anchor(self):
        session = Session("s")
        session.begin_turn("turn-1")
        session.add_item("user", "run it")
        session.add_item(
            "user",
            "[Background job result]",
            origin="job_result",
        )

        replayed = Session("s")
        for event in session.journal:
            replayed.journal.append(event)
            replayed.apply_event(event)

        self.assertEqual(replayed.items[-1].origin, "job_result")
        self.assertEqual(
            [anchor.content for anchor in replayed.user_anchors], ["run it"]
        )

    def test_replay_ignores_only_a_truncated_final_record(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            session.begin_turn("turn-1")
            session.add_item("user", "durable")
            store.append_events("s", session.journal, workspace=root)
            path = next((root / "sessions").rglob("s.jsonl"))
            with path.open("a", encoding="utf-8") as file:
                file.write('{"seq":3')

            loaded = store.load("s")

            self.assertEqual([item.content for item in loaded.items], ["durable"])

    def test_append_discards_a_truncated_final_record(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            session.begin_turn("turn-1")
            session.add_item("user", "durable")
            store.append_events("s", session.journal, workspace=root)
            path = next((root / "sessions").rglob("s.jsonl"))
            with path.open("ab") as file:
                file.write(b'{"seq":999' + b" " * 5000)

            resumed = store.load("s", recover=False)
            resumed.add_item("assistant", "after restart")
            store.append_events("s", [resumed.journal[-1]], workspace=root)

            loaded = store.load("s", recover=False)
            self.assertEqual(
                [item.content for item in loaded.items],
                ["durable", "after restart"],
            )

    def test_append_preserves_a_complete_final_record_without_newline(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = JsonlSessionStore(root / "sessions")
            store.bind_workspace("s", root)
            session = Session("s")
            session.begin_turn("turn-1")
            session.add_item("user", "durable")
            store.append_events("s", session.journal, workspace=root)
            path = next((root / "sessions").rglob("s.jsonl"))
            path.write_bytes(path.read_bytes().rstrip(b"\r\n"))

            resumed = store.load("s", recover=False)
            resumed.add_item("assistant", "after restart")
            store.append_events("s", [resumed.journal[-1]], workspace=root)

            loaded = store.load("s", recover=False)
            self.assertEqual(
                [item.content for item in loaded.items],
                ["durable", "after restart"],
            )


if __name__ == "__main__":
    unittest.main()
