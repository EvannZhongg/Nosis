"""Read Journal records and prepare append-only logs after an interrupted write."""

import json
import os
from typing import BinaryIO, Callable, Iterator, TextIO


def prepare_append(file: BinaryIO) -> None:
    end = file.seek(0, os.SEEK_END)
    if not end:
        return
    file.seek(end - 1)
    if file.read(1) == b"\n":
        return

    cursor = end
    start = 0
    while cursor:
        chunk_start = max(0, cursor - 4096)
        file.seek(chunk_start)
        chunk = file.read(cursor - chunk_start)
        newline = chunk.rfind(b"\n")
        if newline != -1:
            start = chunk_start + newline + 1
            break
        cursor = chunk_start

    file.seek(start)
    tail = file.read(end - start)
    try:
        json.loads(tail)
    except (json.JSONDecodeError, UnicodeDecodeError):
        # Only an unfinished final record can be discarded during replay.
        file.truncate(start)
    else:
        file.write(b"\n")
    file.seek(0, os.SEEK_END)


def read_journal_records(
    file: TextIO, *, should_cancel: Callable[[], bool] | None = None,
) -> Iterator[dict[str, object]]:
    item_index = 0
    for line in file:
        if should_cancel is not None and should_cancel():
            return
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            # An interrupted append can leave an incomplete final record.
            if not line.endswith("\n"):
                return
            raise
        # Reconstruct the original item position for replay, fork and index
        # rebuild, counting even messages excluded from history search.
        if record.get("event_type") == "message_appended" and isinstance(record["payload"].get("message"), dict):
            record["item_index"] = item_index
            item_index += 1
        yield record
