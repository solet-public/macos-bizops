#!/usr/bin/env python3
"""Smoke for the registered flow_service verb that runs the action-history archive (History H4c).

``flow_service::archive_closed_action_history`` runs the selector (A1) and the archive writer and
returns what they say: dry run by default, writes only when confirmed, one bounded batch per call,
resumable by ``after``. It writes only the files ``archive_flows`` writes and deletes nothing.

The store is the writer smoke's ``_Store`` (every datetime served as the postgres provider serializes
it, ISO-8601 text; every mutating call raises) with what the selector and this verb also send: range
filters, datetime cursors, ``max_value``, a read counter, and a row no page may ever return.

  V1  dry run is the default: nothing written, no directory, the writer is not called
  V2  confirm writes a month; a repeat is already_archived and changes no byte
  V3  the budget stops the call; `after` resumes it; each flow is archived once
  V4  the month filter, month inference, and bad or open months refused before any read
  V5  floor flows are archived; the 601 MB flow is never read and is named in `excluded`
  V6  the writer's refusals pass through; the refused list is cut at 100, the count is exact
  V7  operator check, argument checks and the archive root come before any read
  V8  registry key, declaration, return shape of a dry run and a confirmed run, process JSON

Project policy: no pytest. Prints `Ran N tests: OK` and exits 0, else exits 1.

Run:
    env -u SOLET_NAME -u AGENT_SESSION_ID -u AGENT_IDENTITY -u AGENT_WAKE_CLI \
        -u AGENT_CONTEXT_GAUGE_REPORTER_PATH -u AGENT_SESSION_LABEL \
        -u AGENT_COORDINATION_RECEIPT_PATH -u AGENT_INSTANCE_ID \
        .venv/bin/python3 ananta/tests/core/actions/action_history_archive_run_smoke.py
"""

from __future__ import annotations

import importlib
import itertools
import json
import logging
import operator
import sys
import tempfile
import traceback
from collections.abc import Callable, Generator, Iterable
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

from action_history_archive_smoke import (
    _RESULTS,
    NOW,
    REPO_ROOT,
    _archive,
    _at,
    _check_receipt,
    _hashes,
    _manifest,
    _receipt,
    _root,
    _serialize_for_json,
    _sets,
    _two_flow_month,
)
from action_history_archive_smoke import _Store as _WriterStore

