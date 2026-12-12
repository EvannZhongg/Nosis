"""Migrate Session journals and populate their listing/title metadata.

Run with Python 3.11+ on Windows, macOS, or Linux after stopping Nosis:
    python scripts/migrate_sessions.py
    python scripts/migrate_sessions.py --sessions-dir /path/to/sessions

Missing historical cache counts remain unknown (null), not cache misses (0).
Single-question ask_user calls and answers become question/answer batches.
"""

import argparse
import io
import json
import os
import tempfile
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.atomic import atomic_write_text
from agent_core.session import message_from_dict
from agent_core.session_store import _write_session_metadata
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


def migrate_journal(path: Path) -> bool:
    original = path.read_bytes()
    lines = io.StringIO(original.decode("utf-8")).readlines()
    migrated: list[str] = []
    changed = False
    questions_by_call: dict[str, list[dict]] = {}
    questions_by_job: dict[str, list[dict]] = {}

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
        before = json.dumps(event, ensure_ascii=False)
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

        if event_type == "tool_started" and payload.get("name") == "ask_user":
            payload["arguments"] = migrate_question_arguments(payload["arguments"])
            arguments = payload["arguments"]
            if isinstance(arguments, dict) and "questions" in arguments:
                questions_by_call[event["tool_call_id"]] = arguments["questions"]

        if event_type == "message_appended":
            message = payload["message"]
            for call in message.get("tool_calls", []):
                if call["name"] == "ask_user":
                    call["arguments"] = migrate_question_arguments(call["arguments"])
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

        if event_type == "job_completed" and payload.get("kind") == "ask_user":
            result = json.loads(payload["result_content"])
            output = result["output"] if result.get("ok") is True else result
            migrated_output = migrate_question_result(
                output, questions_by_job.get(payload["job_id"])
            )
            if migrated_output != result:
                payload["result_content"] = json.dumps(
                    migrated_output, ensure_ascii=False
                )

        if json.dumps(event, ensure_ascii=False) != before:
            ending = (
                "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            )
            migrated.append(json.dumps(event, ensure_ascii=False) + ending)
            changed = True
        else:
            migrated.append(line)

    if not changed:
        return False

    backup = path.with_name(path.name + ".bak")
    # Reruns overwrite the backup: a journal migrated by an older revision of
    # this script can still need changes, and the file on disk is the only
    # remaining pre-migration copy at that point.
    with backup.open("wb") as file:
        file.write(original)
        file.flush()
        os.fsync(file.fileno())

    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=path.name + ".", delete=False
        ) as file:
            temporary = Path(file.name)
            file.write("".join(migrated).encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, path.stat().st_mode)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True


def migrate_metadata(path: Path) -> bool:
    metadata_path = path.parent / "session.json"
    original = metadata_path.read_bytes() if metadata_path.exists() else None
    metadata = json.loads(original) if original is not None else {}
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
    root = args.sessions_dir.expanduser()
    if not root.is_dir():
        parser.error(f"Session directory does not exist: {root}")

    migrated = 0
    skipped = 0
    metadata_updated = 0
    for path in sorted(root.rglob("*.jsonl")):
        if path.stem != path.parent.name:
            continue
        if migrate_journal(path):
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
