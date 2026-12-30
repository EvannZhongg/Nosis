import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent_core import CacheUsage, JsonlSessionStore
from agent_core.session_paths import session_log_path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_sessions.py"


def event(seq: int, event_type: str, payload: dict[str, object]) -> dict[str, object]:
    return {
        "seq": seq,
        "event_id": f"event-{seq}",
        "event_type": event_type,
        "turn_id": "turn-1",
        "timestamp_utc": "2026-10-01T00:00:00Z",
        "tool_call_id": None,
        "payload": payload,
    }


def write_journal(path: Path, records: list[dict[str, object]]) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n"
    ).encode("utf-8")
    path.write_bytes(body)
    return body


def write_job_journal(path: Path, records: list[dict], **jobs: str) -> bytes:
    events = [event(1, "turn_started", {"status": "running", "source": "user", "interactive": True})]
    for job_id, kind in jobs.items():
        identity = {"job_id": job_id, "kind": kind}
        events.extend([
            event(len(events) + 1, "job_submitted", {**identity, "status": "submitted", "details": {}}),
            event(len(events) + 2, "job_started", {**identity, "status": "running"}),
        ])
    events.extend(records)
    events.append(event(len(events) + 1, "turn_completed", {"status": "completed"}))
    return write_journal(path, [
        {**record, "seq": seq, "event_id": f"event-{seq}"} for seq, record in enumerate(events, 1)
    ])


def run_migration(root: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--sessions-dir", str(root)],
        capture_output=True, text=True, check=check,
        timeout=30,
    )


