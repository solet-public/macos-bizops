#!/usr/bin/env python3
"""Smoke: every summary writer sets the summary state, and the drain reads only pending sessions.

No pytest, no database, no model. The real ``SessionLedgerRepository`` runs over
an in-memory ledger that filters, orders, pages, updates and deletes for real;
the drain runs on the real service code with fixed timelines and inference.

* T1 feed: with every session decided the pending read returns an empty page and
  the drain ends without reading summary or source rows; a pending session whose
  source row is absent is dropped and stays pending.
* T2 equivalence: over summarized, trivial, agent_messaging, absent-source,
  seeded, non-canonical, soft-deleted, newer-than-cutoff and pending sessions the
  pending read returns the ids, in order, that ``select_quiescent_sessions``
  returns for the same data, also when it has to page; afterwards the excluded
  and healed rows carry their states.
* T3 writers: W1 to W4 each set the state in the same write as their fact; W2
  without the keyword writes no state; W3 then W1 ends summarized, W3 alone ends
  pending, a W3 crash between its writes is healed by the next read with a
  WARNING; a seeded oversize session with an empty timeline ends trivial; after
  every case no session has a live summary row with no state, and none is
  summarized without one.
* T5 parking: 45 pending sessions of which 40 raise: one drain parks the 40 as
  errored and summarizes the 5, logs no STALLED line and reports parked=40; a
  park never overwrites a decided session.
* T6 retry: the errored reset runs when its key is absent or 24 hours old, then
  writes the key; inside 24 hours it changes nothing; a failed reset leaves the
  key unset and the drain still runs.
* T7 visibility: one WARNING per drain names the parked count and the first
  three ids with their exception class names.

Run:

    .venv/bin/python3 ananta/tests/llm/session_ledger/summary_state_smoke.py
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from ananta.interfaces.state_management_interface import StateManagementInterface  # noqa: E402
from ananta.llm.session_ledger.read_support import select_quiescent_sessions  # noqa: E402
from ananta.llm.session_ledger.repository import SessionLedgerRepository  # noqa: E402
from ananta.llm.session_ledger.schema import (  # noqa: E402
    TABLE_SESSION,
    TABLE_SOURCE,
    TABLE_SUMMARY,
    SessionSummaryState,
)
from ananta.services.session_ledger_service.service import SessionLedgerService  # noqa: E402
from ananta.services.session_ledger_service.summarize import (  # noqa: E402
    _AUTO_SUMMARIZE_TRIVIAL_SENTINEL,
)

_passed = 0
_failed: list[str] = []

_SENTINEL = _AUTO_SUMMARIZE_TRIVIAL_SENTINEL
_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
_CUTOFF = _NOW - timedelta(minutes=10)
_RESET_KEY = ("session_ledger", "ledger_summarize_errored_reset_at")
_LOGGERS = ("ananta.services.session_ledger_service.summarize", "ananta.llm.session_ledger.read")
_SOURCES: list[dict[str, object]] = [
    {"id": "src-cc", "source_kind": "claude_code", "is_deleted": 0},
    {"id": "src-codex", "source_kind": "codex", "is_deleted": 0},
    {"id": "src-msg", "source_kind": "agent_messaging", "is_deleted": 0},
]


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


# ─── In-memory ledger ──────────────────────────────────────────────────────


def _envelope(data: dict[str, object]) -> dict[str, object]:
    return {"action_status": "completed", "data": data, "actions": [], "error": None, "timestamp": ""}


def _match_op(actual: object, spec: dict[str, object]) -> bool:
    """The operator filters the ledger reads use: is_null, is_not_null and lte."""
    op = spec["op"]
    if op == "is_null":
        return actual is None
    if op == "is_not_null":
        return actual is not None
    if op == "lte":
        return actual is not None and datetime.fromisoformat(str(actual)) <= cast(datetime, spec["value"])
    raise AssertionError(f"unexpected filter op {op!r}")


def _match_column(actual: object, expected: object) -> bool:
    if isinstance(expected, dict):
        return _match_op(actual, cast(dict[str, object], expected))
    if isinstance(expected, list):
        return actual in cast(list[object], expected)
    return actual == expected


def _matches(row: dict[str, object], filters: dict[str, object]) -> bool:
    """The ledger filter grammar: equality, list membership and the operator filters."""
    return all(_match_column(row.get(column), expected) for column, expected in filters.items())


def _sort_key(row: dict[str, object], columns: list[str]) -> tuple[str, ...]:
    return tuple(str(row[column]) for column in columns)


def _after_cursor(rows: list[dict[str, object]], columns: list[str], cursor: tuple[str, ...], descending: bool) -> list[dict[str, object]]:
    """The keyset continuation: the rows strictly past ``cursor`` in the read's direction."""
    if descending:
        return [r for r in rows if _sort_key(r, columns) < cursor]
    return [r for r in rows if _sort_key(r, columns) > cursor]


