"""Search domain mixin for the session-ledger repository.

Holds ``list_events_by_source_window`` — a source-kind/vendor + time-window
event list — plus the LED-01 event-embedding reads
(``list_event_embedding_candidates`` / ``list_events_by_ids``) that back the
:mod:`event_embeddings` policy layer.

SQL-lockdown Slice 7 (Architect-ruled denormalize): the verb's pre-migration
3-table JOIN (event → session → source) retired onto a single-table
``query_ordered`` read over ``__event``, reading the ``session_vendor`` +
``source_kind`` columns denormalized onto each event at append time. The
pure window-filter + projection live as module-level helpers
(:func:`select_events_in_window`) so they are testable offline.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from ananta.llm.session_ledger.base import SessionLedgerRepositoryBase, _naive_utc, count_rows
from ananta.llm.session_ledger.event_embedding_checkpoint import SweepCheckpoint, decode_checkpoint
from ananta.llm.session_ledger.event_embedding_exclusions import EVENT_EMBEDDING_EXCLUSIONS_KV_KEY, EventEmbeddingExclusions, decode_exclusions
from ananta.llm.session_ledger.schema import TABLE_EVENT
from ananta.llm.session_ledger.types import EventType, MessageRole

logger = logging.getLogger(__name__)

RELOAD_SAFE = True

# The ``query_ordered`` primitive caps a page at 100 rows (Gap-C fail-loud over
# the cap, not a silent clamp), so the verb pre-clamps here. Mirrors every other
# ledger read's literal ``min(limit, 100)`` (e.g. ``read.py`` get_session_timeline
# / list_tool_calls). Pre-migration the raw-SQL path clamped at 200 with no live
# consumer; narrowed per the ledger ≤100-and-page convention.
_MAX_WINDOW_LIMIT = 100

# LED-01 Lane-1 durable drain cursor: a single GLOBAL key-value row holding the
# ``(event_at, id)`` frontier of the event-embedding backfill/steady-state
# walk. KV (not an owned table) keeps the cursor schema-free — one row, opaque
# string value, read/written once per drain page.
_EVENT_EMBED_CURSOR_KV_NAMESPACE = "session_ledger"
_EVENT_EMBED_CURSOR_KV_KEY = "event_embed_cursor"
# Durable fire counter driving the periodic reconciliation full-sweep (Codex
# Lane-1 blocker #2): imported_at is assigned in Python BEFORE the autocommit
# insert, so it is NOT commit-visibility-monotonic — a row can be assigned an
# imported_at that only becomes visible AFTER the incremental cursor has
# advanced past it, and the fast cursor would never re-read it. The periodic
# full find-missing sweep (every _RECONCILE_EVERY_FIRES drain fires) re-checks
# the WHOLE corpus and embeds any such straggler, making completeness a hard
# eventual guarantee rather than a probabilistic one.
_EVENT_EMBED_DRAIN_COUNTER_KV_KEY = "event_embed_drain_fires"
# The chunking policy the stored event vectors were cut to (iss_9166af93): a
# change forces one full reconciliation sweep, the backfill for events the old
# policy could not embed.
_EVENT_EMBED_CHUNK_POLICY_KV_KEY = "event_embed_chunk_policy"

# Per-page drain progress (counts and timestamps only): the measured rate behind the coverage read.
_EVENT_EMBED_PROGRESS_KV_KEY = "event_embed_drain_progress"


# The strict writer-side rule for one exclusion-map entry. The drain's reader (``decode_exclusions``) is tolerant on purpose: it
# must never stop on a bad entry. A writer must never store one, so the verb refuses a malformed entry before it writes.
_EXCLUSION_KEY = re.compile(r"[0-9a-f]{64}")
_EXCLUSION_PROBLEMS_SHOWN = 5


def _exclusion_counts(entries: Mapping[str, object]) -> dict[str, int]:
    """Entry totals of one map: every entry, the ones that exclude every copy (null), and the ones that keep one event."""
    return {
        "entry_count": len(entries),
        "null_count": sum(1 for value in entries.values() if value is None),
        "kept_count": sum(1 for value in entries.values() if isinstance(value, str)),
    }


def _stored_exclusion_entries(stored: object) -> dict[str, object]:
    """The entries of a stored map, ``{}`` for an absent key or a value that is not an object with an ``entries`` object."""
    entries = cast("dict[str, object]", stored).get("entries") if isinstance(stored, dict) else None
    return cast("dict[str, object]", entries) if isinstance(entries, dict) else {}


def _stored_exclusion_text(stored: object, field: str) -> str | None:
    """One text field (``recorded_at`` or ``reason``) of a stored map; ``None`` when it is absent or not text."""
    value = cast("dict[str, object]", stored).get(field) if isinstance(stored, dict) else None
    return value if isinstance(value, str) else None


def _exclusion_entry_problem(key: object, value: object) -> str | None:
    """Why one map entry is refused, or ``None`` when it passes: a key of 64 lower-case hex, a value null or a non-empty string."""
    if not isinstance(key, str) or not _EXCLUSION_KEY.fullmatch(key):
        return f"entry key {key!r}: key must be 64 lower-case hex characters (the SHA-256 of an event's content_text)"
    if value is not None and (not isinstance(value, str) or not value):
        return f"entry key {key!r}: value must be null or a non-empty kept event id, not {value!r}"
    return None


def _exclusion_argument_problems(entries: object, reason: object, expected_recorded_at: object) -> list[str]:
    """Why the arguments other than the entries' own keys and values are refused (empty when they pass)."""
    problems: list[str] = []
    if not isinstance(reason, str) or not reason.strip():
        problems.append("reason: must be non-blank text saying why the map changes")
    if expected_recorded_at is not None and not isinstance(expected_recorded_at, str):
        problems.append("expected_recorded_at: must be the recorded_at text of the map you read, or null when the key is absent")
    if not isinstance(entries, dict):
        problems.append(f"entries: must be an object of text hash to null or kept event id, not {type(entries).__name__}")
    return problems


