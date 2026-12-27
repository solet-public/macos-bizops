"""One bounded batch of the action-history archive, run through the registered flow_service verb.

History Project H4c (Change chg_ce1148b5, Problem prb_d339e702). The writer
(``action_history_archive.archive_flows``) and the selector (``action_history_retention.select_flows``)
are libraries; this module is the one entry point the deployed app has to them. It runs them and
returns what they say. ``run``, the archive, writes only the files ``archive_flows`` writes, under
``<APP_HOME>/data/history/action-history``, and deletes no database row and no file.
``prune_batch`` is one batch of the removal of archived rows (``action_history_prune``).

Dry run (``confirm=False``) scans the same pages, applies the same month filter, calls no writer
function and creates no directory. The budget is checked between candidates and, above the floor,
between selector batches. Pass ``next_after`` back as ``after`` to resume; ``complete`` is true when
the scan reached its end. A month written over several calls is several sets (``2026-07``,
``2026-07.part2``, ...): the writer never reopens a published set.

With a month and ``floor=False``, the scan skips flows closed before that month or created at or
after its end. Those flows do not contribute to ``other_month``. A flow created before the month's
end and closed later can still count as ``other_month``. Flows with no close time belong to no month;
omit ``month`` for the writer to report its ``no_close_time`` refusal. Without a month, the selector
uses the evidence floor and the budget without month bounds. Floor mode keeps its existing scan.

Every refusal names what ends it (rul_becb4bed). A bad ``month``, a month not yet entirely older than
30 days, an out-of-range budget or a bad ``after`` raise before any read and end when the caller fixes
the argument or the month ages. A flow the writer refuses carries the writer's reason in ``refused``.
A flow that cannot be read whole is ``excluded`` and ends only by the owner's decision. An exhausted
budget is not a refusal: ``complete`` is false, call again with ``next_after``. This module adds no
timer, scheduler or retry loop.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Final, Protocol, cast

from ananta.core.actions.action_history_archive import AGE_DAYS, archive_flows, live_flow_digest, receipt_for
from ananta.core.actions.action_history_prune import BATCH_FLOWS, PruneStore
from ananta.core.actions.action_history_prune import run as prune_run
from ananta.core.actions.action_history_retention import select_flows
from ananta.core.actions.orphan_reaper import EVIDENCE_FLOOR_CREATED_AT
from ananta.core.domain.enums import ActionStatus
from ananta.core.domain.types import ActionResult
from ananta.services.state_service.bounded_read import iter_table_rows

# Measured 2026-11-22: this event carries a 601 MB payload and cannot be read through the state grammar
# (no column projection), and the writer cannot refuse it before the read. Its flow is found without
# reading the row (a MAX over one column returns only the scalar), left out of every page and named.
OVERSIZE_EVENT_ID: Final = "ae-2m3q4msgmiekh"
OVERSIZE_REASON: Final = "row_too_large_to_read_whole"
MIN_BUDGET_SECONDS: Final = 1.0
MAX_BUDGET_SECONDS: Final = 60.0
REFUSED_LISTED: Final = 100
# ESTIMATE from the writer plan's measured gzip bytes per row: events, results, tokens.
_BYTES_PER_ROW: Final = (2605, 3581, 68)
_PAGE: Final = 100  # query_ordered's page cap; also the id-list chunk for result counts
_CLOSED: Final = ("cancelled", "completed", "failed")
_MONTH: Final = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])")
_TIME_COLUMNS: Final = frozenset({"created_at", "completed_at", "updated_at"})
_ROW_CEILING: Final = 1_000_000
_CEILING_REASON: Final = "one flow's events are a small fraction of the whole table."
_FLOW_ORDER: Final = [["created_at", "asc"], ["id", "asc"]]

Position = tuple[datetime, str]
Counts = tuple[int, int, int]
Candidate = tuple[str, datetime, Counts]


class ArchiveRunError(RuntimeError):
    """A state read did not complete or returned an unusable answer."""


class ArchiveStore(Protocol):
    """The read-only slice of ``StateManagementInterface`` this module needs."""

    def query_ordered(self, namespace: str, data: dict[str, object]) -> ActionResult: ...

    def count(self, namespace: str, data: dict[str, object]) -> ActionResult: ...

    def max_value(self, namespace: str, data: dict[str, object]) -> ActionResult: ...


def archive_root(app_home: str) -> Path:
    """Where the archive lives for an app home."""
    return Path(app_home) / "data" / "history" / "action-history"


# ------------------------------------------------------------ live reads
def _instant(value: object) -> object:
    if not isinstance(value, str):
        return value
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    return parsed if parsed.tzinfo is None else parsed.astimezone(UTC).replace(tzinfo=None)


def _timed(row: object) -> object:
    if not isinstance(row, dict):
        return row
    return {key: _instant(value) if key in _TIME_COLUMNS else value for key, value in row.items()}


class _Datetimes:
    """Reads for the selector. The live state interface returns every datetime as ISO-8601 text (the
    postgres provider serializes each row it returns), and the selector reads datetimes: this puts them
    back in the time columns only, and leaves a datetime alone, so it also works once the selector reads text.
    Delete this class when iss_a8df47b0 (the selector reads ISO-8601 text, as the writer does) lands."""

    def __init__(self, state: ArchiveStore) -> None:
        self._state = state

    def query_ordered(self, namespace: str, data: dict[str, object]) -> ActionResult:
        result = self._state.query_ordered(namespace, data)
        payload = result.get("data")
        records = payload.get("records") if isinstance(payload, dict) else None
        if isinstance(payload, dict) and isinstance(records, list):
            payload["records"] = [_timed(row) for row in records]
        return result

    def count(self, namespace: str, data: dict[str, object]) -> ActionResult:
        return self._state.count(namespace, data)


def _payload(result: ActionResult, what: str) -> dict[str, object]:
    data = result.get("data")
    if str(result.get("action_status")) != ActionStatus.COMPLETED.value or not isinstance(data, dict):
        raise ArchiveRunError(f"{what} did not complete: {result!r}")
    return data


def _records(result: ActionResult, what: str) -> list[dict[str, object]]:
    records = _payload(result, what).get("records")
    if not isinstance(records, list):
        raise ArchiveRunError(f"{what} returned no records: {result!r}")
    return [row for row in records if isinstance(row, dict)]


def _scalar(result: ActionResult, what: str) -> object:
    inner = _payload(result, what).get("result")
    if not isinstance(inner, dict) or "value" not in inner:
        raise ArchiveRunError(f"{what} has no data.result.value: {inner!r}")
    return inner["value"]


def _count(state: ArchiveStore | _Datetimes, table: str, filters: dict[str, object]) -> int:
    value = _scalar(state.count("core", {"table": table, "filters": filters}), f"{table} count")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ArchiveRunError(f"{table} count is not an integer: {value!r}")
    return value


def _oversize_flows(state: ArchiveStore) -> list[dict[str, str]]:
    """The flow that owns the oversize event, found as a scalar without reading the row."""
    query: dict[str, object] = {"table": "action_events", "column": "core__flows_id", "filters": {"id": OVERSIZE_EVENT_ID}}
    flow_id = _scalar(state.max_value("core", query), "oversize event owner")
    return [] if flow_id is None else [{"flow_id": str(flow_id), "reason": OVERSIZE_REASON}]


def _close_month(reads: _Datetimes, flow_id: str) -> str | None:
    """The UTC month of ``flows.completed_at`` (one point read), or None when it has none: the writer names that refusal."""
    query: dict[str, object] = {"table": "flows", "filters": {"id": flow_id}, "order_by": _FLOW_ORDER, "limit": 1, "include_deleted": True}
    rows = _records(reads.query_ordered("core", query), "flows read")
    closed = rows[0].get("completed_at") if rows else None
    return f"{closed.year:04d}-{closed.month:02d}" if isinstance(closed, datetime) else None


# ------------------------------------------------------------ candidates
def _selected(
    reads: _Datetimes,
    cursor: Position | None,
    now: datetime,
    bounds: tuple[datetime | None, datetime | None],
    spent: Callable[[], bool],
    tally: _Tally,
) -> Iterator[Candidate]:
    """The selector's pages: closed flows older than 30 days, above the evidence floor."""
    stopped = False

    def stop() -> bool:
        nonlocal stopped
        stopped = spent()
        return stopped

    closed_from, created_before = bounds
    while True:
        page = select_flows(reads, now=now, page_size=_PAGE, after=cursor, closed_from=closed_from, created_before=created_before, stop=stop)
        for index, flow in enumerate(page.flows, start=1):
            if stopped and index == len(page.flows):
                # Advance past kept flows only once every candidate on this page is handed on.
                tally.scan_stop = page.next_after
            yield flow.flow_id, flow.created_at, (flow.events, flow.results, flow.tokens)
        if stopped:
            tally.scan_stop = page.next_after
            return
        if page.next_after is None:
            return
        cursor = page.next_after


