#!/usr/bin/env python3
"""Smoke for the one-shot close of the stale tokens of the three periodic ledger flows.

The completion check counts the non-terminal tokens of a flow on every action
completion, one block per counted token. The three periodic ledger flows (poll,
summarize, embed) carry a stale backlog of pending tokens whose actions all
finished long ago. ``close_stale_periodic_flow_tokens`` closes them once: state
``cancelled``, ``completed_at`` set, ``result_summary`` naming the plan. Nothing
is deleted, and tokens at or before the evidence floor are kept.

The fake state below applies the real provider's filter grammar (a list filter
is ``= ANY``, ``{"op": "gt"|"lt"}`` is a comparison, a comparison with NULL is
never true) and returns the real ActionResult shapes (``data.result.updated``
for an update, ``data.found``/``data.value`` for a key-value read).

T1 selectivity: only pending rows of the three flows above the floor and not
   updated for 7 days close; exactly three update calls, one per flow; a closed
   row is cancelled, has completed_at and names the plan; nothing is deleted.
T2 marker: a second run makes no update and returns already_done; the marker
   holds at, rows per flow and the plan id; a failing second flow leaves the
   marker unset and the next run closes what is left.
T3 boot: run_at_boot swallows a raising state and logs it; the startup sequence
   calls run_at_boot exactly once, after the pulling-source auto-registration.
T4 ids: the three flow ids equal the private constants of their flow modules.
T5 filter shape: each update filters on exactly flow_id_trace, state (the
   non-terminal values), created_at (gt floor) and updated_at (lt cutoff).

Run:
    .venv/bin/python3 ananta/tests/llm/session_ledger/periodic_flow_token_close_smoke.py
"""

from __future__ import annotations

import json
import logging
import operator
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface

from ananta.core.actions.orphan_reaper import EVIDENCE_FLOOR_CREATED_AT  # noqa: E402
from ananta.core.state.flow_runtime_graph import NON_TERMINAL_STATES  # noqa: E402
from ananta.services.session_ledger_service import (  # noqa: E402
    embedding_drain as embed_module,
)
from ananta.services.session_ledger_service import (  # noqa: E402
    service as service_module,
)
from ananta.services.session_ledger_service import (  # noqa: E402
    summarize as summarize_module,
)
from ananta.services.session_ledger_service.periodic_flow_token_close import (  # noqa: E402
    EMBED_FLOW_ID,
    MARKER_KEY,
    MARKER_NAMESPACE,
    PLAN_ID,
    POLL_FLOW_ID,
    RESULT_SUMMARY,
    STATUS_ALREADY_DONE,
    STATUS_COMPLETED,
    SUMMARIZE_FLOW_ID,
    close_stale_periodic_flow_tokens,
    run_at_boot,
)

_passed = 0
_failed: list[str] = []

_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
# The token table's timestamps are naive UTC, as the provider stores them.
_NOW_NAIVE = _NOW.replace(tzinfo=None)
_OLD = _NOW_NAIVE - timedelta(days=30)
_RECENT = _NOW_NAIVE - timedelta(days=1)
_ABOVE_FLOOR = EVIDENCE_FLOOR_CREATED_AT + timedelta(days=10)
_AT_FLOOR = EVIDENCE_FLOOR_CREATED_AT
_BEFORE_FLOOR = EVIDENCE_FLOOR_CREATED_AT - timedelta(days=10)
_OTHER_FLOW_ID = "flow-some-other-flow"
_FLOW_IDS = (POLL_FLOW_ID, SUMMARIZE_FLOW_ID, EMBED_FLOW_ID)

_COMPARISONS: dict[str, Callable[[Any, Any], bool]] = {
    "lt": operator.lt,
    "lte": operator.le,
    "gt": operator.gt,
    "gte": operator.ge,
}


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _match_one(cell: Any, want: Any) -> bool:
    """One filter column, as the provider compiles it."""
    if isinstance(want, dict):
        spec = cast("dict[str, Any]", want)
        compare = _COMPARISONS[str(spec["op"])]
        return cell is not None and bool(compare(cell, spec["value"]))
    if isinstance(want, list):
        return cell in cast("list[Any]", want)
    if want is None:
        return False
    return bool(cell == want)


