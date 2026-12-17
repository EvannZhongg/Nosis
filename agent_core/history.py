"""Searchable Session text and bounded context from the append-only Journal."""

import json
import re
import sqlite3
from collections import deque
from pathlib import Path
from typing import Callable, Iterable, Iterator

from .content import text_content
from .jsonl import read_journal_records
from .session import message_from_dict
from .session_paths import _validate_session_id, workspace_directory


MAX_HISTORY_FIELD_CHARS = 4000


def history_document(
    kind: str, payload: dict, seq: int, timestamp: str, item_index: int | None,
    *, include_tool_calls: bool = False,
) -> dict | None:
    if kind == "context_archived":
        summary = payload.get("summary")
        if isinstance(summary, str) and summary:
            return {
                "seq": seq, "item_index": None, "role": None, "origin": None,
                "source": kind, "timestamp_utc": timestamp, "text": summary,
            }
        return None
    if kind != "message_appended":
        return None
    data = payload.get("message")
    if not isinstance(data, dict) or data["role"] not in ("assistant", "user"):
        return None
    message = message_from_dict(data)
    if message.is_user_authored:
        source = payload.get("user_source", "user_input")
    elif message.role == "assistant" and message.origin == "conversation":
        source = "assistant"
    else:
        return None
    text = text_content(message.content)
    calls = message.tool_calls if include_tool_calls and source == "assistant" else ()
    if not text and not calls:
        return None
    return {
        "seq": seq, "item_index": item_index, "role": message.role,
        "origin": message.origin, "source": source,
        "timestamp_utc": data.get("timestamp_utc", timestamp), "text": text,
        **({"tool_calls": [call.to_dict() for call in calls]} if calls else {}),
    }


def journal_documents(
    journal: Path, *, include_tool_calls: bool = False,
    should_cancel: Callable[[], bool] | None = None,
) -> Iterator[dict]:
    with journal.open(encoding="utf-8") as file:
        for record in read_journal_records(file, should_cancel=should_cancel):
            kind = record.get("event_type")
            if kind not in ("message_appended", "context_archived"):
                continue
            document = history_document(
                kind, record["payload"], record["seq"], record["timestamp_utc"], record.get("item_index"),
                include_tool_calls=include_tool_calls,
            )
            if document is not None:
                yield document


def insert_documents(db: sqlite3.Connection, session_id: str, documents: Iterable[dict]) -> None:
    # A schema rebuild during append may already have projected the flushed events.
    db.executemany(
        """INSERT INTO documents (session_id, seq, item_index, role, origin, source, timestamp_utc, text)
           VALUES (:session_id, :seq, :item_index, :role, :origin, :source, :timestamp_utc, :text)
           ON CONFLICT(session_id, seq) DO NOTHING""",
        ({"session_id": session_id, **document} for document in documents),
    )


def _sessions(
    db: sqlite3.Connection, workspace_id: str | None, session_id: str | None, include_subagents: bool,
) -> sqlite3.Cursor:
    filters = ["s.has_activity = 1", "s.journal_mtime_ns IS NOT NULL"]
    params = []
    if workspace_id is not None:
        filters.append("s.workspace_id = ?")
        params.append(workspace_id)
    if session_id is not None:
        filters.append("s.session_id = ?")
        params.append(session_id)
    if not include_subagents:
        filters.append("s.parent_session_id IS NULL")
    db.row_factory = sqlite3.Row
    return db.execute(
        f"""SELECT s.session_id, s.parent_session_id, s.title, w.path AS workspace
            FROM sessions s JOIN workspaces w USING (workspace_id)
            WHERE {' AND '.join(filters)}
            ORDER BY rtrim(w.updated, 'Z') DESC, w.path DESC, s.journal_mtime_ns DESC, s.session_id DESC""",
        params,
    )


