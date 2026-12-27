#!/usr/bin/env python3
"""The role-message poll costs the same number of reads however large the capped backlog.

The repair drain (``list_undelivered_for_instance``, behind ``POST /peer/drain``)
used to page through every un-consumed, un-escalated row of a role and drop the
capped ones in Python, so a role holding thousands of capped rows was read in
full on every poll. The cap is now a query filter (``emit_count < cap``), so the
capped backlog never reaches Python and the poll's state calls and rows read do
not depend on its size.

A counting fake state service holds one role with N capped rows (N = 0, 50 and
5000) plus the same 3 genuinely owed rows, in two backlog shapes: capped but not
yet marked terminal (the shape the backlog had before the terminal mark existed)
and capped and marked terminal (``escalated``, ``cap_reached``). With limit 50
the poll makes at most 2 state calls (one role-binding read, one message page)
and reads at most 50 rows, identically for every N.

The one loop that remains pages past rows still inside the re-emit window, a
filter the state grammar cannot express (it has no OR, and a never-emitted row
has a NULL ``last_emitted_at``). Its bound is the number of window rows, not the
backlog: with 150 window rows and limit 50 the message pages stay at most
ceil(150 / 50) + 1 (the last is the short page that ends the loop), plus the one
role-binding read, even beside a 5000-row capped backlog.

Run:
    .venv/bin/python3 ananta/tests/llm/agent_messaging/role_drain_poll_cost_smoke.py
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
from ananta.services.state_service.ordered_query import (  # noqa: E402
    apply_ordered_query_in_memory,
    parse_ordered_query,
)

_FAILED: list[str] = []
_PASSED: list[str] = []
_INSTANCE = "agi-holder"
_ROLE = "R"
_LIMIT = 50
_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
_BACKLOG_SIZES = (0, 50, 5000)
_OWED_IDS = ["owed-0", "owed-1", "owed-2"]
_WINDOW_ROWS = 150


def _check(condition: object, label: str) -> None:
    if condition:
        _PASSED.append(label)
        print(f"  PASS  {label}")
        return
    _FAILED.append(label)
    print(f"  FAIL  {label}")


class _CountingState:
    """In-memory state service that counts every read call and every row it returns."""

    def __init__(self) -> None:
        self._tables: dict[tuple[str, str], list[dict[str, object]]] = {}
        self.calls = 0
        self.page_calls = 0
        self.rows_read = 0

    def _rows(self, namespace: str, table: str) -> list[dict[str, object]]:
        return self._tables.setdefault((namespace, table), [])

    def seed(self, namespace: str, table: str, record: dict[str, object]) -> None:
        self._rows(namespace, table).append(record)

    def reset_counters(self) -> None:
        self.calls = 0
        self.page_calls = 0
        self.rows_read = 0

    def query_state(self, namespace: str, data: dict[str, object]) -> dict[str, Any]:
        table = cast(str, data["table"])
        filters = cast(dict[str, object], data.get("filters", {}))
        records = [dict(row) for row in self._rows(namespace, table) if all(row.get(key) == value for key, value in filters.items())]
        self.calls += 1
        self.rows_read += len(records)
        return {"action_status": "completed", "data": {"records": records}}

    def query_ordered(self, namespace: str, data: dict[str, object]) -> dict[str, Any]:
        table = cast(str, data["table"])
        records = apply_ordered_query_in_memory(
            self._rows(namespace, table),
            parse_ordered_query(data),
        )
        self.calls += 1
        self.page_calls += 1
        self.rows_read += len(records)
        return {"action_status": "completed", "data": {"records": records}}

    def update_state(
        self,
        namespace: str,
        query: dict[str, object],
        updates: dict[str, object],
    ) -> dict[str, Any]:
        del namespace, query, updates
        raise AssertionError("the repair-drain read path must not update state")


@dataclass(frozen=True)
class _Cost:
    calls: int
    page_calls: int
    rows_read: int
    ids: list[str]


def _service(state: _CountingState) -> AgentMessagingService:
    return AgentMessagingService(
        repository=cast(Any, None),
        state_service=cast(StateManagementInterface, state),
        config=AgentMessagingConfig(),
        clock=lambda: _NOW,
    )


def _bind(state: _CountingState) -> None:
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


def _message(
    state: _CountingState,
    *,
    row_id: str,
    created_at: datetime,
    emit_count: int,
    last_emitted_at: datetime | None = None,
    escalated: bool = False,
) -> None:
    state.seed(
        ROLE_NAMESPACE,
        TABLE_AGENT_ROLE_MESSAGE,
        {
            "id": row_id,
            "external_id": f"role:{_ROLE}:{row_id}",
            "recipient_kind": "role",
            "recipient_key": _ROLE,
            "important": True,
            "consumed": False,
            "escalated": escalated,
            "escalation_reason": "cap_reached" if escalated else None,
            "emit_count": emit_count,
            "last_emitted_at": None if last_emitted_at is None else last_emitted_at.isoformat(),
            "created_at": created_at.isoformat(),
            "is_deleted": 0,
        },
    )


def _seed_backlog(state: _CountingState, *, size: int, marked: bool) -> None:
    """``size`` capped rows, older than everything owed, so a full scan meets them first."""
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(size):
        _message(
            state,
            row_id=f"capped-{index:05d}",
            created_at=base + timedelta(seconds=index),
            emit_count=DEFAULT_RE_EMIT_CAP,
            last_emitted_at=base + timedelta(seconds=index),
            escalated=marked,
        )


def _seed_owed(state: _CountingState) -> None:
    base = datetime(2026, 11, 1, tzinfo=UTC)
    for offset, row_id in enumerate(_OWED_IDS):
        _message(state, row_id=row_id, created_at=base + timedelta(minutes=offset), emit_count=0)


def _poll(state: _CountingState) -> _Cost:
    state.reset_counters()
    rows = _service(state).role_delivery.list_undelivered_for_instance(
        agent_instance_id=_INSTANCE,
        limit=_LIMIT,
        now=_NOW,
    )
    return _Cost(
        calls=state.calls,
        page_calls=state.page_calls,
        rows_read=state.rows_read,
        ids=[str(row["id"]) for row in rows],
    )


def _cost_for_backlog(size: int, *, marked: bool) -> _Cost:
    state = _CountingState()
    _bind(state)
    _seed_backlog(state, size=size, marked=marked)
    _seed_owed(state)
    return _poll(state)


def test_poll_cost_is_independent_of_capped_backlog(*, marked: bool) -> None:
    shape = "marked terminal" if marked else "not yet marked terminal"
    costs = {size: _cost_for_backlog(size, marked=marked) for size in _BACKLOG_SIZES}
    for size, cost in costs.items():
        print(
            f"        backlog={size:>5} ({shape}): state calls={cost.calls} pages={cost.page_calls} rows read={cost.rows_read}",
        )
    baseline = costs[_BACKLOG_SIZES[0]]
    _check(
        all((cost.calls, cost.rows_read) == (baseline.calls, baseline.rows_read) for cost in costs.values()),
        f"capped backlog {shape}: state calls and rows read are identical for N in {_BACKLOG_SIZES}",
    )
    _check(
        all(cost.calls <= 2 for cost in costs.values()),
        f"capped backlog {shape}: at most 2 state calls (one role-binding read, one page)",
    )
    _check(
        all(cost.rows_read <= _LIMIT for cost in costs.values()),
        f"capped backlog {shape}: at most {_LIMIT} rows read",
    )
    _check(
        all(cost.ids == _OWED_IDS for cost in costs.values()),
        f"capped backlog {shape}: exactly the 3 owed rows come back, oldest first",
    )


def test_window_loop_is_bounded_by_window_rows() -> None:
    state = _CountingState()
    _bind(state)
    _seed_backlog(state, size=5000, marked=False)
    base = datetime(2026, 10, 1, tzinfo=UTC)
    for index in range(_WINDOW_ROWS):
        _message(
            state,
            row_id=f"window-{index:03d}",
            created_at=base + timedelta(seconds=index),
            emit_count=1,
            last_emitted_at=_NOW - timedelta(seconds=10),
        )
    _seed_owed(state)
    cost = _poll(state)
    page_bound = math.ceil(_WINDOW_ROWS / _LIMIT) + 1
    print(
        f"        window rows={_WINDOW_ROWS} beside 5000 capped: state calls={cost.calls} pages={cost.page_calls} rows read={cost.rows_read} (page bound {page_bound})",
    )
    _check(
        cost.page_calls <= page_bound,
        f"window loop: message pages <= ceil({_WINDOW_ROWS}/{_LIMIT})+1 = {page_bound}",
    )
    _check(
        cost.calls <= page_bound + 1,
        f"window loop: state calls <= {page_bound + 1} (the pages plus one role-binding read)",
    )
    _check(
        cost.rows_read <= _WINDOW_ROWS + len(_OWED_IDS) + 1,
        "window loop: rows read are the window rows, the owed rows and one binding row",
    )
    _check(cost.ids == _OWED_IDS, "window loop: the 3 owed rows come back oldest first")


def main() -> int:
    print("=== role drain poll cost smoke ===")
    for marked in (False, True):
        try:
            test_poll_cost_is_independent_of_capped_backlog(marked=marked)
        except Exception as exc:  # noqa: BLE001 - a crash is reported as a failed check
            _check(False, f"capped backlog (marked={marked}) raised {exc!r}")
    try:
        test_window_loop_is_bounded_by_window_rows()
    except Exception as exc:  # noqa: BLE001 - a crash is reported as a failed check
        _check(False, f"window loop raised {exc!r}")
    print(f"\n{len(_PASSED)} passed, {len(_FAILED)} failed")
    if _FAILED:
        for label in _FAILED:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
