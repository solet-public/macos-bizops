"""External-id backfill mixin for the session-ledger repository.

GAP-5 idempotent-ingest slice 2. Slice 1 added the live ``external_id``
derivation (importer-computed) + the ``(session_id, external_id)`` unique INDEX
+ the ``append_event`` upsert-decouple. Legacy ``__event`` rows predate the
derivation and carry NULL ``external_id``; Postgres treats NULLs as DISTINCT so
they do not violate the unique, but the ``external_id`` NOT-NULL constraint — a
SEPARATE later landing (slice 2b, operator-gated on this backfill reaching 0
nulls) — needs every row stamped first. This one-shot operator backfill stamps
each legacy row with the SAME derivation the live importer uses
(``derive_event_external_id``) so historical re-ingest dedups (best-effort,
operator-ruled "no way to make perfect").

Design (mirrors ``event_source_denorm_backfill`` — no phases, no confirm-gate):

* **idempotent + fill-only.** Stamps only ``external_id IS NULL`` rows; a re-run
  re-derives the SAME id (deterministic) and the fill-only filter makes it a
  no-op once converged.
* **per-session source-order ordinal.** The null-vendor fallback id embeds the
  source-order OCCURRENCE-INDEX within each ``(event_type, role, content_key,
  event_at)`` group; ``sequence`` was allocated in source-order at first ingest,
  so ranking the session's rows by ``sequence`` reproduces the live importer's
  streaming occurrence-counter (which increments for null-vendor events ONLY —
  vendor-present rows take their ``vendor_event_id`` verbatim and consume no
  ordinal). Paged by SESSION keyset because the ordinal needs the per-session
  group context.
* **skip-and-count on a live-window collision.** The slice-1 unique index is
  already live, so a historical event re-ingested post-deploy inserts a NEW
  non-null row; stamping the legacy null row with the SAME derived id would
  collide on ``(session_id, external_id)``. Such a row is SKIPPED (it stays
  NULL) and counted in ``collisions_skipped`` rather than aborting the run or
  silently corrupting. ``collisions_skipped > 0`` is the operator's signal that
  stale null-duplicates remain to dispose of (a separate operator-gated delete
  pass, contract pending) before slice-2b's NOT-NULL can enforce. The main
  backfill stays non-destructive.

* **bounded + resumable (``max_seconds`` set).** The service runs one step of
  at most ``max_seconds`` per call, checked between sessions (a session is never
  split). A durable key-value checkpoint holds the last finished session and the
  running totals, so the next call continues where the last one stopped; a
  session with no null row is skipped after ONE indexed count (served by
  ``idx_event_session_external_unique``) without reading its events. ``done``
  turns true when the session page is empty. ``max_seconds`` None is the
  original unbounded walk and never touches the checkpoint.

The derivation MIRRORS ``importer._event_external_id`` (same content_key /
group-key / ordinal rules over the SAME ``derive_event_external_id`` hash) so a
backfilled id equals what a live re-ingest computes; the round-trip live smoke
``event_external_id_backfill_live_smoke`` locks that agreement against drift.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import cast

from ananta.core.domain.enums import ActionStatus
from ananta.llm.session_ledger.base import (
    LedgerRepositoryError,
    SessionLedgerRepositoryBase,
)
from ananta.llm.session_ledger.schema import NAMESPACE, TABLE_EVENT, TABLE_SESSION
from ananta.llm.session_ledger.shared import _strip_nuls, derive_event_external_id

# Fetches a previously offloaded event's content_text by ``content_blob_id`` —
# the inverse of the importer's blob offload. Supplied by the SERVICE (which owns
# the blob adapter) so the repository stays state-only.
BlobTextFetcher = Callable[[str], str]

RELOAD_SAFE = True

logger = logging.getLogger(__name__)

# Session keyset page size — sessions are far fewer than events; the ≤100 cap
# matches every other ledger paged read.
_BACKFILL_SESSION_PAGE = 100
# Per-session event page size (sequence keyset) — one session is read as a unit
# but never materialized via a single unbounded query. 100 is the
# ``query_ordered`` cap; the live state plugin refuses a larger limit.
_BACKFILL_EVENT_PAGE = 100
# Durable checkpoint of the bounded mode (key-value store, ledger namespace).
_BACKFILL_CHECKPOINT_KEY = "event_external_id_backfill_cursor_v1"

BackfillResult = dict[str, int | str | bool | None]

# Source-order occurrence counter keyed by the importer's group tuple
# ``(session_id, event_type, role, content_key, event_at)`` — null-vendor rows
# only (MIRRORS ``importer._OrdinalCounter``).
_OrdinalCounter = dict[tuple[str, str, str | None, str, datetime], int]


def _parse_event_at(value: object, event_id: object) -> datetime:
    """Coerce a stored ``event_at`` back to a ``datetime`` for the derivation.

    The state read path SERIALIZES datetimes to ISO strings, so ``query_ordered``
    returns ``event_at`` as a string; ``derive_event_external_id`` canonicalizes a
    ``datetime``. ``fromisoformat`` is the exact inverse of the ``isoformat`` the
    column was serialized with, so the parsed value canonicalizes to the IDENTICAL
    string the live importer produced from ``normalized.event_at``. A direct
    ``datetime`` (other read paths) passes through. Fail-loud otherwise —
    ``event_at`` is a NOT-NULL TIMESTAMP column.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    raise LedgerRepositoryError(
        f"backfill_event_external_ids: event {event_id!r} has a non-datetime/str event_at {value!r} (NOT-NULL TIMESTAMP column; data anomaly)",
    )


