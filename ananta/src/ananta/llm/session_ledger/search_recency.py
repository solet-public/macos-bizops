"""Up to what time past messages can be found, said once with every search answer.

A message is searchable only after it was imported and then indexed, so an
empty answer about something recent means "not there yet", not "it never
happened".
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ananta.interfaces.llm_session_source_interface import PullingSourceMixin
from ananta.llm.session_ledger.event_embeddings import event_embedding_frontier
from ananta.llm.session_ledger.poll_budget import FILESYSTEM_POLL_KINDS
from ananta.llm.session_ledger.read import SessionUsageReader
from ananta.llm.session_ledger.registry import SessionSourceRegistry
from ananta.llm.session_ledger.types import CursorScope, IngestSourceKind

if TYPE_CHECKING:
    from ananta.llm.session_ledger.repository import SessionLedgerRepository


def build_search_recency(repository: SessionLedgerRepository, registry: SessionSourceRegistry, *, summaries: bool = False) -> dict[str, Any]:
    """Report the common time covered by ongoing imports and the message index."""
    times = _source_times(repository, registry)
    last_import = min(time for time in times if time) if times and all(times) else None
    caught_up, cursor, newest = event_embedding_frontier(repository)
    searchable_up_to = last_import
    if not caught_up:
        indexed = _utc_iso(cursor)
        searchable_up_to = min(last_import, indexed) if last_import and indexed else None
    note = _search_note(times, searchable_up_to, newest)
    if summaries:
        note += ", and separately generated summaries may lag the reported import and index time"
    return {"last_import_at": last_import, "messages_waiting_for_index": not caught_up, "searchable_up_to": searchable_up_to, "note": note + "."}


def _source_times(repository: SessionLedgerRepository, registry: SessionSourceRegistry) -> list[str | None]:
    """Read each ongoing source once, excluding snapshots and pushed history."""
    reader = SessionUsageReader(repository)
    times: list[str | None] = []
    for source in repository.list_sources():
        kind = source.source_kind
        if kind == IngestSourceKind.CHATGPT_EXPORT or not isinstance(registry.get_by_kind(kind), PullingSourceMixin):
            continue
        if kind in FILESYSTEM_POLL_KINDS:
            checkpoint = repository.read_cursor(source_id=source.id, scope=CursorScope.DISCOVERY)
            times.append(_utc_iso((checkpoint or {}).get("read_through")))
        else:
            times.append(_utc_iso(reader.newest_completed_import_start(source.id)))
    return times


def _search_note(times: list[str | None], searchable_up_to: str | None, newest: str | None) -> str:
    """Explain why a search may omit recent messages."""
    if not times:
        note = "Nothing new is being imported"
    elif newest is None:
        note = "No past message can be found yet"
    elif searchable_up_to:
        note = f"Messages written after {searchable_up_to} may not be found yet"
    elif not all(times):
        note = "At least one source has yet to finish its first walk, so the newest messages may be missing"
    else:
        note = "No past message can be found yet because indexing has yet to begin"
    return note


def _utc_iso(value: object) -> str | None:
    """A stored time as ISO-8601 with its offset; the ledger stores naive UTC."""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(moment, datetime):
        return None
    return (moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)).isoformat()
