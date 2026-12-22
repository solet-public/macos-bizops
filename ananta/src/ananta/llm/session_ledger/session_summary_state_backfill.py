"""Session summary-state backfill mixin for the session-ledger repository.

``__session.summary_state`` records each session's decided summary outcome
(``SessionSummaryState``); ``NULL`` means pending, so a new session is pending
without any writer and ``idx_session_summary_pending`` lists only the canonical
pending ones. The column starts ``NULL`` on every existing row. This operator
backfill decides the existing sessions, with precedence summarized over trivial
over excluded:

* **B1 summarized**: the session has a live ``__summary`` row. The live summary
  rows are walked once, their distinct session ids collected, and each page of
  100 ids is one ``update_state``.
* **B2 trivial**: ``summary_text`` is the drain's trivial sentinel, which the
  caller passes. One ``update_state``.
* **B3 excluded**: the session's source kind is ``agent_messaging``. One read of
  those source ids (without an ``is_deleted`` filter: a retired source's
  sessions keep its kind), then one ``update_state``.

A session whose source row is absent stays ``NULL``. Only live canonical rows
are decided; non-canonical and soft-deleted rows are left alone.

Idempotence replaces a marker: every statement moves only ``NULL`` to a value,
so a re-run changes nothing and running B1 first is what gives summarized its
precedence. ``dry_run`` (the default) writes nothing and returns the counts the
real run would change, precedence included. ``undo`` moves every
``summarized`` / ``trivial`` / ``excluded`` value back to ``NULL``, one
``update_state`` per value; ``errored`` is not this verb's to undo.
"""

from __future__ import annotations

import logging
from datetime import datetime

from ananta.llm.session_ledger.base import (
    SessionLedgerRepositoryBase,
    count_rows,
    walk_table,
)
from ananta.llm.session_ledger.schema import (
    TABLE_SESSION,
    TABLE_SOURCE,
    TABLE_SUMMARY,
    SessionSummaryState,
)
from ananta.llm.session_ledger.types import IngestSourceKind

RELOAD_SAFE = True

logger = logging.getLogger(__name__)

_SESSION_ID_PAGE = 100

_SUMMARY_WALK_CEILING = 1_000_000

_BACKFILLED_STATES = (
    SessionSummaryState.SUMMARIZED,
    SessionSummaryState.TRIVIAL,
    SessionSummaryState.EXCLUDED,
)


def _pending_filter() -> dict[str, object]:
    """Live canonical sessions with no decided state: the only rows a decide statement moves."""
    return {
        "is_deleted": 0,
        "canonical_external_session_id": {"op": "is_null"},
        "summary_state": {"op": "is_null"},
    }