@dataclass
class _Write:
    """One recorded ``update_state``: its table, filters, values and whether it ran in a transaction."""

    table: str
    filters: dict[str, object]
    updates: dict[str, object]
    in_transaction: bool


@dataclass
class _Ledger:
    """Session, source and summary tables plus the key-value store, with real filtering.

    ``reads`` lists the table of every read; ``writes`` every update. A test can
    make an update fail (``refuse_update``) or the chunk delete crash
    (``refuse_delete``).
    """

    sessions: list[dict[str, object]]
    summaries: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    sources: list[dict[str, object]] = field(default_factory=lambda: [dict(s) for s in _SOURCES])
    kv: dict[tuple[str, str], object] = field(default_factory=dict[tuple[str, str], object])
    reads: list[str] = field(default_factory=list[str])
    writes: list[_Write] = field(default_factory=list[_Write])
    refuse_update: Callable[[dict[str, object]], bool] | None = None
    refuse_delete: bool = False

    def __post_init__(self) -> None:
        self.fields = self
        self.key_values = self

    def _table(self, table: str) -> list[dict[str, object]]:
        return {TABLE_SESSION: self.sessions, TABLE_SOURCE: self.sources, TABLE_SUMMARY: self.summaries}[table]

    def select(self, table: str, filters: dict[str, object]) -> list[dict[str, object]]:
        self.reads.append(table)
        return [dict(r) for r in self._table(table) if _matches(r, filters)]

    def apply_update(self, table: str, filters: dict[str, object], updates: dict[str, object], *, in_transaction: bool) -> int:
        if self.refuse_update is not None and self.refuse_update(updates):
            raise RuntimeError("simulated update failure")
        self.writes.append(_Write(table, dict(filters), dict(updates), in_transaction))
        matched = [r for r in self._table(table) if _matches(r, filters)]
        for row in matched:
            row.update(updates)
        return len(matched)

    def query_state(self, namespace: str, query: dict[str, Any]) -> dict[str, object]:
        del namespace
        return _envelope({"records": self.select(str(query["table"]), cast(dict[str, object], query["filters"]))})

    def query_ordered(self, namespace: str, data: dict[str, Any]) -> dict[str, object]:
        """Live rows only, ordered by the composite key, continued past ``after``, limited."""
        del namespace
        rows = [r for r in self.select(str(data["table"]), cast(dict[str, object], data["filters"])) if r.get("is_deleted") == 0]
        order = cast(list[list[str]], data["order_by"])
        columns = [pair[0] for pair in order]
        descending = order[0][1] == "desc"
        rows.sort(key=lambda r: _sort_key(r, columns), reverse=descending)
        after = data.get("after")
        if after is not None:
            rows = _after_cursor(rows, columns, tuple(str(v) for v in cast(list[object], after)), descending)
        return _envelope({"records": rows[: int(data["limit"])]})

    def update_state(self, namespace: str, query: dict[str, Any], updates: dict[str, Any]) -> dict[str, object]:
        del namespace
        table, filters = str(query["table"]), cast(dict[str, object], query["filters"])
        return _envelope({"result": {"updated": self.apply_update(table, filters, updates, in_transaction=False)}})

    def delete_records(self, namespace: str, query: dict[str, Any]) -> dict[str, object]:
        """A hard delete of the matching rows, or a simulated crash before it."""
        del namespace
        if self.refuse_delete:
            raise RuntimeError("simulated crash before the chunk delete")
        table = self._table(str(query["table"]))
        doomed = [r for r in table if _matches(r, cast(dict[str, object], query["filters"]))]
        for row in doomed:
            table.remove(row)
        return _envelope({"result": {"deleted": len(doomed)}})

    def prepare_record(self, namespace: str, table: str, record: dict[str, object]) -> dict[str, object]:
        del namespace, table
        return dict(record)

    @contextmanager
    def transactional(self) -> Generator[_Transaction]:
        yield _Transaction(self)

    def get_key_value(self, namespace: str, key: str, scope: str = "GLOBAL") -> dict[str, object]:
        del scope
        return _envelope({"key": key, "value": self.kv.get((namespace, key)), "found": (namespace, key) in self.kv})

    def set_key_value(self, namespace: str, key: str, value: object, scope: str = "GLOBAL", ttl: int | None = None) -> dict[str, object]:
        del scope, ttl
        self.kv[(namespace, key)] = value
        return _envelope({"key": key})

    def state(self, session_id: str) -> object:
        return next(r for r in self.sessions if r["id"] == session_id).get("summary_state")

    def states(self, session_ids: list[str]) -> dict[str, object]:
        return {sid: self.state(sid) for sid in session_ids}

    def state_writes(self, value: object) -> list[_Write]:
        """The session updates that set ``summary_state`` to ``value``."""
        return [w for w in self.writes if w.table == TABLE_SESSION and w.updates.get("summary_state", "absent") == value]

    def errored(self) -> list[str]:
        return [str(r["id"]) for r in self.sessions if r.get("summary_state") == "errored"]


