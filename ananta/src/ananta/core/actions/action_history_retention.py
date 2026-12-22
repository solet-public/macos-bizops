"""Select the closed action flows whose history may leave the live database.

History Project H4, plan A1 (Change chg_db4baa73, Problem prb_d339e702). The live
action tables grow 200-350 thousand rows a week with no end. The user decided
(2026-11-11) that closed-flow history older than 30 days is archived and then
removed from the live database, that open flows are always kept, and that rows at
or before ``EVIDENCE_FLOOR_CREATED_AT`` stay (preserved incident evidence).

The unit of archive and removal is ONE FLOW: its ``action_events``,
``action_results`` and ``flow_tokens`` rows. The ``flows`` row is read after a
flow closes and stays. This module is READ ONLY: it deletes and writes nothing,
and the archive writer and the prune plans read its answer, so none of them
re-derives the keep rules.

A flow is kept for the FIRST reason that applies, and ``report`` counts it once,
under that reason:

1. ``open_flow``: ``flows.status`` is not completed/failed/cancelled, or any of
   its action events or tokens is not terminal. Ends when the flow closes.
2. ``at_or_before_floor``: the flow was created at or before the floor, or any of
   its events is at or before it; the whole flow stays. Never ends.
3. ``recent_activity``: its newest action event or token is under ``days`` old.
   Age is the flow's last activity (an event's ``created_at``, a token's
   ``created_at`` or ``completed_at``), not its creation, and never ``updated_at``:
   a maintenance rewrite of ``updated_at`` would make all history look recent.
4. ``failed_history``: at least one failed action event. It is the circuit
   breaker's input (``action_queue_poller`` counts a flow's whole failed
   history). Ends only if the owner decides the breaker no longer needs it.

Otherwise the flow is a ``candidate``.

Row counts cover rows ABOVE the floor only. Rows at or before it are never
read: one of them carries a 601 MB payload. A result row carries the payload
too, so results are COUNTED through ``count`` and never read.

A read that does not complete raises ``ActionHistoryRetentionError``. That is the
data-integrity direction: a selector that cannot read must emit no candidate, and
nothing is lost by stopping, because this module deletes nothing.

Cost: ``report`` walks the whole ``flows`` table in batches of 100 (about 15,000
batches at 1.5 million flows), a few reads per batch. A fresh ``select_flows``
scan starts at the evidence floor, supports bounds on close and creation times,
and stops when its page is full or the caller signals a stop between batches.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Protocol

from ananta.core.actions.orphan_reaper import EVIDENCE_FLOOR_CREATED_AT
from ananta.core.domain.enums import ActionStatus
from ananta.core.domain.types import ActionResult
from ananta.core.state.flow_runtime_graph import TERMINAL_STATES as _TOKEN_TERMINAL_STATES
from ananta.services.state_service.bounded_read import iter_table_rows

OPEN_FLOW: Final = "open_flow"
AT_OR_BEFORE_FLOOR: Final = "at_or_before_floor"
RECENT_ACTIVITY: Final = "recent_activity"
FAILED_HISTORY: Final = "failed_history"
CANDIDATE: Final = "candidate"
REASONS: Final = (OPEN_FLOW, AT_OR_BEFORE_FLOOR, RECENT_ACTIVITY, FAILED_HISTORY, CANDIDATE)

# ESTIMATE, not a measurement: 2026-11-22 measured 1,893,871 events older than 30
# days above the floor at an estimated 21.5-36.1 GB with their results and tokens,
# i.e. 11.4-19.1 KB per event; this is the midpoint.
ESTIMATED_BYTES_PER_EVENT: Final = 15_000

_FLOW_TERMINAL_STATUSES: Final = frozenset({"completed", "failed", "cancelled"})
_EVENT_TERMINAL_STATUSES: Final = frozenset(
    {ActionStatus.COMPLETED.value, ActionStatus.FAILED.value, ActionStatus.ERROR.value},
)
_ORDER_BY: Final = [["created_at", "asc"], ["id", "asc"]]
_BATCH_FLOWS: Final = 100  # one query_ordered page; also the 100-row cap
_ID_CHUNK: Final = 100
# One batch holds at most 100 flows, a sliver of the 3.0 million events measured on
# 2026-11-22; a batch that passed ten million rows would exceed the whole table.
_BATCH_ROWS_CEILING: Final = 10_000_000
_CEILING_REASON: Final = "a 100-flow batch is a small fraction of the whole table."


class ActionHistoryRetentionError(RuntimeError):
    """A state read did not complete or returned an unusable row."""


class _RetentionStore(Protocol):
    """The read-only slice of ``StateManagementInterface`` this module needs."""

    def query_ordered(self, namespace: str, data: dict[str, object]) -> ActionResult: ...

    def count(self, namespace: str, data: dict[str, object]) -> ActionResult: ...


@dataclass(frozen=True, slots=True)
class FlowRows:
    """One selected flow and the rows (above the floor) that would leave with it."""

    flow_id: str
    created_at: datetime
    events: int
    results: int
    tokens: int


@dataclass(frozen=True, slots=True)
class RetentionPage:
    """Candidate flows oldest first; ``next_after`` resumes the scan, ``None`` at its end."""

    flows: tuple[FlowRows, ...]
    next_after: tuple[datetime, str] | None


@dataclass(slots=True)
class _Tally:
    flow_id: str
    created_at: datetime
    status: str
    newest: datetime
    events: int = 0
    tokens: int = 0
    failed: bool = False
    unfinished: bool = False
    floor_event: bool = False
    event_ids: list[str] = field(default_factory=list)

    def reason(self, cutoff: datetime) -> str:
        if self.status not in _FLOW_TERMINAL_STATUSES or self.unfinished:
            return OPEN_FLOW
        if self.created_at <= EVIDENCE_FLOOR_CREATED_AT or self.floor_event:
            return AT_OR_BEFORE_FLOOR
        if self.newest > cutoff:
            return RECENT_ACTIVITY
        if self.failed:
            return FAILED_HISTORY
        return CANDIDATE


def _data(result: ActionResult, what: str) -> dict[str, object]:
    if str(result.get("action_status")) != ActionStatus.COMPLETED.value:
        raise ActionHistoryRetentionError(f"{what} did not complete: {result!r}")
    data = result.get("data")
    if not isinstance(data, dict):
        raise ActionHistoryRetentionError(f"{what} returned no data: {result!r}")
    return data


def _records(result: ActionResult, what: str) -> list[dict[str, object]]:
    records = _data(result, what).get("records")
    if not isinstance(records, list):
        raise ActionHistoryRetentionError(f"{what} returned no records: {result!r}")
    return [row for row in records if isinstance(row, dict)]


def _count(state: _RetentionStore, table: str, filters: dict[str, object]) -> int:
    what = f"{table} count"
    inner = _data(state.count("core", {"table": table, "filters": filters}), what).get("result")
    value = inner.get("value") if isinstance(inner, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ActionHistoryRetentionError(f"{what} has no integer data.result.value: {inner!r}")
    return value


def _when(row: dict[str, object], column: str) -> datetime | None:
    value = row.get(column)
    return value if isinstance(value, datetime) else None


def _required_when(row: dict[str, object], column: str, what: str) -> datetime:
    value = _when(row, column)
    if value is None:
        raise ActionHistoryRetentionError(f"{what} row has no {column} datetime: {row!r}")
    return value


def _cutoff(now: datetime, days: int) -> datetime:
    if now.tzinfo is not None:
        raise ValueError("now must be a naive UTC datetime: the action tables store naive UTC")
    return now - timedelta(days=days)


def _read_flows(
    state: _RetentionStore,
    after: tuple[datetime, str] | None,
    filters: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    query: dict[str, object] = {
        "table": "flows",
        "filters": {} if filters is None else filters,
        "order_by": _ORDER_BY,
        "limit": _BATCH_FLOWS,
        "include_deleted": True,
    }
    if after is not None:
        query["after"] = list(after)
    return _records(state.query_ordered("core", query), "flows read")


def _flows_with_floor_event(state: _RetentionStore, flow_ids: list[str]) -> set[str]:
    """Flows with an event at or before the floor, found by count: no such row is read."""
    if not flow_ids:
        return set()
    at_floor = {"op": "lte", "value": EVIDENCE_FLOOR_CREATED_AT}

    def has(flows: list[str] | str) -> bool:
        return _count(state, "action_events", {"core__flows_id": flows, "created_at": at_floor}) > 0

    if not has(flow_ids):
        return set()
    return {flow_id for flow_id in flow_ids if has(flow_id)}


def _tally_events(state: _RetentionStore, ids: list[str], tallies: dict[str, _Tally]) -> None:
    above_floor = {"op": "gt", "value": EVIDENCE_FLOOR_CREATED_AT}
    for row in iter_table_rows(
        state,
        namespace="core",
        table="action_events",
        filters={"core__flows_id": ids, "created_at": above_floor},
        ceiling=_BATCH_ROWS_CEILING,
        reason=_CEILING_REASON,
        include_deleted=True,
    ):
        tally = tallies.get(str(row.get("core__flows_id")))
        if tally is None:
            continue
        status = str(row.get("status"))
        tally.events += 1
        tally.event_ids.append(str(row["id"]))
        tally.failed = tally.failed or status == ActionStatus.FAILED.value
        tally.unfinished = tally.unfinished or status not in _EVENT_TERMINAL_STATUSES
        tally.newest = max(tally.newest, _required_when(row, "created_at", "action_events"))


def _tally_tokens(state: _RetentionStore, ids: list[str], tallies: dict[str, _Tally]) -> None:
    above_floor = {"op": "gt", "value": EVIDENCE_FLOOR_CREATED_AT}
    for row in iter_table_rows(
        state,
        namespace="core",
        table="flow_tokens",
        filters={"flow_id_trace": ids, "created_at": above_floor},
        ceiling=_BATCH_ROWS_CEILING,
        reason=_CEILING_REASON,
        include_deleted=True,
    ):
        tally = tallies.get(str(row.get("flow_id_trace")))
        if tally is None:
            continue
        tally.tokens += 1
        tally.unfinished = tally.unfinished or row.get("state") not in _TOKEN_TERMINAL_STATES
        completed = _when(row, "completed_at") or _required_when(row, "created_at", "flow_tokens")
        tally.newest = max(tally.newest, completed, _required_when(row, "created_at", "flow_tokens"))


def _classify(state: _RetentionStore, flows: list[dict[str, object]]) -> list[_Tally]:
    """One tally per flow of the batch, in scan order, with its rows counted."""
    tallies: dict[str, _Tally] = {}
    for row in flows:
        created = _required_when(row, "created_at", "flows")
        flow_id = str(row["id"])
        tallies[flow_id] = _Tally(flow_id, created, str(row.get("status")), newest=created)
    ids = list(tallies)
    after_floor = [i for i in ids if tallies[i].created_at > EVIDENCE_FLOOR_CREATED_AT]
    for flow_id in _flows_with_floor_event(state, after_floor):
        tallies[flow_id].floor_event = True
    _tally_events(state, ids, tallies)
    _tally_tokens(state, ids, tallies)
    return list(tallies.values())


def _count_results(state: _RetentionStore, event_ids: list[str]) -> int:
    """Result rows of these events, counted (a result row carries the payload)."""
    return sum(_count(state, "action_results", {"core__action_events_id": event_ids[i : i + _ID_CHUNK]}) for i in range(0, len(event_ids), _ID_CHUNK))


def _key(flow: dict[str, object]) -> tuple[datetime, str]:
    return _required_when(flow, "created_at", "flows"), str(flow["id"])


def _selection_filters(closed_from: datetime | None, created_before: datetime | None) -> dict[str, object]:
    filters: dict[str, object] = {}
    if closed_from is not None:
        filters["completed_at"] = {"op": "gte", "value": closed_from}
    if created_before is not None:
        filters["created_at"] = {"op": "lt", "value": created_before}
    return filters


def _candidates(state: _RetentionStore, batch: list[dict[str, object]], cutoff: datetime) -> Iterator[FlowRows]:
    for tally in _classify(state, batch):
        if tally.reason(cutoff) == CANDIDATE:
            yield FlowRows(tally.flow_id, tally.created_at, tally.events, _count_results(state, tally.event_ids), tally.tokens)


def select_flows(
    state: _RetentionStore,
    *,
    now: datetime,
    days: int = 30,
    page_size: int = 100,
    after: tuple[datetime, str] | None = None,
    closed_from: datetime | None = None,
    created_before: datetime | None = None,
    stop: Callable[[], bool] | None = None,
) -> RetentionPage:
    """Return up to ``page_size`` candidate flows, oldest first, resuming ``after``.

    Timestamps are naive UTC. A fresh scan skips flows created before the
    evidence floor. Optional close and creation bounds narrow the flows read.
    A true ``stop()`` between batches returns progress even when the page has no
    candidates. Pass ``next_after`` back as ``after`` to resume; ``None`` marks the end.
    """
    if page_size < 1:
        raise ValueError("page_size must be at least 1")
    cutoff = _cutoff(now, days)
    selected: list[FlowRows] = []
    cursor = (EVIDENCE_FLOOR_CREATED_AT, "") if after is None else after
    filters = _selection_filters(closed_from, created_before)
    while True:
        batch = _read_flows(state, cursor, filters)
        for flow in _candidates(state, batch, cutoff):
            selected.append(flow)
            if len(selected) == page_size:
                return RetentionPage(tuple(selected), (flow.created_at, flow.flow_id))
        if len(batch) < _BATCH_FLOWS:
            return RetentionPage(tuple(selected), None)
        cursor = _key(batch[-1])
        if stop is not None and stop():
            return RetentionPage(tuple(selected), cursor)


def report(state: _RetentionStore, *, now: datetime, days: int = 30) -> dict[str, dict[str, int]]:
    """Per reason: flows, events, results, tokens and ``estimate_bytes`` (an ESTIMATE).

    Walks every flow once; each flow is counted once, under the first reason that
    keeps it, so the flow counts add up to the flows read.
    """
    cutoff = _cutoff(now, days)
    table = {reason: {"flows": 0, "events": 0, "results": 0, "tokens": 0, "estimate_bytes": 0} for reason in REASONS}
    cursor: tuple[datetime, str] | None = None
    while True:
        batch = _read_flows(state, cursor)
        event_ids: dict[str, list[str]] = {reason: [] for reason in REASONS}
        for tally in _classify(state, batch):
            reason = tally.reason(cutoff)
            table[reason]["flows"] += 1
            table[reason]["events"] += tally.events
            table[reason]["tokens"] += tally.tokens
            event_ids[reason].extend(tally.event_ids)
        for reason, ids in event_ids.items():
            table[reason]["results"] += _count_results(state, ids)
        if len(batch) < _BATCH_FLOWS:
            break
        cursor = _key(batch[-1])
    for row in table.values():
        row["estimate_bytes"] = row["events"] * ESTIMATED_BYTES_PER_EVENT
    return table


__all__ = [
    "AT_OR_BEFORE_FLOOR",
    "CANDIDATE",
    "ESTIMATED_BYTES_PER_EVENT",
    "FAILED_HISTORY",
    "OPEN_FLOW",
    "REASONS",
    "RECENT_ACTIVITY",
    "ActionHistoryRetentionError",
    "FlowRows",
    "RetentionPage",
    "report",
    "select_flows",
]