def _floor_counts(reads: _Datetimes, flow_id: str) -> Counts:
    """Events and tokens by count; results by count through the event ids, in chunks of 100."""
    event_ids = [str(row["id"]) for row in iter_table_rows(reads, namespace="core", table="action_events", filters={"core__flows_id": flow_id}, ceiling=_ROW_CEILING, reason=_CEILING_REASON, include_deleted=True)]
    results = sum(_count(reads, "action_results", {"core__action_events_id": event_ids[start : start + _PAGE]}) for start in range(0, len(event_ids), _PAGE))
    return _count(reads, "action_events", {"core__flows_id": flow_id}), results, _count(reads, "flow_tokens", {"core__flows_id": flow_id})


def _floor_page(reads: _Datetimes, cursor: Position | None) -> list[dict[str, object]]:
    query: dict[str, object] = {
        "table": "flows",
        "filters": {"created_at": {"op": "lte", "value": EVIDENCE_FLOOR_CREATED_AT}, "status": list(_CLOSED)},
        "order_by": _FLOW_ORDER,
        "limit": _PAGE,
        "include_deleted": True,
    }
    if cursor is not None:
        query["after"] = list(cursor)
    return _records(reads.query_ordered("core", query), "flows read")


def _floor(reads: _Datetimes, cursor: Position | None, skip: set[str]) -> Iterator[Candidate]:
    """Closed flows created at or before the evidence floor, which the selector keeps; ``skip`` is never read."""
    while True:
        rows = _floor_page(reads, cursor)
        for row in rows:
            created, flow_id = row.get("created_at"), str(row["id"])
            if not isinstance(created, datetime):
                raise ArchiveRunError(f"flows row has no created_at datetime: {row!r}")
            if flow_id not in skip:
                yield flow_id, created, _floor_counts(reads, flow_id)
            cursor = (created, flow_id)
        if len(rows) < _PAGE:
            return


