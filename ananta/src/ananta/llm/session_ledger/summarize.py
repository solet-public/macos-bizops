"""Summarize domain mixin for the session-ledger repository.

W5.O cycle 8 §3.7 (with C5 fold: ``mark_session_summary_text`` is here per
KB-article 03 coherence — all 4 summary-write paths cluster together).

SQL-lockdown (summarize slice): all four paths are off raw SQL onto the
``StateManagementInterface`` typed primitives — autocommit ``_update`` /
``_delete`` and the typed-txn ``write_state`` / ``query_state`` /
``update_state`` ops. The single correlated ``MAX(chunk_index)`` SQL subquery
guard in ``persist_summary`` is recomputed in Python from an in-txn read (the
state-interface grammar cannot emit ``COALESCE((SELECT MAX(...)))``); it is
equivalent under single-writer-per-session (the serial action-queue / cron
summarize path — same fence the ingest slice documents).

Summary state: every writer of a summary row or of the trivial sentinel sets
``__session.summary_state`` in the same write as the fact it records
(``persist_summary`` → ``summarized``, ``mark_session_summary_text`` with a
state → that state, ``overwrite_summary_text_for_codex_stage1`` → ``NULL``), so
the drain's pending read (``list_pending_summary_sessions``) only meets the
sessions still undecided. ``park_session_summary_error`` and
``reset_errored_summary_states`` set a session aside after a failed summary
attempt and return it to pending once a day.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import cast

from ananta.core.domain.enums import ActionStatus
from ananta.interfaces.state_service_protocol import StateServiceProtocol
from ananta.llm.session_ledger.base import LedgerRepositoryError, SessionLedgerRepositoryBase
from ananta.llm.session_ledger.schema import (
    ID_PREFIX_SUMMARY,
    NAMESPACE,
    TABLE_SESSION,
    TABLE_SUMMARY,
    SessionSummaryState,
)
from ananta.llm.session_ledger.shared import _new_id, _strip_nuls

RELOAD_SAFE = True

logger = logging.getLogger(__name__)

# Key-value key (namespace ``session_ledger``) holding when the errored sessions
# were last returned to pending; an absent key counts as older than a day.
_ERRORED_RESET_KEY = "ledger_summarize_errored_reset_at"
_ERRORED_RESET_INTERVAL = timedelta(hours=24)


class SessionLedgerSummarizeMixin(SessionLedgerRepositoryBase):
    """Summarize domain mixin: the summary write and read paths and the summary-state writes."""

    __slots__ = ()

    def overwrite_summary_text_for_codex_stage1(
        self,
        *,
        session_id: str,
        new_summary_text: str,
    ) -> None:
        """Replace ``__session.summary_text`` and hard-delete stale ``__summary`` chunk0.

        Two AUTOCOMMIT writes (NOT one transaction): the typed-txn surface
        (``StateTransaction``) exposes no delete op, and the chunk0 removal must
        be a HARD delete — Postgres UNIQUE indexes ignore ``is_deleted``, so a
        soft-delete would leave a zombie chunk0 row that blocks the caller's
        chunk0 re-insert with a ``UniqueViolation``. The lost atomicity is
        acceptable on recoverability grounds: the sole caller
        (``SessionLedgerService._lift_stage1_candidates``) is an operator-gated,
        cron-paused rewrite that re-pushes a fresh chunk0 immediately after this
        call and is idempotent on re-run — a partial failure (UPDATE done but
        DELETE not, or vice versa) is fully repaired by re-invoking the lift
        verb. The UPDATE keeps the original ``is_deleted = 0`` guard; the hard
        DELETE matches the original ``WHERE session_id AND chunk_index = 0`` (no
        ``is_deleted`` filter — chunk0 is removed whether live or soft-deleted).

        The UPDATE also clears ``summary_state`` to ``NULL`` (pending): the
        caller's chunk0 re-push sets it back to ``summarized`` through
        ``persist_summary``. A crash between the two writes leaves a pending
        session beside a live chunk0, which the drain's pending read heals.
        """
        clean_summary = _strip_nuls(new_summary_text)
        now = self._clock()
        self._update(
            TABLE_SESSION,
            {"id": session_id, "is_deleted": 0},
            {"summary_text": clean_summary, "summary_state": None, "updated_at": now},
        )
        self._delete(
            TABLE_SUMMARY,
            {"session_id": session_id, "chunk_index": 0},
            soft=False,
        )

    def persist_summary(
        self,
        *,
        session_id: str,
        chunk_index: int,
        summary_text: str,
        embedding_vector_id: str,
        generated_by_client_id: str,
        generated_at: datetime,
    ) -> str:
        """Insert one session_ledger__summary row. Returns the new ``sum_...`` id.

        One transaction: INSERT the chunk, then keep ``__session.summary_text``
        tracking the LATEST chunk. The original guard
        ``summary_text IS NULL OR %(chunk_index)s >= COALESCE((SELECT
        MAX(chunk_index) FROM __summary WHERE session_id AND is_deleted=0), -1)``
        is recomputed in Python: read the live chunk set + the session row, then
        fire the denorm UPDATE iff the session's ``summary_text`` is still NULL
        OR this chunk is the highest-indexed one. The correlated subquery ran
        AFTER the INSERT, but in-txn read-visibility of the just-written row does
        NOT change the boolean — its ``chunk_index`` value is exactly
        ``chunk_index``, so ``chunk_index >= MAX`` reduces to ``chunk_index >=
        MAX(existing)`` either way. Equivalent under single-writer-per-session.

        The same transaction sets ``summary_state`` to ``summarized`` for every
        chunk, in the one session update: with the denorm when it fires, alone
        when it does not (a lower chunk arriving after a higher one).
        """
        summary_id = _new_id(ID_PREFIX_SUMMARY)
        now = self._clock()
        clean_summary_text = _strip_nuls(summary_text) or ""
        with self._state.transactional() as txn:
            # ``summary_text`` is passed as a plain str; datetimes go RAW through
            # the typed-txn serializer (the F1 TZ seam), not ``_naive_utc``.
            txn.write_state(
                NAMESPACE,
                {
                    "table": TABLE_SUMMARY,
                    "record": cast(StateServiceProtocol, self._state).fields.prepare_record(
                        NAMESPACE,
                        TABLE_SUMMARY,
                        {
                            "id": summary_id,
                            "namespace": NAMESPACE,
                            "session_id": session_id,
                            "chunk_index": chunk_index,
                            "summary_text": clean_summary_text,
                            "embedding_vector_id": embedding_vector_id,
                            "generated_at": generated_at,
                            "generated_by_client_id": generated_by_client_id,
                            "created_at": now,
                            "updated_at": now,
                        },
                    ),
                },
            )
            chunks = txn.query_state(
                NAMESPACE,
                {
                    "table": TABLE_SUMMARY,
                    "filters": {"session_id": session_id, "is_deleted": 0},
                },
            )
            max_chunk = max(
                (int(cast(int, row["chunk_index"])) for row in chunks),
                default=-1,
            )
            # The original UPDATE's WHERE is just ``id = %s`` (no is_deleted) +
            # the OR guard; read the session the same way to evaluate the NULL arm.
            sessions = txn.query_state(
                NAMESPACE,
                {"table": TABLE_SESSION, "filters": {"id": session_id}},
            )
            summary_text_is_null = bool(sessions) and sessions[0].get("summary_text") is None
            updates: dict[str, object] = {"summary_state": SessionSummaryState.SUMMARIZED.value, "updated_at": now}
            if summary_text_is_null or chunk_index >= max_chunk:
                updates["summary_text"] = clean_summary_text
            txn.update_state(
                NAMESPACE,
                {"table": TABLE_SESSION, "filters": {"id": session_id}},
                updates,
            )
        return summary_id

    def list_summaries_by_external_ids(
        self,
        embedding_vector_ids: list[str],
    ) -> list[dict[str, object]]:
        """Read summary rows whose ``embedding_vector_id`` is in the input list.

        The raw ``embedding_vector_id IN (...)`` becomes the sanctioned list →
        ``= ANY`` grammar; ``is_deleted: 0`` is passed explicitly (``query_state``
        does not inject the soft-delete filter). The primitive returns ``SELECT
        *`` — a superset of the columns the caller (``search``) reads, which is
        harmless.
        """
        if not embedding_vector_ids:
            return []
        return self._query(
            TABLE_SUMMARY,
            {"embedding_vector_id": list(embedding_vector_ids), "is_deleted": 0},
        )

    def mark_session_summary_text(
        self,
        *,
        session_id: str,
        summary_text: str,
        summary_state: SessionSummaryState | None = None,
    ) -> None:
        """Force-set ``session.summary_text`` without inserting a summary chunk.

        Used by the M6 auto-summarize cron to mark trivial sessions
        (operator ruling 2026-06-01) so ``list_quiescent_sessions`` stops
        re-picking them. C5 fold: this lives in Summarize (not Ingest) per
        KB-article 03 coherence — ``summary_text`` is a Summarize-domain
        concept across all four origin paths.

        Without ``summary_state`` the original guard ``WHERE id = %s AND
        summary_text IS NULL`` maps to the ``{"op": "is_null"}`` filter grammar
        (a write-once compare-and-set: a row whose ``summary_text`` is already
        set matches 0 rows and is left untouched) and no state is written. With
        it (the drain passes ``trivial``) the same update writes the state, and
        the write-once guard moves to ``summary_state IS NULL``: the decision
        lands over a seeded ``summary_text`` and never over a decided session.
        The rows-affected count is discarded.
        """
        now = self._clock()
        filters: dict[str, object] = {"id": session_id, "summary_text": {"op": "is_null"}}
        updates: dict[str, object] = {"summary_text": _strip_nuls(summary_text), "updated_at": now}
        if summary_state is not None:
            filters = {"id": session_id, "summary_state": {"op": "is_null"}}
            updates["summary_state"] = summary_state.value
        self._update(TABLE_SESSION, filters, updates)

    def park_session_summary_error(self, session_id: str) -> int:
        """Set a pending session aside as ``errored`` after its summary attempt raised.

        One update under ``summary_state IS NULL``, so a decided session is
        never overwritten. The pending read skips an errored session until
        :meth:`reset_errored_summary_states` returns it to pending. Returns the
        rows changed (0 when the session was already decided).
        """
        return self._update(
            TABLE_SESSION,
            {"id": session_id, "summary_state": {"op": "is_null"}},
            {"summary_state": SessionSummaryState.ERRORED.value, "updated_at": self._clock()},
        )

    def reset_errored_summary_states(self) -> int:
        """Return every ``errored`` session to pending, at most once a day.

        Does nothing while the key-value key ``ledger_summarize_errored_reset_at``
        is under 24 hours old; an absent or unreadable stamp counts as older, so
        the first drain resets. Otherwise one update moves every ``errored``
        session to ``NULL``, then the key is written, so a failed update leaves
        the key as it was. Returns the sessions moved (0 when not yet due).
        """
        now = self._clock()
        stamp = self._read_errored_reset_stamp()
        if stamp is not None and now - stamp < _ERRORED_RESET_INTERVAL:
            return 0
        moved = self._update(
            TABLE_SESSION,
            {"summary_state": SessionSummaryState.ERRORED.value},
            {"summary_state": None, "updated_at": now},
        )
        result = self._state.key_values.set_key_value(namespace=NAMESPACE, key=_ERRORED_RESET_KEY, value=now.isoformat())
        if result.get("action_status") != ActionStatus.COMPLETED.value:
            raise LedgerRepositoryError(f"errored summary reset: key write failed: {result.get('error')!r}")
        logger.info("errored summary reset: %d session(s) returned to pending", moved)
        return moved

    def _read_errored_reset_stamp(self) -> datetime | None:
        """When the errored sessions were last reset, or ``None`` when absent or unreadable."""
        result = self._state.key_values.get_key_value(namespace=NAMESPACE, key=_ERRORED_RESET_KEY)
        if result.get("action_status") != ActionStatus.COMPLETED.value:
            raise LedgerRepositoryError(f"errored summary reset: key read failed: {result.get('error')!r}")
        data = result.get("data")
        value = data.get("value") if isinstance(data, dict) else None
        try:
            stamp = datetime.fromisoformat(value) if isinstance(value, str) else None
        except ValueError:
            stamp = None
        if stamp is None and value is not None:
            logger.warning("errored summary reset: unreadable stamp %r counts as older than a day", value)
        return stamp


__all__ = ["RELOAD_SAFE", "SessionLedgerSummarizeMixin"]
