#!/usr/bin/env python3
"""Smoke for the bounded, resumable external_id backfill (no pytest, no database).

Drives ``SessionLedgerRepository.backfill_event_external_ids`` with
``max_seconds`` set against an in-memory fake state that filters, orders, counts
and updates for real, a fake key-value store and a fake monotonic clock.

* T1 bounded semantics: a session with no null ``external_id`` is skipped after
  one count and none of its events is read; nulls are stamped; a collision is
  skipped and counted; ``done`` and ``last_session_id`` are reported; every
  ``query_ordered`` limit is at most 100.
* T2 time bound: 100 s per session and ``max_seconds`` 240 stop a run after
  three whole sessions; the next run continues with the fourth.
* T3 resume through the checkpoint: totals add up across runs; a done
  checkpoint answers from one key read; a raising stamp or a failed count
  writes no checkpoint; ``max_seconds`` None never touches the key-value store.
* T4 filter shapes of the clean-session count and the stamp update.
* T5 parity of a stamped row with ``_row_external_id``.

Run:
    .venv/bin/python3 ananta/tests/llm/session_ledger/event_external_id_backfill_bounded_smoke.py
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from ananta.interfaces.state_management_interface import StateManagementInterface  # noqa: E402
from ananta.llm.session_ledger.base import LedgerRepositoryError  # noqa: E402
from ananta.llm.session_ledger.event_external_id_backfill import (  # noqa: E402
    _row_external_id,  # pyright: ignore[reportPrivateUsage]
)
from ananta.llm.session_ledger.repository import SessionLedgerRepository  # noqa: E402
from ananta.llm.session_ledger.schema import TABLE_EVENT, TABLE_SESSION  # noqa: E402
from ananta.llm.session_ledger.shared import derive_event_external_id  # noqa: E402
from ananta.services.key_value_operations.value_codec import decode_value, encode_value  # noqa: E402

_passed = 0
_failed: list[str] = []

_KV_NAMESPACE = "session_ledger"
_KV_KEY = "event_external_id_backfill_cursor_v1"
_EVENT_AT = "2024-01-02T03:04:05+00:00"
_TODAY_KEYS = {"sessions_scanned", "events_stamped", "collisions_skipped"}
_NULL_FILTER: dict[str, object] = {"op": "is_null"}


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _envelope(data: dict[str, Any]) -> dict[str, Any]:
    return {"action_status": "completed", "data": data, "actions": [], "error": None, "timestamp": ""}


def _event(session_id: str, sequence: int, *, vendor: str | None, external: str | None, text: str = "") -> dict[str, object]:
    return {
        "id": f"{session_id}-e{sequence}",
        "session_id": session_id,
        "sequence": sequence,
        "external_id": external,
        "vendor_event_id": vendor,
        "event_type": "message",
        "role": "assistant",
        "content_text": text,
        "content_blob_id": None,
        "event_at": _EVENT_AT,
        "is_deleted": 0,
    }


def _derived(session_id: str, text: str, ordinal: int) -> str:
    return derive_event_external_id(
        vendor_event_id=None,
        session_id=session_id,
        event_type="message",
        role="assistant",
        content_key=text,
        event_at=datetime.fromisoformat(_EVENT_AT),
        ordinal=ordinal,
    )


@dataclass
class _FakeLedgerState:
    """In-memory sessions + events with real filtering, a per-session null count and a KV store."""

    sessions: list[str]
    events: list[dict[str, object]]
    seconds_per_session: float = 0.0
    now: float = 0.0
    limits: list[int] = field(default_factory=list)
    session_page_filters: list[dict[str, object]] = field(default_factory=list)
    event_reads: dict[str, int] = field(default_factory=dict)
    count_filters: list[dict[str, object]] = field(default_factory=list)
    count_tables: list[str] = field(default_factory=list)
    update_filters: list[dict[str, object]] = field(default_factory=list)
    kv: dict[tuple[str, str], str] = field(default_factory=dict)
    kv_gets: int = 0
    kv_sets: int = 0
    raise_stamp_for: str | None = None
    fail_count_for: str | None = None
    key_values: _FakeLedgerState = field(init=False)

    def __post_init__(self) -> None:
        self.key_values = self

    def monotonic(self) -> float:
        return self.now

    def counts_for(self, session_id: str) -> int:
        return sum(1 for f in self.count_filters if f.get("session_id") == session_id)

    def query_ordered(self, namespace: str, data: dict[str, Any]) -> dict[str, Any]:
        del namespace
        limit = int(data["limit"])
        self.limits.append(limit)
        filters = cast(dict[str, Any], data["filters"])
        if data["table"] == TABLE_SESSION:
            self.session_page_filters.append(dict(filters))
            after = str(filters["id"]["value"])
            ids = sorted(s for s in self.sessions if s > after)[:limit]
            return _envelope({"records": [{"id": s, "created_at": "2024-01-01T00:00:00+00:00"} for s in ids]})
        session_id = str(filters["session_id"])
        self.event_reads[session_id] = self.event_reads.get(session_id, 0) + 1
        after_seq = int(filters["sequence"]["value"])
        rows = sorted(
            (e for e in self.events if e["session_id"] == session_id and cast(int, e["sequence"]) > after_seq),
            key=lambda e: cast(int, e["sequence"]),
        )[:limit]
        return _envelope({"records": [dict(r) for r in rows]})

    def count(self, namespace: str, data: dict[str, Any]) -> dict[str, Any]:
        del namespace
        filters = cast(dict[str, object], data["filters"])
        self.count_filters.append(dict(filters))
        self.count_tables.append(str(data["table"]))
        session_id = str(filters.get("session_id"))
        if session_id == self.fail_count_for:
            return {"action_status": "error", "data": None, "actions": [], "error": {"code": "state.count_failed"}, "timestamp": ""}
        self.now += self.seconds_per_session
        value = sum(1 for e in self.events if e["session_id"] == session_id and e["external_id"] is None and e["is_deleted"] == 0)
        return _envelope({"namespace": _KV_NAMESPACE, "result": {"value": value}})

    def update_state(self, namespace: str, query: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        del namespace
        filters = cast(dict[str, object], query["filters"])
        self.update_filters.append(dict(filters))
        row = next(e for e in self.events if e["id"] == filters["id"])
        if row["session_id"] == self.raise_stamp_for:
            raise RuntimeError("injected stamp failure")
        updated = 0
        if row["external_id"] is None:
            row["external_id"] = updates["external_id"]
            updated = 1
        return _envelope({"result": {"updated": updated}})

    def get_key_value(self, namespace: str, key: str, scope: str = "GLOBAL") -> dict[str, Any]:
        del scope
        self.kv_gets += 1
        stored = self.kv.get((namespace, key))
        value = decode_value(stored) if stored is not None else None
        return _envelope({"namespace": namespace, "key": key, "value": value, "found": stored is not None})

    def set_key_value(self, namespace: str, key: str, value: object, scope: str = "GLOBAL", ttl: int | None = None) -> dict[str, Any]:
        del scope, ttl
        self.kv_sets += 1
        self.kv[(namespace, key)] = encode_value(value)
        return _envelope({})

    def checkpoint(self) -> object:
        stored = self.kv.get((_KV_NAMESPACE, _KV_KEY))
        return decode_value(stored) if stored is not None else None


def _repo(fake: _FakeLedgerState) -> SessionLedgerRepository:
    return SessionLedgerRepository(
        state_service=cast(StateManagementInterface, fake),
        clock=lambda: datetime(2026, 12, 1, tzinfo=UTC),
    )


def _run(fake: _FakeLedgerState, max_seconds: float | None) -> dict[str, Any]:
    repo = _repo(fake)
    if max_seconds is None:
        return dict(repo.backfill_event_external_ids(fetch_blob_text=lambda _b: ""))
    return dict(
        repo.backfill_event_external_ids(
            fetch_blob_text=lambda _b: "",
            max_seconds=max_seconds,
            monotonic=fake.monotonic,
        )
    )


def _abc_fixture() -> _FakeLedgerState:
    """A: two vendor nulls; B: clean; C: a collision plus two same-key null-vendor rows."""
    events = [
        _event("A", 1, vendor="va1", external=None),
        _event("A", 2, vendor="va2", external=None),
        _event("A", 3, vendor="va0", external="va0"),
        _event("B", 1, vendor="vb1", external="vb1"),
        _event("B", 2, vendor="vb2", external="vb2"),
        _event("C", 1, vendor=None, external=None, text="hello"),
        _event("C", 2, vendor=None, external=None, text="world"),
        _event("C", 3, vendor=None, external=_derived("C", "hello", 0), text="hello"),
        _event("C", 4, vendor=None, external=None, text="world"),
    ]
    return _FakeLedgerState(sessions=["A", "B", "C"], events=events)


def _chain_fixture(n: int) -> _FakeLedgerState:
    sessions = [f"S{i}" for i in range(1, n + 1)]
    events = [_event(s, 1, vendor=f"v-{s}", external=None) for s in sessions]
    return _FakeLedgerState(sessions=sessions, events=events, seconds_per_session=100.0)


def _stamped(fake: _FakeLedgerState, session_id: str) -> bool:
    return all(e["external_id"] is not None for e in fake.events if e["session_id"] == session_id)


def _untouched(fake: _FakeLedgerState, session_id: str) -> bool:
    return all(e["external_id"] is None for e in fake.events if e["session_id"] == session_id)


def _guard(label: str, body: Callable[[], None]) -> None:
    print(label)
    try:
        body()
    except Exception as exc:  # noqa: BLE001 — a red run reports the failure and continues
        _check(False, f"{label} raised {type(exc).__name__}: {exc}")


def t1_bounded_semantics() -> None:
    fake = _abc_fixture()
    result = _run(fake, 1_000_000.0)
    _check(result["events_stamped"] == 4, f"stamps A's two and C's two non-colliding nulls (got {result['events_stamped']})")
    _check(result["collisions_skipped"] == 1, f"C's collision is skipped and counted (got {result['collisions_skipped']})")
    _check(result["sessions_clean_skipped"] == 1, f"B is the one clean session skipped (got {result['sessions_clean_skipped']})")
    _check(fake.event_reads.get("B", 0) == 0, f"no event of B is read (got {fake.event_reads.get('B', 0)})")
    _check(fake.counts_for("B") == 1, f"B costs exactly one count (got {fake.counts_for('B')})")
    _check(result["done"] is True and result["last_session_id"] == "C", f"done with last_session_id C (got {result['done']}, {result['last_session_id']})")
    _check(all(limit <= 100 for limit in fake.limits), f"every query_ordered limit is at most 100 (got {sorted(set(fake.limits))})")
    collided = next(e for e in fake.events if e["id"] == "C-e1")
    _check(collided["external_id"] is None, "the collided legacy row stays NULL")


def t2_time_bound() -> None:
    fake = _chain_fixture(5)
    first = _run(fake, 240.0)
    _check(first["sessions_scanned"] == 3 and first["done"] is False, f"run 1 stops after 3 sessions, not done (got {first['sessions_scanned']}, {first['done']})")
    _check(first["last_session_id"] == "S3", f"run 1 last_session_id S3 (got {first['last_session_id']})")
    _check(all(_stamped(fake, s) for s in ("S1", "S2", "S3")) and all(_untouched(fake, s) for s in ("S4", "S5")), "S1-S3 whole, S4-S5 untouched: no session split")
    counted_before = len(fake.count_filters)
    second = _run(fake, 240.0)
    _check(fake.count_filters[counted_before].get("session_id") == "S4", "run 2 continues with the fourth session")
    _check(second["done"] is True and second["last_session_id"] == "S5", f"run 2 finishes at S5 (got {second['done']}, {second['last_session_id']})")


def t3_resume() -> None:
    fake = _chain_fixture(5)
    first = _run(fake, 240.0)
    saved = fake.checkpoint()
    _check(
        saved == {"after_session_id": "S3", "events_stamped": 3, "collisions_skipped": 0, "runs": 1, "done": False},
        f"run 1 writes the checkpoint at S3 (got {saved})",
    )
    pages_before = len(fake.session_page_filters)
    second = _run(fake, 240.0)
    _check(fake.session_page_filters[pages_before] == {"id": {"op": "gt", "value": "S3"}}, "run 2 pages from after_session_id S3")
    _check(second["done"] is True, "the final run returns done")
    _check(
        second["total_events_stamped"] == first["events_stamped"] + second["events_stamped"] == 5 and second["runs"] == 2,
        f"totals equal the sum of runs (got {second['total_events_stamped']}, runs {second['runs']})",
    )
    _check(second["total_collisions_skipped"] == 0, "total collisions carried")
    reads, counts, gets, sets = len(fake.limits), len(fake.count_filters), fake.kv_gets, fake.kv_sets
    third = _run(fake, 240.0)
    _check(third["done"] is True and third["events_stamped"] == 0, "a further call returns done")
    _check(
        (len(fake.limits), len(fake.count_filters), fake.kv_gets, fake.kv_sets) == (reads, counts, gets + 1, sets),
        "a done checkpoint costs only the one key read",
    )

    raising = _chain_fixture(2)
    raising.raise_stamp_for = "S1"
    try:
        _run(raising, 1_000_000.0)
        _check(False, "a raising stamp propagates")
    except RuntimeError:
        _check(raising.checkpoint() is None, "a raising stamp writes no checkpoint")
    raising.raise_stamp_for = None
    repeat = _run(raising, 1_000_000.0)
    _check(repeat["done"] is True and _stamped(raising, "S1"), "the next run repeats the failed session")

    failing = _chain_fixture(4)
    _run(failing, 240.0)
    before = failing.checkpoint()
    failing.fail_count_for = "S4"
    try:
        _run(failing, 240.0)
        _check(False, "a failed count raises")
    except LedgerRepositoryError:
        _check(failing.checkpoint() == before, "a failed count raises and leaves the checkpoint unchanged")

    unbounded = _abc_fixture()
    plain = _run(unbounded, None)
    _check(unbounded.kv_gets == 0 and unbounded.kv_sets == 0, "max_seconds None never touches the key-value store")
    _check(set(plain) == _TODAY_KEYS, f"max_seconds None returns today's three keys (got {sorted(plain)})")
    _check(plain["events_stamped"] == 4 and plain["collisions_skipped"] == 1, "max_seconds None stamps as today")


def t4_filter_shapes() -> None:
    fake = _abc_fixture()
    _run(fake, 1_000_000.0)
    _check(
        fake.count_filters and all(set(f) == {"session_id", "external_id", "is_deleted"} and f["external_id"] == _NULL_FILTER and f["is_deleted"] == 0 for f in fake.count_filters),
        f"the clean-check count filters are session_id, external_id is_null, is_deleted 0 (got {fake.count_filters[:1]})",
    )
    _check(
        fake.update_filters and all(set(f) == {"id", "external_id"} and f["external_id"] == _NULL_FILTER for f in fake.update_filters),
        "the stamp update filter is unchanged: id plus external_id is_null",
    )
    _check(set(fake.count_tables) == {TABLE_EVENT}, f"the count targets the event table (got {set(fake.count_tables)})")


def t5_parity() -> None:
    fake = _abc_fixture()
    pristine = [dict(e) for e in fake.events if e["session_id"] == "C"]
    _run(fake, 1_000_000.0)
    ordinals: dict[Any, int] = {}
    expected = {str(r["id"]): _row_external_id("C", r, ordinals, lambda _b: "") for r in pristine if r["external_id"] is None}
    stamped = {str(e["id"]): e["external_id"] for e in fake.events if e["session_id"] == "C" and e["id"] != "C-e1"}
    _check(stamped.get("C-e2") == expected["C-e2"] == _derived("C", "world", 0), "null-vendor row stamped with ordinal 0 hash")
    _check(stamped.get("C-e4") == expected["C-e4"] == _derived("C", "world", 1), "same-key row stamped with source-order ordinal 1")
    vendor_row = next(e for e in fake.events if e["id"] == "A-e1")
    _check(vendor_row["external_id"] == "va1", "a vendor row takes vendor_event_id verbatim")


def main() -> int:
    _guard("T1 bounded semantics", t1_bounded_semantics)
    _guard("T2 time bound", t2_time_bound)
    _guard("T3 resume", t3_resume)
    _guard("T4 filter shapes", t4_filter_shapes)
    _guard("T5 parity", t5_parity)
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
