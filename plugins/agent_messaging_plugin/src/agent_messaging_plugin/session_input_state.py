"""Whether a session is waiting on its own question.

A session, or any asker on its behalf, reports that the session is or is no
longer waiting on a question. The record keeps one field, ``needs_input_since``:
the UTC time of the first report that it is waiting, blank when it is not. A
repeat report keeps the first time. The report is not a lifecycle transition,
and an ended record is never written: :func:`needs_input_of` reads an ended
record as not waiting from its lifecycle state, so the end itself writes nothing
here.

The write is one predicated update on the record's id, the lifecycle state it was
read in, and the ``needs_input_since`` it was read with. A write that matches no
row lost a race; the fresh read then decides: an ended record is reported as
ended, a record that already says what was asked is reported unchanged, and a
record that is still live but says something else is considered again.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE
from ananta.llm.agent_messaging.state_results import require_updated

from .asker_change_signal import asker_change_signal
from .schema import LIFECYCLE_RETIRED, LIFECYCLE_TERMINATED, TABLE_MANAGED_SESSION
from .session_lifecycle_store import SessionNotFoundError, read_managed_session

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ananta.interfaces.state_management_interface import StateManagementInterface

logger = logging.getLogger(__name__)

NEEDS_INPUT_SINCE = "needs_input_since"
_ENDED_STATES = frozenset({LIFECYCLE_TERMINATED, LIFECYCLE_RETIRED})
# Each further attempt needs another writer to have changed this record in between.
_MAX_ATTEMPTS = 3


class InputStateError(Exception):
    """A refused report: ``parameter_invalid``, ``session_not_found`` or ``write_contended``."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def _since_of(row: Mapping[str, Any]) -> str:
    return str(row.get(NEEDS_INPUT_SINCE) or "")


def needs_input_of(row: Mapping[str, Any]) -> bool:
    """True while the record has not ended and a report that it is waiting stands."""
    return bool(_since_of(row)) and row.get("lifecycle_state") not in _ENDED_STATES


def _read(state: StateManagementInterface, instance: str) -> dict[str, Any]:
    try:
        return read_managed_session(state, instance)
    except SessionNotFoundError as exc:
        raise InputStateError("session_not_found", f"no managed session {instance!r}") from exc


def _settled(row: Mapping[str, Any], needs_input: bool) -> bool:
    """Nothing to write: the record has ended, or it already says what was asked."""
    return row["lifecycle_state"] in _ENDED_STATES or bool(_since_of(row)) == needs_input


def _result(row: Mapping[str, Any], *, changed: bool) -> dict[str, Any]:
    lifecycle_state = str(row.get("lifecycle_state") or "")
    return {
        "agent_instance_id": str(row["agent_instance_id"]),
        "needs_input": needs_input_of(row),
        "changed": changed,
        "already_ended": lifecycle_state in _ENDED_STATES,
        "lifecycle_state": lifecycle_state,
    }


def _guarded_write(state: StateManagementInterface, row: Mapping[str, Any], value: str) -> bool:
    """Write ``value`` only if the record still has the state and report it was read with."""
    observed = row.get(NEEDS_INPUT_SINCE)
    filters: dict[str, Any] = {
        "agent_instance_id": row["agent_instance_id"],
        "lifecycle_state": row["lifecycle_state"],
        "is_deleted": 0,
        NEEDS_INPUT_SINCE: {"op": "is_null"} if observed is None else observed,
    }
    updated = require_updated(
        state.update_state(
            AGENT_ROLE_BINDING_NAMESPACE,
            {"table": TABLE_MANAGED_SESSION, "filters": filters},
            {NEEDS_INPUT_SINCE: value},
        ),
    )
    return updated == 1


def set_needs_input(
    state: StateManagementInterface,
    *,
    agent_instance_id: object,
    needs_input: object,
    directed_by: str,
) -> dict[str, Any]:
    """Record that the session is (``True``) or is no longer (``False``) waiting on a question.

    Returns ``agent_instance_id``, ``needs_input`` as read after the call,
    ``changed`` (this call wrote the record), ``already_ended`` (the record had
    ended and was left as it is) and ``lifecycle_state``.
    """
    if not isinstance(agent_instance_id, str) or not agent_instance_id.strip():
        raise InputStateError("parameter_invalid", "agent_instance_id must be a non-blank string")
    if not isinstance(needs_input, bool):
        raise InputStateError("parameter_invalid", "needs_input must be true or false")
    instance = agent_instance_id.strip()
    row = _read(state, instance)
    for _attempt in range(_MAX_ATTEMPTS):
        if _settled(row, needs_input):
            return _result(row, changed=False)
        value = datetime.now(UTC).isoformat() if needs_input else ""
        if _guarded_write(state, row, value):
            asker_change_signal.mark_changed(row.get("asker"))
            logger.info("session %s needs_input=%s, reported by %s", instance, needs_input, directed_by)
            return _result(_read(state, instance), changed=True)
        row = _read(state, instance)
    if _settled(row, needs_input):
        return _result(row, changed=False)
    raise InputStateError(
        "write_contended",
        f"managed session {instance!r} changed under each of {_MAX_ATTEMPTS} writes; nothing was written",
    )


__all__ = ["NEEDS_INPUT_SINCE", "InputStateError", "needs_input_of", "set_needs_input"]
