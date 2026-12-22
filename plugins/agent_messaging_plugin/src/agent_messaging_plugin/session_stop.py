"""Stop every session an asker started under a label or a kind, safe to repeat.

The selector names an asker and at least one of a label or a kind, so no call can
stop every session. Each selected record that has not ended is stopped through
:func:`session_lifecycle_control.terminate_session` with the asker passed on, so the
record says it was stopped by its asker. A record that has already ended is reported
as already stopped and no host is invoked for it, so running the same call twice
stops nothing the second time. The asker is a plain name the caller states; nothing
here checks who the caller is.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from .schema import LIFECYCLE_RETIRED, LIFECYCLE_TERMINATED
from .session_lifecycle_control import terminate_session
from .session_lifecycle_store import list_managed_sessions
from .verb_errors import VerbError

if TYPE_CHECKING:
    from collections.abc import Callable

    from ananta.interfaces.state_management_interface import StateManagementInterface

_ENDED_STATES: Final = frozenset({LIFECYCLE_TERMINATED, LIFECYCLE_RETIRED})
_ALREADY_STOPPED_SHOWN: Final = 50


class StopRequestError(ValueError):
    """A stop selector that would not name a bounded set of sessions."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _named(value: object) -> bool:
    return isinstance(value, str) and value != ""


def select_for_stop(
    state: StateManagementInterface,
    *,
    asker: str | None,
    label: str | None,
    kind: str | None,
) -> list[dict[str, Any]]:
    """Every record of ``asker`` matching the given ``label`` and/or ``kind``, ended
    ones included, ordered by ``created_at`` then ``id``."""
    if not isinstance(asker, str) or not asker.strip():
        raise StopRequestError("parameter_invalid", "a stop by selector needs a non-blank asker")
    filters: dict[str, Any] = {"asker": asker}
    filters.update({key: value for key, value in (("label", label), ("kind", kind)) if _named(value)})
    if len(filters) == 1:
        raise StopRequestError("parameter_invalid", "a stop by selector needs a label or a kind with the asker")
    return list_managed_sessions(state, filters)


def stop_sessions(
    state: StateManagementInterface,
    *,
    asker: str | None,
    label: str | None,
    kind: str | None,
    directed_by: str,
    grace_seconds: int | None = None,
    finish: Callable[[dict[str, Any], str], None] | None = None,
) -> dict[str, Any]:
    """Stop each selected record that has not ended; report the rest as already stopped.

    One record's ``VerbError`` is listed in ``failed`` and the others continue.
    ``finish(result, agent_instance_id)``, when given, runs on each stop result.
    """
    rows = select_for_stop(state, asker=asker, label=label, kind=kind)
    grace = {} if grace_seconds is None else {"grace_seconds": grace_seconds}
    stopped: list[str] = []
    already: list[str] = []
    failed: list[dict[str, str]] = []
    results: dict[str, dict[str, Any]] = {}
    for row in rows:
        agent_instance_id = str(row.get("agent_instance_id") or "")
        if row.get("lifecycle_state") in _ENDED_STATES:
            already.append(agent_instance_id)
            continue
        try:
            result = terminate_session(state, agent_instance_id=agent_instance_id, directed_by=directed_by, asker=asker, **grace)
        except VerbError as exc:
            failed.append({"agent_instance_id": agent_instance_id, "code": exc.code, "message": exc.message})
            continue
        if finish is not None:
            finish(result, agent_instance_id)
        results[agent_instance_id] = result
        (already if result.get("already_terminal") else stopped).append(agent_instance_id)
    return {
        "matched": len(rows),
        "stopped": stopped,
        "already_stopped": already[:_ALREADY_STOPPED_SHOWN],
        "already_stopped_total": len(already),
        "failed": failed,
        "results": results,
    }
