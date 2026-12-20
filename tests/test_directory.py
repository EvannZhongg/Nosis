import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from agent_core import JsonlSessionStore, PermissionPreset, Session
from agent_core.directory import SCHEMA_VERSION, MetadataDirectory, _restore_session
from agent_core.session_paths import session_directory, workspace_key
from agent_core.workspace_metadata import touch_workspace_metadata


class MetadataDirectoryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = JsonlSessionStore(self.root / "sessions")
        self.workspace = self.root / "项目 space"
        self.path = self.root / "directory.sqlite"
        self.session = session_directory(self.store.directory, self.workspace, "main")

    def rows(self, sql):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql)]

    def test_explicit_rebuild_scans_once_for_missing_and_existing_database(self):
        self.store.bind_workspace("main", self.workspace)
        directory = MetadataDirectory(self.store.directory)
        self.path.unlink()
        for state in ("missing", "existing"):
            with self.subTest(state=state):
                if state == "existing":
                    with closing(sqlite3.connect(self.path)) as db, db:
                        db.execute("DELETE FROM sessions")
                with patch("agent_core.directory._restore_session", wraps=_restore_session) as restore:
                    directory.rebuild()
                    restore.assert_called_once()
                self.assertEqual(self.rows("SELECT session_id FROM sessions"), [{"session_id": "main"}])

    def test_wal_and_connection_options_survive_reopen(self):
        self.store.bind_workspace("main", self.workspace)
        for _ in range(2):
            with MetadataDirectory(self.store.directory).connect() as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone(), (1,))
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone(), (1,))
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,))

    def test_version_mismatch_replaces_schema_and_restores_from_json_once(self):
        session = Session("main")
        session.add_item("user", "hello")
        self.store.append_events("main", session.journal, self.workspace)
        expected = self.store.list_sessions()
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                DROP TABLE sessions;
                CREATE TABLE sessions(obsolete TEXT);
                PRAGMA user_version = 0;
            """)
        with patch("agent_core.directory._restore_session", wraps=_restore_session) as restore:
            self.assertEqual(self.store.list_sessions(), expected)
            self.assertEqual(self.store.list_sessions(), expected)
            restore.assert_called_once()
        self.assertEqual(self.rows("PRAGMA user_version"), [{"user_version": SCHEMA_VERSION}])

    def test_concurrent_first_readers_rebuild_only_once(self):
        self.store.bind_workspace("main", self.workspace)
        self.path.unlink()
        ready = Barrier(4)

        def read(_):
            ready.wait()
            return JsonlSessionStore(self.store.directory).list_sessions()

        with (
            patch("agent_core.directory._restore_session", wraps=_restore_session) as restore,
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            self.assertEqual(list(pool.map(read, range(4))), [[], [], [], []])
            restore.assert_called_once()

    def test_failed_version_rebuild_rolls_back_schema_and_rows(self):
        self.store.bind_workspace("main", self.workspace)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version = 0")
        with patch("agent_core.directory._restore_session", side_effect=OSError):
            with self.assertRaises(OSError):
                self.store.list_sessions()
        self.assertEqual(self.rows("PRAGMA user_version"), [{"user_version": 0}])
        self.assertEqual(self.rows("SELECT session_id FROM sessions"), [{"session_id": "main"}])

    def test_workspace_listing_does_not_use_grouped_query(self):
        session = Session("main")
        session.add_item("user", "hello")
        self.store.append_events("main", session.journal, self.workspace)
        self.store.append_events("other", session.journal, self.root)
        with patch.object(MetadataDirectory, "list_sessions", side_effect=AssertionError):
            self.assertEqual(self.store.list_workspace_sessions(self.workspace),
                             [{"session_id": "main", "title": "hello"}])
            self.assertEqual(self.store.list_workspace_sessions(self.root / "empty"), [])

    def test_runtime_writes_project_metadata_and_history(self):
        self.assertEqual(self.store.list_sessions(), [])
        self.assertFalse(self.path.exists())
        self.store.bind_workspace("main", self.workspace)
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"),
                         [{"name": "documents"}, {"name": "sessions"}, {"name": "workspaces"}])
        self.assertEqual(self.store.list_sessions(), [])
        session = Session("main")
        with self.store.open_journal("main") as sink:
            session.attach_journal_sink(sink)
            session.begin_turn()
            session.add_item("user", "first question")
            session.set_permission_preset(PermissionPreset.FULL_ACCESS)
            session.finish_turn("completed")
        self.store.set_model_ref("main", "provider", self.workspace)
        self.store.set_title("main", "会话", "manual")
        self.store.set_routing_summary("main", "摘要", 1)
        self.store.record_activity("main")
        touch_workspace_metadata(self.session.parent)
        metadata = json.loads((self.session / "session.json").read_text("utf-8"))
        workspace = json.loads((self.session.parent / "workspace.json").read_text("utf-8"))
        self.assertEqual(self.rows("SELECT * FROM workspaces"), [workspace])
        self.assertEqual(self.rows("SELECT * FROM sessions"), [{
            **metadata, "parent_session_id": None, "forked_from": None, "fork_anchor_id": None,
            "journal_mtime_ns": (self.session / "main.jsonl").stat().st_mtime_ns,
        }])
        reader = JsonlSessionStore(self.store.directory)
        with (
            patch.object(Path, "iterdir", side_effect=AssertionError),
            patch.object(Path, "read_text", side_effect=AssertionError),
            patch("agent_core.directory.acquire_file_lock", side_effect=AssertionError),
        ):
            self.assertEqual(reader.workspace_for("main"), str(self.workspace))
            summaries = [{"session_id": "main", "title": "会话"}]
            self.assertEqual(reader.list_workspace_sessions(self.workspace), summaries)
            self.assertEqual(reader.list_sessions(), [{"workspace": str(self.workspace), "sessions": summaries}])

    def test_children_move_rebuild_and_delete_with_parent(self):
        session = Session("main")
        session.add_item("user", "hello")
        self.store.append_events("main", session.journal, self.workspace)
        child = JsonlSessionStore(self.session / "subagents", group_by_workspace=False)
        child.append_events("child", session.journal)
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.store.bind_workspace("child", self.workspace)
        target = self.root / "target"
        self.store.bind_workspace("main", target)
        self.assertEqual(list(self.root.rglob("directory.sqlite")), [self.path])
        self.assertIsNone(self.store.workspace_for("child"))
        self.assertEqual(self.store.list_workspace_sessions(target), [{"session_id": "main", "title": "hello"}])
        self.assertEqual(self.rows("SELECT session_id, parent_session_id, workspace_id FROM sessions ORDER BY session_id"), [
            {"session_id": "child", "parent_session_id": "main", "workspace_id": workspace_key(target)},
            {"session_id": "main", "parent_session_id": None, "workspace_id": workspace_key(target)},
        ])
        before = self.rows("SELECT * FROM sessions ORDER BY session_id")
        self.path.unlink()
        self.assertEqual(self.store.list_sessions()[0]["workspace"], str(target))
        self.assertEqual(self.rows("SELECT * FROM sessions ORDER BY session_id"), before)
        self.assertTrue(self.store.delete_session("main"))
        self.assertEqual(self.rows("SELECT * FROM sessions"), [])
        self.assertEqual(len(self.rows("SELECT * FROM workspaces")), 2)

    def test_open_restores_only_missing_session_and_workspace_from_files(self):
        session = Session("main")
        session.add_item("user", "hello")
        self.store.append_events("main", session.journal, self.workspace)
        self.store.set_model_ref("main", "saved", self.workspace)
        self.store.append_events("other", session.journal, self.workspace)
        files = [self.session / "session.json", self.session.parent / "workspace.json"]
        before = [path.stat().st_mtime_ns for path in files]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM sessions")
            db.execute("DELETE FROM workspaces")
        self.assertEqual(self.store.list_sessions(), [])
        with self.store.open_journal("main"):
            self.assertEqual(self.store.load("main").items[0].content, "hello")
        self.assertEqual(self.rows("SELECT session_id, model_ref FROM sessions"),
                         [{"session_id": "main", "model_ref": "saved"}])
        self.assertEqual([path.stat().st_mtime_ns for path in files], before)
        with self.store.open_journal("other", self.workspace):
            self.assertEqual(len(self.store.list_workspace_sessions(self.workspace)), 2)
        self.assertIsNone(self.store.workspace_for("unknown"))
        self.assertEqual(len(self.rows("SELECT * FROM sessions")), 2)

    def test_corrupt_database_is_preserved_and_rebuilt_before_lookup(self):
        session = Session("main")
        session.add_item("user", "hello")
        self.store.append_events("main", session.journal, self.workspace)
        self.store.append_events("second", session.journal, self.root / "another")
        before = self.store.list_sessions()
        self.path.write_bytes(b"not a sqlite database")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.store.workspace_for, ("main", "second")))
        self.assertEqual(results, [str(self.workspace), str(self.root / "another")])
        self.assertEqual(self.store.list_sessions(), before)
        backup, = self.root.glob("directory.sqlite.*.corrupt")
        self.assertEqual(backup.read_bytes(), b"not a sqlite database")

    def test_failed_backup_leaves_corrupt_database_untouched(self):
        self.store.bind_workspace("main", self.workspace)
        self.path.write_bytes(b"not a sqlite database")
        with patch("agent_core.directory.shutil.copyfile", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.store.list_sessions()
        self.assertEqual(self.path.read_bytes(), b"not a sqlite database")

    def test_corruption_encountered_during_query_rebuilds_without_losing_results(self):
        session = Session("main")
        session.add_item("user", "hello")
        self.store.append_events("main", session.journal, self.workspace)
        expected = self.store.list_sessions()
        with closing(sqlite3.connect(self.path)) as db:
            page = db.execute("SELECT rootpage FROM sqlite_master WHERE name='sessions'").fetchone()[0]
            size = db.execute("PRAGMA page_size").fetchone()[0]
        with self.path.open("r+b") as file:
            file.seek((page - 1) * size)
            file.write(bytes(80))
        self.assertEqual(self.store.list_sessions(), expected)
        self.assertEqual(self.store.load("main").items[0].content, "hello")
        self.assertEqual(len(list(self.root.glob("directory.sqlite.*.corrupt"))), 1)

    def test_journal_only_append_does_not_open_sqlite_or_reorder(self):
        session = Session("main")
        session.add_item("user", "hello")
        self.store.append_events("main", session.journal, self.workspace)
        self.store.append_events("other", session.journal, self.workspace)
        metadata = self.session / "session.json"
        before = metadata.stat().st_mtime_ns
        session.add_item("assistant", "reply")
        self.store.append_events("main", session.journal[-1:], self.workspace)
        session.add_item("tool", "omitted", tool_call_id="tool-1")
        with patch("agent_core.directory.sqlite3.connect", side_effect=AssertionError):
            self.store.append_events("main", session.journal[-1:], self.workspace)
        self.assertEqual(metadata.stat().st_mtime_ns, before)
        self.assertEqual(self.store.list_workspace_sessions(self.workspace)[0]["session_id"], "other")
        session.begin_turn()
        self.store.append_events("main", session.journal[-1:])
        self.assertEqual(self.store.list_workspace_sessions(self.workspace)[0]["session_id"], "main")

    def test_archives_project_immediately_without_advancing_the_turn_or_reordering(self):
        session = Session("main")
        query = "SELECT item_cursor, archived_item_cursor, compression_count, journal_mtime_ns FROM sessions"
        with self.store.open_journal("main", self.workspace) as sink:
            session.attach_journal_sink(sink)
            session.begin_turn()
            start = self.rows(query)[0]["journal_mtime_ns"]
            session.add_item("user", "question")
            session.add_item("assistant", "answer")
            for count, cursor in enumerate((1, 2, 2), 1):
                session.set_archived_summary(f"summary {count}", cursor)
                expected = {"item_cursor": 0, "archived_item_cursor": cursor, "compression_count": count}
                metadata = json.loads((self.session / "session.json").read_text("utf-8"))
                self.assertEqual({key: metadata[key] for key in expected}, expected)
                self.assertEqual(self.rows(query), [{**expected, "journal_mtime_ns": start}])
            session.finish_turn("cancelled")
        before = self.rows(query)
        self.assertEqual(before[0]["item_cursor"], 2)
        self.assertEqual(before[0]["compression_count"], 3)
        documents = self.rows("SELECT * FROM documents ORDER BY seq")
        self.assertEqual([d["text"] for d in documents], ["question", "answer", "summary 1", "summary 2", "summary 3"])
        MetadataDirectory(self.store.directory).rebuild()
        self.assertEqual(self.rows(query), before)
        self.assertEqual(self.rows("SELECT * FROM documents ORDER BY seq"), documents)

    def test_live_journal_order_tracks_turn_boundaries_only(self):
        session = Session("main")
        journal = self.session / "main.jsonl"

        def indexed_mtime():
            return self.rows("SELECT journal_mtime_ns FROM sessions")[0]["journal_mtime_ns"]

        with self.store.open_journal("main", self.workspace) as sink:
            session.attach_journal_sink(sink)
            for status in ("completed", "cancelled", "failed", "interrupted", "recovered"):
                session.begin_turn()
                start = journal.stat().st_mtime_ns
                self.assertEqual(indexed_mtime(), start)
                session.add_item("user", "question")
                session.set_permission_preset(PermissionPreset.FULL_ACCESS)
                session.add_item("assistant", "answer")
                with patch("agent_core.directory.sqlite3.connect", side_effect=AssertionError):
                    session.add_item("assistant", None, reasoning="private")
                self.store.record_activity("main", self.workspace)
                self.assertEqual(indexed_mtime(), start)
                if status == "recovered":
                    session.recover()
                else:
                    session.finish_turn(status)
                self.assertEqual(indexed_mtime(), journal.stat().st_mtime_ns)

    def test_fork_cleanup_and_json_failure_roll_back_directory_changes(self):
        session = Session("main")
        session.begin_turn()
        session.add_item("user", "edit me")
        session.finish_turn("completed")
        self.store.append_events("main", session.journal, self.workspace)
        anchor = self.store.editable_user_messages("main")[0]["anchor_id"]
        with patch.object(self.store, "_append_events_unlocked", side_effect=OSError):
            with self.assertRaises(OSError):
                self.store.fork_session("main", "fork", anchor)
        self.assertIsNone(self.store.workspace_for("fork"))
        with patch("agent_core.session_store.atomic_write_text", side_effect=OSError):
            with self.assertRaises(OSError):
                self.store.set_title("main", "failed", "manual")
        self.assertEqual(self.rows("SELECT title FROM sessions"), [{"title": "edit me"}])
        self.store.fork_session("main", "fork", anchor)
        self.assertEqual(self.rows("SELECT forked_from, fork_anchor_id FROM sessions WHERE session_id='fork'"),
                         [{"forked_from": "main", "fork_anchor_id": anchor}])
        self.assertEqual(len(self.store.list_workspace_sessions(self.workspace)), 1)
