"""Durable launch and accepted-first-turn evidence for native hosts."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .session_hosts import AcceptedUserTurn


def launch_time() -> datetime:
    return datetime.now(UTC)


def _path(instance: str) -> Path | None:
    home = os.environ.get("APP_HOME")
    return Path(home) / "data" / "accepted_turn_record" / f"{instance}.json" if home else None


def _write(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


def record_launch(instance: str, host_ref: str, runtime: str, workspace: Path, launched_at: datetime) -> None:
    path = _path(instance)
    if path is not None:
        _write(
            path,
            {
                "host_ref": host_ref,
                "runtime": runtime,
                "workspace": str(workspace),
                "launched_at": launched_at.isoformat(),
            },
        )


def _record(instance: str) -> dict[str, Any] | None:
    path = _path(instance)
    if path is None or not path.exists():
        return None
    return cast("dict[str, Any]", json.loads(path.read_text(encoding="utf-8")))


def _lines(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def _claude_matches(path: Path, workspace: str, launched_at: datetime) -> bool:
    for row in _lines(path):
        if "cwd" in row:
            stamp = row.get("timestamp")
            if not isinstance(stamp, str):
                return False
            return row["cwd"] == workspace and datetime.fromisoformat(stamp.replace("Z", "+00:00")) >= launched_at
    return False


def _claude_transcript(workspace: str, launched_at: datetime) -> Path | None:
    name = "".join(c if c.isascii() and c.isalnum() else "-" for c in workspace)
    folder = Path.home() / ".claude" / "projects" / name
    matches = [path for path in folder.glob("*.jsonl") if _claude_matches(path, workspace, launched_at)]
    if len(matches) > 1:
        raise RuntimeError("ambiguous Claude transcripts")
    return matches[0] if matches else None


def _codex_transcript(workspace: str, launched_at: datetime) -> Path | None:
    from .codex_window_ingest import find_rollout
    from .session_end import codex_sessions_root

    result = find_rollout(codex_sessions_root(), workspace, launched_at, launched_at.astimezone().date())
    if result == "rollout_ambiguous":
        raise RuntimeError("ambiguous Codex rollouts")
    return result if isinstance(result, Path) else None


def _codex_turn(row: dict[str, Any], sequence: int) -> AcceptedUserTurn | None:
    from .session_hosts import AcceptedUserTurn

    payload = row.get("payload", {})
    if not (row.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "user"):
        return None
    content = payload.get("content")
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "input_text" and isinstance(content[0].get("text"), str):
        return AcceptedUserTurn(payload["id"], sequence, content[0]["text"].encode("utf-8"))
    return None


def _claude_turn(row: dict[str, Any], sequence: int) -> AcceptedUserTurn | None:
    from .session_hosts import AcceptedUserTurn

    if row.get("type") != "user" or row.get("isMeta"):
        return None
    content = row.get("message", {}).get("content")
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "text":
        content = content[0].get("text")
    return AcceptedUserTurn(row["uuid"], sequence, content.encode("utf-8")) if isinstance(content, str) else None


def _turn(path: Path, runtime: str) -> AcceptedUserTurn | None:
    context = False
    for sequence, row in enumerate(_lines(path), start=1):
        if runtime == "codex":
            if row.get("type") == "turn_context":
                context = True
            turn = _codex_turn(row, sequence) if context else None
        else:
            turn = _claude_turn(row, sequence)
        if turn is not None:
            return turn
    return None


class AcceptedTurnRecordMixin:
    """Read the durable host reference and cache the first runtime turn."""

    def recorded_host_ref(self, agent_instance_id: str) -> str | None:
        record = _record(agent_instance_id)
        return None if record is None else cast("str", record["host_ref"])

    def accepted_user_turn(self, agent_instance_id: str) -> AcceptedUserTurn | None:
        from .session_hosts import AcceptedTurnUnavailableError, AcceptedUserTurn

        path = _path(agent_instance_id)
        if path is None:
            raise AcceptedTurnUnavailableError("APP_HOME is unset")
        record = _record(agent_instance_id)
        if record is None:
            return None
        cached = record.get("turn")
        if cached is not None:
            return AcceptedUserTurn(cached["turn_id"], cached["sequence"], bytes.fromhex(cached["content_hex"]))
        launched_at = datetime.fromisoformat(record["launched_at"])
        transcript = (_codex_transcript if record["runtime"] == "codex" else _claude_transcript)(record["workspace"], launched_at)
        turn = _turn(transcript, record["runtime"]) if transcript else None
        if turn is not None:
            record["turn"] = {
                "turn_id": turn.turn_id,
                "sequence": turn.sequence,
                "content_hex": turn.content.hex(),
            }
            _write(path, record)
        return turn
