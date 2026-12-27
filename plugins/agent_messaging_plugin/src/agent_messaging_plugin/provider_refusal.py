"""Recognize the measured Claude weekly refusal from a transcript's final record."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from os import SEEK_END
from typing import TYPE_CHECKING, cast

from .session_hosts import AGENT_RUNTIME_CLAUDE_CODE

if TYPE_CHECKING:
    from pathlib import Path

_SESSION_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_TAIL_BYTES = 128 * 1024
_WINDOW = "seven_day"


@dataclass(frozen=True, slots=True)
class RefusedProvider:
    source_key: str
    reset: datetime
    advisory: str | None
    runtime: str
    provider: str = "anthropic"
    window: str = _WINDOW


@dataclass(frozen=True, slots=True)
class IgnoredRefusal:
    advisory: str


def _object(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _reset_instant(epoch: object) -> datetime | None:
    if type(epoch) is not int:
        return None
    try:
        return datetime.fromtimestamp(epoch, UTC)
    except (ValueError, OverflowError, OSError):
        return None


def classify_claude_record(record: object, now: datetime) -> RefusedProvider | IgnoredRefusal:
    """Classify structured evidence without interpreting transcript prose."""
    row = _object(record)
    if row.get("type") != "assistant":
        return IgnoredRefusal("no_final_assistant_record")
    if row.get("error") != "rate_limit":
        return IgnoredRefusal("not_rate_limit")
    if row.get("apiError") != "usage_limit_reached":
        return IgnoredRefusal("unrecognized_rate_limit")
    info = _object(_object(row.get("apiErrorParams")).get("rate_limit_info"))
    if info.get("rateLimitType") != _WINDOW:
        return IgnoredRefusal("unrecognized_window")
    if info.get("isUsingOverage") is not False:
        return IgnoredRefusal("overage_status_unknown_or_in_use")
    reset = _reset_instant(info.get("resetsAt"))
    if reset is None:
        return IgnoredRefusal("reset_unavailable")
    source_key = row.get("uuid")
    if not isinstance(source_key, str) or not source_key.strip():
        return IgnoredRefusal("record_key_unavailable")
    # This module reads Claude transcripts only, so its refusal is always Claude's.
    return RefusedProvider(source_key, reset, "reset_passed" if reset <= now else None, AGENT_RUNTIME_CLAUDE_CODE)


def _final_line(path: Path) -> bytes:
    with path.open("rb") as stream:
        size = stream.seek(0, SEEK_END)
        offset = max(0, size - _TAIL_BYTES)
        stream.seek(offset)
        tail = stream.read(_TAIL_BYTES)
        if stream.seek(0, SEEK_END) != size:
            return b""
    if offset:
        # Only complete lines after the first delimiter are attributable.
        tail = tail.partition(b"\n")[2]
    return tail.rstrip().rpartition(b"\n")[2]


def final_refusal_for_session(transcript_root: Path, claude_session_id: str, now: datetime) -> RefusedProvider | IgnoredRefusal:
    """Find one mapped transcript and examine only its bounded tail."""
    if _SESSION_ID.fullmatch(claude_session_id) is None:
        return IgnoredRefusal("transcript_session_id_invalid")
    paths = list(transcript_root.glob(f"*/{claude_session_id}.jsonl"))
    if not paths:
        return IgnoredRefusal("transcript_absent")
    if len(paths) != 1:
        return IgnoredRefusal("transcript_ambiguous")
    path = paths[0]
    if not path.is_file():
        return IgnoredRefusal("transcript_unreadable")
    try:
        line = _final_line(path)
    except OSError:
        return IgnoredRefusal("transcript_unreadable")
    if not line:
        return IgnoredRefusal("transcript_final_line_unavailable")
    try:
        record: object = json.loads(line)
    except (ValueError, RecursionError):
        return IgnoredRefusal("transcript_final_line_invalid")
    return classify_claude_record(record, now)
