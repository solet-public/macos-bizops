#!/usr/bin/env python3
"""Smoke for the session summary state, its index and its backfill verb (no pytest, no database).

Drives ``SessionLedgerRepository.backfill_session_summary_states`` against an
in-memory fake state that filters, orders, counts and updates for real.

* T1 correctness: summarized, trivial, agent_messaging kind, summarized AND
  trivial (summarized wins), agent_messaging AND trivial (trivial wins),
  pending with seed text, source absent, non-canonical, soft-deleted, a
  summary row that is itself deleted, and one session already decided: after
  the verb each holds exactly its expected value, the undecided stay NULL,
  non-canonical and deleted rows are untouched. 150 more summarized sessions
  make the summary walk span several pages.
* T2 idempotence: a second run writes nothing and reports zero changes.
* T3 dry run: writes nothing, and its counts equal what the real run then
  changes (precedence-aware); the same holds for the undo mode, which moves
  every value the verb writes back to NULL.
* T4 the service passes the trivial sentinel of the summarize drain and the
  caller's flags straight through.
* T5 schema: the column's CHECK admits exactly summarized, trivial, excluded
  and errored besides NULL; the partial index is (last_event_at, id) where
  exactly ``canonical_external_session_id IS NULL AND summary_state IS NULL``.

Run:
    .venv/bin/python3 ananta/tests/llm/session_ledger/session_summary_state_backfill_smoke.py
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from ananta.interfaces.state_management_interface import StateManagementInterface  # noqa: E402
from ananta.llm.session_ledger.repository import SessionLedgerRepository  # noqa: E402
from ananta.llm.session_ledger.schema import (  # noqa: E402
    TABLE_SESSION,
    TABLE_SOURCE,
    TABLE_SUMMARY,
    get_session_ledger_schema,
)
from ananta.services.session_ledger_service.service import SessionLedgerService  # noqa: E402
from ananta.services.session_ledger_service.summarize import (  # noqa: E402
    _AUTO_SUMMARIZE_TRIVIAL_SENTINEL,  # pyright: ignore[reportPrivateUsage]
)

_passed = 0
_failed: list[str] = []

_SENTINEL = _AUTO_SUMMARIZE_TRIVIAL_SENTINEL
_BULK = 150
_DECIDE_KEYS = ("summarized", "trivial", "excluded")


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


def _match_op(column: str, actual: object, op: object) -> bool:
    if op == "is_null":
        return actual is None
    if op == "is_not_null":
        return actual is not None
    raise AssertionError(f"unexpected filter op {op!r} on {column!r}")


def _match_column(column: str, actual: object, expected: object) -> bool:
    if isinstance(expected, dict):
        return _match_op(column, actual, cast(dict[str, object], expected)["op"])
    if isinstance(expected, list):
        return actual in cast(list[object], expected)
    return actual == expected


def _matches(row: dict[str, object], filters: dict[str, object]) -> bool:
    """The ledger filter grammar: scalar equality, list membership, is_null / is_not_null."""
    return all(_match_column(column, row.get(column), expected) for column, expected in filters.items())


@dataclass
class _FakeLedgerState:
    """In-memory session, source and summary tables with real filtering."""

    sessions: list[dict[str, object]]
    sources: list[dict[str, object]]
    summaries: list[dict[str, object]]
    updates: int = 0
    walk_limits: list[int] = field(default_factory=list)

    def _table(self, table: str) -> list[dict[str, object]]:
        return {TABLE_SESSION: self.sessions, TABLE_SOURCE: self.sources, TABLE_SUMMARY: self.summaries}[table]

    def query_ordered(self, namespace: str, data: dict[str, Any]) -> dict[str, Any]:
        del namespace
        limit = int(data["limit"])
        self.walk_limits.append(limit)
        rows = [r for r in self._table(str(data["table"])) if _matches(r, cast(dict[str, object], data["filters"]))]
        if not data.get("include_deleted", False):
            rows = [r for r in rows if r.get("is_deleted") == 0]
        rows.sort(key=lambda r: (str(r["created_at"]), str(r["id"])))
        after = data.get("after")
        if after is not None:
            cursor = (str(after[0]), str(after[1]))
            rows = [r for r in rows if (str(r["created_at"]), str(r["id"])) > cursor]
        return _envelope({"records": [dict(r) for r in rows[:limit]]})

    def query_state(self, namespace: str, query: dict[str, Any]) -> dict[str, Any]:
        del namespace
        rows = [dict(r) for r in self._table(str(query["table"])) if _matches(r, cast(dict[str, object], query["filters"]))]
        return _envelope({"records": rows})

    def count(self, namespace: str, data: dict[str, Any]) -> dict[str, Any]:
        del namespace
        rows = [r for r in self._table(str(data["table"])) if _matches(r, cast(dict[str, object], data["filters"]))]
        return _envelope({"result": {"value": len(rows)}})

    def update_state(self, namespace: str, query: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        del namespace
        self.updates += 1
        matched = [r for r in self._table(str(query["table"])) if _matches(r, cast(dict[str, object], query["filters"]))]
        for row in matched:
            row.update(updates)
        return _envelope({"result": {"updated": len(matched)}})

    def states(self) -> dict[str, object]:
        return {str(r["id"]): r.get("summary_state") for r in self.sessions}


def _session(
    session_id: str,
    *,
    source: str = "src-cc",
    text: str | None = None,
    canonical: str | None = None,
    deleted: int = 0,
    state: str | None = None,
) -> dict[str, object]:
    return {
        "id": session_id,
        "source_id": source,
        "summary_text": text,
        "canonical_external_session_id": canonical,
        "is_deleted": deleted,
        "summary_state": state,
        "last_event_at": "2026-11-30T00:00:00+00:00",
        "created_at": "2026-11-30T00:00:00+00:00",
    }


def _summary(session_id: str, chunk: int = 0, *, deleted: int = 0) -> dict[str, object]:
    return {
        "id": f"sum-{session_id}-{chunk}",
        "session_id": session_id,
        "chunk_index": chunk,
        "is_deleted": deleted,
        "created_at": f"2026-11-30T00:00:{chunk:02d}+00:00",
    }


# Expected value per fixture session after one decide run.
_EXPECTED: dict[str, str | None] = {
    "s-sum": "summarized",
    "s-triv": "trivial",
    "s-am": "excluded",
    "s-sum-triv": "summarized",
    "s-am-triv": "trivial",
    "s-am-sum": "summarized",
    "s-am-deleted-source": "excluded",
    "s-pend": None,
    "s-pend-deleted-summary": None,
    "s-nosrc": None,
    "s-noncanon": None,
    "s-deleted": None,
    "s-decided": "trivial",
}


def _fixture() -> _FakeLedgerState:
    sessions = [
        _session("s-sum", text="a real summary"),
        _session("s-triv", text=_SENTINEL),
        _session("s-am", source="src-am"),
        _session("s-sum-triv", text=_SENTINEL),
        _session("s-am-triv", source="src-am", text=_SENTINEL),
        _session("s-am-sum", source="src-am"),
        _session("s-am-deleted-source", source="src-am-retired"),
        _session("s-pend", text="seeded custom title"),
        _session("s-pend-deleted-summary"),
        _session("s-nosrc", source="src-missing"),
        _session("s-noncanon", text=_SENTINEL, canonical="ext-canonical"),
        _session("s-deleted", source="src-am", text=_SENTINEL, deleted=1),
        _session("s-decided", state="trivial"),
    ]
    sessions.extend(_session(f"s-bulk-{i:03d}") for i in range(_BULK))
    sources: list[dict[str, object]] = [
        {"id": "src-cc", "source_kind": "claude_code_local", "is_deleted": 0},
        {"id": "src-am", "source_kind": "agent_messaging", "is_deleted": 0},
        {"id": "src-am-retired", "source_kind": "agent_messaging", "is_deleted": 1},
    ]
    summaries = [
        _summary("s-sum", 0),
        _summary("s-sum", 1),
        _summary("s-sum-triv"),
        _summary("s-am-sum"),
        _summary("s-pend-deleted-summary", deleted=1),
        _summary("s-noncanon"),
        _summary("s-deleted"),
        _summary("s-decided"),
    ]
    summaries.extend(_summary(f"s-bulk-{i:03d}") for i in range(_BULK))
    return _FakeLedgerState(sessions=sessions, sources=sources, summaries=summaries)


def _repo(fake: _FakeLedgerState) -> SessionLedgerRepository:
    return SessionLedgerRepository(
        state_service=cast(StateManagementInterface, fake),
        clock=lambda: datetime(2026, 12, 1, tzinfo=UTC),
    )


def _run(fake: _FakeLedgerState, *, dry_run: bool, undo: bool = False) -> dict[str, object]:
    return dict(_repo(fake).backfill_session_summary_states(trivial_sentinel=_SENTINEL, dry_run=dry_run, undo=undo))


def _counts(result: dict[str, object]) -> dict[str, object]:
    return {key: result.get(key) for key in _DECIDE_KEYS}


def test_t1_backfill_correctness() -> None:
    print("T1 backfill correctness")
    fake = _fixture()
    result = _run(fake, dry_run=False)
    states = fake.states()
    for session_id, expected in _EXPECTED.items():
        _check(states[session_id] == expected, f"{session_id} ends {expected!r} (got {states[session_id]!r})")
    _check(
        all(states[f"s-bulk-{i:03d}"] == "summarized" for i in range(_BULK)),
        f"all {_BULK} paged summarized sessions end 'summarized'",
    )
    _check(
        _counts(result) == {"summarized": 3 + _BULK, "trivial": 2, "excluded": 2},
        f"apply reports summarized={3 + _BULK} trivial=2 excluded=2 (got {_counts(result)})",
    )
    _check(result.get("dry_run") is False and result.get("undo") is False, "apply echoes dry_run=False undo=False")
    _check(all(limit <= 100 for limit in fake.walk_limits), "every ordered read asks for at most 100 rows")


def test_t2_idempotence() -> None:
    print("T2 idempotence")
    fake = _fixture()
    _run(fake, dry_run=False)
    before = fake.states()
    second = _run(fake, dry_run=False)
    _check(_counts(second) == dict.fromkeys(_DECIDE_KEYS, 0), f"second run reports zero changes (got {_counts(second)})")
    _check(fake.states() == before, "second run changes no session's state")


def test_t3_dry_run_matches_apply() -> None:
    print("T3 dry run")
    fake = _fixture()
    before = fake.states()
    dry = _run(fake, dry_run=True)
    _check(fake.updates == 0, f"dry run issues no update (got {fake.updates})")
    _check(fake.states() == before, "dry run changes no session's state")
    _check(dry.get("dry_run") is True and dry.get("undo") is False, "dry run echoes dry_run=True undo=False")
    applied = _run(fake, dry_run=False)
    _check(_counts(dry) == _counts(applied), f"dry-run counts equal applied counts ({_counts(dry)} vs {_counts(applied)})")
    default = dict(_repo(_fixture()).backfill_session_summary_states(trivial_sentinel=_SENTINEL))
    _check(default.get("dry_run") is True, "dry run is the default")

    print("T3 undo")
    decided = fake.states()
    updates_before = fake.updates
    undo_dry = _run(fake, dry_run=True, undo=True)
    _check(fake.updates == updates_before and fake.states() == decided, "undo dry run writes nothing")
    undo = _run(fake, dry_run=False, undo=True)
    expected_undo = {key: sum(1 for value in decided.values() if value == key) for key in _DECIDE_KEYS}
    _check(_counts(undo) == expected_undo, f"undo resets every value the verb writes ({_counts(undo)} vs {expected_undo})")
    _check(_counts(undo_dry) == _counts(undo), f"undo dry-run counts equal undo counts ({_counts(undo_dry)} vs {_counts(undo)})")
    _check(undo.get("undo") is True and undo.get("dry_run") is False, "undo echoes undo=True dry_run=False")
    _check(all(value is None for value in fake.states().values()), "after undo no session holds a state")


def test_t4_service_passes_the_drain_sentinel() -> None:
    print("T4 service wiring")
    calls: list[dict[str, object]] = []

    def _backfill(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {"dry_run": kwargs["dry_run"], "undo": kwargs["undo"]}

    holder = SimpleNamespace(_repository=SimpleNamespace(backfill_session_summary_states=_backfill))
    result = SessionLedgerService.backfill_session_summary_states(cast(SessionLedgerService, holder), dry_run=False, undo=True)
    _check(
        calls == [{"trivial_sentinel": _SENTINEL, "dry_run": False, "undo": True}],
        f"service passes the drain's sentinel and the flags (got {calls})",
    )
    _check(result == {"dry_run": False, "undo": True}, "service returns the repository result")
    SessionLedgerService.backfill_session_summary_states(cast(SessionLedgerService, holder))
    _check(calls[-1] == {"trivial_sentinel": _SENTINEL, "dry_run": True, "undo": False}, "service defaults to a dry run")


def test_t5_schema() -> None:
    print("T5 schema")
    table = get_session_ledger_schema().tables[TABLE_SESSION]
    column = table.columns.get("summary_state")
    _check(column is not None, "session table declares summary_state")
    if column is not None:
        _check(not column.not_null and column.default is None, "summary_state is nullable with no default")
        _check(
            column.check == "summary_state IS NULL OR summary_state IN ('summarized', 'trivial', 'excluded', 'errored')",
            f"CHECK admits exactly NULL, summarized, trivial, excluded, errored (got {column.check!r})",
        )
    index = next((idx for idx in table.indexes if idx.name == "idx_session_summary_pending"), None)
    _check(index is not None, "idx_session_summary_pending is declared")
    if index is not None:
        _check(list(index.columns) == ["last_event_at", "id"], f"index columns are (last_event_at, id) (got {index.columns!r})")
        _check(
            index.where == "canonical_external_session_id IS NULL AND summary_state IS NULL",
            f"index predicate is the two literal IS NULL tests (got {index.where!r})",
        )
        _check(not index.unique, "index is not unique")


def main() -> int:
    print("=== session_ledger session_summary_state_backfill_smoke ===")
    for test in (
        test_t1_backfill_correctness,
        test_t2_idempotence,
        test_t3_dry_run_matches_apply,
        test_t4_service_passes_the_drain_sentinel,
        test_t5_schema,
    ):
        try:
            test()
        except Exception as exc:  # noqa: BLE001 — a smoke reports every test, red or green
            _failed.append(f"{test.__name__} raised {type(exc).__name__}: {exc}")
            print(f"  FAIL  {test.__name__} raised {type(exc).__name__}: {exc}")
    print(f"\n{_passed} passed, {len(_failed)} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