def _row_external_id(
    session_id: str,
    row: dict[str, object],
    ordinals: _OrdinalCounter,
    fetch_blob_text: BlobTextFetcher,
) -> str:
    """The stored event row's ``external_id`` — MIRRORS ``importer._event_external_id``.

    ``vendor_event_id`` verbatim when present (consumes NO ordinal); else the
    ``derv:`` hash over the source-order occurrence ordinal within the row's
    ``(event_type, role, content_key, event_at)`` group. ``content_key`` =
    ``_strip_nuls(text) or ""`` where ``text`` is the stored inline
    ``content_text`` OR — when the row is OFFLOADED (``content_blob_id`` set,
    stored ``content_text`` NULL) — the FETCHED blob content. The live importer
    hashes ``_strip_nuls(normalized.content_text)`` (content-addressed; the blob
    is stored as the raw ``normalized.content_text``), so fetching the blob and
    NUL-stripping it reproduces the IDENTICAL content_key — forward dedup of
    offloaded legacy rows holds. The hash itself is the shared
    ``derive_event_external_id`` — one source of truth for live + backfill.
    """
    vendor_event_id = row.get("vendor_event_id")
    if vendor_event_id is not None:
        return str(vendor_event_id)
    event_type = str(row["event_type"])
    role = str(row["role"]) if row.get("role") is not None else None
    content_blob_id = row.get("content_blob_id")
    if content_blob_id is not None:
        text: str | None = fetch_blob_text(str(content_blob_id))
    else:
        stored = row.get("content_text")
        text = stored if isinstance(stored, str) else None
    content_key = _strip_nuls(text) or ""
    event_at = _parse_event_at(row.get("event_at"), row.get("id"))
    key = (session_id, event_type, role, content_key, event_at)
    ordinal = ordinals.get(key, 0)
    ordinals[key] = ordinal + 1
    return derive_event_external_id(
        vendor_event_id=None,
        session_id=session_id,
        event_type=event_type,
        role=role,
        content_key=content_key,
        event_at=event_at,
        ordinal=ordinal,
    )