def search_documents(
    db: sqlite3.Connection, query: str, *, limit: int, per_session_limit: int,
    workspace_id: str | None, session_id: str | None, include_subagents: bool,
    conversation_only: bool = False, should_cancel: Callable[[], bool] | None = None,
) -> tuple[list[dict], bool]:
    query = query.strip()
    if not query or limit <= 0 or per_session_limit <= 0 or (should_cancel and should_cancel()):
        return [], False
    # Preserve literal, Unicode case-insensitive matching and original string
    # offsets. SQLite LIKE only folds ASCII by default.
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    db.create_function("matches", 1, lambda text: pattern.search(text) is not None)
    if should_cancel:
        db.set_progress_handler(should_cancel, 1000)
    visible = "AND origin = 'conversation'" if conversation_only else ""
    order = "ASC" if conversation_only else "DESC"
    sql = f"""SELECT seq, item_index, role, origin, source, timestamp_utc, text
              FROM documents WHERE session_id = ? {visible} AND matches(text)
              ORDER BY seq {order} LIMIT ?"""
    # Transcript search keeps its grouped order. For the Agent, collect the
    # first match from each session before spending slots on second matches.
    interleave = not conversation_only and session_id is None
    rounds = [[] for _ in range(per_session_limit if interleave else 1)]
    # The transcript caller already requests an extra row for its own pagination.
    stop_after = limit if conversation_only else limit + 1
    more_in_session = set()
    try:
        for session in _sessions(db, workspace_id, session_id, include_subagents):
            if should_cancel and should_cancel():
                return [], False
            rows = list(db.execute(sql, (session["session_id"], per_session_limit + 1)))
            title = session["title"]
            if (
                not conversation_only and pattern.search(title)
                and not any(title == row["text"] for row in rows)
            ):
                rows.append({"source": "title", "text": title})
            if len(rows) > per_session_limit:
                more_in_session.add(session["session_id"])
            for rank, row in enumerate(rows[:per_session_limit]):
                match = pattern.search(row["text"])
                hit = {**session, **row, "title": title or session["session_id"]}
                if conversation_only:
                    hit.update(match_start=match.start(), match_end=match.end())
                else:
                    start = max(0, match.start() - 80)
                    hit["snippet"] = hit.pop("text")[start:max(start + 240, match.end())]
                rounds[rank if interleave else 0].append(hit)
            if len(rounds[0]) >= stop_after:
                break
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT and should_cancel and should_cancel():
            return [], False
        raise
    if should_cancel and should_cancel():
        return [], False
    results = [hit for group in rounds for hit in group]
    if not conversation_only:
        more_in_session.update(hit["session_id"] for hit in results[limit:])
    results = results[:limit]
    for hit in results:
        hit["has_more_in_session"] = hit["session_id"] in more_in_session
    return results, bool(more_in_session)


def read_history(
    db: sqlite3.Connection, root: Path, *, workspace_id: str | None, session_id: str,
    include_subagents: bool, seq: int | None, context: int, include_tool_calls: bool,
    should_cancel: Callable[[], bool] | None = None,
) -> dict:
    session = _sessions(db, workspace_id, session_id, include_subagents).fetchone()
    if session is None:
        raise ValueError("Session not found in the requested history scope")
    if include_tool_calls:
        journal = _journal_path(db, root, session)
        before = deque(maxlen=context)
        after = []
        for entry in journal_documents(journal, include_tool_calls=True, should_cancel=should_cancel):
            if seq is None or entry["seq"] < seq:
                before.append(entry)
            else:
                after.append(entry)
                if len(after) > context:
                    break
    else:
        # Seek on the (session_id, seq) primary key in both directions.
        select = """SELECT seq, item_index, role, origin, source, timestamp_utc, text
                    FROM documents WHERE session_id = ?"""
        params = (session_id,) if seq is None else (session_id, seq)
        bound = "" if seq is None else " AND seq < ?"
        before = [dict(row) for row in db.execute(
            select + bound + " ORDER BY seq DESC LIMIT ?", (*params, context),
        )]
        before.reverse()
        after = [] if seq is None else [dict(row) for row in db.execute(
            select + " AND seq >= ? ORDER BY seq LIMIT ?", (session_id, seq, context + 1),
        )]
    if should_cancel and should_cancel():
        return {}
    if seq is not None and (not after or after[0]["seq"] != seq):
        raise ValueError("History entry not found")
    entries = [*before, *after]
    for entry in entries:
        if entry["text"]:
            _clip_field(entry, "text")
        for call in entry.get("tool_calls", ()):
            _clip_field(call, "arguments")
    return {**session, "entries": entries}


def _clip_field(record: dict, key: str) -> None:
    value = record[key]
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) > MAX_HISTORY_FIELD_CHARS:
        record[key] = text[:MAX_HISTORY_FIELD_CHARS]
        record[f"{key}_truncated"] = True
        record[f"{key}_original_chars"] = len(text)


def _journal_path(db: sqlite3.Connection, root: Path, session: sqlite3.Row) -> Path:
    # Start from the scoped row. The caller cannot supply a filesystem path.
    current = session
    path = Path()
    while True:
        _validate_session_id(current["session_id"])
        path = Path(current["session_id"]) / path
        parent = current["parent_session_id"]
        if parent is None:
            break
        path = "subagents" / path
        current = db.execute(
            "SELECT session_id, parent_session_id FROM sessions WHERE session_id = ?", (parent,),
        ).fetchone()
    return workspace_directory(root, session["workspace"]) / path / f"{session['session_id']}.jsonl"
