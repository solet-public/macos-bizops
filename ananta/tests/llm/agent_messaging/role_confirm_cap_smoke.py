#!/usr/bin/env python3
"""A role-message emission confirm never counts past the cap.

``mark_delivered_for_instance`` (behind ``POST /peer/delivered``) reads the
row's ``emit_count`` n and writes the confirmation in ONE ``update_state``
guarded by ``external_id``, ``escalated=False`` and ``emit_count=n``. The
confirmation that brings the count to the cap writes the terminal mark
(``escalated=True``, ``escalated_at``, ``escalation_reason='cap_reached'``) in
that same update, so the row leaves the owed poll at the moment it reaches the
cap and a later confirm finds it terminal and writes nothing.

Checked here against an in-memory state service that applies the update
guards and reports rows affected:

* a confirm at cap-1 issues one update holding emit_count=cap and the three
  mark columns, guarded on the count it read;
* a confirm below cap-1 writes no mark column;
* a confirm on a terminal row, or on a row that does not exist, writes nothing
  and returns False;
* a row already past the cap without the mark (the shape rows had before the
  mark existed) gets the mark and keeps its count;
* two confirms from one read at cap-1: one wins, the loser's guarded update
  affects 0 rows, it re-reads the terminal row and returns False; the count
  ends at the cap;
* two confirms from one read below the cap: the loser retries on the fresh
  count, so both emissions are counted and the second one marks the row;
* a confirm whose guarded update keeps losing gives up after 3 tries and
  returns False without raising.

Run:
    .venv/bin/python3 ananta/tests/llm/agent_messaging/role_confirm_cap_smoke.py
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from ananta.interfaces.state_management_interface import StateManagementInterface  # noqa: E402
from ananta.llm.agent_messaging.role_binding import (  # noqa: E402
    AGENT_ROLE_BINDING_NAMESPACE,
    HOLDER_KIND_SESSION,
    TABLE_ROLE_BINDING,
    role_binding_external_id,
)
from ananta.llm.agent_messaging.role_delivery import (  # noqa: E402
    DEFAULT_RE_EMIT_CAP,
)
from ananta.llm.agent_messaging.schema import NAMESPACE as ROLE_NAMESPACE  # noqa: E402
from ananta.llm.agent_messaging.schema import TABLE_AGENT_ROLE_MESSAGE  # noqa: E402
from ananta.llm.agent_messaging.service import (  # noqa: E402
    AgentMessagingConfig,
    AgentMessagingService,
)

_FAILED: list[str] = []
_PASSED: list[str] = []
_INSTANCE = "agi-holder"
_ROLE = "R"
_EXTERNAL_ID = "role:R:m-1"
_CAP = DEFAULT_RE_EMIT_CAP
_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
_MARK_COLUMNS = ("escalated", "escalated_at", "escalation_reason")


def _check(condition: object, label: str) -> None:
    if condition:
        _PASSED.append(label)
        print(f"  PASS  {label}")
        return
    _FAILED.append(label)
    print(f"  FAIL  {label}")


class _State:
    """In-memory state: equality-guarded updates that report rows affected."""

    def __init__(self) -> None:
        self._tables: dict[tuple[str, str], list[dict[str, object]]] = {}
        self.updates: list[tuple[dict[str, object], dict[str, object], int]] = []
        self.before_next_update: Callable[[], None] | None = None
        self.force_zero_rows = False

    def _rows(self, namespace: str, table: str) -> list[dict[str, object]]:
        return self._tables.setdefault((namespace, table), [])

    def seed(self, namespace: str, table: str, record: dict[str, object]) -> None:
        self._rows(namespace, table).append(record)

    def role_row(self) -> dict[str, object]:
        return self._rows(ROLE_NAMESPACE, TABLE_AGENT_ROLE_MESSAGE)[0]

    def query_state(self, namespace: str, data: dict[str, object]) -> dict[str, Any]:
        table = cast(str, data["table"])
        filters = cast(dict[str, object], data.get("filters", {}))
        records = [dict(row) for row in self._rows(namespace, table) if all(row.get(key) == value for key, value in filters.items())]
        return {"action_status": "completed", "data": {"records": records}}

    def update_state(
        self,
        namespace: str,
        query: dict[str, object],
        updates: dict[str, object],
    ) -> dict[str, Any]:
        interleave = self.before_next_update
        if interleave is not None:
            self.before_next_update = None
            interleave()
        table = cast(str, query["table"])
        filters = cast(dict[str, object], query.get("filters", {}))
        updated = 0
        if not self.force_zero_rows:
            for row in self._rows(namespace, table):
                if all(row.get(key) == value for key, value in filters.items()):
                    row.update(updates)
                    updated += 1
        self.updates.append((dict(filters), dict(updates), updated))
        return {"action_status": "completed", "data": {"result": {"updated": updated}}}


def _state_with_row(*, emit_count: int | None, escalated: bool = False) -> _State:
    state = _State()
    state.seed(
        AGENT_ROLE_BINDING_NAMESPACE,
        TABLE_ROLE_BINDING,
        {
            "external_id": role_binding_external_id(_ROLE),
            "role": _ROLE,
            "holder_kind": HOLDER_KIND_SESSION,
            "agent_id": "codex",
            "agent_instance_id": _INSTANCE,
            "agent_session_id": "sess-holder",
            "session_label": _ROLE,
            "is_deleted": 0,
        },
    )
    if emit_count is not None:
        state.seed(
            ROLE_NAMESPACE,
            TABLE_AGENT_ROLE_MESSAGE,
            {
                "id": "m-1",
                "external_id": _EXTERNAL_ID,
                "recipient_kind": "role",
                "recipient_key": _ROLE,
                "important": True,
                "consumed": False,
                "delivered": emit_count > 0,
                "escalated": escalated,
                "escalated_at": None,
                "escalation_reason": "cap_reached" if escalated else None,
                "emit_count": emit_count,
                "is_deleted": 0,
            },
        )
    return state


def _confirm(state: _State) -> bool:
    service = AgentMessagingService(
        repository=cast(Any, None),
        state_service=cast(StateManagementInterface, state),
        config=AgentMessagingConfig(),
        clock=lambda: _NOW,
    )
    return service.role_delivery.mark_delivered_for_instance(
        external_id=_EXTERNAL_ID,
        recipient_key=_ROLE,
        agent_instance_id=_INSTANCE,
        agent_session_id="sess-holder",
        activity_at_emission=None,
        cap=_CAP,
    )


def test_confirm_reaching_the_cap_marks_in_the_same_update() -> None:
    state = _state_with_row(emit_count=_CAP - 1)
    flagged = _confirm(state)
    print(f"        updates at cap-1: {state.updates!r}")
    _check(flagged is True, "confirm at cap-1 returns True")
    _check(len(state.updates) == 1, "confirm at cap-1 issues exactly one update_state")
    if not state.updates:
        return
    filters, updates, _ = state.updates[0]
    _check(
        filters == {"external_id": _EXTERNAL_ID, "escalated": False, "emit_count": _CAP - 1},
        "the update is guarded by external_id, escalated=False and the emit_count it read",
    )
    _check(updates.get("emit_count") == _CAP, f"the update writes emit_count={_CAP}")
    _check(updates.get("escalated") is True, "the same update writes escalated=True")
    _check(
        updates.get("escalation_reason") == "cap_reached",
        "the same update writes escalation_reason='cap_reached'",
    )
    _check(updates.get("escalated_at") == _NOW.isoformat(), "the same update writes escalated_at")


def test_confirm_below_cap_writes_no_mark() -> None:
    for emit_count in range(_CAP - 1):
        state = _state_with_row(emit_count=emit_count)
        flagged = _confirm(state)
        updates = state.updates[0][1] if state.updates else {}
        _check(
            flagged is True and len(state.updates) == 1 and updates.get("emit_count") == emit_count + 1,
            f"confirm at emit_count={emit_count} writes emit_count={emit_count + 1} in one update",
        )
        _check(
            not any(column in updates for column in _MARK_COLUMNS),
            f"confirm at emit_count={emit_count} writes no mark column",
        )


def test_terminal_or_missing_row_is_not_written() -> None:
    terminal = _state_with_row(emit_count=_CAP, escalated=True)
    _check(
        _confirm(terminal) is False and not terminal.updates,
        "confirm on an escalated row writes nothing and returns False",
    )
    missing = _state_with_row(emit_count=None)
    _check(
        _confirm(missing) is False and not missing.updates,
        "confirm on a missing row writes nothing and returns False",
    )


def test_unmarked_row_past_the_cap_keeps_its_count() -> None:
    state = _state_with_row(emit_count=_CAP + 2)
    flagged = _confirm(state)
    row = state.role_row()
    print(f"        unmarked past-cap row after confirm: emit_count={row.get('emit_count')} escalated={row.get('escalated')}")
    _check(flagged is True and len(state.updates) == 1, "confirm on an unmarked past-cap row issues one update")
    _check(row.get("emit_count") == _CAP + 2, "the count is not raised past where it already was")
    _check(
        row.get("escalated") is True and row.get("escalation_reason") == "cap_reached",
        "the row gets the terminal mark",
    )


def test_interleaved_confirms_at_cap_minus_one() -> None:
    state = _state_with_row(emit_count=_CAP - 1)
    results: list[bool] = []
    state.before_next_update = lambda: results.append(_confirm(state))
    results.append(_confirm(state))
    row = state.role_row()
    print(f"        interleaved at cap-1: results={results} emit_count={row.get('emit_count')} updates={len(state.updates)}")
    _check(isinstance(row.get("emit_count"), int) and cast(int, row["emit_count"]) <= _CAP, "emit_count ends at most the cap")
    _check(row.get("emit_count") == _CAP and row.get("escalated") is True, "the winner's update reached the cap and marked the row")
    _check(sorted(results) == [False, True], "exactly one of the two confirms reports True")
    _check(
        [affected for _, _, affected in state.updates] == [1, 0],
        "the loser's guarded update affects 0 rows and it writes nothing more after re-reading the terminal row",
    )


def test_interleaved_confirms_below_cap_count_both() -> None:
    state = _state_with_row(emit_count=_CAP - 2)
    results: list[bool] = []
    state.before_next_update = lambda: results.append(_confirm(state))
    results.append(_confirm(state))
    row = state.role_row()
    print(f"        interleaved at cap-2: results={results} emit_count={row.get('emit_count')} updates={len(state.updates)}")
    _check(results == [True, True], "both confirms report True")
    _check(
        row.get("emit_count") == _CAP and row.get("escalated") is True,
        "the loser retried on the fresh count: both emissions counted and the second marked the row",
    )


def test_lost_races_give_up_after_three_tries() -> None:
    state = _state_with_row(emit_count=0)
    state.force_zero_rows = True
    try:
        flagged: bool | None = _confirm(state)
    except Exception as exc:  # noqa: BLE001 - raising is the failure being checked
        print(f"        raised {exc!r}")
        flagged = None
    _check(flagged is False, "a confirm that keeps losing returns False without raising")
    _check(len(state.updates) == 3, f"it tries the guarded update exactly 3 times (got {len(state.updates)})")


def main() -> int:
    print("=== role confirm cap smoke ===")
    for test in (
        test_confirm_reaching_the_cap_marks_in_the_same_update,
        test_confirm_below_cap_writes_no_mark,
        test_terminal_or_missing_row_is_not_written,
        test_unmarked_row_past_the_cap_keeps_its_count,
        test_interleaved_confirms_at_cap_minus_one,
        test_interleaved_confirms_below_cap_count_both,
        test_lost_races_give_up_after_three_tries,
    ):
        try:
            test()
        except Exception as exc:  # noqa: BLE001 - a crash is reported as a failed check
            _check(False, f"{test.__name__} raised {exc!r}")
    print(f"\n{len(_PASSED)} passed, {len(_FAILED)} failed")
    if _FAILED:
        for label in _FAILED:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