@dataclass(frozen=True, slots=True)
class _BackfillCheckpoint:
    """The bounded backfill's durable position and running totals."""

    after_session_id: str = ""
    events_stamped: int = 0
    collisions_skipped: int = 0
    runs: int = 0
    done: bool = False

    @classmethod
    def from_value(cls, value: object) -> _BackfillCheckpoint:
        """Decode the stored value; an absent key is a fresh start, a malformed one raises."""
        if value is None:
            return cls()
        if not isinstance(value, dict):
            raise LedgerRepositoryError(f"backfill_event_external_ids: checkpoint is not an object: {value!r}")
        raw = cast(dict[str, object], value)
        after, stamped, skipped, runs, done = (
            raw.get("after_session_id"),
            raw.get("events_stamped"),
            raw.get("collisions_skipped"),
            raw.get("runs"),
            raw.get("done"),
        )
        if not (isinstance(after, str) and isinstance(stamped, int) and isinstance(skipped, int) and isinstance(runs, int) and isinstance(done, bool)):
            raise LedgerRepositoryError(f"backfill_event_external_ids: malformed checkpoint {value!r}")
        return cls(after, stamped, skipped, runs, done)

    def payload(self) -> dict[str, object]:
        return {
            "after_session_id": self.after_session_id,
            "events_stamped": self.events_stamped,
            "collisions_skipped": self.collisions_skipped,
            "runs": self.runs,
            "done": self.done,
        }


@dataclass(slots=True)
class _StepCounts:
    """One bounded run's counters."""

    sessions_scanned: int = 0
    events_stamped: int = 0
    collisions_skipped: int = 0
    sessions_clean_skipped: int = 0
    cursor: str = ""
    done: bool = False