class _FakeState:
    """Rows of ``core.flow_tokens`` and a key-value store, with real result shapes."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.kv: dict[tuple[str, str], object] = {}
        self.update_calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.fail_update_for: str | None = None
        self.raise_on_kv_read = False
        self.key_values = self

    def update_state(self, namespace: str, query: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        filters = cast("dict[str, Any]", query["filters"])
        self.update_calls.append((filters, updates))
        if self.fail_update_for is not None and filters.get("flow_id_trace") == self.fail_update_for:
            return {"action_status": "failed", "error": {"message": "injected update fault"}, "data": {}}
        affected = 0
        if namespace == "core" and query["table"] == "flow_tokens":
            for row in self.rows:
                if all(_match_one(row.get(col), want) for col, want in filters.items()):
                    row.update(updates)
                    affected += 1
        return {"action_status": "completed", "data": {"result": {"updated": affected}}}

    def get_key_value(self, namespace: str, key: str) -> dict[str, Any]:
        if self.raise_on_kv_read:
            raise RuntimeError("injected state fault")
        if (namespace, key) not in self.kv:
            return {"action_status": "completed", "data": {"value": None, "found": False}}
        return {"action_status": "completed", "data": {"value": self.kv[(namespace, key)], "found": True}}

    def set_key_value(self, namespace: str, key: str, value: object) -> dict[str, Any]:
        self.kv[(namespace, key)] = value
        return {"action_status": "completed", "data": {"namespace": namespace, "key": key}}


def _row(row_id: str, flow_id: str, state: str, created_at: datetime, updated_at: datetime) -> dict[str, Any]:
    return {
        "id": row_id,
        "flow_id_trace": flow_id,
        "state": state,
        "created_at": created_at,
        "updated_at": updated_at,
        "completed_at": None,
        "result_summary": "{}",
        "is_deleted": 0,
    }


def _seed() -> tuple[list[dict[str, Any]], set[str]]:
    """Rows per flow covering every T1 case; returns the rows and the ids that must close."""
    rows: list[dict[str, Any]] = []
    expected: set[str] = set()
    for flow_id in _FLOW_IDS:
        closes = f"{flow_id}:stale"
        rows.append(_row(closes, flow_id, "pending", _ABOVE_FLOOR, _OLD))
        expected.add(closes)
        rows.append(_row(f"{flow_id}:at-floor", flow_id, "pending", _AT_FLOOR, _OLD))
        rows.append(_row(f"{flow_id}:before-floor", flow_id, "pending", _BEFORE_FLOOR, _OLD))
        rows.append(_row(f"{flow_id}:recent", flow_id, "pending", _ABOVE_FLOOR, _RECENT))
        for terminal in ("completed", "failed", "cancelled"):
            rows.append(_row(f"{flow_id}:{terminal}", flow_id, terminal, _ABOVE_FLOOR, _OLD))
    rows.append(_row("other:stale", _OTHER_FLOW_ID, "pending", _ABOVE_FLOOR, _OLD))
    return rows, expected


def _as_state(fake: _FakeState) -> StateManagementInterface:
    return cast("StateManagementInterface", fake)


def _t1_selectivity() -> None:
    print("T1 selectivity")
    rows, expected = _seed()
    before = {str(r["id"]): dict(r) for r in rows}
    fake = _FakeState(rows)
    result = close_stale_periodic_flow_tokens(_as_state(fake), now=_NOW)
    _check(result.get("status") == STATUS_COMPLETED, f"first run completes ({result.get('status')})")
    _check(len(fake.update_calls) == 3, f"exactly three update calls ({len(fake.update_calls)})")
    called_flows = [f.get("flow_id_trace") for f, _ in fake.update_calls]
    _check(sorted(map(str, called_flows)) == sorted(_FLOW_IDS), f"one update per flow ({called_flows})")
    changed = {str(r["id"]) for r in rows if r != before[str(r["id"])]}
    _check(changed == expected, f"only the stale rows above the floor close ({sorted(changed)})")
    for row in rows:
        if str(row["id"]) not in expected:
            continue
        summary = json.loads(str(row["result_summary"]))
        _check(row["state"] == "cancelled", f"{row['id']} is cancelled")
        _check(row["completed_at"] == _NOW.isoformat(), f"{row['id']} completed_at is now ({row['completed_at']})")
        _check(summary.get("plan_id") == PLAN_ID, f"{row['id']} result_summary names the plan")
    _check(len(rows) == len(before), "row count unchanged")
    _check(all(r["is_deleted"] == 0 for r in rows), "no row is deleted")
    rows_per_flow = cast("dict[str, int]", result.get("rows"))
    _check(rows_per_flow == dict.fromkeys(_FLOW_IDS, 1), f"rows per flow reported ({rows_per_flow})")


def _t2_marker() -> None:
    print("T2 marker")
    rows, _ = _seed()
    fake = _FakeState(rows)
    close_stale_periodic_flow_tokens(_as_state(fake), now=_NOW)
    stored = fake.kv.get((MARKER_NAMESPACE, MARKER_KEY))
    _check(isinstance(stored, dict), "marker set after the first run")
    marker = cast("dict[str, Any]", stored) if isinstance(stored, dict) else {}
    _check(marker.get("at") == _NOW.isoformat(), f"marker at ({marker.get('at')})")
    _check(marker.get("rows") == dict.fromkeys(_FLOW_IDS, 1), f"marker rows per flow ({marker.get('rows')})")
    _check(marker.get("plan_id") == PLAN_ID, "marker names the plan")
    fake.update_calls.clear()
    second = close_stale_periodic_flow_tokens(_as_state(fake), now=_NOW)
    _check(second.get("status") == STATUS_ALREADY_DONE, f"second run is already_done ({second.get('status')})")
    _check(not fake.update_calls, f"second run makes no update ({len(fake.update_calls)})")

    print("T2 fault on the second flow")
    rows, expected = _seed()
    fake = _FakeState(rows)
    fake.fail_update_for = SUMMARIZE_FLOW_ID
    raised = False
    try:
        close_stale_periodic_flow_tokens(_as_state(fake), now=_NOW)
    except RuntimeError:
        raised = True
    _check(raised, "a failed update raises")
    _check((MARKER_NAMESPACE, MARKER_KEY) not in fake.kv, "a failed update leaves the marker unset")
    fake.fail_update_for = None
    fake.update_calls.clear()
    retry = close_stale_periodic_flow_tokens(_as_state(fake), now=_NOW)
    _check(retry.get("status") == STATUS_COMPLETED, "the next run completes")
    retry_rows = cast("dict[str, int]", retry.get("rows"))
    _check(retry_rows.get(POLL_FLOW_ID) == 0, f"closed rows no longer match ({retry_rows})")
    _check(retry_rows.get(SUMMARIZE_FLOW_ID) == 1 and retry_rows.get(EMBED_FLOW_ID) == 1, "the rest close")
    closed = {str(r["id"]) for r in rows if r["state"] == "cancelled" and r["result_summary"] == RESULT_SUMMARY}
    _check(closed == expected, f"after the retry exactly the stale rows are closed ({sorted(closed)})")
    _check((MARKER_NAMESPACE, MARKER_KEY) in fake.kv, "the retry sets the marker")


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _t3_boot() -> None:
    print("T3 boot")
    module_logger = logging.getLogger("ananta.services.session_ledger_service.periodic_flow_token_close")
    capture = _Capture()
    module_logger.addHandler(capture)
    previous_level = module_logger.level
    module_logger.setLevel(logging.DEBUG)
    try:
        fake = _FakeState([])
        fake.raise_on_kv_read = True
        swallowed = True
        try:
            run_at_boot(_as_state(fake))
        except Exception:  # noqa: BLE001 - the assertion is that nothing escapes
            swallowed = False
        _check(swallowed, "run_at_boot swallows a raising state")
        _check(any(r.levelno >= logging.ERROR and r.exc_info for r in capture.records), "the failure is logged")
        capture.records.clear()
        rows, _ = _seed()
        run_at_boot(_as_state(_FakeState(rows)))
        infos = [r.getMessage() for r in capture.records if r.levelno == logging.INFO]
        _check(len(infos) == 1 and POLL_FLOW_ID in infos[0], f"one INFO line with rows per flow ({infos})")
    finally:
        module_logger.setLevel(previous_level)
        module_logger.removeHandler(capture)
    text = (REPO_ROOT / "ananta/src/ananta/core/orchestration/startup_sequence.py").read_text(encoding="utf-8")
    _check(text.count("run_at_boot(") == 1, f"startup calls run_at_boot once ({text.count('run_at_boot(')})")
    register_at = text.find("_auto_register_declared_pulling_sources(service)")
    call_at = text.find("run_at_boot(orch.state_service)")
    _check(0 <= register_at < call_at, "the call follows the pulling-source auto-registration")


def _t4_ids() -> None:
    print("T4 ids")
    _check(POLL_FLOW_ID == vars(service_module)["_LEDGER_PERIODIC_POLL_FLOW_ID"], "poll id matches service.py")
    _check(
        SUMMARIZE_FLOW_ID == vars(summarize_module)["_LEDGER_PERIODIC_SUMMARIZE_FLOW_ID"],
        "summarize id matches summarize.py",
    )
    _check(EMBED_FLOW_ID == vars(embed_module)["_LEDGER_PERIODIC_EMBED_FLOW_ID"], "embed id matches embedding_drain.py")


def _t5_filter_shape() -> None:
    print("T5 filter shape")
    fake = _FakeState([])
    close_stale_periodic_flow_tokens(_as_state(fake), now=_NOW)
    want_states = sorted(s.value for s in NON_TERMINAL_STATES)
    cutoff = _NOW_NAIVE - timedelta(days=7)
    for filters, updates in fake.update_calls:
        flow = filters.get("flow_id_trace")
        _check(set(filters) == {"flow_id_trace", "state", "created_at", "updated_at"}, f"{flow} filter keys")
        _check(filters.get("state") == want_states, f"{flow} state is the non-terminal values")
        _check(filters.get("created_at") == {"op": "gt", "value": EVIDENCE_FLOOR_CREATED_AT}, f"{flow} created_at gt floor")
        _check(filters.get("updated_at") == {"op": "lt", "value": cutoff}, f"{flow} updated_at lt now minus 7 days")
        _check(set(updates) == {"state", "completed_at", "result_summary"}, f"{flow} writes only the three columns")


def main() -> int:
    _t1_selectivity()
    _t2_marker()
    _t3_boot()
    _t4_ids()
    _t5_filter_shape()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