class _Transaction:
    """The typed transaction surface ``persist_summary`` uses, applied at once."""

    def __init__(self, ledger: _Ledger) -> None:
        self._ledger = ledger

    def write_state(self, namespace: str, data: dict[str, Any]) -> str:
        del namespace
        if data["table"] != TABLE_SUMMARY:
            raise AssertionError(f"unexpected transactional insert into {data['table']!r}")
        record = {"is_deleted": 0, **cast(dict[str, object], data["record"])}
        self._ledger.summaries.append(record)
        return str(record["id"])

    def query_state(self, namespace: str, query: dict[str, Any]) -> list[dict[str, object]]:
        del namespace
        return self._ledger.select(str(query["table"]), cast(dict[str, object], query["filters"]))

    def update_state(self, namespace: str, query: dict[str, Any], updates: dict[str, Any]) -> int:
        del namespace
        table, filters = str(query["table"]), cast(dict[str, object], query["filters"])
        return self._ledger.apply_update(table, filters, updates, in_transaction=True)


def _session(
    session_id: str,
    *,
    hours: int,
    source: str = "src-cc",
    text: str | None = None,
    state: str | None = None,
    canonical: str | None = None,
    deleted: int = 0,
) -> dict[str, object]:
    """A session row whose last event is ``hours`` before the fixed clock."""
    return {
        "id": session_id,
        "source_id": source,
        "summary_text": text,
        "summary_state": state,
        "canonical_external_session_id": canonical,
        "is_deleted": deleted,
        "last_event_at": (_NOW - timedelta(hours=hours)).replace(tzinfo=None).isoformat(),
    }


def _summary(session_id: str, chunk: int = 0, *, deleted: int = 0) -> dict[str, object]:
    return {"id": f"sum-{session_id}-{chunk}", "session_id": session_id, "chunk_index": chunk, "is_deleted": deleted}


def _repo(ledger: _Ledger, clock: Callable[[], datetime] = lambda: _NOW) -> SessionLedgerRepository:
    return SessionLedgerRepository(state_service=cast(StateManagementInterface, ledger), clock=clock)


def _violations(ledger: _Ledger) -> list[str]:
    """Sessions breaking the invariant: a live summary row with no state, or summarized without one."""
    live = {str(s["session_id"]) for s in ledger.summaries if s.get("is_deleted") == 0}
    stale = [str(r["id"]) for r in ledger.sessions if str(r["id"]) in live and r.get("summary_state") is None]
    return stale + [str(r["id"]) for r in ledger.sessions if r.get("summary_state") == "summarized" and str(r["id"]) not in live]


# ─── Drain fakes ───────────────────────────────────────────────────────────


def _conversation(session_id: str) -> list[dict[str, object]]:
    """Four events with assistant turns: clears the trivial floor and goes to inference."""
    return [
        {"event_type": "message", "role": "user", "content_text": f"ask {session_id}"},
        {"event_type": "message", "role": "assistant", "content_text": f"reply {session_id}"},
        {"event_type": "message", "role": "user", "content_text": f"more {session_id}"},
        {"event_type": "message", "role": "assistant", "content_text": f"done {session_id}"},
    ]


class _DrainView:
    """The real repository for every state read and write; fixed timelines, and raising sessions."""

    def __init__(
        self,
        repo: SessionLedgerRepository,
        *,
        raises: dict[str, type[Exception]] | None = None,
        timelines: dict[str, list[dict[str, object]]] | None = None,
    ) -> None:
        self._repo = repo
        self._raises = dict(raises or {})
        self._timelines = dict(timelines or {})

    def __getattr__(self, name: str) -> Any:
        return getattr(self._repo, name)

    def find_latest_away_summary_for_session(self, session_id: str) -> str | None:
        """The first read of a summary attempt: a raising session fails here."""
        error = self._raises.get(session_id)
        if error is not None:
            raise error(f"simulated failure for {session_id}")
        return None

    def get_session_timeline(self, *, session_id: str, after_sequence: int, limit: int) -> list[dict[str, object]]:
        del after_sequence, limit
        return [dict(e) for e in self._timelines.get(session_id, _conversation(session_id))]


