"""Delete messages that were delivered and read, with their delivery records.

Part of ``delete_old_records``. A role message is proved read by ``consumed``. A thread
message is proved read by a direct pickup that ended ``inbox_returned`` or by a consumed
direct-wake row. A message without proof stays, and so do its records. Role read pages go
by their age with their items. Threads, covered marks and read watermarks stay.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from platform_health_plugin.guard_support import _unwrap_response

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateTransaction
    from ananta.services.state_service import StateService

_PLUGIN: Final[str] = "agent_messaging_plugin"
_PAGE: Final[int] = 100


class UncheckedError(RuntimeError):
    """A record that may name a row could not be read, so the row stays."""


@dataclass(frozen=True)
class _Source:
    """The table whose old rows lead to what goes."""

    namespace: str
    table: str
    where: dict[str, object]
    of_messages: str | None = None  # The message table that must be installed too.


_ROLE: Final = _Source("core", "agent_role_message", {"consumed": True})
_PICKUPS: Final = _Source(_PLUGIN, "delivery_pickup", {"pending": False, "phase": "inbox_returned", "role_name": ""}, "agent_message")
_WAKES: Final = _Source("core", "agent_direct_wake", {"consumed": True}, "agent_message")
_PAGES: Final = _Source("core", "role_read_page", {})
_SOURCES: Final = (_ROLE, _PICKUPS, _WAKES, _PAGES)


def _read[T](what: str, read: Callable[[], T]) -> T:
    try:
        return read()
    except Exception as error:
        raise UncheckedError(f"{what}: {error}") from error


class OldMessages:
    """One run over the messages made before ``cutoff``: it counts them or deletes them."""

    def __init__(self, state: StateService, cutoff: datetime, installed: Callable[[str, str], bool]) -> None:
        self._state = state
        self._cutoff = cutoff
        self._installed = installed
        self._delete = False
        self._seen: set[str] = set()  # Message ids whose records are counted or gone.

    def count(self) -> dict[str, Any]:
        """Rows per table that a run would delete."""
        report, _ran, _complete = self._run(None, lambda: 0.0)
        return report

    def delete_due(self, due_before: datetime, deadline: float, clock: Callable[[], float]) -> tuple[dict[str, Any], bool, bool]:
        """Delete when something is older than ``due_before``. Returns the counts, whether it ran and whether it came through."""
        self._delete = True
        try:
            if not any(self._has_row(source, due_before) for source in _SOURCES):
                return {}, False, True
        except UncheckedError as error:
            return {"unchecked": [f"messages: {error}"]}, False, True
        return self._run(deadline, clock)

    def _run(self, deadline: float | None, clock: Callable[[], float]) -> tuple[dict[str, Any], bool, bool]:
        counts: dict[str, int] = {}
        unchecked: list[str] = []
        complete = True
        for source in _SOURCES:
            try:
                complete = self._walk(source, counts, deadline, clock) and complete
            except UncheckedError as error:
                unchecked.append(f"{source.table}: {error}")
        report: dict[str, Any] = {table: number for table, number in counts.items() if number}
        if unchecked:
            report["unchecked"] = unchecked
        return report, True, complete

    def _walk(self, source: _Source, counts: dict[str, int], deadline: float | None, clock: Callable[[], float]) -> bool:
        """One transaction for each page; False when the time ran out."""
        for rows in self._pages(source):
            if deadline is not None and clock() >= deadline:
                return False
            found: dict[str, int] = {}
            with self._state.transactional() as transaction:
                self._take_page(transaction, source, rows, found)
            for table, number in found.items():  # Counted only once the page is committed.
                counts[table] = counts.get(table, 0) + number
        return True

    def _older(self, before: datetime | None = None) -> dict[str, object]:
        return {"op": "lt", "value": before or self._cutoff}

    def _there(self, source: _Source) -> bool:
        if not self._installed(source.namespace, source.table):
            return False
        return source.of_messages is None or self._installed("core", source.of_messages)

    def _query(self, source: _Source, before: datetime | None, limit: int) -> dict[str, object]:
        filters = {**source.where, "created_at": self._older(before)}
        return {"table": source.table, "filters": filters, "order_by": [["created_at", "asc"], ["id", "asc"]], "limit": limit, "include_deleted": True}

    def _records(self, source: _Source, query: dict[str, object]) -> list[dict[str, Any]]:
        what = f"{source.namespace}.{source.table}"
        return _read(what, lambda: _unwrap_response(self._state.query_ordered(source.namespace, query), action=f"read {what}")["records"])

    def _has_row(self, source: _Source, before: datetime) -> bool:
        return self._there(source) and bool(self._records(source, self._query(source, before, 1)))

    def _pages(self, source: _Source) -> Iterator[list[dict[str, Any]]]:
        if not self._there(source):
            return
        query = self._query(source, None, _PAGE)
        while True:
            rows = self._records(source, query)
            if rows:
                yield rows
            if len(rows) < _PAGE:
                return
            query = {**query, "after": [rows[-1]["created_at"], rows[-1]["id"]]}

    def _rows(self, transaction: StateTransaction, table: str, filters: dict[str, object]) -> list[dict[str, Any]]:
        query: dict[str, object] = {"table": table, "filters": filters, "unbounded": True}
        return _read(f"core.{table}", lambda: transaction.query_state("core", query))

    def _take(self, transaction: StateTransaction, namespace: str, table: str, filters: dict[str, object], found: dict[str, int]) -> None:
        """Delete the rows, or in a preview count them."""
        if self._delete:
            number = transaction.delete_records(namespace, {"table": table, "filters": filters, "soft_delete": False})
        else:
            number = _read(f"{namespace}.{table}", lambda: transaction.count(namespace, {"table": table, "filters": filters}))
        found[table] = found.get(table, 0) + number

    def _take_page(self, transaction: StateTransaction, source: _Source, rows: list[dict[str, Any]], found: dict[str, int]) -> None:
        if source is _ROLE:
            self._take_role(transaction, [row["id"] for row in rows], found)
        elif source is _PAGES:
            self._take_read_pages(transaction, rows, found)
        else:
            self._take_thread(transaction, {str(row["message_id"]) for row in rows}, found)

    def _take_pickups(self, transaction: StateTransaction, message_ids: set[str], found: dict[str, int]) -> None:
        for table in ("delivery_pickup", "delivery_pickup_event"):
            if message_ids and self._installed(_PLUGIN, table):
                self._take(transaction, _PLUGIN, table, {"message_id": sorted(message_ids)}, found)

    def _take_role(self, transaction: StateTransaction, ids: list[str], found: dict[str, int]) -> None:
        goes: dict[str, object] = {"id": ids, "consumed": True, "created_at": self._older()}
        rows = self._rows(transaction, _ROLE.table, goes)
        if not rows:
            return
        self._take_receipts(transaction, rows, found)
        message_ids = {str(row["message_id"]) for row in rows} - self._seen
        message_ids -= self._shared_with_a_row_that_stays(transaction, message_ids)
        self._seen |= message_ids
        self._take_pickups(transaction, message_ids, found)
        self._take(transaction, "core", _ROLE.table, goes, found)

    def _shared_with_a_row_that_stays(self, transaction: StateTransaction, message_ids: set[str]) -> set[str]:
        """Those a role row names that is unconsumed or young."""
        if not message_ids:
            return set()
        named: dict[str, object] = {"message_id": sorted(message_ids)}
        unread = self._rows(transaction, _ROLE.table, {**named, "consumed": False})
        young = self._rows(transaction, _ROLE.table, {**named, "created_at": {"op": "gte", "value": self._cutoff}})
        return {str(row["message_id"]) for row in (*unread, *young)}

    def _take_receipts(self, transaction: StateTransaction, rows: list[dict[str, Any]], found: dict[str, int]) -> None:
        if not self._installed("core", "role_read_receipt"):
            return
        by_recipient: dict[str, list[str]] = {}
        for row in rows:
            by_recipient.setdefault(str(row["recipient_key"]), []).append(str(row["id"]))
        for recipient, row_ids in by_recipient.items():
            self._take(transaction, "core", "role_read_receipt", {"recipient_key": recipient, "role_row_id": row_ids}, found)

    def _take_thread(self, transaction: StateTransaction, message_ids: set[str], found: dict[str, int]) -> None:
        """``message_ids`` are proved read; one that is gone leaves only its records to take."""
        ids = message_ids - self._seen
        if not ids:
            return
        young = self._rows(transaction, "agent_message", {"id": sorted(ids), "created_at": {"op": "gte", "value": self._cutoff}})
        ids -= {str(row["id"]) for row in young}
        if not ids:
            return
        self._seen |= ids
        self._take_pickups(transaction, ids, found)
        if self._installed("core", _WAKES.table):
            self._take(transaction, "core", _WAKES.table, {"message_id": sorted(ids)}, found)
        self._take(transaction, "core", "agent_message", {"id": sorted(ids), "created_at": self._older()}, found)

    def _take_read_pages(self, transaction: StateTransaction, rows: list[dict[str, Any]], found: dict[str, int]) -> None:
        if self._installed("core", "role_read_page_item"):
            self._take(transaction, "core", "role_read_page_item", {"page_external_id": [row["external_id"] for row in rows]}, found)
        self._take(transaction, "core", _PAGES.table, {"id": [row["id"] for row in rows], "created_at": self._older()}, found)
