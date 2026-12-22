#!/usr/bin/env python3
"""Smoke for the action-history retention selector (History H4, plan A1).

The selector names the CLOSED flows whose history (action_events, action_results,
flow_tokens rows) may leave the live database, and says why every other flow
stays. It is read only: it feeds the archive writer and the prune plans, so none
of them re-derives the keep rules.

Keep reasons, the FIRST that applies: open_flow, at_or_before_floor,
recent_activity, failed_history; otherwise candidate. The store below honours the
filters, ordering and cursor the module actually sends, and raises on every
mutating call.

  S1 a closed flow whose last row is 31 days old is selected, with exact counts
  S2 open flows are kept: status running, a queued event, a pending token
  S3 flows at or before 2026-07-01, or with an event there, stay whole
  S4 a flow created 60 days ago with activity 20 days ago is kept
  S5 a flow with a failed action event is kept
  S6 reasons are exclusive and the per-reason flow counts add up to the flows read
  S7 the module never writes, never reads a result row, binds only naive datetimes
  S8 paging: oldest first, no repeats, a tie-safe cursor that resumes

Project policy: no pytest. Prints `Ran N tests: OK` and exits 0, else exits 1.

Run:
    env -u SOLET_NAME -u AGENT_SESSION_ID -u AGENT_IDENTITY -u AGENT_WAKE_CLI \
        -u AGENT_CONTEXT_GAUGE_REPORTER_PATH -u AGENT_SESSION_LABEL \
        -u AGENT_COORDINATION_RECEIPT_PATH -u AGENT_INSTANCE_ID \
        .venv/bin/python3 ananta/tests/core/actions/action_history_retention_smoke.py
"""

from __future__ import annotations

