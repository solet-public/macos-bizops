"""Claude Stop hook for a managed session started with ends_when_done."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from os import fstat
from os.path import samestat
from pathlib import Path
from time import sleep
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import BinaryIO, TextIO

JOB_DONE_PROCESS = "plugin::agent_messaging_plugin::session_job_done"
TRANSCRIPT_QUIET_SECONDS = 30
_TRANSCRIPT_READ_CHUNK = 64 * 1024


def job_done_hook() -> dict[str, list[dict[str, str | bool | int]]]:
    return {"hooks": [{"type": "command", "command": '"$AGENT_WAKE_CLI" job-done', "async": True, "timeout": 120}]}


def _transcript_lines_from_end(transcript: BinaryIO, file_size: int) -> Iterator[bytes]:
    fragments: list[bytes] = []
    end = file_size
    while end:
        size = min(end, _TRANSCRIPT_READ_CHUNK)
        end -= size
        transcript.seek(end)
        chunk = transcript.read(size)
        if len(chunk) != size:
            raise ValueError("the Claude transcript changed during the read")
        first, *lines = chunk.split(b"\n")
        if not lines:
            fragments.append(first)
            continue
        last = b"".join([lines.pop(), *reversed(fragments)])
        if last or end + size != file_size:
            yield last
        yield from reversed(lines)
        fragments = [first]
    if fragments:
        yield b"".join(reversed(fragments))


def _last_turn_ended_before(transcript: BinaryIO, file_size: int, cutoff: datetime) -> bool:
    for line in _transcript_lines_from_end(transcript, file_size):
        match json.loads(line):
            case {"isSidechain": True}:
                continue
            case {"type": "user" | "queue-operation"}:
                return False
            case {"type": "assistant", "timestamp": str(timestamp), "message": {"stop_reason": (str() | None) as stop_reason}}:
                return datetime.fromisoformat(timestamp) <= cutoff and stop_reason == "end_turn"
            case {"type": str(row_type)} if row_type and row_type != "assistant":
                continue
            case _:
                raise ValueError("the Claude transcript row has an invalid shape")
    return False


def _transcript_stayed_quiet(path: Path) -> bool:
    with path.open("rb") as transcript:
        start = fstat(transcript.fileno())
        started_at = datetime.now(UTC)
        sleep(TRANSCRIPT_QUIET_SECONDS)
        latest = path.stat()
        if not samestat(latest, start) or latest.st_size < start.st_size:
            raise ValueError("the Claude transcript was replaced or shortened")
        cutoff = min(started_at, datetime.now(UTC) - timedelta(seconds=TRANSCRIPT_QUIET_SECONDS))
        quiet = _last_turn_ended_before(transcript, latest.st_size, cutoff)
        current = path.stat()
        if not samestat(current, latest) or current.st_size < latest.st_size:
            raise ValueError("the Claude transcript was replaced or shortened")
        return quiet and (current.st_size, current.st_mtime_ns) == (latest.st_size, latest.st_mtime_ns)


def report_job_done(stdin: TextIO, submit: Callable[[], None], warn: Callable[[str], None]) -> None:
    try:
        payload = json.load(stdin)
        if isinstance(payload, dict) and payload.get("background_tasks") == [] and payload.get("session_crons") == []:
            path = payload.get("transcript_path")
            if not isinstance(path, str) or not path:
                raise ValueError("the Claude Stop hook did not provide transcript_path")
            if _transcript_stayed_quiet(Path(path)):
                submit()
    except Exception as exc:  # noqa: BLE001 — a background hook reports faults without failing the turn
        warn(f"job-done: {' '.join(str(exc).splitlines())[:400]}")
