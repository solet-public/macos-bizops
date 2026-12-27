"""The answers a smoke plants in ``StubStateService``, and the call record."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class RecordedCall:
    sql: str
    params: list[object]


@dataclass
class PlantedAnswers:
    """The planted answers and the functions that plant and read them."""

    calls: list[RecordedCall] = field(default_factory=list)
    select_responses: list[tuple[str, list[dict[str, object]]]] = field(default_factory=list)
    # Filter-aware planted responses for the typed ``query_state`` /
    # ``query_ordered`` shims: ``(table, when, rows)`` where ``when`` is an
    # optional ``filters -> bool`` predicate (first match wins). Lets a smoke
    # distinguish two queries against the SAME table by their filters — e.g. the
    # session-upsert keystone's existing-row read (source_id/external_session_id)
    # vs its canonical resolve (canonical_external_session_id IS NULL).
    query_responses: list[tuple[str, Any, list[dict[str, object]]]] = field(default_factory=list)
    fetch_one_responses: list[tuple[Any, dict[str, object] | None]] = field(default_factory=list)
    _update_rows_affected: int = 1
    _delete_rows_affected: int = 1
    _acquire_lease_result: bool = True
    _upsert_inserted_result: bool = True
    # Controllable scalar for the ``max_value`` aggregate stub (append_event's
    # ``_next_sequence`` MAX(sequence) read). None = empty set → first sequence 1.
    _max_value_result: object | None = None
    # Controllable scalar for the ``count`` aggregate stub (the reset verbs'
    # null-external_id precondition guard + count_rows_per_table). Default 0 =
    # no null-external_id events, so the reset guard passes.
    _count_result: int = 0
    # Matcher-keyed FAILURE injection for ``upsert_state`` (2026-08-06,
    # session-ledger duplicate-external_id fix): distinct from
    # ``_upsert_inserted_result``, which only models the CLEAN "conflict fired,
    # DO NOTHING" outcome (still ``action_status: completed``). This models a
    # genuine provider-level failure envelope (``action_status: failed``) for
    # ONE matched record — e.g. a unique-constraint violation on a DIFFERENT,
    # untargeted index the caller's ``ON CONFLICT`` clause doesn't cover — so a
    # smoke can prove the repository's specific-error handling without a real
    # Postgres connection. ``(table, when, error_message)``; first match wins.
    upsert_failures: list[tuple[str, Any, str]] = field(default_factory=list)

    def add_upsert_failure(
        self,
        table: str,
        when: Any,
        error_message: str,
    ) -> None:
        """Queue a FAILED ``upsert_state`` envelope for the first record
        matching ``when(record) -> bool`` on ``table``. Never fires for a
        non-matching record — those still hit the normal
        ``_upsert_inserted_result`` path."""
        self.upsert_failures.append((table, when, error_message))

    def _match_upsert_failure(
        self,
        table_name: str,
        record: dict[str, object],
    ) -> dict[str, Any] | None:
        """Split out of ``upsert_state`` to keep it under the radon-cc
        threshold — the first queued ``upsert_failures`` entry matching
        ``table_name`` + ``when(record)``, rendered as a FAILED envelope, or
        ``None`` if nothing matches."""
        for fail_table, when, error_message in self.upsert_failures:
            if fail_table != table_name:
                continue
            if when is None or when(record):
                return {
                    "action_status": "failed",
                    "data": {},
                    "actions": [],
                    "error": error_message,
                    "timestamp": "",
                }
        return None

    def add_select_response(self, sql_fragment: str, rows: list[dict[str, object]]) -> None:
        """Queue a canned SELECT response keyed by a substring of the SQL."""
        self.select_responses.append((sql_fragment, list(rows)))

    def add_query_response(
        self,
        table: str,
        rows: list[dict[str, object]],
        *,
        when: Any = None,
    ) -> None:
        """Queue a filter-aware ``query_state`` / ``query_ordered`` response.

        ``table`` is the bare table name (e.g. ``"session"``); ``when`` is an
        optional ``filters -> bool`` predicate so a smoke can target one of two
        queries against the same table by inspecting its filters (first match
        wins). Checked before the substring ``select_responses``.
        """
        self.query_responses.append((table, when, list(rows)))

    def add_fetch_one_response(
        self,
        matcher: Any,
        response: dict[str, object] | None,
    ) -> None:
        """Queue a canned fetch_one response keyed by a (sql, params)->bool matcher."""
        self.fetch_one_responses.append((matcher, response))

    def set_update_rows_affected(self, rows_affected: int) -> None:
        """Override the rows-affected reported by ``update_state`` (CAS-miss tests)."""
        self._update_rows_affected = rows_affected

    def set_delete_rows_affected(self, rows_affected: int) -> None:
        """Override the rows-affected reported by ``delete_records``."""
        self._delete_rows_affected = rows_affected

    def set_acquire_lease_result(self, acquired: bool) -> None:
        """Override the verdict reported by ``acquire_lease`` (not-acquired tests)."""
        self._acquire_lease_result = acquired

    def set_upsert_inserted_result(self, inserted: bool) -> None:
        """Override the ``inserted`` verdict reported by ``upsert_state`` DO-NOTHING.

        ``False`` models the partial-unique conflict firing (Phase 1 loser),
        so the session-upsert keystone falls through to its Phase-2 demotion.
        """
        self._upsert_inserted_result = inserted

    def set_max_value_result(self, value: object | None) -> None:
        """Override the scalar returned by the ``max_value`` aggregate stub."""
        self._max_value_result = value

    def set_count_result(self, value: int) -> None:
        """Override the scalar returned by the ``count`` aggregate stub."""
        self._count_result = value

    def _planted_records(
        self,
        namespace: str,
        table: object,
        filters: dict[str, object] | None = None,
    ) -> dict[str, Any]:
        return {
            "action_status": "completed",
            "data": {"records": self._planted_rows(namespace, table, filters)},
            "actions": [],
            "error": None,
            "timestamp": "",
        }

    def _planted_rows(
        self,
        namespace: str,
        table: object,
        filters: dict[str, object] | None = None,
    ) -> list[dict[str, object]]:
        """Return planted rows for ``namespace__table`` (the raw list, no envelope).

        Shared by the autocommit ``query_state`` / ``query_ordered`` envelope
        shims AND the typed ``StubTransaction.query_state`` (which returns the
        list directly). Records the access so call-count assertions still work.
        Filter-aware ``query_responses`` (matched on bare table + an optional
        ``filters`` predicate) take precedence over the substring
        ``select_responses``.
        """
        needle = f"{namespace}__{table}"
        self.calls.append(RecordedCall(sql=f"query {needle}", params=[]))
        for resp_table, when, rows in self.query_responses:
            if resp_table == table and (when is None or when(filters or {})):
                return list(rows)
        for fragment, rows in self.select_responses:
            if needle in fragment:
                return list(rows)
        return []