import copy
import importlib
import importlib.util
import operator
import sys
import traceback
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
_SRC = str(REPO_ROOT / "ananta" / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

_MODULE = "ananta.core.actions.action_history_retention"
_ORDER_BY = [["created_at", "asc"], ["id", "asc"]]
NOW = datetime(2026, 11, 22, 12, 0, 0)  # noqa: DTZ001 -- naive UTC, as the live tables store it


def _retention() -> ModuleType:
    """The module under test, imported per test so a missing module fails each one."""
    return importlib.import_module(_MODULE)


def _floor() -> datetime:
    floor = importlib.import_module("ananta.core.actions.orphan_reaper").EVIDENCE_FLOOR_CREATED_AT
    assert isinstance(floor, datetime)
    return floor


def _load_real_result_helpers() -> Any:
    """The postgres state plugin's own ``create_success_result``, loaded by file.

    Every fake envelope is built with the live constructor, so the fake cannot
    drift to a looser shape than the real seam (``data.records``,
    ``data.result.value``).
    """
    path = REPO_ROOT / "plugins/postgres_state_management_plugin/src/postgres_state_management_plugin" / "result_helpers.py"
    spec = importlib.util.spec_from_file_location("_pg_result_helpers", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_RESULTS = _load_real_result_helpers()


def _ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


_RANGE_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
}


def _column_matches(value: Any, expected: Any) -> bool:
    if isinstance(expected, dict):
        # An op the module sends but the grammar here does not know raises KeyError.
        return value is not None and _RANGE_OPS[expected["op"]](value, expected["value"])
    if isinstance(expected, list):
        return value in expected
    return bool(value == expected)


def _matches(row: dict[str, Any], filters: dict[str, Any]) -> bool:
    return all(_column_matches(row.get(column), expected) for column, expected in filters.items())


def _walk_values(value: object) -> list[object]:
    if isinstance(value, dict):
        return [leaf for item in value.values() for leaf in _walk_values(item)]
    if isinstance(value, (list, tuple)):
        return [leaf for item in value for leaf in _walk_values(item)]
    return [value]


class _Store:
    """In-memory flows/action_events/action_results/flow_tokens, read only.

    ``query_ordered`` is refused for ``action_results`` (a result row carries the
    payload) and, for events and tokens, for any read that could return a row at
    or before the evidence floor (that row is 601 MB). Every mutating call raises.
    """

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            "flows": [],
            "action_events": [],
            "action_results": [],
            "flow_tokens": [],
        }
        self.reads: list[tuple[str, str, dict[str, Any]]] = []
        self.flow_pages: list[tuple[object, list[str]]] = []
        self.mutations: list[str] = []

    # ------------------------------------------------------------ builders
    def flow(self, flow_id: str, created: datetime, status: str = "completed") -> None:
        self.tables["flows"].append({"id": flow_id, "created_at": created, "status": status})

    def event(
        self,
        flow_id: str,
        event_id: str,
        at: datetime,
        status: str = "completed",
        *,
        result: bool = True,
    ) -> None:
        self.tables["action_events"].append(
            {
                "id": event_id,
                "core__flows_id": flow_id,
                "flow_id_trace": flow_id,
                "created_at": at,
                "status": status,
            },
        )
        if result:
            self.tables["action_results"].append(
                {
                    "id": f"r-{event_id}",
                    "core__action_events_id": event_id,
                    "created_at": at,
                    "result_data": "PAYLOAD-MUST-NEVER-BE-READ",
                },
            )

    def token(self, flow_id: str, token_id: str, at: datetime, state: str = "completed") -> None:
        self.tables["flow_tokens"].append(
            {
                "id": token_id,
                "core__flows_id": flow_id,
                "flow_id_trace": flow_id,
                "created_at": at,
                "state": state,
            },
        )

    def closed(
        self,
        flow_id: str,
        created_days: int,
        events: Sequence[int | tuple[int, str]] = (40,),
        tokens: Sequence[int] = (40,),
        *,
        status: str = "completed",
        token_state: str = "completed",
    ) -> None:
        """A flow created ``created_days`` ago; each event/token is ``days`` ago."""
        self.flow(flow_id, _ago(created_days), status)
        for index, spec in enumerate(events):
            days, event_status = spec if isinstance(spec, tuple) else (spec, "completed")
            self.event(flow_id, f"{flow_id}-e{index}", _ago(days), event_status)
        for index, days in enumerate(tokens):
            self.token(flow_id, f"{flow_id}-t{index}", _ago(days), token_state)

    # ------------------------------------------------------------- reads
    @staticmethod
    def _guard_read(table: str, filters: dict[str, Any], data: dict[str, object]) -> int:
        """Refuse the reads the module must never make; return the validated page limit.

        Never a result row, never a row that could be at or before the evidence floor,
        never a page over the 100-row cap.
        """
        assert table != "action_results", "a result row carries the payload: count it, never read it"
        assert data["order_by"] == _ORDER_BY, data["order_by"]
        limit = data["limit"]
        assert isinstance(limit, int) and 1 <= limit <= 100, f"limit {limit!r} breaks the 100-row cap"
        if table in {"action_events", "flow_tokens"}:
            created = filters.get("created_at")
            above_floor = {"op": "gt", "value": _floor()}
            assert created == above_floor, f"{table} read could return an evidence-floor row: {filters!r}"
        return limit

    def query_ordered(self, namespace: str, data: dict[str, object]) -> Any:
        assert namespace == "core"
        table = str(data["table"])
        filters = data["filters"]
        assert isinstance(filters, dict)
        self.reads.append(("query_ordered", table, copy.deepcopy(filters)))
        limit = self._guard_read(table, filters, data)
        rows = [row for row in self.tables[table] if _matches(row, filters)]
        rows.sort(key=lambda row: (row["created_at"], row["id"]))
        after = data.get("after")
        if after is not None:
            cursor = tuple(after)  # type: ignore[call-overload]
            rows = [row for row in rows if (row["created_at"], row["id"]) > cursor]
        if table == "flows":
            self.flow_pages.append((after, [row["id"] for row in rows[:limit]]))
        return _RESULTS.create_success_result({"records": copy.deepcopy(rows[:limit])})

    def count(self, namespace: str, data: dict[str, object]) -> Any:
        assert namespace == "core"
        table = str(data["table"])
        filters = data["filters"]
        assert isinstance(filters, dict)
        self.reads.append(("count", table, copy.deepcopy(filters)))
        value = sum(1 for row in self.tables[table] if _matches(row, filters))
        return _RESULTS.create_success_result({"namespace": namespace, "result": {"value": value}})

    # ------------------------------------------------------------ writes
    def _refuse(self, name: str) -> Any:
        self.mutations.append(name)
        raise AssertionError(f"the selector is read only; it called {name}")

    def update_state(self, *args: object, **kwargs: object) -> Any:
        return self._refuse("update_state")

    def delete_records(self, *args: object, **kwargs: object) -> Any:
        return self._refuse("delete_records")

    def write_state(self, *args: object, **kwargs: object) -> Any:
        return self._refuse("write_state")

    def insert_record(self, *args: object, **kwargs: object) -> Any:
        return self._refuse("insert_record")

    def execute_sql(self, *args: object, **kwargs: object) -> Any:
        return self._refuse("execute_sql")