class SessionLedgerEventExternalIdBackfillMixin(SessionLedgerRepositoryBase):
    """Slice-2 external_id backfill mixin (see module docstring)."""

    __slots__ = ()

    def backfill_event_external_ids(
        self,
        *,
        fetch_blob_text: BlobTextFetcher,
        max_seconds: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> BackfillResult:
        """Stamp ``external_id`` on legacy null-``external_id`` ``__event`` rows.

        Idempotent (deterministic re-derivation + fill-only), session-keyset
        paged, skip-and-count on a live-window collision. ``fetch_blob_text``
        recovers an OFFLOADED row's content_text by ``content_blob_id`` (the
        service supplies it from its blob adapter) so offloaded rows derive the
        content-addressed id the live importer uses. A non-zero
        ``collisions_skipped`` flags stale null-duplicates the operator must
        dispose of before slice-2b's NOT-NULL.

        ``max_seconds`` None walks every session in one call and returns
        ``{"sessions_scanned", "events_stamped", "collisions_skipped"}``. With
        ``max_seconds`` set, one bounded step runs from the durable checkpoint
        (see :meth:`_backfill_bounded_step`).
        """
        if max_seconds is not None:
            return self._backfill_bounded_step(
                fetch_blob_text=fetch_blob_text,
                max_seconds=max_seconds,
                monotonic=monotonic,
            )
        now = self._clock()
        sessions_scanned = 0
        events_stamped = 0
        collisions_skipped = 0
        cursor = ""
        while True:
            page = self._query_ordered(
                TABLE_SESSION,
                filters={"id": {"op": "gt", "value": cursor}},
                order_by=[["id", "asc"], ["created_at", "asc"]],
                limit=_BACKFILL_SESSION_PAGE,
            )
            if not page:
                break
            for session in page:
                sessions_scanned += 1
                stamped, skipped = self._stamp_session(
                    str(session["id"]),
                    now=now,
                    fetch_blob_text=fetch_blob_text,
                )
                events_stamped += stamped
                collisions_skipped += skipped
            cursor = str(page[-1]["id"])
        logger.info(
            "backfill_event_external_ids: scanned %d session(s), stamped %d event(s), skipped %d live-window collision(s)",
            sessions_scanned,
            events_stamped,
            collisions_skipped,
        )
        return {
            "sessions_scanned": sessions_scanned,
            "events_stamped": events_stamped,
            "collisions_skipped": collisions_skipped,
        }

    def _backfill_bounded_step(
        self,
        *,
        fetch_blob_text: BlobTextFetcher,
        max_seconds: float,
        monotonic: Callable[[], float],
    ) -> BackfillResult:
        """Run one step of at most ``max_seconds`` from the checkpoint; persist it.

        A done checkpoint returns at once. Otherwise sessions are visited by id
        after ``after_session_id``; the clock is read between sessions only, so
        a session is never split. The checkpoint is written at the end of every
        run (also a timed stop); an error before that write loses at most this
        run, which is safe because stamping is fill-only. Returns this run's
        ``sessions_scanned``/``events_stamped``/``collisions_skipped`` plus
        ``sessions_clean_skipped``, ``last_session_id``, ``done`` and the totals
        ``total_events_stamped``, ``total_collisions_skipped`` and ``runs``.
        """
        checkpoint = _BackfillCheckpoint.from_value(self._read_backfill_checkpoint())
        step = _StepCounts(cursor=checkpoint.after_session_id, done=checkpoint.done)
        if not checkpoint.done:
            self._run_bounded_sessions(
                step,
                fetch_blob_text=fetch_blob_text,
                deadline=monotonic() + max_seconds,
                monotonic=monotonic,
            )
            checkpoint = _BackfillCheckpoint(
                after_session_id=step.cursor,
                events_stamped=checkpoint.events_stamped + step.events_stamped,
                collisions_skipped=checkpoint.collisions_skipped + step.collisions_skipped,
                runs=checkpoint.runs + 1,
                done=step.done,
            )
            self._write_backfill_checkpoint(checkpoint)
            logger.info(
                "backfill_event_external_ids step: scanned %d session(s) (%d clean), stamped %d event(s), skipped %d collision(s), last session %r, done %s",
                step.sessions_scanned,
                step.sessions_clean_skipped,
                step.events_stamped,
                step.collisions_skipped,
                step.cursor,
                step.done,
            )
        return {
            "sessions_scanned": step.sessions_scanned,
            "events_stamped": step.events_stamped,
            "collisions_skipped": step.collisions_skipped,
            "sessions_clean_skipped": step.sessions_clean_skipped,
            "last_session_id": step.cursor or None,
            "done": checkpoint.done,
            "total_events_stamped": checkpoint.events_stamped,
            "total_collisions_skipped": checkpoint.collisions_skipped,
            "runs": checkpoint.runs,
        }

    def _run_bounded_sessions(
        self,
        step: _StepCounts,
        *,
        fetch_blob_text: BlobTextFetcher,
        deadline: float,
        monotonic: Callable[[], float],
    ) -> None:
        """Visit whole sessions after ``step.cursor`` until the deadline or the end."""
        now = self._clock()
        while True:
            page = self._query_ordered(
                TABLE_SESSION,
                filters={"id": {"op": "gt", "value": step.cursor}},
                order_by=[["id", "asc"], ["created_at", "asc"]],
                limit=_BACKFILL_SESSION_PAGE,
            )
            if not page:
                step.done = True
                return
            for session in page:
                if monotonic() >= deadline:
                    return
                session_id = str(session["id"])
                step.sessions_scanned += 1
                if self._count_session_null_external_ids(session_id) == 0:
                    step.sessions_clean_skipped += 1
                else:
                    stamped, skipped = self._stamp_session(
                        session_id,
                        now=now,
                        fetch_blob_text=fetch_blob_text,
                    )
                    step.events_stamped += stamped
                    step.collisions_skipped += skipped
                step.cursor = session_id

    def _count_session_null_external_ids(self, session_id: str) -> int:
        """One indexed count of a session's live null-``external_id`` rows.

        Served by ``idx_event_session_external_unique (session_id,
        external_id)``. Unlike ``_count_scalar`` (which maps an error to 0), a
        count that does not complete RAISES: reading it as 0 would skip a
        session that still has nulls.
        """
        result = self._state.count(
            NAMESPACE,
            {
                "table": TABLE_EVENT,
                "filters": {
                    "session_id": session_id,
                    "external_id": {"op": "is_null"},
                    "is_deleted": 0,
                },
            },
        )
        data = result.get("data")
        inner = data.get("result") if isinstance(data, dict) else None
        value = inner.get("value") if isinstance(inner, dict) else None
        if result.get("action_status") != ActionStatus.COMPLETED.value or not isinstance(value, int):
            raise LedgerRepositoryError(
                f"backfill_event_external_ids: null count for session {session_id!r} failed: {result.get('error')!r}",
            )
        return value

    def _read_backfill_checkpoint(self) -> object:
        result = self._state.key_values.get_key_value(namespace=NAMESPACE, key=_BACKFILL_CHECKPOINT_KEY)
        if result.get("action_status") != ActionStatus.COMPLETED.value:
            raise LedgerRepositoryError(
                f"backfill_event_external_ids: checkpoint read failed: {result.get('error')!r}",
            )
        data = result.get("data")
        return data.get("value") if isinstance(data, dict) else None

    def _write_backfill_checkpoint(self, checkpoint: _BackfillCheckpoint) -> None:
        result = self._state.key_values.set_key_value(
            namespace=NAMESPACE,
            key=_BACKFILL_CHECKPOINT_KEY,
            value=checkpoint.payload(),
        )
        if result.get("action_status") != ActionStatus.COMPLETED.value:
            raise LedgerRepositoryError(
                f"backfill_event_external_ids: checkpoint write failed: {result.get('error')!r}",
            )

    def _stamp_session(
        self,
        session_id: str,
        *,
        now: datetime,
        fetch_blob_text: BlobTextFetcher,
    ) -> tuple[int, int]:
        """Stamp one session's null-``external_id`` rows in source order; skip-and-count.

        Reads ALL the session's events ordered by ``sequence`` (source order),
        seeds the live ``existing`` set from the already-stamped rows (the
        complete set must be known BEFORE any update — a colliding live row can
        sort AFTER the legacy null row by ``sequence``), then derives + stamps
        each null row, SKIPPING any whose derived id already lives in the session
        (a live-window duplicate). Returns ``(stamped, collisions_skipped)``.
        """
        events = self._read_session_events(session_id)
        existing = {str(e["external_id"]) for e in events if e.get("external_id") is not None}
        ordinals: _OrdinalCounter = {}
        stamped = 0
        skipped = 0
        for row in events:
            if row.get("external_id") is not None:
                continue
            external_id = _row_external_id(session_id, row, ordinals, fetch_blob_text)
            if external_id in existing:
                skipped += 1
                continue
            self._update(
                TABLE_EVENT,
                {"id": str(row["id"]), "external_id": {"op": "is_null"}},
                {"external_id": external_id, "updated_at": now},
            )
            existing.add(external_id)
            stamped += 1
        return stamped, skipped

    def _read_session_events(self, session_id: str) -> list[dict[str, object]]:
        """All of a session's events ordered by ``sequence`` (source order), paged.

        One session is read as a unit — the ordinal counter and the collision
        set both need the whole session — but sequence-keyset paged so a single
        ``query_ordered`` never materializes a multi-thousand-event session in
        one shot.
        """
        out: list[dict[str, object]] = []
        cursor = -1
        while True:
            page = self._query_ordered(
                TABLE_EVENT,
                filters={
                    "session_id": session_id,
                    "sequence": {"op": "gt", "value": cursor},
                },
                order_by=[["sequence", "asc"], ["id", "asc"]],
                limit=_BACKFILL_EVENT_PAGE,
            )
            if not page:
                break
            out.extend(page)
            cursor = int(str(page[-1]["sequence"]))
        return out


__all__ = [
    "RELOAD_SAFE",
    "BackfillResult",
    "SessionLedgerEventExternalIdBackfillMixin",
]