class _Writer:
    """Summary writer fake: every push goes through the real ``persist_summary`` (W1)."""

    def __init__(self, repo: SessionLedgerRepository, *, fits: bool = True) -> None:
        self._repo = repo
        self._fits = fits

    def fits_embedding(self, text: str) -> bool:
        del text
        return self._fits

    def push_summary_chunk(self, *, session_id: str, chunk_index: int, summary_text: str, generated_by_client_id: str) -> dict[str, object]:
        vector_id = f"ev-{session_id}-{chunk_index}"
        summary_id = self._repo.persist_summary(
            session_id=session_id,
            chunk_index=chunk_index,
            summary_text=summary_text,
            embedding_vector_id=vector_id,
            generated_by_client_id=generated_by_client_id,
            generated_at=_NOW,
        )
        return {"summary_id": summary_id, "embedding_vector_id": vector_id}


class _Inference:
    def generate_completion(self, request: Any) -> dict[str, object]:
        messages = list(getattr(request, "messages", []) or [])
        last = str(messages[-1]["content"]) if messages else ""
        return {"action_status": "completed", "data": {"result": {"completion": f"Summary: {last[-30:]}"}}}


def _drain(repo: SessionLedgerRepository, *, raises: dict[str, type[Exception]] | None = None, timelines: dict[str, list[dict[str, object]]] | None = None, fits: bool = True) -> dict[str, int]:
    """One drain of the real service code over the real repository."""
    instance = SessionLedgerService.__new__(SessionLedgerService)
    fields: Any = instance
    fields._repository = _DrainView(repo, raises=raises, timelines=timelines)
    fields._summary_writer = _Writer(repo, fits=fits)
    fields._inference_service = _Inference()
    fields._summary_executor = None
    return instance._drain_all_quiescent(quiescence_minutes=10, batch_size=10)


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def at(self, level: int) -> list[str]:
        return [r.getMessage() for r in self.records if r.levelno == level]

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextmanager
def _captured() -> Generator[_Lines]:
    """Capture the drain's and the pending read's log lines; nothing reaches the console."""
    handler = _Lines()
    saved: list[tuple[logging.Logger, int, bool]] = []
    for name in _LOGGERS:
        log = logging.getLogger(name)
        saved.append((log, log.level, log.propagate))
        log.setLevel(logging.INFO)
        log.propagate = False
        log.addHandler(handler)
    try:
        yield handler
    finally:
        for log, level, propagate in saved:
            log.removeHandler(handler)
            log.setLevel(level)
            log.propagate = propagate


# ─── T1 feed ───────────────────────────────────────────────────────────────


def t1_feed_reads_only_pending() -> None:
    """Nothing pending: the drain and the pending read touch no summary or source rows."""
    print("T1 nothing pending: an empty page, and no summary or source rows read")
    ledger = _Ledger(
        sessions=[
            _session("d-sum", hours=2, state="summarized", text="a summary"),
            _session("d-triv", hours=3, state="trivial", text=_SENTINEL),
            _session("d-excl", hours=4, source="src-msg", state="excluded"),
        ],
        summaries=[_summary("d-sum")],
    )
    repo = _repo(ledger)
    result = _drain(repo)
    _check(result["sessions_examined"] == 0, f"T1 the drain examines nothing (got {result})")
    _check(not {TABLE_SUMMARY, TABLE_SOURCE} & set(ledger.reads), f"T1 the drain reads no summary or source rows (tables read: {sorted(set(ledger.reads))})")
    _check(repo.list_pending_summary_sessions(cutoff=_CUTOFF, limit=10) == [], "T1 the pending read returns an empty page")
    _check(not {TABLE_SUMMARY, TABLE_SOURCE} & set(ledger.reads), f"T1 the empty page read no summary or source rows (tables read: {sorted(set(ledger.reads))})")
    ledger.sessions.append(_session("p-nosrc", hours=1, source="src-gone"))
    _check(repo.list_pending_summary_sessions(cutoff=_CUTOFF, limit=10) == [], "T1 a pending session whose source row is absent is dropped")
    _check(ledger.state("p-nosrc") is None, f"T1 the dropped session stays pending (got {ledger.state('p-nosrc')!r})")


# ─── T2 equivalence ────────────────────────────────────────────────────────