def _strict_exclusion_entries(entries: object, reason: object, expected_recorded_at: object) -> dict[str, str | None]:
    """The map to store, or a ``ValueError`` naming each offending key or field (the first five, then the count of the rest).

    Pass condition: ``entries`` is an object whose every key is 64 lower-case hex characters and whose every value is null
    or a non-empty string, ``reason`` is non-blank text and ``expected_recorded_at`` is text or null. It runs inside every
    set call, dry run or not; a stored bad entry would be ignored by the drain with a warning, so this is the data boundary.
    """
    problems = _exclusion_argument_problems(entries, reason, expected_recorded_at)
    valid: dict[str, str | None] = {}
    for key, value in cast("dict[object, object]", entries).items() if isinstance(entries, dict) else ():
        problem = _exclusion_entry_problem(key, value)
        if problem is None:
            valid[cast("str", key)] = cast("str | None", value)
        else:
            problems.append(problem)
    if problems:
        rest = len(problems) - _EXCLUSION_PROBLEMS_SHOWN
        listed = "; ".join(problems[:_EXCLUSION_PROBLEMS_SHOWN]) + (f"; and {rest} more" if rest > 0 else "")
        raise ValueError(f"set_event_embedding_exclusions refused, nothing written: {len(problems)} problem(s): {listed}")
    return valid


