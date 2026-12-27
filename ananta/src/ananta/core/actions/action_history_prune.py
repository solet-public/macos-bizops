"""Remove archived action history in bounded, atomic batches.

A flow needs a verified receipt, equal row counts and the archive writer's
canonical digest of the current live rows. The keep checks and deletes run in
the batch transaction. The digest read does not exclude writers, so a writer
can still change a row in the interval between hashing and deleting it.
The operator confirms only after the relevant archive has a second copy.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol

from ananta.core.actions.action_history_retention import (
    _EVENT_TERMINAL_STATUSES,
    _FLOW_TERMINAL_STATUSES,
    FlowRows,
    RetentionPage,
)
from ananta.core.actions.orphan_reaper import EVIDENCE_FLOOR_CREATED_AT
from ananta.core.domain.enums import ActionStatus
from ananta.core.domain.types import ActionResult
from ananta.core.state.flow_runtime_graph import TERMINAL_STATES
from ananta.interfaces.state_management_interface import StateTransaction

BATCH_FLOWS: Final = 500
_ID_CHUNK: Final = 100
_REFUSAL_LIMIT: Final = 100
_MONTH: Final = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")
_COUNT_KEYS: Final = ("event_rows", "result_rows", "token_rows")
_CHILD_FLOW: Final = "core__flows_id"

Counts = tuple[int, int, int]
Position = tuple[datetime, str]
ReceiptReader = Callable[[str], dict[str, object] | None]
DigestReader = Callable[[str], tuple[str, Counts, list[str]]]


class SelectPage(Protocol):
    def __call__(self, *, after: Position | None, stop: Callable[[], bool]) -> RetentionPage: ...


class PruneStore(Protocol):
    def transactional(self) -> AbstractContextManager[StateTransaction]: ...

    def count(self, namespace: str, data: dict[str, object]) -> ActionResult: ...


@dataclass(slots=True)
class _Tally:
    scanned: int = 0
    qualified: int = 0
    pruned: int = 0
    rows: Counts = (0, 0, 0)
    refused_count: int = 0
    refused: dict[str, str] = field(default_factory=dict)
    advisories: list[dict[str, object]] = field(default_factory=list)
    on_refusal: Callable[[str, str], None] | None = None

    def refuse(self, flow_id: str, reason: str) -> None:
        self.refused_count += 1
        if len(self.refused) < _REFUSAL_LIMIT:
            self.refused[flow_id] = reason
        if self.on_refusal is not None:
            self.on_refusal(flow_id, reason)

    def record(self, flow_id: str, archive_id: str, counts: Counts, *, confirm: bool) -> None:
        self.qualified += 1
        events, results, tokens = self.rows
        ne, nr, nt = counts
        self.rows = (events + ne, results + nr, tokens + nt)
        if confirm:
            self.pruned += 1
        else:
            self.advisories.append({"flow_id": flow_id, "archive_id": archive_id, **dict(zip(_COUNT_KEYS, counts, strict=True))})


def _arguments(month: str | None, budget_seconds: float, after: Sequence[object] | None) -> Position | None:
    if month is not None and _MONTH.fullmatch(month) is None:
        raise ValueError("month must be YYYY-MM")
    if isinstance(budget_seconds, bool) or not 1 <= budget_seconds <= 60:
        raise ValueError("budget_seconds must be from 1 to 60")
    if after is None:
        return None
    if len(after) != 2 or not isinstance(after[0], str) or not isinstance(after[1], str) or not after[1]:
        raise ValueError("after must be the [created_at, flow_id] pair returned as next_after")
    return _utc_naive(datetime.fromisoformat(after[0])), after[1]


def _utc_naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo is not None else value


def _count(tx: StateTransaction, table: str, filters: dict[str, object]) -> int:
    return tx.count("core", {"table": table, "filters": filters})


def _active_children(tx: StateTransaction, filters: dict[str, object], cutoff: datetime, counts: Counts) -> bool:
    # The selector keeps failed event history even when the flow has closed. Use
    # the same terminal status set, with that kept class removed.
    events, _, tokens = counts
    event_statuses = sorted(_EVENT_TERMINAL_STATUSES - {ActionStatus.FAILED.value})
    if _count(tx, "action_events", filters | {"status": event_statuses}) != events:
        return True
    if _count(tx, "flow_tokens", filters | {"state": sorted(TERMINAL_STATES)}) != tokens:
        return True
    newer = {"op": "gt", "value": cutoff}
    return bool(_count(tx, "action_events", filters | {"created_at": newer}) or _count(tx, "flow_tokens", filters | {"created_at": newer}) or _count(tx, "flow_tokens", filters | {"completed_at": newer}))


def _keep_reason(tx: StateTransaction, flow: FlowRows, now: datetime) -> str | None:
    flow_id = flow.flow_id
    rows = tx.query_state("core", {"table": "flows", "filters": {"id": flow_id}, "limit": 1})
    if not rows or rows[0].get("status") not in _FLOW_TERMINAL_STATUSES:
        return "active"
    created = rows[0].get("created_at")
    if not isinstance(created, datetime):
        raise RuntimeError(f"prune flow {flow_id} has no created_at timestamp")
    filters: dict[str, object] = {_CHILD_FLOW: flow_id}
    floor = {"op": "lte", "value": EVIDENCE_FLOOR_CREATED_AT}
    if created <= EVIDENCE_FLOOR_CREATED_AT or _count(tx, "action_events", filters | {"created_at": floor}) or _count(tx, "flow_tokens", filters | {"created_at": floor}):
        return "floor"
    cutoff = now - timedelta(days=30)
    if created > cutoff or _active_children(tx, filters, cutoff, (flow.events, flow.results, flow.tokens)):
        return "active"
    return None


def _delete(tx: StateTransaction, table: str, filters: dict[str, object]) -> int:
    return tx.delete_records("core", {"table": table, "filters": filters, "soft_delete": False})


def _remove(tx: StateTransaction, flow_id: str, event_ids: list[str], counts: Counts) -> None:
    results = sum(_delete(tx, "action_results", {"core__action_events_id": event_ids[index : index + _ID_CHUNK]}) for index in range(0, len(event_ids), _ID_CHUNK))
    tokens = _delete(tx, "flow_tokens", {_CHILD_FLOW: flow_id})
    events = _delete(tx, "action_events", {_CHILD_FLOW: flow_id})
    if (events, results, tokens) != counts:
        raise RuntimeError(f"action-history rows changed during prune of {flow_id}; batch rolled back")


def _checked_content(
    tx: StateTransaction,
    flow: FlowRows,
    receipt: dict[str, object],
    read_digest: DigestReader,
    now: datetime,
) -> tuple[str, Counts, list[str]]:
    if reason := _keep_reason(tx, flow, now):
        return reason, (0, 0, 0), []
    digest, counts, event_ids = read_digest(flow.flow_id)
    if not any(counts):  # The receipt survives a successful prune.
        return "", counts, event_ids
    if any(type(receipt.get(key)) is not int or receipt[key] != count for key, count in zip(_COUNT_KEYS, counts, strict=True)):
        return "count_mismatch", counts, event_ids
    if digest != receipt.get("content_sha256"):
        return "content_changed_since_archive", counts, event_ids
    return "", counts, event_ids


def _receipt_scope(flow_id: str, receipt: dict[str, object] | None, month: str | None) -> tuple[str | None, str | None]:
    if receipt is None:
        return None, "no_receipt"
    archive_id = receipt.get("archive_id")
    if receipt.get("flow_id") != flow_id or not isinstance(archive_id, str) or not receipt.get("verified_readback_at"):
        return None, "receipt_unverified"
    if month is not None and not archive_id.startswith(month):
        return None, None
    return archive_id, None


def _process(
    tx: StateTransaction,
    flow: FlowRows,
    receipt: dict[str, object] | None,
    read_digest: DigestReader,
    tally: _Tally,
    *,
    month: str | None,
    confirm: bool,
    now: datetime,
) -> None:
    flow_id = flow.flow_id
    archive_id, reason = _receipt_scope(flow_id, receipt, month)
    if reason is not None:
        tally.refuse(flow_id, reason)
        return
    if archive_id is None or receipt is None:
        return

    reason, counts, event_ids = _checked_content(tx, flow, receipt, read_digest, now)
    if reason:
        tally.refuse(flow_id, reason)
        return
    if not any(counts):
        return
    if confirm:
        _remove(tx, flow_id, event_ids, counts)
    tally.record(flow_id, archive_id, counts, confirm=confirm)


def _joseki_count(state: PruneStore, flow_ids: list[str]) -> int:
    total = 0
    for index in range(0, len(flow_ids), _ID_CHUNK):
        result = state.count(
            "default_thinking_plugin",
            {"table": "thinking_joseki_run", "filters": {"status": "running", "flow_id": flow_ids[index : index + _ID_CHUNK]}},
        )
        data = result.get("data")
        aggregate = data.get("result") if isinstance(data, dict) else None
        value = aggregate.get("value") if isinstance(aggregate, dict) else None
        if result.get("action_status") != ActionStatus.COMPLETED or type(value) is not int:
            raise RuntimeError("state interface returned no Joseki run count")
        total += value
    return total


def _measure_joseki(state: PruneStore, tally: _Tally) -> None:
    flow_ids = [str(preview["flow_id"]) for preview in tally.advisories]
    try:
        tally.advisories.append({"running_joseki_runs": _joseki_count(state, flow_ids)})
    except Exception as exc:  # noqa: BLE001 -- this independent measurement cannot stop pruning
        tally.advisories.append({"running_joseki_runs": None, "reason": str(exc)})


def _report(tally: _Tally, month: str | None, confirm: bool, now: datetime, elapsed: float, cursor: Position | None) -> dict[str, object]:
    return {
        "confirmed": confirm,
        "month": month,
        "scanned_count": tally.scanned,
        "candidate_flows": tally.qualified,
        "pruned_flows": tally.pruned,
        **dict(zip(_COUNT_KEYS, tally.rows, strict=True)),
        "refused": tally.refused,
        "refused_count": tally.refused_count,
        "advisories": tally.advisories,
        "started_at": now.replace(tzinfo=UTC).isoformat(),
        "elapsed_seconds": round(elapsed, 3),
        "complete": cursor is None,
        "next_after": None if cursor is None else [cursor[0].isoformat(), cursor[1]],
    }


def run(
    state: PruneStore,
    read_receipt: ReceiptReader,
    read_digest: DigestReader,
    select_page: SelectPage,
    *,
    now: datetime,
    month: str | None = None,
    confirm: bool = False,
    budget_seconds: float = 20.0,
    after: Sequence[object] | None = None,
    clock: Callable[[], float] = time.monotonic,
    on_refusal: Callable[[str, str], None] | None = None,
) -> dict[str, object]:
    """Preview one page or apply bounded batches; resume with the returned cursor."""
    start = clock()
    cursor = _arguments(month, budget_seconds, after)
    tally = _Tally(on_refusal=on_refusal)

    def spent() -> bool:
        return clock() - start >= budget_seconds

    while True:
        page = select_page(after=cursor, stop=spent)
        tally.scanned += len(page.flows)
        if page.flows:
            with state.transactional() as tx:
                for flow in page.flows:
                    _process(tx, flow, read_receipt(flow.flow_id), read_digest, tally, month=month, confirm=confirm is True, now=now)
        cursor = page.next_after
        if cursor is None or confirm is not True or spent():
            break

    if confirm is not True:
        _measure_joseki(state, tally)
    return _report(tally, month, confirm is True, now, clock() - start, cursor)