def _t2_ledger() -> _Ledger:
    """One session of every class the old rule tells apart, newest first."""
    return _Ledger(
        sessions=[
            _session("fresh", hours=0),
            _session("am", hours=1, source="src-msg"),
            _session("heal", hours=2),
            _session("nosrc", hours=3, source="src-gone"),
            _session("p1", hours=4),
            _session("p2", hours=5),
            _session("titled", hours=6, source="src-codex", text="Operator title"),
            _session("sum", hours=7, state="summarized", text="a summary"),
            _session("triv", hours=8, state="trivial", text=_SENTINEL),
            _session("sibling", hours=9, canonical="ext-x"),
            _session("deleted", hours=10, deleted=1),
            _session("p3", hours=11),
            _session("dead-summary", hours=12),
        ],
        summaries=[_summary("sum"), _summary("heal"), _summary("dead-summary", deleted=1)],
    )


def _reference_ids(ledger: _Ledger) -> list[str]:
    """What the old fold selects for the same data: the rule the pending read replaces."""
    cutoff = _CUTOFF.replace(tzinfo=None)
    live = [r for r in ledger.sessions if r["is_deleted"] == 0 and r["canonical_external_session_id"] is None]
    candidates = [dict(r) for r in live if datetime.fromisoformat(str(r["last_event_at"])) <= cutoff]
    survivors = select_quiescent_sessions(
        candidates,
        summarized_session_ids={str(s["session_id"]) for s in ledger.summaries if s["is_deleted"] == 0},
        source_kind_by_id={str(s["id"]): s.get("source_kind") for s in ledger.sources},
        trivial_sentinel=_SENTINEL,
        limit=len(candidates),
    )
    return [str(r["id"]) for r in survivors]


def _ids(rows: list[dict[str, object]]) -> list[str]:
    return [str(r["id"]) for r in rows]


def t2_equivalence() -> None:
    """The pending read returns what the old rule selected, narrow, in order, also when it pages."""
    print("T2 the pending read selects what the old rule selected, in order")
    reference = _reference_ids(_t2_ledger())
    _check(reference == ["p1", "p2", "titled", "p3", "dead-summary"], f"T2 the old rule's selection (got {reference})")
    ledger = _t2_ledger()
    with _captured() as lines:
        rows = _repo(ledger).list_pending_summary_sessions(cutoff=_CUTOFF, limit=50)
    _check(_ids(rows) == reference, f"T2 same ids in the same order (got {_ids(rows)})")
    _check(all(set(r) == {"id", "summary_text", "source_kind"} for r in rows), f"T2 rows are id, summary_text, source_kind (got {[sorted(r) for r in rows[:1]]})")
    titled = next((r for r in rows if r["id"] == "titled"), {})
    _check((titled.get("summary_text"), titled.get("source_kind")) == ("Operator title", "codex"), f"T2 the seeded row carries its text and kind (got {titled})")
    _t2_states_after_one_pass(ledger, lines)
    paged = _repo(_t2_ledger()).list_pending_summary_sessions(cutoff=_CUTOFF, limit=2)
    _check(_ids(paged) == reference[:2], f"T2 a small limit pages past decided rows to the same first ids (got {_ids(paged)})")


def _t2_states_after_one_pass(ledger: _Ledger, lines: _Lines) -> None:
    """After one read the excluded and healed rows carry their states; nothing else moved."""
    expected = {"am": "excluded", "heal": "summarized", "nosrc": None, "p1": None, "sum": "summarized", "triv": "trivial", "sibling": None, "deleted": None, "fresh": None}
    after = ledger.states(list(expected))
    _check(after == expected, f"T2 after one pass the excluded and healed rows carry their states (got {after})")
    heal_lines = [m for m in lines.at(logging.WARNING) if "healed 1 " in m and "heal" in m]
    _check(len(heal_lines) == 1, f"T2 the heal count is logged at WARNING (got {lines.at(logging.WARNING)})")


# ─── T3 writers ────────────────────────────────────────────────────────────


def _t3_ledger() -> _Ledger:
    """One session per writer case; the summarized ones carry a live chunk0."""
    return _Ledger(
        sessions=[
            _session("w1", hours=1),
            _session("w2-seed", hours=2, text="Operator seed"),
            _session("w2-decided", hours=3, state="summarized", text="a summary"),
            _session("w2-old-seed", hours=4, text="Operator seed"),
            _session("w2-old-null", hours=5),
            _session("w3-then-w1", hours=6, state="summarized", text="old"),
            _session("w3-alone", hours=7, state="summarized", text="old"),
            _session("w3-crash", hours=8, state="summarized", text="old"),
            _session("w4", hours=9, source="src-msg"),
            _session("seed-big", hours=10, text="x" * 12_000),
        ],
        summaries=[_summary("w2-decided"), _summary("w3-then-w1"), _summary("w3-alone"), _summary("w3-crash")],
    )