def _ids(page: Any) -> list[str]:
    return [flow.flow_id for flow in page.flows]


def _row(flows: int, events: int, results: int, tokens: int, estimate: int) -> dict[str, int]:
    return {
        "flows": flows,
        "events": events,
        "results": results,
        "tokens": tokens,
        "estimate_bytes": estimate,
    }


def _mixed_store() -> _Store:
    """Five flows, one per reason (S6)."""
    floor = _floor()
    store = _Store()
    store.flow("o", floor - timedelta(days=20), status="active")  # open + floor + failed
    store.event("o", "o-e0", floor - timedelta(days=20), "failed")
    store.flow("f", floor - timedelta(days=10))  # floor + failed
    store.event("f", "f-e0", floor - timedelta(days=10), "failed")
    store.closed("r", 40, events=[40, (20, "failed")])  # recent + failed
    store.closed("x", 45, events=[(45, "failed")])  # failed only
    store.closed("c", 40, events=[40, 31])  # candidate
    return store


def test_s1_closed_flow_selected_with_exact_counts() -> None:
    module = _retention()
    store = _Store()
    store.closed("A", 40, events=[40, 31], tokens=[35])
    page = module.select_flows(store, now=NOW)
    assert _ids(page) == ["A"], _ids(page)
    flow = page.flows[0]
    assert (flow.events, flow.results, flow.tokens) == (2, 2, 1), flow
    assert page.next_after is None
    table = module.report(store, now=NOW)
    estimate = 2 * module.ESTIMATED_BYTES_PER_EVENT
    assert table["candidate"] == _row(1, 2, 2, 1, estimate), table["candidate"]
    assert set(table) == {
        "open_flow",
        "at_or_before_floor",
        "recent_activity",
        "failed_history",
        "candidate",
    }, set(table)
    assert all(table[reason]["flows"] == 0 for reason in table if reason != "candidate")


def test_s2_open_flows_are_kept() -> None:
    module = _retention()
    store = _Store()
    store.closed("running", 40, status="active")
    store.closed("queued", 40, events=[40, (40, "queued")])
    store.closed("pending", 40, token_state="pending")
    page = module.select_flows(store, now=NOW)
    assert _ids(page) == [], _ids(page)
    table = module.report(store, now=NOW)
    assert table["open_flow"]["flows"] == 3, table["open_flow"]
    assert table["open_flow"]["events"] == 4 and table["open_flow"]["tokens"] == 3, table["open_flow"]
    assert table["candidate"]["flows"] == 0, table["candidate"]


