"""Delete the solet's copy of conversations nobody has continued for a number of days.

Without a number of days nothing is deleted: a solet keeps every conversation. No
schedule calls this. A conversation is one external session, with every row that other
sources added for it; it goes as a whole, and only when all its rows are old enough.

An importer may be writing old events into a conversation, so deleting holds the polling
lease of each of its sources; a conversation whose source is being read is left for the next
call. A pushed import takes no lease.

The read cursors stay, so an unchanged source file is not imported again. A conversation
that is continued later starts with its new events only.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from ananta.core.domain.timestamps import to_naive_utc
from ananta.core.services.call_context import CallContext
from ananta.llm.session_ledger.event_embeddings import EVENT_MAX_CHUNKS, event_chunk_external_id
from ananta.llm.session_ledger.schema import (
    EVENT_VECTOR_NAMESPACE,
    SUMMARY_VECTOR_NAMESPACE,
    TABLE_ACTIVE_LEASE,
    TABLE_ATTACHMENT,
    TABLE_EVENT,
    TABLE_SESSION,
    TABLE_SESSION_LABEL_CLEAR,
    TABLE_SESSION_SOURCE_KIND,
    TABLE_SUMMARY,
    TABLE_TOOL_CALL,
)
from ananta.llm.session_ledger.types import EventType
from ananta.services.session_ledger_service.blob_reclaim import EventTextBlobReclaimer
from ananta.services.session_ledger_service.enforcement import assert_operator_principal
from ananta.services.session_ledger_service.interfaces.public import SessionLedgerOldConversationsAPI

if TYPE_CHECKING:
    from pathlib import Path

    from ananta.interfaces.state_management_interface import StateManagementInterface
    from ananta.interfaces.vector_service_interface import VectorServiceInterface
    from ananta.llm.session_ledger.blob_adapter import SessionLedgerBlobAdapter
    from ananta.llm.session_ledger.polling_driver import PollingLeaseHandle
    from ananta.llm.session_ledger.repository import SessionLedgerRepository

BUDGET_SECONDS: Final[float] = 60.0
_PAGE: Final[int] = 100
_BY_SESSION: Final = (TABLE_TOOL_CALL, TABLE_ACTIVE_LEASE, TABLE_SESSION_LABEL_CLEAR)


class OldConversations:
    """The conversations whose newest event is older than ``cutoff``."""

    def __init__(
        self,
        repository: SessionLedgerRepository,
        vectors: VectorServiceInterface | None,
        texts: EventTextBlobReclaimer | None,
        cutoff: datetime,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repository = repository
        self._vectors = vectors
        self._texts = texts
        # The columns hold naive UTC; an aware value is read in the database session's zone.
        self._old: dict[str, object] = {"op": "lt", "value": to_naive_utc(cutoff)}
        self._clock = clock
        self._counts = {"conversations": 0, "events": 0, "texts": 0, "text_bytes": 0}
        # By source id; None where the importer holds the lease.
        self._leases: dict[str, PollingLeaseHandle | None] = {}

    def _pages(self, table: str, filters: dict[str, object], column: str) -> Iterator[list[dict[str, object]]]:
        """Pages in order; the next one starts behind the last row, deleted or not."""
        after: tuple[object, ...] | None = None
        while True:
            rows = self._repository._query_ordered(table, filters=filters, order_by=[[column, "asc"], ["id", "asc"]], limit=_PAGE, after=after)
            if rows:
                yield rows
            if len(rows) < _PAGE:
                return
            after = (rows[-1][column], rows[-1]["id"])

    def _old_conversations(self) -> Iterator[list[dict[str, object]]]:
        """Each old conversation: the rows other sources added, then its main row."""
        for page in self._pages(TABLE_SESSION, {"canonical_external_session_id": {"op": "is_null"}, "last_event_at": self._old}, "last_event_at"):
            for main in page:
                same = {"vendor": main["vendor"], "external_session_id": main["external_session_id"]}
                added = [row for rows in self._pages(TABLE_SESSION, {**same, "canonical_external_session_id": {"op": "is_not_null"}}, "created_at") for row in rows]
                old = [row for rows in self._pages(TABLE_SESSION, {**same, "last_event_at": self._old}, "created_at") for row in rows]
                if len(old) == len(added) + 1:
                    yield [*added, main]

    def preview(self) -> dict[str, Any]:
        """How many would go, counted for as long as the budget lasts."""
        deadline = self._clock() + BUDGET_SECONDS
        for rows in self._old_conversations():
            self._counts["conversations"] += 1
            self._counts["events"] += sum(int(str(row["event_count"] or 0)) for row in rows)
            if self._clock() >= deadline:
                return {"status": "preview", "counted_all": False, **self._counts}
        return {"status": "preview", "counted_all": True, **self._counts}

    def delete(self) -> dict[str, Any]:
        """Delete from the oldest on until none is left or the budget is used up."""
        deadline = self._clock() + BUDGET_SECONDS
        self._counts["being_read"] = 0
        try:
            for rows in self._old_conversations():
                if not self._delete_conversation(rows, deadline):
                    return {"status": "goes_on", **self._counts}
                if self._clock() >= deadline:
                    return {"status": "goes_on", **self._counts}
        finally:
            for lease in self._leases.values():
                if lease is not None:
                    self._repository.release_polling_lease(lease)
            self._leases.clear()
        return {"status": "goes_on" if self._counts["being_read"] else "done", **self._counts}

    def _delete_conversation(self, rows: list[dict[str, object]], deadline: float) -> bool:
        """Delete one conversation, or leave it while a source is read; False when the time ran out."""
        if not self._hold(rows):
            self._counts["being_read"] += 1
            return True
        for row in rows:
            if not self._delete_events(str(row["id"]), deadline):
                return False
        gone = [self._delete_session(str(row["id"])) for row in rows]
        self._counts["conversations"] += gone[-1]
        return True

    def _hold(self, rows: list[dict[str, object]]) -> bool:
        """Take the polling lease of each source of a conversation; False when one is being read."""
        sources = {str(row["source_id"]) for row in rows}
        for source_id in sources - self._leases.keys():
            # A removed source has no lease and nobody reads it.
            if self._repository.get_source(source_id) is not None:
                self._leases[source_id] = self._repository.try_acquire_polling_lease(source_id)
        return all(self._leases.get(source_id, True) for source_id in sources)

    def _delete_events(self, session_id: str, deadline: float) -> bool:
        """The old events of one row; False when the time ran out first."""
        for page in self._pages(TABLE_EVENT, {"session_id": session_id, "event_at": self._old}, "sequence"):
            ids = [str(row["id"]) for row in page]
            messages = [str(row["id"]) for row in page if row["event_type"] == EventType.MESSAGE.value]
            # The event row goes last: while it is there, a stopped run finds the rest again.
            self._delete_vectors(EVENT_VECTOR_NAMESPACE, [event_chunk_external_id(event_id, index) for event_id in messages for index in range(EVENT_MAX_CHUNKS)])
            self._repository._delete(TABLE_ATTACHMENT, {"event_id": ids}, soft=False)
            self._counts["events"] += self._repository._delete(TABLE_EVENT, {"id": ids}, soft=False)
            self._delete_texts([str(row["content_blob_id"]) for row in page if row["content_blob_id"]])
            if self._clock() >= deadline:
                return False
        return True

    def _delete_session(self, session_id: str) -> int:
        """Delete one row and what hangs on it: 1, or 0 when the conversation went on meanwhile."""
        if self._repository._query_ordered(TABLE_EVENT, filters={"session_id": session_id}, order_by=[["sequence", "asc"], ["id", "asc"]], limit=1):
            return 0
        for page in self._pages(TABLE_SUMMARY, {"session_id": session_id}, "chunk_index"):
            self._delete_vectors(SUMMARY_VECTOR_NAMESPACE, [str(row["embedding_vector_id"]) for row in page if row["embedding_vector_id"]])
            self._repository._delete(TABLE_SUMMARY, {"id": [row["id"] for row in page]}, soft=False)
        for table in _BY_SESSION:
            self._repository._delete(table, {"session_id": session_id}, soft=False)
        self._repository._delete(TABLE_SESSION_SOURCE_KIND, {"canonical_session_id": session_id}, soft=False)
        # A new event moves last_event_at first, so a conversation that goes on right now keeps its row.
        return self._repository._delete(TABLE_SESSION, {"id": session_id, "last_event_at": self._old}, soft=False)

    def _delete_vectors(self, namespace: str, external_ids: list[str]) -> None:
        if self._vectors is None or not external_ids:
            return
        result = self._vectors.delete_by_external_ids(namespace=namespace, external_ids=external_ids)
        if result.get("action_status") != "completed":
            raise RuntimeError(f"search entries not deleted in {namespace}: {result.get('error')!r}")

    def _delete_texts(self, blob_ids: list[str]) -> None:
        if self._texts is None or not blob_ids:
            return
        counts = self._texts.reclaim(blob_ids)
        self._counts["texts"] += counts["deleted_count"]
        self._counts["text_bytes"] += counts["deleted_bytes"]


def cutoff_for(older_than_days: object, now: datetime | None = None) -> datetime:
    """The instant ``older_than_days`` full days ago."""
    if isinstance(older_than_days, bool) or not isinstance(older_than_days, int) or older_than_days < 1:
        raise ValueError(f"older_than_days must be a whole number of days, 1 or more, not {older_than_days!r}")
    return (now or datetime.now(UTC)) - timedelta(days=older_than_days)


class SessionLedgerOldConversationsMixin(SessionLedgerOldConversationsAPI):
    """The verb; the full contract is on the ABC in ``interfaces/public.py``."""

    __slots__ = ()

    _repository: SessionLedgerRepository
    _state_service: StateManagementInterface
    _blob_adapter: SessionLedgerBlobAdapter
    _vector_service: VectorServiceInterface | None
    _history_archive: Path | None

    def delete_old_conversations(self, older_than_days: int | None = None, confirm: bool = False, *, call_context: CallContext | None = None) -> dict[str, Any]:
        """Count, or delete for good, the conversations not continued for ``older_than_days`` days."""
        assert_operator_principal(call_context, "delete_old_conversations")
        if type(confirm) is not bool:
            raise TypeError("confirm must be a boolean")
        if older_than_days is None:
            return {"status": "keeps_everything"}
        cutoff = cutoff_for(older_than_days)
        if self._history_archive is not None and self._history_archive.is_dir() and any(self._history_archive.iterdir()):
            return {"status": "kept_by_archive", "archive": str(self._history_archive)}
        blobs = self._blob_adapter.blob_storage_service
        root = blobs.get_blob_store_root()
        texts = None if root is None else EventTextBlobReclaimer(state=self._state_service, blobs=blobs, blob_root=root)
        old = OldConversations(self._repository, self._vector_service, texts, cutoff)
        return {"cutoff": cutoff.isoformat(), **(old.delete() if confirm else old.preview())}


__all__ = ["OldConversations", "SessionLedgerOldConversationsMixin", "cutoff_for"]