# ------------------------------------------------------------ one batch
@dataclass(slots=True)
class _Tally:
    month: str | None
    scanned: int = 0
    already: int = 0
    other_month: int = 0
    rows: list[int] = field(default_factory=lambda: [0, 0, 0])
    handed: int = 0
    last: Position | None = None
    scan_stop: Position | None = None
    complete: bool = False


def _wanted(reads: _Datetimes, root: Path, tally: _Tally, flow_id: str, counts: Counts) -> bool:
    """Count this candidate once, and say whether the writer takes it."""
    if receipt_for(root, flow_id) is not None:
        tally.already += 1
        return False
    close = _close_month(reads, flow_id)
    if tally.month is None:
        tally.month = close
    elif close is not None and close != tally.month:
        tally.other_month += 1
        return False
    tally.handed += 1
    tally.rows = [total + rows for total, rows in zip(tally.rows, counts, strict=True)]
    return True


def _batch(
    reads: _Datetimes,
    root: Path,
    tally: _Tally,
    candidates: Iterator[Candidate],
    spent: Callable[[], bool],
) -> Iterator[tuple[str, int, int, int]]:
    """The flows the writer takes, as the writer takes them; stops after the flow that spends the budget."""
    for flow_id, created, counts in candidates:
        tally.last, tally.scanned = (created, flow_id), tally.scanned + 1
        if _wanted(reads, root, tally, flow_id, counts):
            yield flow_id, *counts
        if spent():
            return
    tally.complete = tally.scan_stop is None


