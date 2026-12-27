"""Whether past conversations still arrive whole and stay searchable.

The bridge's own health says that the platform serves. It stays ``healthy``
while the search index stands still or a session file cannot be read, so this is
a verdict of its own, for the operator health read and the coverage read. It
only reads and it holds nothing up.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from ananta.llm.session_ledger.base import count_rows
from ananta.llm.session_ledger.schema import TABLE_IMPORT_BATCH
from ananta.llm.session_ledger.session_failures import TABLE_SESSION_FAILURE
from ananta.llm.session_ledger.types import ImportBatchStatus

if TYPE_CHECKING:
    from ananta.llm.session_ledger.repository import SessionLedgerRepository

# The drain fires every ten minutes and records every page. A day without a page
# while a message has waited for a day is neither pacing nor a night's sleep.
INDEX_STALL_AFTER: Final[timedelta] = timedelta(hours=24)


def build_history_health(repository: SessionLedgerRepository, *, index_bound: bool, now: datetime | None = None) -> dict[str, Any]:
    """Unreadable sessions, failed imports and the index's standstill, as counts and a verdict.

    ``index_stalled`` is ``None`` in a profile without an embedder or a vector
    store: nothing indexes there, so nothing can stand still. FAILED import
    batches are history and never leave, so they are counted and not judged.
    """
    clock = now or datetime.now(UTC)
    last_progress = (repository.get_event_embed_progress() or {}).get("updated_at")
    waiting = _oldest_waiting(repository) if index_bound and _older(last_progress, clock) else None
    stalled = waiting is not None and _older(waiting, clock)
    failed_sessions = count_rows(repository._state, TABLE_SESSION_FAILURE, {"status": "failed", "is_current": True, "is_deleted": 0})
    problems = []
    if stalled:
        problems.append(f"the search index has made no progress since {last_progress or 'it was set up'}; messages that arrived since {waiting} are waiting for it")
    if failed_sessions:
        problems.append(f"{failed_sessions} session file(s) could not be read; their conversations are missing or cut short in the history")
    return {
        "healthy": not problems,
        "problems": problems,
        "index_stalled": stalled if index_bound else None,
        "last_index_progress_at": last_progress,
        "failed_sessions": failed_sessions,
        "failed_import_batches": count_rows(repository._state, TABLE_IMPORT_BATCH, {"status": ImportBatchStatus.FAILED.value, "is_deleted": 0}),
    }


def _oldest_waiting(repository: SessionLedgerRepository) -> str | None:
    """Read the first arrival strictly beyond the drain's timestamp."""
    cursor = repository.get_event_embed_cursor()
    after = ((datetime.fromisoformat(cursor) + timedelta(microseconds=1)).isoformat(), "") if cursor is not None else None
    rows = repository.list_event_embedding_candidates(limit=1, after=after, order_column="imported_at", ascending=True)
    return str(rows[0]["imported_at"]) if rows else None


def _older(moment: object, now: datetime) -> bool:
    """True when ``moment`` lies further back than the limit, or was never recorded. A naive time is UTC."""
    if not isinstance(moment, str):
        return True
    parsed = datetime.fromisoformat(moment)
    return now - (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)) > INDEX_STALL_AFTER
