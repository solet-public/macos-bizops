"""One-shot close of the stale tokens of the three periodic ledger flows.

The completion check (``FlowRuntimeGraph.get_pending_token_count``) counts the
non-terminal tokens of a flow on every action completion, one index block per
counted token. The ledger's periodic poll, summarize and embed flows carry a
backlog of pending tokens that stopped growing on 2026-11-10 and whose actions
all finished. This closes them once: per flow, one ``update_state`` sets
``state='cancelled'``, ``completed_at`` and a ``result_summary`` naming the plan
on the non-terminal tokens created after the evidence floor
(``orphan_reaper.EVIDENCE_FLOOR_CREATED_AT``) and not updated for 7 days.

Nothing is deleted. Tokens at or before the floor stay as preserved evidence.
The filter is staleness only: that the actions behind these tokens finished is
a measured premise of the plan, not a filter, and a closed token is terminal,
so no later write moves it.

Gated by a durable key-value marker set only after all three updates succeed.
A fault leaves it unset and the next boot runs again, which is safe because a
closed token no longer matches the non-terminal filter. The marker value
records ``at`` (the ``completed_at`` written), the rows closed per flow and the
plan id.

Undo, per flow: one ``update_state`` setting ``state='pending'`` and
``completed_at=None`` on the flow's tokens whose ``state`` is ``'cancelled'``
and whose ``result_summary`` equals :data:`RESULT_SUMMARY`. The undo leaves the
marker set so the next boot does not close them again.

Covered by ``ananta/tests/llm/session_ledger/periodic_flow_token_close_smoke.py``.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from ananta.core.actions.orphan_reaper import EVIDENCE_FLOOR_CREATED_AT
from ananta.core.state.flow_runtime_graph import NON_TERMINAL_STATES

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface
    from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)

# Equal to the private constants of service.py, summarize.py and
# embedding_drain.py; the smoke asserts it.
POLL_FLOW_ID = "flow-ledger-periodic-poll"
SUMMARIZE_FLOW_ID = "flow-ledger-periodic-summarize"
EMBED_FLOW_ID = "flow-ledger-periodic-embed"
FLOW_IDS = (POLL_FLOW_ID, SUMMARIZE_FLOW_ID, EMBED_FLOW_ID)

MARKER_NAMESPACE = "session_ledger"
MARKER_KEY = "ledger_periodic_flow_stale_token_close_v1_complete"
PLAN_ID = "upl_552a753e85114b3eb5de431a75549bb5"
RESULT_SUMMARY = json.dumps({"plan_id": PLAN_ID, "reason": "closed stale non-terminal token of a periodic ledger flow"})
STALE_AFTER = timedelta(days=7)

STATUS_COMPLETED = "completed"
STATUS_ALREADY_DONE = "already_done"


def close_stale_periodic_flow_tokens(
    state: StateManagementInterface,
    now: datetime | None = None,
) -> dict[str, object]:
    """Close the stale tokens of the three periodic ledger flows once.

    ``now`` is timezone-aware UTC. Returns ``{"status": "already_done"}`` once
    the marker is set, otherwise ``{"status": "completed", "at", "rows",
    "plan_id"}`` where ``rows`` maps each flow id to the tokens it closed.
    Raises ``RuntimeError`` when a state call does not complete.
    """
    if _completed_data(cast("StateServiceProtocol", state).key_values.get_key_value(MARKER_NAMESPACE, MARKER_KEY), "read marker").get("found"):
        return {"status": STATUS_ALREADY_DONE}
    at = now or datetime.now(UTC)
    # The token timestamps are naive UTC, the same form as the evidence floor.
    cutoff = (at - STALE_AFTER).astimezone(UTC).replace(tzinfo=None)
    states = sorted(s.value for s in NON_TERMINAL_STATES)
    rows: dict[str, int] = {}
    for flow_id in FLOW_IDS:
        result = state.update_state(
            "core",
            {
                "table": "flow_tokens",
                "filters": {
                    "flow_id_trace": flow_id,
                    "state": states,
                    "created_at": {"op": "gt", "value": EVIDENCE_FLOOR_CREATED_AT},
                    "updated_at": {"op": "lt", "value": cutoff},
                },
            },
            {"state": "cancelled", "completed_at": at.isoformat(), "result_summary": RESULT_SUMMARY},
        )
        rows[flow_id] = _updated(result, flow_id)
    marker: dict[str, object] = {"at": at.isoformat(), "rows": rows, "plan_id": PLAN_ID}
    _completed_data(cast("StateServiceProtocol", state).key_values.set_key_value(MARKER_NAMESPACE, MARKER_KEY, marker), "set marker")
    return {"status": STATUS_COMPLETED, **marker}


def run_at_boot(state: StateManagementInterface) -> None:
    """Run the close at startup; log the outcome and never stop boot."""
    try:
        outcome = close_stale_periodic_flow_tokens(state)
    except Exception:
        logger.exception("periodic ledger flow stale-token close failed; the next boot retries")
        return
    logger.info(
        "periodic ledger flow stale-token close: status=%s rows=%s",
        outcome["status"],
        outcome.get("rows", {}),
    )


def _completed_data(result: object, op: str) -> dict[str, object]:
    """``data`` of a completed ActionResult; raise on any other status."""
    if not isinstance(result, dict) or result.get("action_status") != "completed":
        raise RuntimeError(f"periodic flow token close: {op} did not complete: {result!r}")
    data = result.get("data")
    return data if isinstance(data, dict) else {}


def _updated(result: object, flow_id: str) -> int:
    """Rows affected, at ``data.result.updated`` as the providers return it."""
    inner = _completed_data(result, f"update {flow_id}").get("result")
    updated = inner.get("updated") if isinstance(inner, dict) else None
    return updated if isinstance(updated, int) else 0


__all__ = [
    "EMBED_FLOW_ID",
    "FLOW_IDS",
    "MARKER_KEY",
    "MARKER_NAMESPACE",
    "PLAN_ID",
    "POLL_FLOW_ID",
    "RESULT_SUMMARY",
    "STATUS_ALREADY_DONE",
    "STATUS_COMPLETED",
    "SUMMARIZE_FLOW_ID",
    "close_stale_periodic_flow_tokens",
    "run_at_boot",
]