# ------------------------------------------------------------ arguments
def _month_bounds(month: str | None) -> tuple[datetime | None, datetime | None]:
    if month is None:
        return None, None
    year, number = int(month[:4]), int(month[5:])
    start = datetime(year, number, 1)  # noqa: DTZ001 -- naive UTC, as stored
    end = datetime(year + number // 12, number % 12 + 1, 1)  # noqa: DTZ001 -- naive UTC, as stored
    return start, end


def _check_month(month: str | None, now: datetime) -> None:
    if month is None:
        return
    if _MONTH.fullmatch(month) is None:
        raise ValueError(f"month must be YYYY-MM, for example 2026-07, not {month!r}; it ends when the caller passes such a month or omits it")
    year, number = int(month[:4]), int(month[5:])
    ripe = datetime(year + number // 12, number % 12 + 1, 1) + timedelta(days=AGE_DAYS)  # noqa: DTZ001 -- naive UTC, as stored
    if now < ripe:
        raise ValueError(f"month {month} is not yet entirely older than {AGE_DAYS} days; it ends when the month ages, from {ripe.date().isoformat()}")


def _check_after(after: Sequence[object] | None) -> Position | None:
    """``after`` arrives from JSON: any shape but the [created_at text, flow_id text] pair is refused."""
    if after is None:
        return None
    if len(after) == 2 and isinstance(after[1], str) and isinstance(created := _instant(after[0]), datetime):
        return created, after[1]
    raise ValueError(f"after must be the [created_at, flow_id] pair a previous call returned as next_after, not {after!r}")


def _check_arguments(month: str | None, budget_seconds: float, after: Sequence[object] | None, now: datetime) -> Position | None:
    if now.tzinfo is not None:
        raise ValueError("now must be a naive UTC datetime: the action tables store naive UTC")
    if isinstance(budget_seconds, bool) or not MIN_BUDGET_SECONDS <= budget_seconds <= MAX_BUDGET_SECONDS:
        raise ValueError(f"budget_seconds must be from {MIN_BUDGET_SECONDS:g} to {MAX_BUDGET_SECONDS:g}, not {budget_seconds!r}; it ends when the caller passes a value in range")
    _check_month(month, now)
    return _check_after(after)


# ------------------------------------------------------------ result
def _bytes_written(root: Path, sets: list[str]) -> int:
    """The file sizes each written set's manifest records."""
    total = 0
    for name in sets:
        manifest = json.loads((root / name / "manifest.json").read_text(encoding="utf-8"))
        total += sum(int(entry["bytes"]) for entry in manifest["files"].values())
    return total


def run(
    state: ArchiveStore,
    root: Path,
    *,
    month: str | None,
    floor: bool,
    confirm: bool,
    budget_seconds: float,
    after: Sequence[object] | None,
    now: datetime,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, object]:
    """Preview (default) or write one batch of the archive; see the module docstring.

    ``now`` is naive UTC. ``month`` is ``YYYY-MM`` (the flows' close month) or omitted to take the
    close month of the first flow without a receipt. The arguments are checked before any read.
    """
    started = clock()
    cursor = _check_arguments(month, budget_seconds, after, now)

    def spent() -> bool:
        return clock() - started >= budget_seconds

    reads = _Datetimes(state)
    excluded = _oversize_flows(state) if floor else []
    tally = _Tally(month)
    candidates = _floor(reads, cursor, {item["flow_id"] for item in excluded}) if floor else _selected(reads, cursor, now, _month_bounds(month), spent, tally)
    flows = _batch(reads, root, tally, candidates, spent)
    written: dict[str, object] = {"archived": 0, "already_archived": 0, "refused": {}, "sets": [], "advisories": []}
    if confirm:
        written = archive_flows(state, root, flows, now=now)
    else:
        for _ in flows:
            pass
    return _report(tally, written, excluded, root, started=now, elapsed=clock() - started, confirm=confirm, floor=floor)


def _report(tally: _Tally, written: dict[str, object], excluded: list[dict[str, str]], root: Path, *, started: datetime, elapsed: float, confirm: bool, floor: bool) -> dict[str, object]:
    refused = dict(written["refused"]) if isinstance(written["refused"], dict) else {}
    sets = [str(name) for name in written["sets"]] if isinstance(written["sets"], list) else []
    archived = int(str(written["archived"]))
    events, results, tokens = tally.rows
    last = tally.scan_stop or tally.last
    return {
        "confirmed": confirm,
        "month": tally.month,
        "floor": floor,
        "scanned_count": tally.scanned,
        "candidate_flows": tally.handed,
        "already_archived": tally.already + int(str(written["already_archived"])),
        "other_month": tally.other_month,
        "archived": archived,
        "event_rows": events,
        "result_rows": results,
        "token_rows": tokens,
        "receipts_written": archived,
        "bytes_written": _bytes_written(root, sets),
        "estimated_bytes": sum(rows * size for rows, size in zip(tally.rows, _BYTES_PER_ROW, strict=True)),
        "sets": sets,
        "refused": dict(list(refused.items())[:REFUSED_LISTED]),
        "refused_count": len(refused),
        "excluded": excluded,
        "advisories": list(written["advisories"]) if isinstance(written["advisories"], list) else [],
        "started_at": started.replace(tzinfo=UTC).isoformat(),
        "elapsed_seconds": round(elapsed, 3),
        "complete": tally.complete,
        "next_after": None if tally.complete or last is None else [last[0].isoformat(), last[1]],
    }


def prune_batch(
    state: PruneStore,
    root: Path,
    *,
    month: str | None,
    confirm: bool,
    budget_seconds: float,
    after: Sequence[object] | None,
    now: datetime,
    on_refusal: Callable[[str, str], None] | None = None,
) -> dict[str, object]:
    """Preview (default) or remove one batch of receipt-verified history; ``now`` is naive UTC.

    ``on_refusal`` is given the flow id and the reason of every refusal.
    """
    select_page = partial(select_flows, _Datetimes(cast("ArchiveStore", state)), now=now, page_size=BATCH_FLOWS)
    return prune_run(
        state,
        partial(receipt_for, root),
        partial(live_flow_digest, cast("Any", state)),
        select_page,
        now=now,
        month=month,
        confirm=confirm,
        budget_seconds=budget_seconds,
        after=after,
        on_refusal=on_refusal,
    )