def test_s3_floor_flows_stay_whole() -> None:
    module = _retention()
    floor = _floor()
    day = timedelta(days=1)
    store = _Store()
    store.flow("pre", floor - day)
    store.event("pre", "pre-e0", floor - day)
    store.token("pre", "pre-t0", floor - day)
    store.flow("edge", floor)  # created exactly at the floor: at or before
    store.event("edge", "edge-e0", floor)
    store.flow("straddle", floor + day)  # created 2026-07-02, first event 2026-06-30
    store.event("straddle", "straddle-e0", floor - day)
    store.event("straddle", "straddle-e1", floor + day)
    store.token("straddle", "straddle-t0", floor + day)
    assert _ids(module.select_flows(store, now=NOW)) == []
    table = module.report(store, now=NOW)
    # Counts cover rows above the floor only: the evidence rows are never read.
    estimate = 1 * module.ESTIMATED_BYTES_PER_EVENT
    assert table["at_or_before_floor"] == _row(3, 1, 1, 1, estimate), table["at_or_before_floor"]
    assert table["candidate"]["flows"] == 0, table["candidate"]


def test_s4_recent_activity_is_kept() -> None:
    module = _retention()
    store = _Store()
    store.closed("event20", 60, events=[60, 20], tokens=[60])
    store.closed("token10", 60, events=[60, 50], tokens=[60, 10])
    assert _ids(module.select_flows(store, now=NOW)) == []
    table = module.report(store, now=NOW)
    assert table["recent_activity"]["flows"] == 2, table["recent_activity"]
    assert table["candidate"]["flows"] == 0, table["candidate"]


def test_s5_failed_history_is_kept() -> None:
    module = _retention()
    store = _Store()
    store.closed("bad", 40, events=[40, (39, "failed")], tokens=[40])
    assert _ids(module.select_flows(store, now=NOW)) == []
    table = module.report(store, now=NOW)
    estimate = 2 * module.ESTIMATED_BYTES_PER_EVENT
    assert table["failed_history"] == _row(1, 2, 2, 1, estimate), table["failed_history"]


def test_s6_reasons_are_exclusive_and_add_up() -> None:
    module = _retention()
    store = _mixed_store()
    table = module.report(store, now=NOW)
    flows = {reason: row["flows"] for reason, row in table.items()}
    assert flows == {
        "open_flow": 1,
        "at_or_before_floor": 1,
        "recent_activity": 1,
        "failed_history": 1,
        "candidate": 1,
    }, flows
    assert sum(flows.values()) == len(store.tables["flows"]), flows
    assert _ids(module.select_flows(store, now=NOW)) == ["c"]


def test_s7_the_module_never_writes() -> None:
    module = _retention()
    store = _mixed_store()
    module.select_flows(store, now=NOW, page_size=2)
    module.report(store, now=NOW)
    assert store.mutations == [], store.mutations
    assert store.reads, "the run read nothing"
    assert all(table != "action_results" or kind == "count" for kind, table, _ in store.reads)
    for _, _, filters in store.reads:
        for leaf in _walk_values(filters):
            if isinstance(leaf, datetime):
                assert leaf.tzinfo is None, f"aware datetime bound in {filters!r}"
    try:
        module.select_flows(store, now=NOW.replace(tzinfo=UTC))
    except ValueError:
        return
    raise AssertionError("an aware `now` was accepted: the tables store naive UTC")


def test_s8_paging_is_oldest_first_and_resumes() -> None:
    module = _retention()
    store = _Store()
    for flow_id, days in (("c5", 47), ("c3", 48), ("c1", 50), ("c4", 47), ("c2", 49)):
        store.closed(flow_id, days, events=[days], tokens=[days])
    store.closed("k", 49, status="active")  # kept: between c2 and c3 in the scan
    first = module.select_flows(store, now=NOW, page_size=2)
    assert _ids(first) == ["c1", "c2"], _ids(first)
    assert first.next_after is not None
    second = module.select_flows(store, now=NOW, page_size=2, after=first.next_after)
    assert _ids(second) == ["c3", "c4"], _ids(second)
    assert second.next_after is not None
    third = module.select_flows(store, now=NOW, page_size=2, after=second.next_after)
    assert _ids(third) == ["c5"], _ids(third)  # c5 ties c4 on created_at: the id breaks the tie
    assert third.next_after is None
    seen = _ids(first) + _ids(second) + _ids(third)
    assert seen == ["c1", "c2", "c3", "c4", "c5"] and len(set(seen)) == 5, seen


