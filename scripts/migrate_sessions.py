"""Migrate Session journals and populate their listing/title metadata.

Run with Python 3.11+ on Windows, macOS, or Linux after stopping Nosis:
    python scripts/migrate_sessions.py
    python scripts/migrate_sessions.py --sessions-dir /path/to/sessions

Missing historical cache counts remain unknown (null), not cache misses (0).
Pending ask_user answers become individual job results.
Turn origins are recovered from scheduled runs and nested subagent journals.
"""

import argparse
import io
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.atomic import atomic_write_text
from agent_core.scheduler import SchedulerService
from agent_core.session import message_from_dict
from agent_core.session_store import (
    JsonlSessionStore, SessionInUseError, _open_journal_file, _write_session_metadata,
)
from agent_core.session_title import initial_session_title
from agent_core.user_questions import validate_questions


def migrate_question_arguments(arguments: object) -> object:
    if not isinstance(arguments, dict) or "question" not in arguments:
        return arguments
    try:
        questions = validate_questions(
            [
                {
                    "id": "q1",
                    "question": arguments["question"],
                    "options": arguments["options"],
                    "multiple": False,
                    "allow_free_text": arguments.get("allow_free_text", False),
                }
            ]
        )
    except (KeyError, ValueError):
        # A call the old tool already rejected keeps its raw arguments.
        return arguments
    return {"questions": questions}


def migrate_question_result(output: dict, questions: list[dict] | None) -> dict:
    if "answer" in output:
        question = output["question"]
        answer = output["answer"]
        if questions is None:
            questions = [{"id": "q1", "question": question}]
    elif output.get("type") in {"option", "text"}:
        if questions is None:
            raise ValueError("ask_user answer has no corresponding question")
        answer = output
    else:
        return output
    result = {"question_id": questions[0]["id"]}
    if answer["type"] == "option":
        result["options"] = [{"id": answer["id"], "label": answer["label"]}]
    elif answer["type"] == "text":
        result["text"] = answer["text"]
    else:
        raise ValueError("unknown ask_user answer type")
    return {"questions": questions, "answers": [result]}