def _t3_w1(ledger: _Ledger, repo: SessionLedgerRepository) -> None:
    """W1: every chunk sets summarized in the one session update of its transaction."""
    writer = _Writer(repo)
    for chunk in (0, 2, 1):
        before = len(ledger.writes)
        writer.push_summary_chunk(session_id="w1", chunk_index=chunk, summary_text=f"c{chunk}", generated_by_client_id="client")
        session_writes = [(w.updates.get("summary_state"), w.in_transaction) for w in ledger.writes[before:] if w.table == TABLE_SESSION]
        _check(session_writes == [("summarized", True)], f"T3 W1 chunk {chunk}: one session write in the insert's transaction sets summarized (got {session_writes})")
    first = [w for w in ledger.state_writes("summarized") if w.filters.get("id") == "w1"][0]
    _check(first.updates.get("summary_text") == "c0", f"T3 W1 the state rides the same write as summary_text (got {first.updates})")
    _check(ledger.state("w1") == "summarized", f"T3 W1 ends summarized (got {ledger.state('w1')!r})")


def _t3_w2(ledger: _Ledger, repo: SessionLedgerRepository) -> None:
    """W2: with the keyword one write sets the sentinel and trivial, under summary_state is_null."""
    repo.mark_session_summary_text(session_id="w2-seed", summary_text=_SENTINEL, summary_state=SessionSummaryState.TRIVIAL)
    trivial_texts = [w.updates.get("summary_text") for w in ledger.state_writes("trivial")]
    _check(trivial_texts == [_SENTINEL], f"T3 W2 one write sets the sentinel and trivial together (got {trivial_texts})")
    _check(ledger.state("w2-seed") == "trivial", f"T3 W2 a decision lands over a seed (got {ledger.state('w2-seed')!r})")
    repo.mark_session_summary_text(session_id="w2-decided", summary_text=_SENTINEL, summary_state=SessionSummaryState.TRIVIAL)
    _check(ledger.state("w2-decided") == "summarized", f"T3 W2 never overwrites a decided session (got {ledger.state('w2-decided')!r})")


def _t3_w2_without_keyword(ledger: _Ledger, repo: SessionLedgerRepository) -> None:
    """W2 without the keyword: no state written, write-once on summary_text as before."""
    before = len(ledger.writes)
    repo.mark_session_summary_text(session_id="w2-old-seed", summary_text=_SENTINEL)
    repo.mark_session_summary_text(session_id="w2-old-null", summary_text=_SENTINEL)
    plain = [w.updates for w in ledger.writes[before:]]
    _check(all("summary_state" not in updates for updates in plain), f"T3 W2 without the keyword writes no state (got {plain})")
    texts = {r["id"]: (r["summary_text"], r["summary_state"]) for r in ledger.sessions if str(r["id"]).startswith("w2-old")}
    _check(texts == {"w2-old-seed": ("Operator seed", None), "w2-old-null": (_SENTINEL, None)}, f"T3 W2 without the keyword stays write-once on summary_text (got {texts})")


def _t3_w3(ledger: _Ledger, repo: SessionLedgerRepository) -> None:
    """W3: one update rewrites the text and clears the state; then W1, alone, or a crash."""
    before = len(ledger.writes)
    repo.overwrite_summary_text_for_codex_stage1(session_id="w3-then-w1", new_summary_text="rewritten")
    overwrite = [w.updates for w in ledger.writes[before:] if w.table == TABLE_SESSION]
    cleared = [(u.get("summary_text"), u.get("summary_state", "absent")) for u in overwrite]
    _check(cleared == [("rewritten", None)], f"T3 W3 one update rewrites the text and clears the state (got {overwrite})")
    _Writer(repo).push_summary_chunk(session_id="w3-then-w1", chunk_index=0, summary_text="rewritten", generated_by_client_id="client")
    _check(ledger.state("w3-then-w1") == "summarized", f"T3 W3 then W1 ends summarized (got {ledger.state('w3-then-w1')!r})")
    repo.overwrite_summary_text_for_codex_stage1(session_id="w3-alone", new_summary_text="rewritten")
    _check(ledger.state("w3-alone") is None, f"T3 W3 alone ends pending (got {ledger.state('w3-alone')!r})")
    ledger.refuse_delete = True
    try:
        repo.overwrite_summary_text_for_codex_stage1(session_id="w3-crash", new_summary_text="rewritten")
    except RuntimeError:
        ledger.refuse_delete = False
    _check(not ledger.refuse_delete, "T3 W3 crash: the chunk delete raised after the update")
    _check(ledger.state("w3-crash") is None and "w3-crash" in _violations(ledger), "T3 W3 crash: pending beside a live summary row")


