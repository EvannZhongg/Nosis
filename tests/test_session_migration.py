import json
import subprocess
import sys
import tempfile
import unittest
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


def run_migration(root: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--sessions-dir", str(root)],
        capture_output=True, text=True, check=check,
    )


class SessionMigrationTest(unittest.TestCase):
    def test_unicode_separators_are_preserved_inside_json_records(self) -> None:
        for separator in ("\u2028", "\u2029", "\x85"):
            for migrate_usage in (False, True):
                with self.subTest(separator=repr(separator), migrate_usage=migrate_usage), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    path = root / "s" / "s.jsonl"
                    content = f"first{separator}second"
                    records = [
                        event(1, "turn_started", {"status": "running"}),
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
                write_journal(path, [event(1, "turn_started", {"status": "running"})])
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
            usages = [
                {"input_tokens": 10000, "output_tokens": 10, "total_tokens": 10010},
                {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110,
                 "cache_read_tokens": 80},
                {"input_tokens": 900, "output_tokens": 10, "total_tokens": 910,
                 "cache_read_tokens": 0, "cache_write_tokens": 200},
                None,
                {"input_tokens": None, "output_tokens": None, "total_tokens": None},
            ]
            records = [event(1, "turn_started", {"status": "running"})]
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
            body = write_journal(path, [
                event(1, "job_submitted", {
                    "job_id": "job-1", "kind": "shell", "status": "submitted",
                    "details": {"command": "echo hi"},
                }),
                event(2, "job_completed", {
                    "job_id": "job-1", "kind": "shell", "status": "completed",
                    "elapsed_seconds": 1.0, "result_summary": {"exit_code": 0}, "progress": None, "result_content": "hi",
                    "user_interaction": None,
                }),
            ])

            result = run_migration(root)

            self.assertIn("Migrated 0 Session journal(s), skipped 1", result.stdout)
            self.assertEqual(path.read_bytes(), body)
            self.assertFalse(path.with_name(path.name + ".bak").exists())

    def test_job_interactions_migrate_preserve_answers_and_replay(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "s" / "s.jsonl"
            records = [event(1, "turn_started", {"status": "running"})]
            statuses = ("completed", "failed", "cancelled", "interrupted")
            for status in statuses:
                records.append(event(len(records) + 1, f"job_{status}", {
                    "job_id": status, "kind": "shell", "status": status,
                    "elapsed_seconds": 0, "result_summary": {}, "progress": None,
                    "result_content": "result",
                }))
            answer = "Question: 存储？\nUser answer: SQLite"
            records.append(event(len(records) + 1, "job_completed", {
                "job_id": "answered", "kind": "ask_user", "status": "completed",
                "elapsed_seconds": 1.0, "result_summary": {"answered": True},
                "progress": None, "result_content": "answer", "user_interaction": answer,
            }))
            original = write_journal(path, records)
            with self.assertRaisesRegex(KeyError, "user_interaction"):
                JsonlSessionStore(root, group_by_workspace=False).load("s", recover=False)

            first = run_migration(root)

            self.assertIn("Migrated 1 Session journal(s)", first.stdout)
            backup = path.with_name(path.name + ".bak")
            self.assertEqual(backup.read_bytes(), original)
            with path.open(encoding="utf-8") as file:
                migrated = [json.loads(line) for line in file]
            self.assertEqual(migrated[0], records[0])
            self.assertEqual(migrated[-1], records[-1])
            for record in migrated[1:-1]:
                self.assertIsNone(record["payload"]["user_interaction"])
                self.assertEqual(record["payload"]["elapsed_seconds"], 0)
                self.assertEqual(record["payload"]["result_summary"], {})
            restored = JsonlSessionStore(root, group_by_workspace=False).load("s", recover=False)
            for status in statuses:
                self.assertEqual(restored.jobs[status].status, status)
                self.assertIsNone(restored.jobs[status].user_interaction)
            self.assertEqual(restored.jobs["answered"].user_interaction, answer)

            after_first = path.read_bytes()
            second = run_migration(root)
            self.assertIn("Migrated 0 Session journal(s)", second.stdout)
            self.assertEqual(path.read_bytes(), after_first)
            self.assertEqual(backup.read_bytes(), original)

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
