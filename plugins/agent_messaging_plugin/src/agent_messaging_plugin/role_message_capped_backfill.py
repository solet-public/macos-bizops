"""One-shot backfill: mark the role messages that reached the cap before the mark existed.

The confirm that brings a role message's ``emit_count`` to the re-emit cap writes
the terminal mark (``escalated``, ``escalated_at``, ``escalation_reason=
'cap_reached'``) in the same update, and the poll filters ``emit_count < cap``.
Rows capped before that change have no mark: the poll skips them, but a read
that counts unconsumed, unescalated rows still counts them as owed. This backfill marks them once, through
:func:`~ananta.llm.agent_messaging.role_delivery.escalate_capped_role_messages`, in a
single ``update_state`` statement. Nothing is deleted and ``consumed`` is never
written, so the mail and its history are untouched.

Gated by a durable key-value marker, set only after the update succeeds: a
fault before the marker leaves it unset and the next boot runs again, which is
safe because a marked row no longer matches the ``escalated=false`` filter.

The marker value records ``at`` (the ``escalated_at`` written on every marked
row), ``rows``, ``cap`` and the plan id. Undo is one ``update_state`` setting
``escalated=false``, ``escalated_at=None``, ``escalation_reason=None`` on rows
whose ``escalation_reason`` is ``'cap_reached'`` and whose ``escalated_at``
equals the marker's ``at``.

Covered by ``plugins/agent_messaging_plugin/tests/role_message_capped_backfill_smoke.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from ananta.llm.agent_messaging.role_delivery import (
    escalate_capped_role_messages,
)
from ananta.llm.agent_messaging.schema import NAMESPACE
from ananta.llm.agent_messaging.state_results import require_completed

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface
    from ananta.interfaces.state_service_protocol import StateServiceProtocol

MARKER_KEY = "agent_role_message_capped_backfill_v1_complete"
PLAN_ID = "upl_0965af16260043839098fc6b2202230d"

STATUS_COMPLETED = "completed"
STATUS_ALREADY_DONE = "already_done"


def backfill_role_message_capped(
    state: StateManagementInterface,
    *,
    cap: int,
    now: datetime | None = None,
) -> dict[str, object]:
    """Mark the existing capped role messages once; return the status and marker.

    Returns ``{"status": "already_done", "rows": 0}`` once the marker is set,
    otherwise ``{"status": "completed", "at", "rows", "cap", "plan_id"}``.
    """
    if _already_complete(state):
        return {"status": STATUS_ALREADY_DONE, "rows": 0}
    at = now or datetime.now(UTC)
    rows = escalate_capped_role_messages(state, cap=cap, now=at)
    marker: dict[str, object] = {
        "at": at.isoformat(),
        "rows": rows,
        "cap": cap,
        "plan_id": PLAN_ID,
    }
    require_completed(
        cast("StateServiceProtocol", state).key_values.set_key_value(NAMESPACE, MARKER_KEY, marker),
        "set role-message capped backfill marker",
    )
    return {"status": STATUS_COMPLETED, **marker}


def _already_complete(state: StateManagementInterface) -> bool:
    data = require_completed(
        cast("StateServiceProtocol", state).key_values.get_key_value(NAMESPACE, MARKER_KEY),
        "get role-message capped backfill marker",
    )
    return bool(data.get("found"))


__all__ = [
    "MARKER_KEY",
    "PLAN_ID",
    "STATUS_ALREADY_DONE",
    "STATUS_COMPLETED",
    "backfill_role_message_capped",
]