def _t3_heal_and_w4(ledger: _Ledger, repo: SessionLedgerRepository) -> None:
    """The next pending read heals the crashed W3 with a WARNING and marks W4's excluded kind."""
    with _captured() as lines:
        repo.list_pending_summary_sessions(cutoff=_CUTOFF, limit=50)
    _check(ledger.state("w3-crash") == "summarized", f"T3 the next read heals the crashed W3 (got {ledger.state('w3-crash')!r})")
    _check(any("healed 1 " in m and "w3-crash" in m for m in lines.at(logging.WARNING)), f"T3 the heal is logged at WARNING (got {lines.at(logging.WARNING)})")
    excluded = [(w.filters.get("id"), w.filters.get("summary_state")) for w in ledger.state_writes("excluded")]
    _check(excluded == [(["w4"], {"op": "is_null"})], f"T3 W4 one write marks the excluded kind, pending rows only (got {excluded})")
    _check(ledger.state("w4") == "excluded", f"T3 W4 ends excluded (got {ledger.state('w4')!r})")


def t3_writers() -> None:
    """Every writer sets the state in its own write; the invariant holds after every case."""
    print("T3 every writer sets the state in the same write as its fact")
    ledger = _t3_ledger()
    repo = _repo(ledger)
    _t3_w1(ledger, repo)
    _t3_w2(ledger, repo)
    _t3_w2_without_keyword(ledger, repo)
    _t3_w3(ledger, repo)
    _t3_heal_and_w4(ledger, repo)
    result = _drain(repo, timelines={"seed-big": []}, fits=False)
    big = next(r for r in ledger.sessions if r["id"] == "seed-big")
    _check((big["summary_state"], big["summary_text"]) == ("trivial", _SENTINEL), f"T3 an oversize seed over an empty timeline ends trivial (got {big['summary_state']!r})")
    _check(result["sessions_marked_trivial"] >= 1, f"T3 the drain marked it trivial (got {result})")
    _check(_violations(ledger) == [], f"T3 invariant holds after every case (violations {_violations(ledger)})")


# ─── T5 parking ────────────────────────────────────────────────────────────


def t5_parking() -> None:
    """45 pending, 40 raise: one drain parks the 40 and summarizes the 5 without stalling."""
    print("T5 a raising session is parked, so the drain moves on")
    ids = [f"p{i:02d}" for i in range(45)]
    healthy = ids[::9]
    ledger = _Ledger(sessions=[_session(sid, hours=i + 1) for i, sid in enumerate(ids)])
    repo = _repo(ledger)
    raises: dict[str, type[Exception]] = {sid: RuntimeError for sid in ids if sid not in healthy}
    with _captured() as lines:
        result = _drain(repo, raises=raises)
    _check(sorted(ledger.errored()) == sorted(raises), f"T5 the 40 raising sessions are errored (got {len(ledger.errored())})")
    _check(set(ledger.states(healthy).values()) == {"summarized"}, f"T5 the other 5 are summarized (got {ledger.states(healthy)})")
    _check((result["sessions_examined"], result["sessions_errored"]) == (45, 40), f"T5 all 45 examined, 40 errored (got {result})")
    _check(not [m for m in lines.at(logging.WARNING) if "STALLED" in m], "T5 no STALLED line")
    _check([m for m in lines.at(logging.INFO) if "DRAIN complete" in m and "parked=40" in m], "T5 the DRAIN complete line reports parked=40")
    again = _drain(repo, raises=raises)
    _check(again["sessions_examined"] == 0, f"T5 a second drain within the day skips the parked sessions (got {again})")
    changed = repo.park_session_summary_error("p00")
    _check((changed, ledger.state("p00")) == (0, "summarized"), f"T5 a park never overwrites a summarized session (changed {changed}, {ledger.state('p00')!r})")


# ─── T6 daily retry ────────────────────────────────────────────────────────


def _errored_ledger() -> _Ledger:
    """Three errored sessions and one summarized one."""
    return _Ledger(
        sessions=[
            _session("e1", hours=1, state="errored"),
            _session("e2", hours=2, state="errored"),
            _session("e3", hours=3, state="errored"),
            _session("s1", hours=4, state="summarized", text="a summary"),
        ],
        summaries=[_summary("s1")],
    )


