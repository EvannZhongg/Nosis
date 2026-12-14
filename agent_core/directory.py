"""SQLite projection of the Workspace and Session metadata files."""

import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path
from typing import Callable, Iterator
from uuid import uuid4

from .file_lock import acquire_file_lock


_CORRUPTION = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    workspace_id TEXT PRIMARY KEY NOT NULL,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY NOT NULL,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    parent_session_id TEXT REFERENCES sessions(session_id) ON DELETE CASCADE,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    title TEXT NOT NULL,
    title_source TEXT NOT NULL,
    has_activity INTEGER NOT NULL,
    provider TEXT,
    permission_preset TEXT,
    forked_from TEXT,
    fork_anchor_id TEXT,
    item_cursor INTEGER NOT NULL,
    routing_summary TEXT,
    routing_summary_item_cursor INTEGER NOT NULL,
    journal_mtime_ns INTEGER
);
CREATE INDEX IF NOT EXISTS session_children ON sessions(parent_session_id);
CREATE INDEX IF NOT EXISTS visible_sessions
    ON sessions(workspace_id, journal_mtime_ns DESC, session_id DESC)
    WHERE parent_session_id IS NULL AND has_activity = 1 AND journal_mtime_ns IS NOT NULL;
"""


def _recover_corruption(operation):
    """Repeat only directory opens and lookups, never Session file mutations."""
    @wraps(operation)
    def run(self, *args, **kwargs):
        try:
            return operation(self, *args, **kwargs)
        except sqlite3.DatabaseError as error:
            if (getattr(error, "sqlite_errorcode", 0) & 0xFF) not in _CORRUPTION:
                raise
        self._repair()
        return operation(self, *args, **kwargs)

    return run


class MetadataDirectory:
    def __init__(self, sessions_root: Path) -> None:
        self.root = sessions_root
        self.path = sessions_root.parent / "directory.sqlite"

    @_recover_corruption
    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            tables = db.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('workspaces','sessions')"
            ).fetchone()[0]
            if tables != 2:
                # Publish the schema and its initial contents in one transaction.
                db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                self.rebuild(db)
                db.commit()
            return db
        except BaseException:
            db.close()
            raise

    def _repair(self) -> None:
        with acquire_file_lock(self.root / ".locks" / "directory", blocking=True):
            # Recheck under the lock in case another process already repaired it.
            with closing(sqlite3.connect(self.path)) as db:
                try:
                    if db.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",):
                        return
                except sqlite3.DatabaseError as error:
                    if (getattr(error, "sqlite_errorcode", 0) & 0xFF) not in _CORRUPTION:
                        raise
            # Windows readers can hold the file open and prevent a rename.
            backup = self.path.with_suffix(f".sqlite.{uuid4().hex}.corrupt")
            shutil.copyfile(self.path, backup)
            self.path.write_bytes(b"")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with closing(self._open()) as db, db:
            yield db

    def rebuild(self, db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM sessions")
        db.execute("DELETE FROM workspaces")
        for path in self.root.glob("*/workspace.json"):
            upsert_workspace(db, json.loads(path.read_text(encoding="utf-8")))
            for session in path.parent.glob("*/session.json"):
                _restore_session(db, session)

    @_recover_corruption
    def workspace_for(self, session_id: str, directory: Path | None = None) -> str | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT w.path FROM sessions s JOIN workspaces w USING (workspace_id)
                   WHERE s.session_id = ? AND s.parent_session_id IS NULL""",
                (session_id,),
            ).fetchone()
            if row is not None:
                return row[0]
            # The caller holds the Session lock. Look only for that ID on a miss.
            if directory is None:
                directory = next((
                    group / session_id for group in self.root.iterdir()
                    if not group.name.startswith(".") and (group / session_id / "session.json").is_file()
                ), None)
            if directory is not None:
                db.execute("BEGIN IMMEDIATE")
                workspace = json.loads((directory.parent / "workspace.json").read_text(encoding="utf-8"))
                upsert_workspace(db, workspace)
                _restore_session(db, directory / "session.json")
                return workspace["path"]
            return None

    @_recover_corruption
    def list_sessions(
        self, *, workspace_id: str | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> list[dict[str, object]]:
        if (should_cancel is not None and should_cancel()) or not self.root.is_dir():
            return []
        query = """
            SELECT w.path, s.session_id, s.title, s.forked_from
            FROM sessions s JOIN workspaces w USING (workspace_id)
            WHERE s.parent_session_id IS NULL AND s.has_activity = 1
              AND s.journal_mtime_ns IS NOT NULL
        """
        params: tuple[str, ...] = ()
        if workspace_id is not None:
            query += " AND s.workspace_id = ?"
            params = (workspace_id,)
        # UTC ISO timestamps omit the fractional part at whole seconds.
        query += """
            ORDER BY rtrim(w.updated, 'Z') DESC, w.path DESC,
                     s.journal_mtime_ns DESC, s.session_id DESC
        """
        groups: dict[str, list[dict[str, object]]] = {}
        with self.connect() as db:
            for workspace, session_id, title, forked_from in db.execute(query, params):
                if should_cancel is not None and should_cancel():
                    return []
                summary = {"session_id": session_id, "title": title or session_id}
                if forked_from is not None:
                    summary["forked_from"] = forked_from
                groups.setdefault(workspace, []).append(summary)
        return [{"workspace": path, "sessions": items} for path, items in groups.items()]


def _restore_session(db: sqlite3.Connection, path: Path) -> None:
    upsert_session(db, path.parent, json.loads(path.read_text(encoding="utf-8")))
    for child in (path.parent / "subagents").glob("*/session.json"):
        _restore_session(db, child)


def upsert_workspace(db: sqlite3.Connection, metadata: dict[str, str]) -> None:
    db.execute(
        """INSERT INTO workspaces (workspace_id, path, name, created, updated)
           VALUES (:workspace_id, :path, :name, :created, :updated)
           ON CONFLICT(workspace_id) DO UPDATE SET
               path = excluded.path, name = excluded.name,
               created = excluded.created, updated = excluded.updated""",
        metadata,
    )


def parent_session_id(directory: Path) -> str | None:
    parent = directory.parent
    return parent.parent.name if parent.name == "subagents" else None


def upsert_session(
    db: sqlite3.Connection, directory: Path, metadata: dict[str, object],
) -> None:
    journal = directory / f"{directory.name}.jsonl"
    result = db.execute(
        """INSERT INTO sessions (
               session_id, workspace_id, parent_session_id, created, updated,
               title, title_source, has_activity, provider, permission_preset,
               forked_from, fork_anchor_id, item_cursor, routing_summary,
               routing_summary_item_cursor, journal_mtime_ns
           ) VALUES (
               :session_id, :workspace_id, :parent_session_id, :created, :updated,
               :title, :title_source, :has_activity, :provider, :permission_preset,
               :forked_from, :fork_anchor_id, :item_cursor, :routing_summary,
               :routing_summary_item_cursor, :journal_mtime_ns
           ) ON CONFLICT(session_id) DO UPDATE SET
               workspace_id = excluded.workspace_id, created = excluded.created,
               updated = excluded.updated, title = excluded.title,
               title_source = excluded.title_source, has_activity = excluded.has_activity,
               provider = excluded.provider, permission_preset = excluded.permission_preset,
               forked_from = excluded.forked_from, fork_anchor_id = excluded.fork_anchor_id,
               item_cursor = excluded.item_cursor, routing_summary = excluded.routing_summary,
               routing_summary_item_cursor = excluded.routing_summary_item_cursor,
               journal_mtime_ns = excluded.journal_mtime_ns
           WHERE sessions.parent_session_id IS excluded.parent_session_id""",
        {
            "provider": None, "permission_preset": None,
            "forked_from": None, "fork_anchor_id": None,
            **metadata,
            "parent_session_id": parent_session_id(directory),
            "journal_mtime_ns": journal.stat().st_mtime_ns if journal.is_file() else None,
        },
    )
    if result.rowcount == 0:
        raise ValueError(f"session already exists: {directory.name!r}")