@dataclass(frozen=True, slots=True)
class EventEmbeddingExclusionMap:
    """The operator's read and replace of the exclusion map, over the repository's key-value read and write and its event read by id."""

    read: Callable[[], object]
    write: Callable[[dict[str, object]], None]
    list_events_by_ids: Callable[[list[str]], list[dict[str, object]]]

    def report(self) -> dict[str, object]:
        """What the operator reads: the stored map with its counts, ``present`` false and no entries for an absent key; a failed read raises."""
        stored = self.read()
        entries = _stored_exclusion_entries(stored)
        return {
            "present": stored is not None,
            "entries": entries,
            **_exclusion_counts(entries),
            "recorded_at": _stored_exclusion_text(stored, "recorded_at"),
            "reason": _stored_exclusion_text(stored, "reason"),
        }

    def replace(self, entries: object, reason: object, expected_recorded_at: object, confirm: bool = False) -> dict[str, object]:
        """Replace the whole exclusion map after the strict check; a dry run unless ``confirm``.

        ``expected_recorded_at`` is the ``recorded_at`` of the map the caller read (``None`` when the key was absent), so every
        write is made against a read; a stored map with another ``recorded_at`` raises and nothing is written. This guards a
        sequential caller only: the key-value write has no compare-and-set, so two interleaved sets are not protected.
        A stored map with no ``recorded_at`` reads as ``None``, so an ``expected_recorded_at`` of ``None`` passes over it.
        Setting a smaller map deletes entries and setting ``{}`` deletes the map (an empty map reads as an absent key).
        A kept event id that names no live event is listed in ``unknown_kept_ids``, an advisory and not a refusal.
        """
        new_entries = _strict_exclusion_entries(entries, reason, expected_recorded_at)
        stored = self.read()
        stored_recorded_at = _stored_exclusion_text(stored, "recorded_at")
        if stored_recorded_at != expected_recorded_at:
            raise ValueError(f"set_event_embedding_exclusions refused, nothing written: the stored map has recorded_at {stored_recorded_at!r} but expected_recorded_at is {expected_recorded_at!r}; read it again with get_event_embedding_exclusions and decide against that read")
        old_entries = _stored_exclusion_entries(stored)
        result: dict[str, object] = {
            "confirmed": False,
            **_exclusion_counts(new_entries),
            "added": len(new_entries.keys() - old_entries.keys()),
            "removed": len(old_entries.keys() - new_entries.keys()),
            "unknown_kept_ids": self._unknown_event_ids(sorted({value for value in new_entries.values() if value is not None})),
        }
        if not confirm:
            return result
        record: dict[str, object] = {"entries": new_entries, "recorded_at": datetime.now(UTC).isoformat(), "reason": cast("str", reason)}
        self.write(record)
        if self.read() != record:
            raise RuntimeError(f"event embedding exclusion map read back differently from what was written; the stored value is not the one recorded_at {record['recorded_at']!r}")
        previous_entries = cast("dict[str, object] | None", cast("dict[str, object]", stored).get("entries")) if isinstance(stored, dict) else None
        return {
            **result,
            "confirmed": True,
            "recorded_at": record["recorded_at"],
            "read_back_equal": True,
            "previous": stored,
            "previous_sha256": hashlib.sha256(json.dumps(previous_entries, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest() if isinstance(previous_entries, dict) else None,
        }

    def _unknown_event_ids(self, event_ids: list[str]) -> list[str]:
        """The ids that name no live event row, read in pages of ``_MAX_WINDOW_LIMIT`` through the state interface."""
        live: set[str] = set()
        for start in range(0, len(event_ids), _MAX_WINDOW_LIMIT):
            live.update(str(row["id"]) for row in self.list_events_by_ids(event_ids[start : start + _MAX_WINDOW_LIMIT]))
        return [event_id for event_id in event_ids if event_id not in live]


def _event_at_naive(value: object) -> datetime:
    """Parse a row's serialized ``event_at`` back to a naive-UTC datetime.

    ``query_ordered`` runs ``statement_values.serialize_for_json`` so the value arrives as a
    naive ISO string (the column is ``timestamp without time zone``); an
    offline shim may hand back a ``datetime`` directly. Either way the result
    is normalized to naive UTC so it compares against the ``_naive_utc``-
    normalized ``since`` bound naive-vs-naive — never the silent
    tz-aware-vs-naive mismatch (F1 seam).
    """
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo is not None else dt


def project_event_window_row(row: dict[str, Any]) -> dict[str, Any]:
    """Narrow a raw ``__event`` row to the verb's public per-row envelope.

    The single-table ``query_ordered`` read returns ``SELECT *`` (every event
    column). This projects to the 8 keys the service layer consumes, renaming
    the row's ``id`` to ``event_id`` (the pre-migration SQL aliased
    ``e.id AS event_id``). ``session_vendor`` + ``source_kind`` are the Slice-7
    denormalized columns; the service maps ``session_vendor`` → its public
    ``vendor`` field. Public (LED-01): ``event_embeddings.search`` builds its
    per-hit envelope on the same projection so the two event-listing surfaces
    cannot drift.
    """
    return {
        "event_id": row.get("id"),
        "session_id": row.get("session_id"),
        "sequence": row.get("sequence"),
        "event_at": row.get("event_at"),
        "role": row.get("role"),
        "content_text": row.get("content_text"),
        "session_vendor": row.get("session_vendor"),
        "source_kind": row.get("source_kind"),
    }


def select_events_in_window(
    rows: list[dict[str, Any]],
    *,
    since_naive: datetime | None,
) -> list[dict[str, Any]]:
    """Apply the lower (``since``) window bound + project to the envelope.

    The single-table ``query_ordered`` read already applied the upper bound
    (``event_at <= until`` — the DESC anchor), the ``source_kind`` / vendor
    equality, and the limit. The flat filter grammar is one-condition-per-
    column, so the second ``event_at >= since`` bound CANNOT ride the same
    query; it is applied here on the returned page.

    FAITHFUL to the pre-migration ``WHERE event_at BETWEEN since AND until
    ORDER BY event_at DESC LIMIT n``: every in-window event is newer than every
    dropped ``< since`` event, so the in-window rows are a DESC-prefix of the
    page and the dropped rows are its oldest suffix — the result is exactly the
    newest ``min(n, in-window-count)`` in-window events. A ``< since`` row
    appears in the page ONLY when the in-window count is below ``n`` (otherwise
    the page fills with in-window rows first), so no in-window event is ever
    silently lost to the post-filter. ``since_naive`` is pre-normalized by the
    caller (F1 seam) so the compare is naive-vs-naive.
    """
    kept = rows if since_naive is None else [row for row in rows if _event_at_naive(row["event_at"]) >= since_naive]
    return [project_event_window_row(row) for row in kept]


class SessionLedgerSearchMixin(SessionLedgerRepositoryBase):
    """Search domain mixin."""

    __slots__ = ()

    def list_events_by_source_window(
        self,
        *,
        source_kind: str | None = None,
        since: datetime | None = None,
        until: datetime,
        limit: int,
        vendor: str | None = None,
    ) -> list[dict[str, Any]]:
        """Single-table event list filtered by source kind / vendor + time window.

        SQL-lockdown Slice 7 (Architect-ruled denormalize): the pre-migration
        3-table JOIN (event → session → source) collapses to one
        ``query_ordered`` read over ``__event`` using the ``session_vendor`` +
        ``source_kind`` columns denormalized at append time (faithful-forever —
        both are INSERT-only on their source rows and events are never
        re-parented). The original ``s.is_deleted = 0`` / ``src.is_deleted = 0``
        join predicates are dropped because no code path soft-deletes a
        session/source/event row, so they were vacuously true; ``query_ordered``
        still applies the event-level ``is_deleted = 0`` by default.

        ``until`` (always supplied — the service wrapper defaults it to
        ``datetime.now(UTC)``) is the DESC anchor and the ONLY ``event_at`` bound
        expressible in the one-condition-per-column filter grammar; the optional
        lower bound ``since`` is applied as a Python post-filter on the page (see
        :func:`select_events_in_window` for the faithfulness proof). Both bounds
        are ``_naive_utc``-normalized (F1 seam — the column is naive-UTC
        ``timestamp without time zone``). ``limit`` is clamped to ``[1, 100]``
        (the ``query_ordered`` cap; pre-migration clamp was 200 — narrowed per
        the ledger ≤100-and-page convention, page via ``until`` if 200 is ever
        needed). The caller-side scope-is-intentional check (at least one of
        source_kind / vendor) lives in the service wrapper.
        """
        filters: dict[str, object] = {
            "event_at": {"op": "lte", "value": _naive_utc(until)},
        }
        if source_kind is not None:
            filters["source_kind"] = source_kind
        if vendor is not None:
            filters["session_vendor"] = vendor
        rows = self._query_ordered(
            TABLE_EVENT,
            filters=filters,
            order_by=[["event_at", "desc"], ["id", "desc"]],
            limit=max(1, min(int(limit), _MAX_WINDOW_LIMIT)),
        )
        since_naive = cast("datetime", _naive_utc(since)) if since is not None else None
        return select_events_in_window(rows, since_naive=since_naive)

    # ------------------------------------------------------------------
    # LED-01 — event-embedding reads
    # ------------------------------------------------------------------

    def list_event_embedding_candidates(
        self,
        *,
        limit: int,
        after: tuple[object, object] | None = None,
        order_column: str = "event_at",
        ascending: bool = False,
    ) -> list[dict[str, object]]:
        """One page of embed-scope candidate ``__event`` rows.

        Applies the SQL-expressible legs of the LED-01 scope filter
        (``event_type = MESSAGE``, ``role = ANY(user, assistant)``,
        ``content_text IS NOT NULL`` — blob-offloaded rows have a NULL
        ``content_text`` so they fall out here by construction); the
        JSON-subfield leg (the excluded ``content_json.subtype`` values) and the
        recorded exclusion map are outside the flat filter grammar and live in
        ``event_embeddings.is_embeddable_event``. ``after`` is the previous
        page's last ``(order_column, id)`` row-value cursor; the primitive
        continues STRICTLY in the chosen direction (``> after`` ascending,
        ``< after`` descending).

        Two orderings back the two LED-01 walks:
        * ``order_column="event_at"`` + ``ascending=False`` (default,
          newest-first by VENDOR wall-clock) backs the operator subset backfill.
        * ``order_column="imported_at"`` + ``ascending=True`` (oldest-first by
          ARRIVAL time) backs the Lane-1 drain's monotonic forward cursor. The
          drain MUST key on ``imported_at`` (platform receive time,
          per-row ``now()`` at append, index ``idx_event_imported_at``), NOT
          ``event_at``: ``event_at`` is vendor wall-clock, so a historical
          session imported AFTER the cursor advanced (a cloud/export/history
          backfill — the ledger's routine load) carries an OLD ``event_at`` and
          would be silently skipped forever by an ``event_at`` frontier. Arrival
          time is monotonic with insertion, so a late historical import always
          sorts AFTER the cursor and is caught.

        Returns full rows — the caller needs ``content_text`` + ``content_json``
        for the Python leg and the chunker, plus ``imported_at`` to advance the
        drain cursor — not just the window projection.
        """
        direction = "asc" if ascending else "desc"
        return self._query_ordered(
            TABLE_EVENT,
            filters={
                "event_type": EventType.MESSAGE.value,
                "role": [MessageRole.USER.value, MessageRole.ASSISTANT.value],
                "content_text": {"op": "is_not_null"},
            },
            order_by=[[order_column, direction], ["id", direction]],
            limit=max(1, min(int(limit), _MAX_WINDOW_LIMIT)),
            after=after,
        )

    # ------------------------------------------------------------------
    # LED-01 Lane-1 — durable drain cursor (KV-backed)
    # ------------------------------------------------------------------

    def get_event_embed_cursor(self) -> str | None:
        """Read the durable Lane-1 drain frontier: the ``imported_at`` (arrival
        time) at-or-before which every embeddable event is already embedded.

        The resume point for
        :meth:`event_embeddings.EventEmbeddingWriter.drain_missing_events`.
        ``None`` (never set) starts the forward walk from the oldest arrival.
        Stored as the raw ``imported_at`` ISO string. Keyed on ARRIVAL time (not
        vendor ``event_at``) so a historical import landing after the cursor is
        never stranded; the drain restarts INCLUSIVELY at this timestamp (via an
        empty-string id sentinel that sorts before every uuid) so same-arrival
        ties re-surface and ``find_missing`` skips the already-embedded ones.
        """
        raw = self._read_embed_value(_EVENT_EMBED_CURSOR_KV_KEY)
        if raw is not None and (not isinstance(raw, str) or not raw):
            logger.warning("event embedding derived cursor/policy invalid; restarting safe sweep")
        return raw if isinstance(raw, str) and raw else None

    def set_event_embed_cursor(self, imported_at: str) -> None:
        """Persist progress only after a safely completed page; never regress it."""
        previous = self.get_event_embed_cursor()
        if previous is None or imported_at > previous:
            self._write_embed_value(_EVENT_EMBED_CURSOR_KV_KEY, imported_at)

    def bump_event_embed_drain_counter(self) -> int:
        """Advance the reconciliation schedule under the single-slot executor."""
        raw = self._read_embed_value(_EVENT_EMBED_DRAIN_COUNTER_KV_KEY)
        if raw is not None and not (isinstance(raw, str) and raw.isdigit()):
            logger.warning("event embedding reconciliation counter invalid; restarting schedule")
        current = int(raw) if isinstance(raw, str) and raw.isdigit() else 0
        nxt = current + 1
        self._write_embed_value(_EVENT_EMBED_DRAIN_COUNTER_KV_KEY, str(nxt))
        return nxt

    def get_event_embed_chunk_policy(self) -> str | None:
        """The policy of the last clean sweep; failed reads are not missing state."""
        raw = self._read_embed_value(_EVENT_EMBED_CHUNK_POLICY_KV_KEY)
        if raw is not None and (not isinstance(raw, str) or not raw):
            logger.warning("event embedding derived cursor/policy invalid; restarting safe sweep")
        return raw if isinstance(raw, str) and raw else None

    def set_event_embed_chunk_policy(self, policy: str) -> None:
        """Record a clean sweep before retiring its checkpoint."""
        self._write_embed_value(_EVENT_EMBED_CHUNK_POLICY_KV_KEY, policy)

    def count_event_embedding_candidates_after(self, imported_at: str | None) -> int:
        """Embed-scope candidates (SQL legs) that arrived after ``imported_at``, all when ``None``; a COUNT, no rows."""
        filters: dict[str, object] = {
            "event_type": EventType.MESSAGE.value,
            "role": [MessageRole.USER.value, MessageRole.ASSISTANT.value],
            "content_text": {"op": "is_not_null"},
            "is_deleted": 0,
        }
        if imported_at is not None:
            filters["imported_at"] = {"op": "gt", "value": imported_at}
        return count_rows(self._state, TABLE_EVENT, filters)

    def get_event_embed_progress(self) -> dict[str, object] | None:
        """The last drain fire's per-page progress record; ``None`` when absent or unreadable."""
        raw = self._read_embed_value(_EVENT_EMBED_PROGRESS_KV_KEY)
        return cast(dict[str, object], raw) if isinstance(raw, dict) else None

    def set_event_embed_progress(self, progress: dict[str, object]) -> None:
        """Replace the drain progress record (telemetry; it never gates progress)."""
        self._write_embed_value(_EVENT_EMBED_PROGRESS_KV_KEY, progress)

    def get_event_embed_checkpoint(self) -> SweepCheckpoint | None:
        """Read typed disposable sweep progress through the existing state service."""
        return decode_checkpoint(self._read_embed_value("event_embed_sweep_checkpoint"))

    def get_event_embedding_exclusions(self) -> EventEmbeddingExclusions:
        """Read the writer's recorded exclusion map: an absent key is the empty map, a failed read raises naming the key."""
        return decode_exclusions(self._read_embed_value(EVENT_EMBEDDING_EXCLUSIONS_KV_KEY))

    def event_embedding_exclusion_map(self) -> EventEmbeddingExclusionMap:
        """The operator's read and replace of the exclusion map, bound to this repository's key-value store and event read."""
        return EventEmbeddingExclusionMap(
            read=lambda: self._read_embed_value(EVENT_EMBEDDING_EXCLUSIONS_KV_KEY),
            write=lambda record: self._write_embed_value(EVENT_EMBEDDING_EXCLUSIONS_KV_KEY, record),
            list_events_by_ids=self.list_events_by_ids,
        )

    def set_event_embed_checkpoint(
        self,
        checkpoint: SweepCheckpoint | None,
        *,
        expected: SweepCheckpoint | None,
    ) -> None:
        """Create/correct/clear only the expected generation under singleton custody.

        Matching expected state and a completed persistence envelope are the
        integrity pass condition. The installed ten-minute single-slot drain
        supplies serialization; clean-page/restart/completion smokes pin it.
        """
        current = self.get_event_embed_checkpoint()
        if current != expected:
            raise RuntimeError("event embedding checkpoint changed; stale generation refused")
        if checkpoint is None:
            result = self._state.key_values.delete_key_value(namespace=_EVENT_EMBED_CURSOR_KV_NAMESPACE, key="event_embed_sweep_checkpoint")
            if result.get("action_status") != "completed":
                raise RuntimeError(f"event embedding checkpoint retirement failed: {result.get('error')!r}")
        else:
            self._write_embed_value("event_embed_sweep_checkpoint", checkpoint.payload())
        logger.info("event embedding checkpoint transition: previous=%s current=%s", expected, checkpoint)

    def _read_embed_value(self, key: str) -> object:
        result = self._state.key_values.get_key_value(namespace=_EVENT_EMBED_CURSOR_KV_NAMESPACE, key=key)
        if result.get("action_status") != "completed":
            raise RuntimeError(f"event embedding KV read failed ({key}): {result.get('error')!r}")
        return (result.get("data") or {}).get("value")

    def _write_embed_value(self, key: str, value: object) -> None:
        result = self._state.key_values.set_key_value(namespace=_EVENT_EMBED_CURSOR_KV_NAMESPACE, key=key, value=value)
        if result.get("action_status") != "completed":
            raise RuntimeError(f"event embedding KV write failed ({key}): {result.get('error')!r}")

    def list_events_by_ids(self, event_ids: list[str]) -> list[dict[str, object]]:
        """Read live ``__event`` rows by id (the ANN join-back read).

        The raw ``id IN (...)`` becomes the sanctioned list → ``= ANY``
        grammar; ``is_deleted: 0`` is passed explicitly (``query_state``
        does not inject the soft-delete filter).
        """
        if not event_ids:
            return []
        return self._query(
            TABLE_EVENT,
            {"id": list(event_ids), "is_deleted": 0},
        )


__all__ = [
    "RELOAD_SAFE",
    "EventEmbeddingExclusionMap",
    "SessionLedgerSearchMixin",
    "project_event_window_row",
    "select_events_in_window",
]