def migrate_journal(
    path: Path, scheduled_turns: set[tuple[str, str]], *, is_subagent: bool,
) -> bool:
    original = path.read_bytes().decode("utf-8")
    lines = io.StringIO(original)
    migrated: list[str] = []
    changed = False
    questions_by_call: dict[str, list[dict]] = {}
    questions_by_job: dict[str, list[dict]] = {}
    incremental_jobs: set[str] = set()
    pending_answers: dict[str, tuple[dict, dict]] = {}

    for number, line in enumerate(lines, 1):
        if not line.strip():
            migrated.append(line)
            continue
        try:
            event = json.loads(line)
            if not isinstance(event, dict) or not isinstance(
                event.get("payload"), dict
            ):
                raise ValueError("event and payload must be objects")
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"{path}:{number}: invalid Journal event") from exc

        payload = event["payload"]
        event_type = event.get("event_type")
        line_changed = False
        if event_type == "turn_started":
            if "source" not in payload:
                if is_subagent:
                    payload["source"] = "delegation"
                elif (path.stem, event["turn_id"]) in scheduled_turns:
                    payload["source"] = "scheduled"
                else:
                    payload["source"] = "user"
                line_changed = True
            if "interactive" not in payload:
                payload["interactive"] = payload["source"] != "scheduled"
                line_changed = True

        if event_type == "model_completed":
            usage = payload["usage"]
            if usage is not None:
                if not isinstance(usage, dict):
                    raise ValueError(
                        f"{path}:{number}: model_completed usage must be an object or null"
                    )
                for field in ("cache_read_tokens", "cache_write_tokens"):
                    if field not in usage:
                        usage[field] = None
                        line_changed = True

        if event_type == "tool_started" and payload.get("name") == "ask_user":
            arguments = migrate_question_arguments(payload["arguments"])
            if arguments != payload["arguments"]:
                payload["arguments"] = arguments
                line_changed = True
            if isinstance(arguments, dict) and "questions" in arguments:
                questions_by_call[event["tool_call_id"]] = arguments["questions"]

        if event_type == "job_result_available":
            incremental_jobs.add(payload["job_id"])

        if event_type == "message_appended":
            for job_id in payload.get("job_ids", ()):
                pending_answers.pop(job_id, None)
            message = payload["message"]
            for call in message.get("tool_calls", []):
                if call["name"] == "ask_user":
                    arguments = migrate_question_arguments(call["arguments"])
                    if arguments != call["arguments"]:
                        call["arguments"] = arguments
                        line_changed = True
                    if (
                        isinstance(call["arguments"], dict)
                        and "questions" in call["arguments"]
                    ):
                        questions_by_call[call["id"]] = call["arguments"]["questions"]
            questions = questions_by_call.get(message.get("tool_call_id"))
            if message.get("role") == "tool" and questions is not None:
                result = json.loads(message["content"])
                if result.get("ok") is True:
                    output = result["output"]
                    if isinstance(output, dict):
                        if output.get("kind") == "ask_user" and "job_id" in output:
                            questions_by_job[output["job_id"]] = questions
                        migrated_output = migrate_question_result(output, questions)
                        if migrated_output != output:
                            result["output"] = migrated_output
                            message["content"] = json.dumps(result, ensure_ascii=False)
                            line_changed = True

        if (
            event_type == "job_completed"
            and payload.get("kind") == "ask_user"
            and "result_content" in payload
        ):
            job_id = payload["job_id"]
            result = json.loads(payload.pop("result_content"))
            line_changed = True
            if job_id not in incremental_jobs:
                output = result["output"] if result.get("ok") is True else result
                batch = migrate_question_result(output, questions_by_job.get(job_id))
                answers = batch.get("answers")
                # A cancelled or failed call keeps its error result and no answers.
                if answers is not None:
                    pending_answers[job_id] = event, batch
                    cancelled = sum(
                        bool(answer.get("cancelled")) for answer in answers
                    )
                    payload["result_summary"] = {
                        "answered": len(answers) - cancelled,
                        "cancelled": cancelled,
                        "total": len(answers),
                    }

        if line_changed:
            ending = (
                "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            )
            migrated.append(json.dumps(event, ensure_ascii=False) + ending)
            changed = True
        else:
            migrated.append(line)

    if not changed:
        return False

    # Append only undelivered outcomes, keeping existing event sequence numbers.
    if pending_answers:
        seq = event["seq"]
        if not migrated[-1].endswith("\n"):
            migrated.append("\n")
        for job_id, (terminal, batch) in pending_answers.items():
            questions = {question["id"]: question for question in batch["questions"]}
            for answer in batch["answers"]:
                seq += 1
                result_id = answer["question_id"]
                update = {
                    **terminal,
                    "seq": seq,
                    "event_id": str(uuid4()),
                    "event_type": "job_result_available",
                    "payload": {
                        "job_id": job_id,
                        "result_id": result_id,
                        "output": {"questions": [questions[result_id]], "answers": [answer]},
                    },
                }
                migrated.append(json.dumps(update, ensure_ascii=False) + "\n")

    backup = path.with_name(path.name + ".bak")
    # Reruns overwrite the backup: a journal migrated by an older revision of
    # this script can still need changes, and the file on disk is the only
    # remaining pre-migration copy at that point.
    atomic_write_text(backup, original)
    atomic_write_text(path, "".join(migrated), mode=path.stat().st_mode)
    return True


def listing_metadata(path: Path, metadata: dict[str, object]) -> dict[str, object]:
    with path.open(encoding="utf-8") as file:
        records = [json.loads(line) for line in file if line.strip()]
    updated = dict(metadata)
    if "title" not in updated:
        message = next(
            (
                record["payload"]["message"]
                for record in records
                if record["event_type"] == "message_appended"
                and record["payload"].get("message", {}).get("role") == "user"
            ),
            None,
        )
        updated["title"] = (
            initial_session_title(message_from_dict(message), path.stem)
            if message is not None
            else path.stem
        )
    if "title_source" not in updated:
        updated["title_source"] = "manual" if metadata.get("title") else "initial"
    updated["has_activity"] = any(
        record["event_type"] not in {"permission_preset_changed", "plan_updated"}
        for record in records
    )
    return updated


def migrate_metadata(path: Path) -> bool:
    metadata_path = path.parent / "session.json"
    original = metadata_path.read_bytes() if metadata_path.exists() else None
    metadata = json.loads(original) if original is not None else {}
    updated = listing_metadata(path, metadata)
    if updated == metadata:
        return False
    if original is not None:
        atomic_write_text(
            metadata_path.with_name("session.json.bak"), original.decode("utf-8")
        )
    _write_session_metadata(path.parent, updated)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sessions-dir",
        type=Path,
        default=Path.home() / ".nosis" / "sessions",
        help="Session root (default: ~/.nosis/sessions)",
    )
    args = parser.parse_args()
    root = args.sessions_dir.expanduser().resolve()
    if not root.is_dir():
        parser.error(f"Session directory does not exist: {root}")

    scheduled_turns = {
        (run.session_id, run.turn_id)
        for run in SchedulerService(root.parent / "schedule.jsonl").runs
    }
    migrated = 0
    skipped = 0
    metadata_updated = 0
    stores = {root: JsonlSessionStore(root)}
    for path in sorted(root.rglob("*.jsonl")):
        if path.stem != path.parent.name:
            continue
        parent = path.parent.parent
        is_subagent = parent.name == "subagents"
        store_root = parent if is_subagent else root
        if store_root not in stores:
            stores[store_root] = JsonlSessionStore(store_root, group_by_workspace=False)
        with stores[store_root]._locked_session(path.stem):
            # Keep the Session lock across the writer check and atomic replacement.
            if os.name == "nt":
                try:
                    with _open_journal_file(path):
                        pass
                except SessionInUseError:
                    print(f"Skipped active Session: {path}")
                    continue
            if migrate_journal(path, scheduled_turns, is_subagent=is_subagent):
                print(f"Migrated: {path}")
                migrated += 1
            else:
                skipped += 1
            if migrate_metadata(path):
                metadata_updated += 1
    print(
        f"Migrated {migrated} Session journal(s), skipped {skipped} already up to date."
    )
    print(f"Updated metadata for {metadata_updated} Session(s).")


if __name__ == "__main__":
    main()