_SRC = str(REPO_ROOT / "ananta" / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

_MODULE = "ananta.core.actions.action_history_archive"
_OPS: dict[str, Callable[[Any, Any], bool]] = {"lt": operator.lt, "lte": operator.le, "gt": operator.gt, "gte": operator.ge}


def _as_time(value: Any) -> Any:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def _matches(row: dict[str, Any], filters: dict[str, Any]) -> bool:
    for key, want in filters.items():
        if isinstance(want, dict):  # the range grammar: {"op": "lt"|"lte"|"gt"|"gte", "value": X}
            got = _as_time(row.get(key))
            if got is None or not _OPS[want["op"]](got, _as_time(want["value"])):
                return False
        elif isinstance(want, list):
            assert len(want) <= 100, f"an id list of {len(want)} breaks the 100-id chunk"
            if row.get(key) not in want:
                return False
        elif row.get(key) != want:
            return False
    return True


def _page(rows: list[dict[str, Any]], data: dict[str, Any]) -> list[dict[str, Any]]:
    """The ordered, cursor-resumed, limited page ``query_ordered`` returns; a datetime cursor is bound as the same instant."""
    columns = [column for column, _ in data["order_by"]]

    def key(row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row[column] for column in columns)

    ordered = sorted((_serialize_for_json(row) for row in rows), key=key)
    if data.get("after") is not None:
        cursor = tuple(_serialize_for_json(item) for item in data["after"])
        ordered = [row for row in ordered if key(row) > cursor]
    return ordered[: data["limit"]]


class _Store(_WriterStore):
    """The writer smoke's store, widened to the reads the selector and this verb send."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0  # every query_ordered, count and max_value call
        self.flow_pages: list[list[str]] = []
        self.row_filters: list[dict[str, Any]] = []
        self.forbidden: set[str] = set()  # event ids no page may ever return (the 601 MB row)

    def token(self, flow_id: str, token_id: str, at: datetime) -> None:
        self.tables["flow_tokens"].append({"id": token_id, "core__flows_id": flow_id, "flow_id_trace": flow_id, "created_at": at, "state": "completed", "is_deleted": 0})

    def query_ordered(self, namespace: str, data: dict[str, Any]) -> Any:
        self.reads += 1
        assert namespace == "core" and data.get("include_deleted") is True and 1 <= data["limit"] <= 100 and len(data["order_by"]) >= 2, data
        rows = [row for row in self.tables[data["table"]] if _matches(row, data["filters"])]
        page = _page(rows, data)
        if data["table"] == "flows":
            self.flow_pages.append([row["id"] for row in page])
        else:
            self.row_filters.append(data["filters"])
        assert not any(row.get("id") in self.forbidden for row in page), "a row that cannot be read whole was returned"
        return _RESULTS.create_success_result({"records": page})

    def count(self, namespace: str, data: dict[str, Any]) -> Any:
        self.reads += 1
        self.row_filters.append(data["filters"])
        assert "is_deleted" not in data["filters"], "a count with an is_deleted filter would not equal the rows archived"
        value = sum(_matches(row, data["filters"]) for row in self.tables[data["table"]])
        return _RESULTS.create_success_result({"namespace": namespace, "result": {"value": value}})

    def max_value(self, namespace: str, data: dict[str, Any]) -> Any:
        """SQL MAX inside the owner: the scalar at data.result.value, no row shipped; None over an empty set."""
        self.reads += 1
        values = [row[data["column"]] for row in self.tables[data["table"]] if _matches(row, data["filters"])]
        return _RESULTS.create_success_result({"namespace": namespace, "result": {"value": max(values) if values else None}})


# ------------------------------------------------- the registered verb (H4c)
_RUN_MODULE = "ananta.services.flow_service.action_history_archive_run"
_BIG_EVENT = "ae-2m3q4msgmiekh"
_BIG_REASON = "row_too_large_to_read_whole"
_BYTES_PER_ROW = (2605, 3581, 68)  # measured gzip bytes per event, result and token row (writer plan)
_ARCHIVE_ROOT = ("data", "history", "action-history")


def _helper() -> ModuleType:
    return importlib.import_module(_RUN_MODULE)


def _call(store: _Store, root: Path, **changes: Any) -> Any:
    """The helper with the dry-run defaults of the verb; ``changes`` override them."""
    arguments: dict[str, Any] = {"month": None, "floor": False, "confirm": False, "budget_seconds": 20.0, "after": None, "now": NOW} | changes
    return _helper().run(store, root, **arguments)


def _spent_clock() -> Callable[[], float]:
    """A clock that has spent any budget by its second reading: one flow per call."""
    ticks = itertools.count(0, 100)
    return lambda: float(next(ticks))


def _service(store: Any, home: Path | None) -> Any:
    from ananta.services.flow_service.service import FlowService

    return FlowService(mock.Mock(), store, app_home=None if home is None else str(home))


def _operator() -> Any:
    from ananta.core.services.call_context import CallContext

    return CallContext.for_operator()


def _raises(kind: type[Exception], action: Callable[[], object]) -> None:
    try:
        action()
    except kind:
        return
    raise AssertionError(f"expected {kind.__name__}")


def _estimate(events: int, results: int, tokens: int) -> int:
    return sum(rows * size for rows, size in zip((events, results, tokens), _BYTES_PER_ROW, strict=True))


def test_v1_dry_run_is_the_default_and_writes_nothing() -> None:
    store = _Store()
    _two_flow_month(store)
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(_helper(), "archive_flows", side_effect=AssertionError("a dry run called the writer")):
        result = _service(store, Path(tmp)).archive_closed_action_history(call_context=_operator())
        assert not (Path(tmp) / "data").exists(), sorted(Path(tmp).rglob("*"))
    assert result["confirmed"] is False and result["month"] == "2026-08" and result["floor"] is False, result
    assert (result["scanned_count"], result["candidate_flows"], result["already_archived"], result["other_month"]) == (2, 2, 0, 0), result
    assert (result["event_rows"], result["result_rows"], result["token_rows"]) == (4, 3, 1), result
    assert result["estimated_bytes"] == _estimate(4, 3, 1) and not result["bytes_written"], result
    assert (result["archived"], result["receipts_written"], result["sets"]) == (0, 0, []), result
    assert result["complete"] is True and result["next_after"] is None and result["refused_count"] == 0, result


def test_v2_confirm_writes_a_month_and_a_repeat_writes_nothing() -> None:
    store = _Store()
    _two_flow_month(store)
    with _root() as root:
        first = _call(store, root, confirm=True)
        assert first["confirmed"] is True and first["sets"] == ["2026-08"] and first["month"] == "2026-08", first
        assert (first["archived"], first["receipts_written"], first["refused_count"]) == (2, 2, 0), first
        files = _manifest(root / "2026-08")["files"]
        assert first["bytes_written"] == sum(entry["bytes"] for entry in files.values()) > 0, (first, files)
        for flow_id in ("A", "B"):
            _check_receipt(store, root, flow_id, "2026-08")
        before = _hashes(root)
        again = _call(store, root, confirm=True)
        assert (again["already_archived"], again["archived"], again["candidate_flows"], again["sets"]) == (2, 0, 0, []), again
        assert again["bytes_written"] == 0 and _hashes(root) == before and _sets(root) == ["2026-08"]


def test_v3_the_budget_stops_the_call_and_after_resumes_it() -> None:
    store = _Store()
    _two_flow_month(store)
    expected_after = _at(2026, 8, 10).replace(hour=8).isoformat()  # A: closed 10:00, created two hours earlier
    with _root() as root:
        first = _call(store, root, confirm=True, clock=_spent_clock())
        assert first["complete"] is False and first["archived"] == 1 and first["sets"] == ["2026-08"], first
        assert first["next_after"] == [expected_after, "A"], first
        calls, position = [first], first["next_after"]
        while not calls[-1]["complete"]:
            calls.append(_call(store, root, confirm=True, after=position, clock=_spent_clock()))
            position = calls[-1]["next_after"]
            assert len(calls) < 6, "the scan never reached its end"
        assert calls[1]["sets"] == ["2026-08.part2"] and calls[-1]["next_after"] is None, calls
        assert sum(call["archived"] for call in calls) == 2 and _sets(root) == ["2026-08", "2026-08.part2"], _sets(root)
        for flow_id, home in (("A", "2026-08"), ("B", "2026-08.part2")):
            assert _receipt(root, flow_id)["archive_id"] == home


def test_v4_month_filter_and_the_refusals_before_any_read() -> None:
    store = _Store()
    store.closed("A", _at(2026, 8, 10))
    store.closed("B", _at(2026, 9, 10))
    with _root() as root:
        picked = _call(store, root)
        assert (picked["month"], picked["candidate_flows"], picked["other_month"]) == ("2026-08", 1, 1), picked  # A's month; B waits for its own
        written = _call(store, root, month="2026-09", confirm=True)
        assert (written["month"], written["archived"], written["other_month"], written["sets"]) == ("2026-09", 1, 0, ["2026-09"]), written
        assert _receipt(root, "B") is not None and _receipt(root, "A") is None
        assert [entry["flow_id"] for entry in _manifest(root / "2026-09")["flows"]] == ["B"]
        _check_receipt(store, root, "B", "2026-09")
        inferred = _call(store, root)
        assert (inferred["month"], inferred["candidate_flows"], inferred["already_archived"]) == ("2026-08", 1, 1), inferred
        august = _call(store, root, month="2026-08", confirm=True)
        assert (august["archived"], august["sets"]) == (1, ["2026-08"]), august
        _check_receipt(store, root, "A", "2026-08")
    fresh = _Store()
    _two_flow_month(fresh)
    for bad in ("2026-11", "2026-10", "2026-9", "last", "2026-13", "2026-00"):
        with _root() as root:
            _raises(ValueError, lambda bad=bad, root=root: _call(fresh, root, month=bad))
    assert fresh.reads == 0, f"{fresh.reads} reads happened before a bad month was refused"


def _floor_store() -> _Store:
    store = _Store()
    store.closed("F1", _at(2026, 7, 3), created=_at(2026, 6, 30))
    store.closed("OPEN", None, status="active", created=_at(2026, 6, 20))
    store.closed("ABOVE", _at(2026, 8, 5))
    store.tables["flows"].append({"id": "BIG", "created_at": _at(2026, 6, 29), "status": "completed", "completed_at": _at(2026, 7, 2)})
    store.event("BIG", _BIG_EVENT, 1, _at(2026, 6, 29, 11))
    store.token("BIG", "BIG-t000", _at(2026, 6, 29, 11))
    store.forbidden = {_BIG_EVENT}
    return store


def test_v5_floor_includes_the_evidence_flows_and_never_reads_the_601_mb_one() -> None:
    store = _floor_store()
    with _root() as root:
        dry = _call(store, root, floor=True)
        assert not root.exists() and dry["floor"] is True and dry["month"] == "2026-07", dry
        assert (dry["candidate_flows"], dry["scanned_count"], dry["event_rows"]) == (1, 1, 1), dry
        assert dry["excluded"] == [{"flow_id": "BIG", "reason": _BIG_REASON}], dry
        done = _call(store, root, floor=True, confirm=True)
        assert done["archived"] == 1 and done["sets"] == ["2026-07"] and done["excluded"] == dry["excluded"], done
        _check_receipt(store, root, "F1", "2026-07")
        assert all(_receipt(root, flow_id) is None for flow_id in ("BIG", "OPEN", "ABOVE"))
    assert store.counts("BIG") == (1, 1, 1), "the flow's rows stay live"
    assert _call(store, Path("/nonexistent-root"), floor=False)["excluded"] == [], "without floor the selector keeps floor flows out"


def test_v6_the_writers_refusals_pass_through_and_the_list_is_cut_at_100() -> None:
    module, real = _helper(), _archive().archive_flows
    store = _Store()
    store.closed("A", _at(2026, 8, 10))
    store.closed("B", _at(2026, 8, 11))

    def changing(state: Any, root: Path, flows: Iterable[Any], *, now: datetime) -> Any:
        def mutated() -> Generator[Any]:
            for row in flows:
                if row[0] != "B":  # a live event lands after the selector counted, before the writer reads
                    state.event(row[0], f"{row[0]}-late", 99, _at(2026, 8, 12))
                yield row

        return real(state, root, mutated(), now=now)

    with _root() as root, mock.patch.object(module, "archive_flows", changing):
        result = _call(store, root, confirm=True)
        assert result["refused"] == {"A": "count_changed"} and result["refused_count"] == 1, result
        assert (result["archived"], result["receipts_written"]) == (1, 1) and _receipt(root, "A") is None, result
    many = _Store()
    for index in range(105):
        many.closed(f"F{index:03d}", _at(2026, 8, 10) + timedelta(minutes=index))
    with _root() as root, mock.patch.object(module, "archive_flows", changing), mock.patch.object(logging.getLogger(_MODULE), "disabled", True):  # 105 expected warnings
        result = _call(many, root, confirm=True, budget_seconds=60.0)
        assert result["refused_count"] == 105 and len(result["refused"]) == 100 and result["archived"] == 0, result["refused_count"]


def test_v7_operator_arguments_and_root_come_before_any_read() -> None:
    from ananta.core.services.call_context import CallContext

    store = _Store()
    _two_flow_month(store)
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(store, Path(tmp))
        for context in (None, CallContext.for_external("synthetic")):
            _raises(PermissionError, lambda context=context: service.archive_closed_action_history(confirm=True, budget_seconds=0.5, call_context=context))
        for bad in (0.5, 61.0):
            _raises(ValueError, lambda bad=bad: service.archive_closed_action_history(budget_seconds=bad, call_context=_operator()))
        _raises(RuntimeError, lambda: _service(store, None).archive_closed_action_history(call_context=_operator()))
        assert store.reads == 0, f"{store.reads} reads happened before the call was refused"
        result = service.archive_closed_action_history(confirm=True, call_context=_operator())
        assert result["archived"] == 2 and (Path(tmp).joinpath(*_ARCHIVE_ROOT) / "2026-08" / "manifest.json").is_file(), result


def test_v8_registration_declaration_and_return_shape() -> None:
    from ananta.core.actions.registered_operations import REGISTERED_JOB_OPERATIONS

    assert "archive_closed_action_history" in REGISTERED_JOB_OPERATIONS["flow_service"]
    public = importlib.import_module("ananta.services.flow_service.interfaces.public")
    metadata = public.FlowServiceAPI.archive_closed_action_history._service_interface_metadata
    assert metadata.is_async and metadata.requires_call_context and metadata.processor_policy_category.name == "EDGE", metadata
    assert set(metadata.parameters) == {"month", "floor", "confirm", "budget_seconds", "after"}, set(metadata.parameters)
    store = _Store()
    _two_flow_month(store)
    with _root() as root:
        shapes = [set(_call(store, root, confirm=confirm)) for confirm in (False, True)]
    declared = set(public.ARCHIVE_RETURN_SCHEMA.properties)
    assert shapes[0] == shapes[1] == declared, (shapes[0] ^ declared, shapes[1] ^ declared)
    path = REPO_ROOT / "ananta/knowledge_base/processes/flow_service/archive_closed_action_history.json"
    assert json.loads(path.read_text(encoding="utf-8"))["process_key"] == "service_interface::flow_service::archive_closed_action_history"


def _assert_unread(store: _Store, *flow_ids: str) -> None:
    returned = {flow_id for page in store.flow_pages for flow_id in page}
    assert returned.isdisjoint(flow_ids), returned.intersection(flow_ids)
    for filters in store.row_filters:
        for column in ("core__flows_id", "flow_id_trace", "core__action_events_id"):
            value = filters.get(column, [])
            ids = value if isinstance(value, list) else [value]
            assert all(item != flow_id and not item.startswith(f"{flow_id}-") for item in ids for flow_id in flow_ids), filters


def test_m1_month_bounds_skip_unrelated_flow_reads() -> None:
    store = _Store()
    store.closed("floor", _at(2026, 7, 1), created=_at(2026, 7, 1, 0))
    store.closed("pre-floor", _at(2026, 7, 2), created=_at(2026, 6, 30))
    store.closed("july", _at(2026, 7, 15))
    store.closed("august", _at(2026, 8, 15))
    store.closed("september", _at(2026, 9, 15))
    with _root() as root:
        result = _call(store, root, month="2026-08")
    assert result["candidate_flows"] == 1 and result["complete"] is True, result
    assert result["other_month"] == 0, result
    _assert_unread(store, "floor", "pre-floor", "july", "september")


def _add_kept_flows(store: _Store, count: int) -> None:
    for index in range(count):
        store.closed(f"kept-{index:03d}", _at(2026, 8, 10) + timedelta(minutes=index))
        store.tables["action_events"][-1]["status"] = "failed"


def _walk_budget(store: _Store) -> Callable[[], float]:
    return lambda: 100.0 if store.flow_pages else 0.0


def test_m2_budget_stops_before_candidates_and_resumes_at_the_scan_cursor() -> None:
    store = _Store()
    _add_kept_flows(store, 201)
    for flow_id in ("A", "B"):
        store.closed(flow_id, _at(2026, 8, 15))
    with _root() as root:
        first = _call(store, root, month="2026-08", clock=_walk_budget(store))
        assert (first["complete"], first["scanned_count"]) == (False, 0), first
        assert first["next_after"] == [(_at(2026, 8, 10, 8) + timedelta(minutes=99)).isoformat(), "kept-099"], first
        assert len(store.flow_pages) == 1, store.flow_pages
        resumed = _call(store, root, month="2026-08", after=first["next_after"])
        assert (resumed["complete"], resumed["candidate_flows"], resumed["next_after"]) == (True, 2, None), resumed


def test_m3_month_edges_use_close_time_and_bound_creation_time() -> None:
    store = _Store()
    start, end = _at(2026, 8, 1, 0), _at(2026, 9, 1, 0)
    store.closed("at-start", start)
    store.closed("previous-create", _at(2026, 8, 12), created=_at(2026, 7, 25))
    store.closed("at-end", end)
    store.closed("created-at-end", _at(2026, 9, 1), created=end)
    with _root() as root:
        august = _call(store, root, month="2026-08", confirm=True)
        assert august["archived"] == 2 and august["complete"] is True, august
        _assert_unread(store, "created-at-end")
        assert august["other_month"] == 1, august
        august_ids = {entry["flow_id"] for entry in _manifest(root / "2026-08")["flows"]}
        assert august_ids == {"at-start", "previous-create"}, august_ids
        september = _call(store, root, month="2026-09", confirm=True)
        assert september["archived"] == 2 and september["complete"] is True, september
        _check_receipt(store, root, "at-end", "2026-09")


def test_m4_budget_between_candidates_keeps_the_archive_parts_disjoint() -> None:
    store = _Store()
    store.closed("A", _at(2026, 8, 5))
    _add_kept_flows(store, 201)
    store.closed("B", _at(2026, 8, 15))
    with _root() as root:
        first = _call(store, root, month="2026-08", confirm=True, clock=_walk_budget(store))
        assert (first["complete"], first["archived"], first["sets"]) == (False, 1, ["2026-08"]), first
        assert first["next_after"] == [(_at(2026, 8, 10, 8) + timedelta(minutes=98)).isoformat(), "kept-098"], first
        second = _call(store, root, month="2026-08", confirm=True, after=first["next_after"])
        assert (second["complete"], second["archived"], second["sets"]) == (True, 1, ["2026-08.part2"]), second
        _check_receipt(store, root, "A", "2026-08")
        _check_receipt(store, root, "B", "2026-08.part2")
        before = _hashes(root)
        again = _call(store, root, month="2026-08", confirm=True)
        assert (again["already_archived"], again["archived"], again["sets"]) == (2, 0, []), again
        assert _hashes(root) == before


TESTS: tuple[Callable[[], None], ...] = (
    test_v1_dry_run_is_the_default_and_writes_nothing,
    test_v2_confirm_writes_a_month_and_a_repeat_writes_nothing,
    test_v3_the_budget_stops_the_call_and_after_resumes_it,
    test_v4_month_filter_and_the_refusals_before_any_read,
    test_v5_floor_includes_the_evidence_flows_and_never_reads_the_601_mb_one,
    test_v6_the_writers_refusals_pass_through_and_the_list_is_cut_at_100,
    test_v7_operator_arguments_and_root_come_before_any_read,
    test_v8_registration_declaration_and_return_shape,
    test_m1_month_bounds_skip_unrelated_flow_reads,
    test_m2_budget_stops_before_candidates_and_resumes_at_the_scan_cursor,
    test_m3_month_edges_use_close_time_and_bound_creation_time,
    test_m4_budget_between_candidates_keeps_the_archive_parts_disjoint,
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
