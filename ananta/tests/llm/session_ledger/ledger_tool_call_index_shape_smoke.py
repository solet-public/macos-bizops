#!/usr/bin/env python3
"""Smoke test: the session-ledger tool-call result update has a declared index it can use.

Static query-shape check (no database, no statement counts). It drives the
result update once through the in-memory state stub, then reads the DECLARED
schema:

* T1 - result update. ``resolve_tool_call`` filters the tool-call table on
  call_event_id alone. The captured update must carry exactly that filter key,
  and the declared tool-call table must hold a non-partial, non-unique index
  whose leading columns equal those filter keys, in order.
* T2 - guard. The two existing non-partial tool-call indexes stay declared
  unchanged, so the lookups they serve keep their index.

Run:
    .venv/bin/python3 ananta/tests/llm/session_ledger/ledger_tool_call_index_shape_smoke.py
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "tests" / "llm" / "session_ledger"))

from _stub_state_service import StubStateService  # noqa: E402
from ananta.llm.session_ledger.repository import SessionLedgerRepository  # noqa: E402
from ananta.llm.session_ledger.schema import TABLE_TOOL_CALL, get_session_ledger_schema  # noqa: E402
from ananta.types.schema_types import IndexDefinition  # noqa: E402

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _tool_call_indexes() -> list[IndexDefinition]:
    return get_session_ledger_schema().tables[TABLE_TOOL_CALL].indexes


def test_result_update_filters_on_call_event_id_alone() -> None:
    state = StubStateService()
    repo = SessionLedgerRepository(state_service=cast("Any", state))
    repo.resolve_tool_call(
        call_event_id="evt_call_probe",
        result_event_id="evt_result_probe",
        status="succeeded",
        resolved_at=datetime(2026, 11, 30, tzinfo=UTC),
    )
    updates = [record for record in state.updates if record.table == TABLE_TOOL_CALL]
    _check(len(updates) == 1, "resolve_tool_call issues exactly one update on the tool-call table")
    filter_keys = list(updates[0].filters) if updates else []
    _check(set(filter_keys) == {"call_event_id"}, f"result update filters on exactly call_event_id (captured {filter_keys})")
    led = [idx for idx in _tool_call_indexes() if idx.where is None and list(idx.columns[: len(filter_keys)]) == filter_keys]
    _check(bool(filter_keys) and bool(led), "tool_call declares a non-partial index led by the result update's filter columns")
    exact = [idx for idx in led if not idx.unique]
    _check(bool(exact), "that index is non-unique (a plain index serves the equality filter)")


def test_existing_tool_call_indexes_unchanged() -> None:
    indexes = _tool_call_indexes()
    for name, columns in (
        ("idx_tool_call_name_status", ["tool_name", "status"]),
        ("idx_tool_call_session_called", ["session_id", "called_at"]),
    ):
        idx = next((candidate for candidate in indexes if candidate.name == name), None)
        _check(
            idx is not None and idx.where is None and list(idx.columns) == columns,
            f"{name} is still a non-partial index on {columns}",
        )


def main() -> int:
    print("=== session_ledger ledger_tool_call_index_shape_smoke ===")
    test_result_update_filters_on_call_event_id_alone()
    test_existing_tool_call_indexes_unchanged()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    if _failed:
        for label in _failed:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