class SessionLedgerSessionSummaryStateBackfillMixin(SessionLedgerRepositoryBase):
    """Operator backfill of ``__session.summary_state`` (see module docstring)."""

    __slots__ = ()

    def backfill_session_summary_states(
        self,
        *,
        trivial_sentinel: str,
        dry_run: bool = True,
        undo: bool = False,
    ) -> dict[str, object]:
        """Decide (or, with ``undo``, clear) every existing session's summary state.

        Returns ``{dry_run, undo, summarized, trivial, excluded}``: the rows
        moved per value, or with ``dry_run`` the rows the same call would move.
        """
        if undo:
            counts = self._clear_summary_states(dry_run=dry_run)
        elif dry_run:
            counts = self._count_undecided_summary_states(trivial_sentinel)
        else:
            counts = self._decide_summary_states(trivial_sentinel)
        logger.info(
            "backfill_session_summary_states: dry_run=%s undo=%s %s",
            dry_run,
            undo,
            counts,
        )
        return {"dry_run": dry_run, "undo": undo, **counts}

    def _decide_summary_states(self, trivial_sentinel: str) -> dict[str, int]:
        now = self._clock()
        summarized = sum(self._set_state(SessionSummaryState.SUMMARIZED, {"id": page}, now) for page in self._summarized_session_id_pages())
        trivial = self._set_state(
            SessionSummaryState.TRIVIAL,
            {"summary_text": trivial_sentinel},
            now,
        )
        excluded_source_ids = self._excluded_source_ids()
        excluded = (
            self._set_state(
                SessionSummaryState.EXCLUDED,
                {"source_id": excluded_source_ids},
                now,
            )
            if excluded_source_ids
            else 0
        )
        return {"summarized": summarized, "trivial": trivial, "excluded": excluded}

    def _set_state(
        self,
        state: SessionSummaryState,
        filters: dict[str, object],
        now: datetime,
    ) -> int:
        """One ``update_state``: pending rows matching ``filters`` move to ``state``."""
        return self._update(
            TABLE_SESSION,
            {**filters, **_pending_filter()},
            {"summary_state": state.value, "updated_at": now},
        )

    def _count_undecided_summary_states(self, trivial_sentinel: str) -> dict[str, int]:
        """What ``_decide_summary_states`` would move, without writing.

        B1 reads its pending rows page by page; B2 and B3 are counts less the
        rows an earlier rule claims first.
        """
        excluded_source_ids = set(self._excluded_source_ids())
        summarized = 0
        claimed_trivial = 0
        claimed_excluded_not_trivial = 0
        for page in self._summarized_session_id_pages():
            for row in self._query(TABLE_SESSION, {"id": page, **_pending_filter()}):
                summarized += 1
                is_trivial = row.get("summary_text") == trivial_sentinel
                claimed_trivial += int(is_trivial)
                claimed_excluded_not_trivial += int(
                    str(row["source_id"]) in excluded_source_ids and not is_trivial,
                )
        trivial_filter: dict[str, object] = {"summary_text": trivial_sentinel, **_pending_filter()}
        trivial = count_rows(self._state, TABLE_SESSION, trivial_filter) - claimed_trivial
        excluded = 0
        if excluded_source_ids:
            source_filter: dict[str, object] = {"source_id": sorted(excluded_source_ids)}
            excluded_all = count_rows(
                self._state,
                TABLE_SESSION,
                {**source_filter, **_pending_filter()},
            )
            excluded_trivial = count_rows(
                self._state,
                TABLE_SESSION,
                {**source_filter, **trivial_filter},
            )
            excluded = excluded_all - excluded_trivial - claimed_excluded_not_trivial
        return {"summarized": summarized, "trivial": trivial, "excluded": excluded}

    def _clear_summary_states(self, *, dry_run: bool) -> dict[str, int]:
        """Undo: every value this verb writes back to ``NULL``, one statement per value."""
        now = self._clock()
        counts: dict[str, int] = {}
        for state in _BACKFILLED_STATES:
            filters: dict[str, object] = {"summary_state": state.value}
            counts[state.value] = (
                count_rows(self._state, TABLE_SESSION, filters)
                if dry_run
                else self._update(
                    TABLE_SESSION,
                    filters,
                    {"summary_state": None, "updated_at": now},
                )
            )
        return counts

    def _summarized_session_id_pages(self) -> list[list[str]]:
        """The distinct session ids of every live summary row, in pages of 100."""
        session_ids = sorted(
            {
                str(row["session_id"])
                for row in walk_table(
                    self._state,
                    TABLE_SUMMARY,
                    {},
                    ceiling=_SUMMARY_WALK_CEILING,
                    reason=("one row per summary chunk, a small multiple of the summarized session count (17,081 live rows measured 2026-12-01)."),
                )
            },
        )
        return [session_ids[start : start + _SESSION_ID_PAGE] for start in range(0, len(session_ids), _SESSION_ID_PAGE)]

    def _excluded_source_ids(self) -> list[str]:
        """Every source id of an excluded kind, retired sources included (sources are few)."""
        return sorted(
            str(row["id"])
            for row in self._query(
                TABLE_SOURCE,
                {"source_kind": IngestSourceKind.AGENT_MESSAGING.value},
            )
        )


__all__ = [
    "RELOAD_SAFE",
    "SessionLedgerSessionSummaryStateBackfillMixin",
]