def _t6_reset_schedule() -> None:
    """Absent key and a 24-hour-old key reset; inside 24 hours nothing moves, key included."""
    now = [_NOW]
    ledger = _errored_ledger()
    repo = _repo(ledger, clock=lambda: now[0])
    reset = repo.reset_errored_summary_states()
    _check((reset, ledger.errored(), ledger.state("s1")) == (3, [], "summarized"), f"T6 key absent: every errored session is pending again (reset {reset})")
    _check(ledger.kv.get(_RESET_KEY) == _NOW.isoformat(), f"T6 the key is written after the reset (got {ledger.kv.get(_RESET_KEY)!r})")
    for sid in ("e1", "e2", "e3"):
        repo.park_session_summary_error(sid)
    now[0] = _NOW + timedelta(hours=23, minutes=59)
    reset = repo.reset_errored_summary_states()
    _check((reset, ledger.errored()) == (0, ["e1", "e2", "e3"]), f"T6 inside 24 hours nothing changes (reset {reset}, errored {ledger.errored()})")
    _check(ledger.kv.get(_RESET_KEY) == _NOW.isoformat(), f"T6 inside 24 hours the key is unchanged (got {ledger.kv.get(_RESET_KEY)!r})")
    now[0] = _NOW + timedelta(hours=24)
    reset = repo.reset_errored_summary_states()
    _check((reset, ledger.errored()) == (3, []), f"T6 a 24-hour-old key resets every errored session (reset {reset})")
    _check(ledger.kv.get(_RESET_KEY) == now[0].isoformat(), f"T6 the key moves to this reset (got {ledger.kv.get(_RESET_KEY)!r})")


def _t6_failed_reset() -> None:
    """A failed reset leaves the key unset and the sessions errored; the drain still runs."""
    ledger = _errored_ledger()
    ledger.refuse_update = lambda updates: updates.get("summary_state", "absent") is None
    repo = _repo(ledger)
    try:
        repo.reset_errored_summary_states()
        failure = "the reset did not fail"
    except RuntimeError as exc:
        failure = str(exc)
    _check(failure == "simulated update failure", f"T6 the reset's update failed (got {failure!r})")
    _check((ledger.kv.get(_RESET_KEY), len(ledger.errored())) == (None, 3), "T6 a failed reset leaves the key unset and the sessions errored")
    ledger.sessions.append(_session("p-new", hours=5))
    with _captured():
        result = _drain(repo)
    _check((result["sessions_examined"], ledger.state("p-new")) == (1, "summarized"), f"T6 the drain still runs after a failed reset (got {result})")


def t6_daily_retry() -> None:
    """The errored reset runs once a day, at the start of a drain."""
    print("T6 errored sessions return to pending once a day")
    _t6_reset_schedule()
    _t6_failed_reset()
    ledger = _errored_ledger()
    first = _drain(_repo(ledger))
    _check((first["sessions_examined"], ledger.errored()) == (3, []), f"T6 the first drain retries every errored session (got {first})")
    _check(ledger.kv.get(_RESET_KEY) is not None, "T6 the drain's reset writes the key")


# ─── T7 visibility ─────────────────────────────────────────────────────────


def t7_visibility() -> None:
    """One parked WARNING names the count and the first three ids with their exception classes."""
    print("T7 one WARNING names the parked count and the first three ids with their classes")
    raises: dict[str, type[Exception]] = {"r0": RuntimeError, "r1": ValueError, "r2": KeyError, "r3": TimeoutError}
    ledger = _Ledger(sessions=[_session(sid, hours=i + 1) for i, sid in enumerate([*raises, "ok"])])
    with _captured() as lines:
        result = _drain(_repo(ledger), raises=raises)
    parked = [m for m in lines.at(logging.WARNING) if "parked 4 session(s) as errored" in m]
    _check(len(parked) == 1, f"T7 one parked WARNING per drain (got {lines.at(logging.WARNING)})")
    line = "".join(parked)
    named = [token for token in ("r0", "r1", "r2", "RuntimeError", "ValueError", "KeyError") if token in line]
    _check(len(named) == 6 and "r3" not in line, f"T7 the WARNING names the first three ids and their exception classes (got {line!r})")
    _check(result["sessions_errored"] == 4, f"T7 four errored (got {result})")


def _run(label: str, case: Callable[[], None]) -> None:
    try:
        case()
    except Exception as exc:  # noqa: BLE001 - a raising case is reported and the rest still run
        _failed.append(f"{label} raised {type(exc).__name__}: {exc}")
        print(f"  FAIL  {label} raised {type(exc).__name__}: {exc}")


def main() -> int:
    print("=== summary_state_smoke ===")
    _run("T1", t1_feed_reads_only_pending)
    _run("T2", t2_equivalence)
    _run("T3", t3_writers)
    _run("T5", t5_parking)
    _run("T6", t6_daily_retry)
    _run("T7", t7_visibility)
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
