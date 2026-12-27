"""Durable launch and accepted-first-turn evidence for native hosts."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from .session_hosts import AcceptedUserTurn

logger = logging.getLogger(__name__)


def launch_time() -> datetime:
    return datetime.now(UTC)


def _path(instance: str) -> Path | None:
    home = os.environ.get("APP_HOME")
    return Path(home) / "data" / "accepted_turn_record" / f"{instance}.json" if home else None


def _write(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid4().hex}")
    try:
        temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def record_launch(instance: str, host_ref: str, workspace: Path, launched_at: datetime) -> None:
    path = _path(instance)
    if path is not None:
        _write(
            path,
            {
                "agent_instance_id": instance,
                "host_ref": host_ref,
                "workspace": str(workspace),
                "launched_at": launched_at.isoformat(),
            },
        )


def _record(instance: str) -> dict[str, Any] | None:
    path = _path(instance)
    if path is None or not path.exists():
        return None
    return cast("dict[str, Any]", json.loads(path.read_text(encoding="utf-8")))


def transcript_rows(path: Path) -> Iterator[dict[str, Any]]:
    """Every JSON line of a runtime's own transcript."""
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


class AcceptedTurnRecordMixin:
    """Read the durable host reference and cache the first runtime turn.

    Each driver supplies where its runtime's transcript is and how a turn reads
    from it, so this record holds no runtime of its own. A record from before it named
    its instance answers unavailable and is not read under its file's name, by decision.
    """

    transcript_locator: Callable[[str, datetime], Path | None]
    turn_reader: Callable[[Iterable[dict[str, Any]], str], Iterator[AcceptedUserTurn]]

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
        if "agent_instance_id" not in record:
            logger.warning("read_accepted_user_turn unavailable: the launch record names no instance (agent_instance_id=%s)", agent_instance_id)
            raise AcceptedTurnUnavailableError("the launch record names no instance")
        instance = cast("str", record["agent_instance_id"])
        cached = record.get("turn")
        if cached is not None:
            return AcceptedUserTurn(cached["turn_id"], cached["sequence"], bytes.fromhex(cached["content_hex"]), instance)
        transcript = self.transcript_locator(record["workspace"], datetime.fromisoformat(record["launched_at"]))
        turn = next(self.turn_reader(transcript_rows(transcript), instance), None) if transcript else None
        if turn is not None:
            record["turn"] = {
                "turn_id": turn.turn_id,
                "sequence": turn.sequence,
                "content_hex": turn.content.hex(),
            }
            _write(path, record)
        return turn

    def accepted_start_turns(self, agent_instance_id: str) -> int | None:
        """The count in the transcript now, else the last number read; a fault changes nothing else."""
        kept: int | None = None
        try:
            path, record = _path(agent_instance_id), _record(agent_instance_id)
            if path is None or record is None or "turn" not in record or "agent_instance_id" not in record:
                return None
            kept = cast("int | None", record.get("accepted_start_turns"))
            count = self._start_turns_in_transcript(record)
            if count is None:
                return kept
            if count != kept:
                record["accepted_start_turns"] = count
                _write(path, record)
        except Exception as exc:  # noqa: BLE001 -- counting never changes the answer
            logger.warning("read_accepted_user_turn: the start turn was not counted (agent_instance_id=%s, %s)", agent_instance_id, type(exc).__name__)
            return kept
        return count

    def _start_turns_in_transcript(self, record: dict[str, Any]) -> int | None:
        """None when there is no transcript, or it no longer holds the start turn."""
        transcript = self.transcript_locator(record["workspace"], datetime.fromisoformat(record["launched_at"]))
        if transcript is None:
            return None
        start_id, start = record["turn"]["turn_id"], bytes.fromhex(record["turn"]["content_hex"])
        count, held = 0, False
        for turn in self.turn_reader(transcript_rows(transcript), record["agent_instance_id"]):
            if turn.content == start:
                count += 1
                held = held or turn.turn_id == start_id
        return count if held else None