class SessionMigrationTest(unittest.TestCase):

    def test_turn_origins_are_migrated_per_turn_and_preserved_on_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "sessions"
            path = session_log_path(root, Path(directory), "main")
            JsonlSessionStore(root).bind_workspace("main", Path(directory))
            child = path.parent / "subagents" / "child" / "child.jsonl"
            old = event(1, "turn_started", {"status": "running"})
            existing = event(5, "turn_started", {
                "status": "running", "source": "job_result", "interactive": False,
            })
            original = write_journal(path, [
                old,
                event(2, "turn_completed", {"status": "completed"}),
                {**event(3, "turn_started", {"status": "running"}), "turn_id": "timed"},
                {**event(4, "turn_completed", {"status": "completed"}), "turn_id": "timed"},
                {**existing, "turn_id": "result"},
            ])
            write_journal(child, [old])
            (root.parent / "schedule.jsonl").write_text(json.dumps({
                "op": "run", "run": {
                    "schedule_id": "sched", "run_id": "run", "session_id": "main",
                    "turn_id": "timed", "status": "completed", "scheduled_for": old["timestamp_utc"],
                },
            }) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(KeyError, "source"):
                JsonlSessionStore(root).load("main")
            run_migration(root)
            turns = JsonlSessionStore(root).load("main", recover=False).turns
            self.assertEqual([(t.source, t.interactive) for t in turns.values()], [
                ("user", True), ("automation", False), ("job_result", False),
            ])
            nested = JsonlSessionStore(child.parent.parent, group_by_workspace=False)
            self.assertEqual(nested.load("child").turns["turn-1"].source, "delegation")
            self.assertIn("Migrated 0 Session journal(s)", run_migration(root).stdout)
            self.assertEqual(path.with_suffix(".jsonl.bak").read_bytes(), original)

    def test_automation_origin_and_tool_settings_migrate_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "sessions"
            store = JsonlSessionStore(root)
            store.bind_workspace("main", Path(directory))
            journal = session_log_path(root, Path(directory), "main")
            write_journal(journal, [
                event(1, "turn_started", {"status": "running", "source": "scheduled", "interactive": True}),
                event(2, "message_appended", {"message": {"role": "user", "content": "task"}}),
                event(3, "turn_completed", {"status": "completed"}),
            ])
            config = root.parent / "agent_config.json"
            original = '{"main_agent":{"tools":{"scheduled_task":true}}}'
            config.write_text(original, encoding="utf-8")
            run_migration(root)
            session = store.load("main")
            self.assertEqual(session.turns["turn-1"].source, "automation")
            self.assertFalse(session.turns["turn-1"].interactive)
            self.assertEqual(session.items[0].origin, "automation")
            self.assertFalse(session.user_anchors)
            self.assertIn("Migrated 0 Session journal(s)", run_migration(root).stdout)
            self.assertEqual(json.loads(config.read_text())["main_agent"]["tools"], {"automation": True})
            self.assertEqual(config.with_suffix(".json.bak").read_text(), original)

    def test_single_question_calls_and_synchronous_answers_migrate_together(
        self,
    ) -> None:
        for answer in (
            {"type": "option", "id": "sqlite", "label": "SQLite"},
            {"type": "text", "text": "Redis\n\u2028custom"},
        ):
            with (
                self.subTest(answer=answer),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                path = root / "s" / "s.jsonl"
                arguments = {
                    "question": "Which store?",
                    "options": [
                        {"id": "sqlite", "label": "SQLite", "recommended": True},
                    ],
                    "allow_free_text": True,
                    "background": False,
                }
                records = [
                    event(
                        1,
                        "message_appended",
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call",
                                        "name": "ask_user",
                                        "arguments": arguments,
                                    }
                                ],
                            }
                        },
                    ),
                    event(
                        2, "tool_started", {"name": "ask_user", "arguments": arguments}
                    ),
                    event(
                        3,
                        "message_appended",
                        {
                            "message": {
                                "role": "tool",
                                "tool_call_id": "call",
                                "content": json.dumps({"ok": True, "output": answer}),
                            }
                        },
                    ),
                ]
                records[1]["tool_call_id"] = "call"
                original = write_journal(path, records)
                run_migration(root)
                migrated = [
                    json.loads(line)
                    for line in path.read_bytes().split(b"\n")
                    if line.strip()
                ]
                arguments = migrated[0]["payload"]["message"]["tool_calls"][0][
                    "arguments"
                ]
                self.assertEqual(set(arguments), {"questions"})
                self.assertEqual(migrated[1]["payload"]["arguments"], arguments)
                self.assertFalse(arguments["questions"][0]["multiple"])
                result = json.loads(migrated[2]["payload"]["message"]["content"])
                self.assertTrue(result["ok"])
                self.assertEqual(result["output"]["questions"], arguments["questions"])
                expected = (
                    {"options": [{"id": "sqlite", "label": "SQLite"}]}
                    if answer["type"] == "option"
                    else {"text": answer["text"]}
                )
                self.assertEqual(
                    result["output"]["answers"], [{"question_id": "q1", **expected}]
                )
                self.assertEqual(path.with_suffix(".jsonl.bak").read_bytes(), original)
                after = path.read_bytes()
                self.assertIn(
                    "Migrated 0 Session journal(s)", run_migration(root).stdout
                )
                self.assertEqual(path.read_bytes(), after)
                self.assertEqual(path.with_suffix(".jsonl.bak").read_bytes(), original)

    def test_background_answers_migrate_and_can_be_delivered_by_current_runtime(
        self,
    ) -> None:
        for wrapped in (False, True):
            with (
                self.subTest(wrapped=wrapped),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                path = root / "s" / "s.jsonl"
                arguments = {
                    "question": "Which store?",
                    "options": [{"id": "sqlite", "label": "SQLite"}],
                }
                output = {
                    "question": "Which store?",
                    "answer": {"type": "option", "id": "sqlite", "label": "SQLite"},
                }
                result = {"ok": True, "output": output} if wrapped else output
                records = [
                    event(
                        1,
                        "message_appended",
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call",
                                        "name": "ask_user",
                                        "arguments": arguments,
                                    }
                                ],
                            }
                        },
                    ),
                    event(
                        2,
                        "message_appended",
                        {
                            "message": {
                                "role": "tool",
                                "tool_call_id": "call",
                                "content": json.dumps(
                                    {
                                        "ok": True,
                                        "output": {
                                            "job_id": "answer",
                                            "kind": "ask_user",
                                            "status": "running",
                                        },
                                    }
                                ),
                            }
                        },
                    ),
                    event(
                        3,
                        "job_completed",
                        {
                            "job_id": "answer",
                            "kind": "ask_user",
                            "status": "completed",
                            "elapsed_seconds": 1.0,
                            "result_summary": {"answered": True},
                            "progress": None,
                            "result_content": json.dumps(result),
                        },
                    ),
                ]
                original = write_job_journal(path, records, answer="ask_user")
                run_migration(root)
                restored = JsonlSessionStore(root, group_by_workspace=False).load(
                    "s", recover=False
                )
                job = restored.jobs["answer"]
                self.assertIsNone(job.result_content)
                result = job.pending_results["q1"]
                self.assertEqual(
                    result["questions"][0]["options"], arguments["options"]
                )
                self.assertFalse(result["questions"][0]["allow_free_text"])
                restored.begin_turn("next")
                self.assertTrue(
                    restored.deliver_job_results(datetime.now(timezone.utc))
                )
                self.assertIn(
                    "Question [q1]: Which store?\nUser selected: sqlite (SQLite)",
                    restored.user_anchors[0].content,
                )
                self.assertEqual(path.with_suffix(".jsonl.bak").read_bytes(), original)

    def test_invalid_question_result_leaves_the_whole_journal_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            original = write_journal(
                path,
                [
                    event(1, "model_completed", {"usage": {"input_tokens": 10}}),
                    event(
                        2,
                        "job_completed",
                        {
                            "job_id": "answer",
                            "kind": "ask_user",
                            "result_content": "{invalid}",
                        },
                    ),
                ],
            )
            self.assertNotEqual(run_migration(root, check=False).returncode, 0)
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(path.with_suffix(".jsonl.bak").exists())

    def test_result_without_the_original_call_preserves_the_available_question(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            write_job_journal(
                path,
                [
                    event(
                        1,
                        "job_completed",
                        {
                            "job_id": "answer",
                            "kind": "ask_user",
                            "status": "completed",
                            "elapsed_seconds": 1.0,
                            "result_summary": {"answered": True},
                            "progress": None,
                            "result_content": json.dumps(
                                {
                                    "question": "Which store?",
                                    "answer": {"type": "text", "text": "Redis"},
                                }
                            ),
                        },
                    )
                ],
                answer="ask_user",
            )
            run_migration(root)
            restored = JsonlSessionStore(root, group_by_workspace=False).load(
                "s", recover=False
            )
            self.assertEqual(
                restored.jobs["answer"].pending_results["q1"],
                {
                    "questions": [{"id": "q1", "question": "Which store?"}],
                    "answers": [{"question_id": "q1", "text": "Redis"}],
                },
            )
            restored.begin_turn("next")
            self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
            self.assertIn("User answer: Redis", restored.user_anchors[0].content)

    def test_migration_does_not_republish_delivered_or_incremental_answers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            batch = {
                "questions": [{"id": "q1", "question": "Store?"}],
                "answers": [{"question_id": "q1", "text": "Redis"}],
            }
            terminal = {
                "kind": "ask_user", "status": "completed", "elapsed_seconds": 1.0,
                "result_summary": {"answered": 1, "cancelled": 0, "total": 1},
                "progress": None, "result_content": json.dumps(batch),
            }
            grouped = {
                "questions": [*batch["questions"], {"id": "q2", "question": "Client?"}],
                "answers": [*batch["answers"], {"question_id": "q2", "cancelled": True}],
            }
            write_job_journal(path, [
                event(1, "job_completed", {**terminal, "job_id": "delivered"}),
                event(2, "message_appended", {
                    "message": {"role": "user", "content": "Redis", "origin": "user_interaction"},
                    "job_ids": ["delivered"], "user_source": "question_response",
                }),
                event(4, "job_result_available", {"job_id": "pending", "result_id": "q1", "output": batch}),
                event(5, "job_completed", {**terminal, "job_id": "pending"}),
                event(6, "job_completed", {**terminal, "job_id": "group", "result_content": json.dumps(grouped)}),
            ], delivered="ask_user", pending="ask_user", group="ask_user")
            run_migration(root)
            self.assertIn("Migrated 0 Session journal(s)", run_migration(root).stdout)
            restored = JsonlSessionStore(root, group_by_workspace=False).load("s", recover=False)
            self.assertEqual([e.seq for e in restored.journal], list(range(1, 17)))
            self.assertTrue(restored.jobs["delivered"].delivered)
            self.assertEqual(restored.jobs["group"].result_summary, {"answered": 1, "cancelled": 1, "total": 2})
            restored.begin_turn("next")
            self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
            self.assertEqual(len(restored.user_anchors), 4)
            self.assertIn("job_id: pending", restored.user_anchors[1].content)
            self.assertIn("Question [q1]: Store?", restored.user_anchors[2].content)
            self.assertIn("Question [q2]: Client?\nUser cancelled", restored.user_anchors[3].content)
            self.assertFalse(restored.deliver_job_results(datetime.now(timezone.utc)))

    def test_previously_appended_answer_moves_before_completion_without_changing_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            original = write_job_journal(path, [
                event(1, "job_completed", {
                    "job_id": "ask", "kind": "ask_user", "status": "completed",
                    "elapsed_seconds": 1, "progress": None, "result_summary": {"answered": 1},
                }),
                event(2, "job_result_available", {
                    "job_id": "ask", "result_id": "q1",
                    "output": {
                        "questions": [{"id": "q1", "question": "Store?"}],
                        "answers": [{"question_id": "q1", "text": "Redis"}],
                    },
                }),
            ], ask="ask_user")
            store = JsonlSessionStore(root, group_by_workspace=False)
            with self.assertRaisesRegex(ValueError, "illegal Job transition"):
                store.load("s")
            run_migration(root)
            restored = store.load("s")
            self.assertEqual([e.event_id for e in restored.journal[3:5]], ["event-5", "event-4"])
            self.assertEqual(list(restored.jobs["ask"].pending_results), ["q1"])
            self.assertIn("Migrated 0 Session journal(s)", run_migration(root).stdout)
            self.assertEqual(path.with_suffix(".jsonl.bak").read_bytes(), original)

    def test_invalid_transition_aborts_before_rewriting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            original = write_journal(path, [
                event(1, "turn_started", {"status": "running"}),
                event(2, "turn_completed", {"status": "completed"}),
                event(3, "turn_failed", {"status": "failed"}),
            ])
            result = run_migration(root, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("illegal Turn transition", result.stderr)
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(path.with_suffix(".jsonl.bak").exists())

    def test_migration_strips_a_cancelled_question_result_without_publishing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            write_job_journal(path, [
                event(2, "job_completed", {
                    "job_id": "cancelled", "kind": "ask_user", "status": "cancelled",
                    "elapsed_seconds": 1.0, "result_summary": None, "progress": None,
                    "result_content": json.dumps(
                        {"ok": False, "error": {"type": "cancelled"}}
                    ),
                }),
            ], cancelled="ask_user")
            run_migration(root)
            restored = JsonlSessionStore(root, group_by_workspace=False).load(
                "s", recover=False
            )
            job = restored.jobs["cancelled"]
            self.assertEqual(job.status, "cancelled")
            self.assertIsNone(job.result_content)
            self.assertIsNone(job.result_summary)
            self.assertFalse(job.pending_results)

    def test_invalid_raw_arguments_and_failed_question_results_are_preserved(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            original = write_journal(
                path,
                [
                    event(
                        1,
                        "message_appended",
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "bad",
                                        "name": "ask_user",
                                        "arguments": "{invalid}",
                                    },
                                ],
                            }
                        },
                    ),
                    event(
                        2,
                        "message_appended",
                        {
                            "message": {
                                "role": "tool",
                                "tool_call_id": "bad",
                                "content": json.dumps(
                                    {
                                        "ok": False,
                                        "error": {"type": "invalid_tool_arguments"},
                                    }
                                ),
                            }
                        },
                    ),
                ],
            )
            run_migration(root)
            self.assertEqual(path.read_bytes(), original)

    def test_rejected_question_arguments_keep_their_raw_shape(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            arguments = {"question": "Which?", "options": [{"id": "only-id"}]}
            original = write_journal(
                path,
                [
                    event(
                        1,
                        "message_appended",
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {"id": "bad", "name": "ask_user", "arguments": arguments}
                                ],
                            }
                        },
                    ),
                    dict(
                        event(
                            2, "tool_started", {"name": "ask_user", "arguments": arguments}
                        ),
                        tool_call_id="bad",
                    ),
                ],
            )
            run_migration(root)
            self.assertEqual(path.read_bytes(), original)

    def test_unicode_separators_are_preserved_inside_json_records(self) -> None:
        for separator in ("\u2028", "\u2029", "\x85"):
            for migrate_usage in (False, True):
                with self.subTest(separator=repr(separator), migrate_usage=migrate_usage), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    path = root / "s" / "s.jsonl"
                    content = f"first{separator}second"
                    records = [
                        event(1, "turn_started", {"status": "running", "source": "user", "interactive": True}),
                        event(2, "message_appended", {"message": {"role": "user", "content": "hello"}}),
                        event(3, "message_appended", {"message": {"role": "assistant", "content": content}}),
                    ]
                    if migrate_usage:
                        records.append(event(4, "model_completed", {
                            "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
                        }))
                    records.append(event(len(records) + 1, "turn_completed", {"status": "completed"}))
                    original = write_journal(path, records)
                    result = run_migration(root)
                    migrated = [json.loads(line) for line in path.read_bytes().split(b"\n") if line.strip()]
                    self.assertEqual(len(migrated), len(records))
                    self.assertEqual(migrated[2], records[2])
                    self.assertEqual(path.read_bytes().split(b"\n")[2], original.split(b"\n")[2])
                    restored = JsonlSessionStore(root, group_by_workspace=False).load("s", recover=False)
                    self.assertEqual(restored.items[-1].content, content)
                    self.assertEqual(json.loads(path.with_name("session.json").read_text(encoding="utf-8"))["title"], "hello")
                    if migrate_usage:
                        self.assertIn("Migrated 1 Session journal(s)", result.stdout)
                        self.assertEqual(path.with_name(path.name + ".bak").read_bytes(), original)
                        self.assertIsNone(migrated[3]["payload"]["usage"]["cache_read_tokens"])
                    else:
                        self.assertEqual(path.read_bytes(), original)
                        self.assertFalse(path.with_name(path.name + ".bak").exists())

    def test_metadata_migration_preserves_journal_and_existing_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            body = write_journal(path, [event(1, "message_appended", {
                "message": {"role": "user", "content": "首条提问"},
            })])
            metadata_path = path.parent / "session.json"
            metadata_path.write_text(json.dumps({"provider": "main"}), encoding="utf-8")
            modified = path.stat().st_mtime_ns
            first = run_migration(root)
            self.assertIn("Updated metadata for 1 Session(s)", first.stdout)
            self.assertEqual(json.loads(metadata_path.read_text(encoding="utf-8")), {
                "provider": "main", "title": "首条提问", "title_source": "initial", "has_activity": True,
            })
            self.assertEqual(path.read_bytes(), body)
            self.assertEqual(path.stat().st_mtime_ns, modified)
            second = run_migration(root)
            self.assertIn("Updated metadata for 0 Session(s)", second.stdout)

    def test_metadata_migration_preserves_manual_and_generated_titles(self) -> None:
        for source in ("manual", "generated"):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "s" / "s.jsonl"
                write_journal(path, [event(1, "turn_started", {"status": "running", "source": "user", "interactive": True})])
                metadata = {"title": "已有标题", "title_source": source}
                metadata_path = path.parent / "session.json"
                metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
                run_migration(root)
                self.assertEqual(json.loads(metadata_path.read_text(encoding="utf-8")), {
                    **metadata, "has_activity": True,
                })

    def test_old_model_usage_migrates_and_session_cache_totals_replay(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "sessions"
            workspace = Path(directory) / "workspace"
            path = session_log_path(root, workspace, "session-1")
            JsonlSessionStore(root).bind_workspace("session-1", workspace)
            usages = [
                {"input_tokens": 10000, "output_tokens": 10, "total_tokens": 10010},
                {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110,
                 "cache_read_tokens": 80},
                {"input_tokens": 900, "output_tokens": 10, "total_tokens": 910,
                 "cache_read_tokens": 0, "cache_write_tokens": 200},
                None,
                {"input_tokens": None, "output_tokens": None, "total_tokens": None},
            ]
            records = [event(1, "turn_started", {"status": "running", "source": "user", "interactive": True})]
            records.extend(event(index + 2, "model_completed", {
                "model_call_index": index + 1, "has_tool_calls": False, "usage": usage,
            }) for index, usage in enumerate(usages))
            records.append(event(7, "turn_completed", {"status": "completed"}))
            original = write_journal(path, records)
            with self.assertRaisesRegex(KeyError, "cache_read_tokens"):
                JsonlSessionStore(root).load("session-1", recover=False)

            first = run_migration(root)
            self.assertIn("Migrated 1 Session journal(s), skipped 0", first.stdout)
            self.assertEqual(path.with_name(path.name + ".bak").read_bytes(), original)
            migrated = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(migrated[1]["payload"]["usage"], {
                "input_tokens": 10000, "output_tokens": 10, "total_tokens": 10010,
                "cache_read_tokens": None, "cache_write_tokens": None,
            })
            self.assertEqual(migrated[2]["payload"]["usage"]["cache_read_tokens"], 80)
            self.assertIsNone(migrated[2]["payload"]["usage"]["cache_write_tokens"])
            self.assertEqual(migrated[3], records[3])
            self.assertIsNone(migrated[4]["payload"]["usage"])
            self.assertIsNone(migrated[5]["payload"]["usage"]["cache_read_tokens"])
            self.assertEqual(JsonlSessionStore(root).load("session-1", recover=False).cache_usage,
                             CacheUsage(1000, 80))

            after_first = path.read_bytes()
            second = run_migration(root)
            self.assertIn("Migrated 0 Session journal(s), skipped 1", second.stdout)
            self.assertEqual(path.read_bytes(), after_first)
            self.assertEqual(path.with_name(path.name + ".bak").read_bytes(), original)

    def test_invalid_usage_does_not_change_journal_or_create_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "session-1" / "session-1.jsonl"
            original = write_journal(path, [
                event(1, "model_completed", {"usage": {"input_tokens": 100}}),
                event(2, "model_completed", {"usage": []}),
            ])
            result = run_migration(root, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("usage must be an object or null", result.stderr)
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(path.with_name(path.name + ".bak").exists())

    def test_up_to_date_journal_is_skipped_without_a_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "session-1" / "session-1.jsonl"
            body = write_job_journal(path, [
                event(2, "job_completed", {
                    "job_id": "job-1", "kind": "shell", "status": "completed",
                    "elapsed_seconds": 1.0, "result_summary": {"exit_code": 0}, "progress": None, "result_content": "hi",
                }),
                event(4, "job_result_available", {
                    "job_id": "answer", "result_id": "q1",
                    "output": {
                        "questions": [{"id": "q1", "question": "存储？"}],
                        "answers": [{"question_id": "q1", "text": "SQLite"}],
                    },
                }),
                event(5, "job_completed", {
                    "job_id": "answer", "kind": "ask_user", "status": "completed",
                    "elapsed_seconds": 1.0, "progress": None,
                    "result_summary": {"answered": 1, "cancelled": 0, "total": 1},
                }),
            ], **{"job-1": "shell", "answer": "ask_user"})

            result = run_migration(root)

            self.assertIn("Migrated 0 Session journal(s), skipped 1", result.stdout)
            self.assertEqual(path.read_bytes(), body)
            self.assertFalse(path.with_name(path.name + ".bak").exists())

            restored = JsonlSessionStore(root, group_by_workspace=False).load("session-1", recover=False)
            restored.begin_turn("next")
            self.assertTrue(restored.deliver_job_results(datetime.now(timezone.utc)))
            self.assertEqual(len(restored.user_anchors), 1)
            self.assertEqual(restored.user_anchors[0].source, "question_response")
            self.assertIn("Question [q1]: 存储？\nUser answer: SQLite", restored.user_anchors[0].content)

    def test_rerun_overwrites_a_stale_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "session-1" / "session-1.jsonl"
            body = write_journal(path, [
                event(1, "model_completed", {
                    "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
                }),
            ])
            backup = path.with_name(path.name + ".bak")
            backup.write_bytes(b"stale backup\n")

            first = run_migration(root)

            self.assertIn("Migrated 1 Session journal(s), skipped 0", first.stdout)
            self.assertEqual(backup.read_bytes(), body)
            migrated = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertIsNone(migrated[0]["payload"]["usage"]["cache_read_tokens"])

            after_first = path.read_bytes()
            second = run_migration(root)
            self.assertIn("Migrated 0 Session journal(s), skipped 1", second.stdout)
            self.assertEqual(path.read_bytes(), after_first)
            self.assertEqual(backup.read_bytes(), body)

    def test_invalid_journal_is_not_changed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "session-1" / "session-1.jsonl"
            path.parent.mkdir()
            path.write_text("{invalid}\n", encoding="utf-8")

            result = run_migration(root, check=False)

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.read_text(encoding="utf-8"), "{invalid}\n")
            self.assertFalse(path.with_name(path.name + ".bak").exists())


if __name__ == "__main__":
    unittest.main()