def _read_mentions(store: _Store, *ids: str) -> set[str]:
    leaves = {leaf for _, _, filters in store.reads for leaf in _walk_values(filters) if isinstance(leaf, str)}
    return {flow_id for flow_id in ids if any(leaf == flow_id or leaf.startswith(f"{flow_id}-") for leaf in leaves)}


def test_r9_selection_starts_at_the_floor_but_report_reads_earlier_flows() -> None:
    module, store = _retention(), _Store()
    floor, day = _floor(), timedelta(days=1)
    for flow_id, created in (("before", floor - day), ("edge", floor), ("after", floor + day)):
        store.flow(flow_id, created)
        store.event(flow_id, f"{flow_id}-event", created + 2 * day)
        store.token(flow_id, f"{flow_id}-token", created + 2 * day)
    assert _ids(module.select_flows(store, now=NOW)) == ["after"]
    assert store.flow_pages == [([floor, ""], ["edge", "after"])], store.flow_pages
    assert not _read_mentions(store, "before")
    assert module.report(store, now=NOW)["at_or_before_floor"]["flows"] == 2


def test_r10_selection_applies_both_month_bounds_to_flows() -> None:
    module, store = _retention(), _Store()
    start, end = _floor() + timedelta(days=31), _floor() + timedelta(days=62)
    for flow_id, created, closed in (
        ("early", start - timedelta(days=4), start - timedelta(days=1)),
        ("inside", start - timedelta(days=3), start),
        ("late-close", start - timedelta(days=2), end),
        ("late-create", end, end + timedelta(days=1)),
    ):
        store.flow(flow_id, created)
        store.tables["flows"][-1]["completed_at"] = closed
        store.event(flow_id, f"{flow_id}-event", created)
    page = module.select_flows(store, now=NOW, closed_from=start, created_before=end)
    assert _ids(page) == ["inside", "late-close"] and page.next_after is None, page
    assert store.flow_pages == [([_floor(), ""], ["inside", "late-close"])], store.flow_pages
    assert not _read_mentions(store, "early", "late-create")


def test_r11_stop_returns_the_scan_cursor_through_kept_flows() -> None:
    module, store = _retention(), _Store()
    for index in range(201):
        store.closed(f"kept-{index:03d}", 55, events=[(55, "failed")], tokens=[])
    for flow_id in ("A", "B"):
        store.closed(flow_id, 54)
    page = module.select_flows(store, now=NOW, stop=lambda: bool(store.flow_pages))
    assert _ids(page) == [] and page.next_after == (_ago(55), "kept-099"), page
    assert len(store.flow_pages) == 1, store.flow_pages
    resumed = module.select_flows(store, now=NOW, after=page.next_after)
    assert _ids(resumed) == ["A", "B"] and resumed.next_after is None, resumed


TESTS: tuple[Callable[[], None], ...] = (
    test_s1_closed_flow_selected_with_exact_counts,
    test_s2_open_flows_are_kept,
    test_s3_floor_flows_stay_whole,
    test_s4_recent_activity_is_kept,
    test_s5_failed_history_is_kept,
    test_s6_reasons_are_exclusive_and_add_up,
    test_s7_the_module_never_writes,
    test_s8_paging_is_oldest_first_and_resumes,
    test_r9_selection_starts_at_the_floor_but_report_reads_earlier_flows,
    test_r10_selection_applies_both_month_bounds_to_flows,
    test_r11_stop_returns_the_scan_cursor_through_kept_flows,
)


def main() -> int:
    failures = 0
    for test in TESTS:
        try:
            test()
        except Exception as exc:  # noqa: BLE001 -- a smoke reports every test, then exits non-zero
            failures += 1
            print(f"  FAIL {test.__name__}: {type(exc).__name__}: {exc}")
            if not isinstance(exc, (AssertionError, ModuleNotFoundError)):
                traceback.print_exc()
        else:
            print(f"  ok   {test.__name__}")
    verdict = "OK" if failures == 0 else f"FAILED (failures={failures})"
    print(f"Ran {len(TESTS)} tests: {verdict}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
