import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from agent_core import JsonlSessionStore, PermissionPreset, Session
from agent_core import session_store as session_store_module
from agent_core.llm import AuxiliaryModelCall
from agent_core.session_paths import session_directory, workspace_key
from agent_core.time_utils import format_utc


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_metadata.py"
FIELDS = {"session_id", "workspace_id", "created", "updated"}


class SessionMetadataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = JsonlSessionStore(self.root / "sessions")
        self.clock = self.enterContext(patch.object(session_store_module, "datetime"))
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.clock.now.return_value = self.now

    def metadata_path(self, session_id: str) -> Path:
        return session_directory(self.store.directory, self.root, session_id) / "session.json"

    def metadata(self, session_id: str) -> dict:
        return json.loads(self.metadata_path(session_id).read_text(encoding="utf-8"))

    def advance(self) -> None:
        self.now += timedelta(seconds=1)
        self.clock.now.return_value = self.now

    def test_all_creation_paths_populate_identity_and_times(self) -> None:
        session = Session("appended")
        session.add_item("user", "hello")
        self.store.bind_workspace("bound", self.root)
        with self.store.open_journal("opened", self.root):
            pass
        self.store.append_events("appended", session.journal, self.root)
        self.store.set_model_ref("provider", "main", self.root)
        self.store.set_permission_preset("permission", PermissionPreset.FULL_ACCESS, self.root)
        for session_id in ("bound", "opened", "appended", "provider", "permission"):
            with self.subTest(session_id=session_id):
                metadata = self.metadata(session_id)
                self.assertEqual({key: metadata[key] for key in FIELDS}, {
                    "session_id": session_id, "workspace_id": workspace_key(self.root),
                    "created": format_utc(self.now), "updated": format_utc(self.now),
                })

    def test_only_explicit_activity_refreshes_time_and_preserves_existing_fields(self) -> None:
        self.store.bind_workspace("session", self.root)
        self.store.set_model_ref("session", "main", self.root)
        before = self.metadata("session")
        self.advance()
        with self.store.open_journal("session") as sink:
            session = Session("session")
            session.attach_journal_sink(sink)
            session.begin_turn("turn")
            session.add_item("user", "hello")
            session.finish_turn("completed")
        self.store.set_title("session", "Manual title", "manual")
        self.store.set_permission_preset("session", PermissionPreset.FULL_ACCESS, self.root)
        self.assertEqual(self.metadata("session")["updated"], before["updated"])
        projected = self.metadata("session")
        self.store.record_activity("session", self.root)
        self.assertEqual(self.metadata("session"), {**projected, "updated": format_utc(self.now)})
        self.assertEqual(self.metadata("session")["created"], before["created"])
        self.store.load("session")
        self.store.list_sessions()
        self.assertEqual(self.metadata("session")["updated"], format_utc(self.now))

    def test_cursor_tracks_only_finished_turns_including_recovery(self) -> None:
        session = Session("s")
        with self.store.open_journal("s", self.root) as sink:
            session.attach_journal_sink(sink)
            for index, status in enumerate(("completed", "cancelled", "failed", "interrupted")):
                session.begin_turn()
                session.add_item("user", "hello")
                self.assertEqual(self.metadata("s")["item_cursor"], index)
                session.finish_turn(status)
                self.assertEqual(self.metadata("s")["item_cursor"], index + 1)
            session.begin_turn()
            session.add_item("user", "interrupted")
            session.recover()
            self.assertEqual(self.metadata("s")["item_cursor"], 5)

    def test_fork_projects_the_retained_cursor_and_summary(self) -> None:
        session = Session("source")
        for index, turn in enumerate(("one", "two"), 1):
            session.begin_turn(turn)
            session.add_item("user", turn)
            session.add_item("assistant", "done")
            session.set_archived_summary(turn, index * 2)
            session.finish_turn("completed")
        self.store.append_events("source", session.journal, self.root)
        summary = "本次会话负责代码审查。"
        self.store.set_routing_summary("source", summary, 2)
        for source, target, cursor in (("source", "fork", 2), ("fork", "empty", 0)):
            anchor = self.store.editable_user_messages(source)[0]["anchor_id"]
            self.store.fork_session(source, target, anchor)
            metadata = self.metadata(target)
            self.assertEqual(metadata["item_cursor"], cursor)
            self.assertEqual(metadata["archived_item_cursor"], cursor)
            self.assertEqual(metadata["compression_count"], cursor // 2)
            self.assertEqual(metadata["routing_summary_item_cursor"], cursor)
            self.assertEqual(metadata["routing_summary"], summary if cursor else None)

    def test_fork_has_its_own_identity_and_creation_time(self) -> None:
        session = Session("source")
        session.begin_turn("turn")
        session.add_item("user", "hello")
        session.finish_turn("completed")
        self.store.append_events("source", session.journal, self.root)
        before = self.metadata("source")
        self.advance()
        anchor = self.store.editable_user_messages("source")[0]["anchor_id"]
        self.store.fork_session("source", "fork", anchor)
        fork = self.metadata("fork")
        self.assertEqual(fork["session_id"], "fork")
        self.assertEqual(fork["workspace_id"], before["workspace_id"])
        self.assertEqual(fork["created"], format_utc(self.now))
        self.assertEqual(fork["updated"], fork["created"])
        self.assertEqual(fork["forked_from"], "source")
        self.assertEqual(self.metadata("source"), before)

    def test_workspace_move_updates_parent_and_child_identity_without_resetting_times(self) -> None:
        self.store.bind_workspace("parent", self.root)
        parent_path = self.metadata_path("parent")
        child_store = JsonlSessionStore(parent_path.parent / "subagents", group_by_workspace=False)
        with child_store.open_journal("child", self.root):
            pass
        child_path = child_store.directory / "child" / "session.json"
        child_before = json.loads(child_path.read_text(encoding="utf-8"))
        parent_before = self.metadata("parent")
        self.advance()
        other = self.root / "other"
        self.store.bind_workspace("parent", other)
        moved = session_directory(self.store.directory, other, "parent")
        for path, before in (
            (moved / "session.json", parent_before),
            (moved / "subagents" / "child" / "session.json", child_before),
        ):
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {
                **before, "workspace_id": workspace_key(other),
            })

    def test_existing_records_are_not_backfilled_at_runtime(self) -> None:
        self.store.bind_workspace("old", self.root)
        path = self.metadata_path("old")
        old = {key: value for key, value in self.metadata("old").items() if key not in FIELDS}
        path.write_text(json.dumps(old), encoding="utf-8")
        with self.assertRaisesRegex(KeyError, "backfill_metadata.py"):
            self.store.record_activity("old", self.root)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), old)

    def test_backfill_restores_directory_fields_and_last_finished_turn_cursor(self) -> None:
        session = Session("old")
        session.begin_turn()
        session.add_item("user", "question")
        session.add_item("assistant", "answer")
        session.finish_turn("completed")
        session.begin_turn()
        session.add_item("user", "unfinished")
        self.store.append_events("old", session.journal, self.root)
        self.store.set_permission_preset("idle", PermissionPreset.FULL_ACCESS, self.root)
        path = self.metadata_path("old")
        metadata = self.metadata("old")
        for key in ("item_cursor", "routing_summary", "routing_summary_item_cursor",
                    "title", "title_source", "has_activity"):
            metadata.pop(key)
        path.write_text(json.dumps(metadata), encoding="utf-8")
        idle = self.metadata("idle")
        self.metadata_path("idle").write_text(json.dumps({
            key: idle[key] for key in FIELDS | {"permission_preset"}
        }), encoding="utf-8")
        journal = path.with_name("old.jsonl")
        records = [json.loads(line) for line in journal.read_text("utf-8").splitlines()]
        for record in records:
            record["payload"].pop("item_cursor", None)
        journal.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        before = journal.read_bytes()
        (self.root / "directory.sqlite").unlink()
        for changed in (2, 0):
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--sessions-dir", str(self.store.directory)],
                capture_output=True, text=True, check=True,
                timeout=30,
            )
            self.assertIn(f"Updated metadata for {changed} Session(s).", result.stdout)
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(self.metadata("idle"), idle)
        self.assertEqual(self.metadata("old"), {
            **metadata, "item_cursor": 2, "routing_summary": None, "routing_summary_item_cursor": 0,
            "title": "question", "title_source": "initial", "has_activity": True,
        })
        self.assertEqual(self.store.list_workspace_sessions(self.root),
                         [{"session_id": "old", "title": "question"}])

    def test_backfill_projects_archives_including_subagents_and_unfinished_turns(self) -> None:
        session = Session("parent")
        session.begin_turn()
        session.add_item("user", "first")
        session.set_archived_summary("one", 1)
        session.finish_turn("completed")
        prefix = session.journal.copy()
        session.begin_turn()
        session.add_item("user", "second")
        session.add_item("assistant", "reply")
        session.set_archived_summary("two", 3)
        session.auxiliary_model_completed(AuxiliaryModelCall(
            task="compression", scope=None, attempt=1, status="failed",
            started_at_utc=self.now, duration_ms=100,
        ), model="test")
        self.store.append_events("parent", session.journal, self.root)
        parent = self.metadata_path("parent")
        children = JsonlSessionStore(parent.parent / "subagents", group_by_workspace=False)
        children.append_events("child", prefix)
        child = children.directory / "child" / "session.json"
        for path in (parent, child):
            metadata = json.loads(path.read_text("utf-8"))
            del metadata["archived_item_cursor"], metadata["compression_count"]
            path.write_text(json.dumps(metadata), encoding="utf-8")
        journal = parent.with_name("parent.jsonl")
        before = journal.read_bytes()
        database = self.root / "directory.sqlite"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("PRAGMA user_version = 1")
            db.execute("DELETE FROM sessions")
        for changed in (2, 0):
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--sessions-dir", str(self.store.directory)],
                capture_output=True, text=True, check=True,
                timeout=30,
            )
            self.assertIn(f"Updated metadata for {changed} Session(s).", result.stdout)
        self.assertEqual(journal.read_bytes(), before)
        for path, cursor, count in ((parent, 3, 2), (child, 1, 1)):
            metadata = json.loads(path.read_text("utf-8"))
            self.assertEqual(metadata["item_cursor"], 1)
            self.assertEqual(metadata["archived_item_cursor"], cursor)
            self.assertEqual(metadata["compression_count"], count)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute(
                "SELECT session_id, archived_item_cursor, compression_count FROM sessions ORDER BY session_id"
            ).fetchall(), [("child", 1, 1), ("parent", 3, 2)])

    def test_combined_migration_preserves_fields_journals_and_original_workspace_times(self) -> None:
        directory = self.metadata_path("old").parent
        directory.mkdir(parents=True)
        existing = {
            "title": "保留标题", "title_source": "manual", "has_activity": True,
            "model_ref": "main", "permission_preset": "full_access", "extra": {"keep": 1},
        }
        path = directory / "session.json"
        path.write_text(json.dumps(existing), encoding="utf-8")
        journal = directory / "old.jsonl"
        journal.write_text('{"timestamp_utc":"2026-01-01T00:00:00Z"}\n', encoding="utf-8")
        modified = datetime(2026, 2, 1, tzinfo=timezone.utc).timestamp()
        for file in (path, journal):
            os.utime(file, (modified, modified))
        child_path = directory / "subagents" / "child" / "session.json"
        child_path.parent.mkdir(parents=True)
        child_existing = {"title": "child", "created": "2026-01-02T00:00:00Z"}
        child_path.write_text(json.dumps(child_existing), encoding="utf-8")
        artifact = directory / "artifacts" / "session.json"
        artifact.parent.mkdir()
        artifact.write_text("invalid artifact", encoding="utf-8")
        original = journal.read_bytes(), journal.stat().st_mtime_ns

        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--sessions-dir", str(self.store.directory)],
            capture_output=True, text=True, check=True,
            timeout=30,
        )
        self.assertIn("Updated metadata for 1 Workspace(s).", result.stdout)
        self.assertIn("Updated metadata for 2 Session(s).", result.stdout)
        metadata = self.metadata("old")
        self.assertEqual({key: metadata[key] for key in existing}, existing)
        self.assertEqual(metadata["session_id"], "old")
        self.assertEqual(metadata["workspace_id"], workspace_key(self.root))
        self.assertEqual(metadata["created"], "2026-01-01T00:00:00Z")
        self.assertEqual(metadata["updated"], "2026-02-01T00:00:00Z")
        child = json.loads(child_path.read_text(encoding="utf-8"))
        self.assertEqual(child["workspace_id"], workspace_key(self.root))
        self.assertEqual(child["created"], child_existing["created"])
        workspace_path = directory.parent / "workspace.json"
        workspace = json.loads(workspace_path.read_text(encoding="utf-8"))
        self.assertEqual(workspace["updated"], "2026-02-01T00:00:00Z")
        self.assertEqual((journal.read_bytes(), journal.stat().st_mtime_ns), original)
        self.assertEqual(artifact.read_text(encoding="utf-8"), "invalid artifact")
        snapshots = {file: (file.read_bytes(), file.stat().st_mtime_ns) for file in (path, child_path, workspace_path)}
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--sessions-dir", str(self.store.directory)],
            capture_output=True, text=True, check=True,
            timeout=30,
        )
        self.assertIn("Updated metadata for 0 Workspace(s).", result.stdout)
        self.assertIn("Updated metadata for 0 Session(s).", result.stdout)
        for file, snapshot in snapshots.items():
            self.assertEqual((file.read_bytes(), file.stat().st_mtime_ns), snapshot)
