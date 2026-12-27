"""The bounded ordinary ``solet-bridge inbox`` read (iss_25088d8b).

The ordinary merged read used to re-emit the instance's whole direct history on
every call, with no total bound. This module decides what one ordinary read
emits: unshown rows of both sections, within a stated row and byte bound, with
an explicit continuation while rows remain. It also keeps the session's direct
read cursor, which moves only after output is flushed and never backward.

It reads pages only through ``InboxPageReader``, so the transport, the retry
window and the section-fault account stay with the ``inbox`` command.
"""

from __future__ import annotations

import fcntl
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Protocol, cast

import click
from ananta.core.runtime.port_manager import get_runtime_dir
from ananta.llm.agent_messaging.peer_inbox_cursor import (
    decode_peer_inbox_since_cursor,
    encode_peer_inbox_since_cursor,
)

from .client import BridgeCallError
from .spool import watch_instance_digest


class InboxPageReader(Protocol):
    """The page source the bounded read uses: one fetch per call, one payload."""

    @property
    def limit(self) -> int: ...

    def fetch(
        self,
        after: str | None,
        role_after: str | None,
        *,
        observe: bool,
        covered: bool = False,
        role_page: bool = False,
        since: str | None = None,
        since_cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]: ...

    def payload(
        self,
        direct_entries: list[Any],
        role_entries: list[Any],
        *,
        direct_exhausted: bool,
        role_exhausted: bool,
        since_applied: dict[str, str | None] | None,
    ) -> dict[str, Any]: ...


def inbox_section(page: dict[str, Any], section: str) -> list[Any]:
    items = page.get(section, [])
    if not isinstance(items, list):
        raise BridgeCallError(f"inbox section {section!r} malformed: {page!r}")
    return items


def role_cursor_exhausted(cursor: object, role_after: str | None) -> bool:
    """No cursor, or one that does not advance past ``role_after``."""
    return not isinstance(cursor, str) or not cursor or cursor == role_after


# The ordinary read's emission bound (iss_25088d8b). Before it, every ordinary
# read re-emitted the instance's whole direct history with no total bound
# (measured 153 direct rows, 273,791 bytes, 5,053 lines for one seat). The byte
# figure is the server's role page ceiling, so one full role page fits a fresh
# budget. Bytes are the compact JSON of each emitted entry, section included.
INBOX_EMIT_ROW_BUDGET: Final[int] = 50
INBOX_EMIT_BYTE_BUDGET: Final[int] = 200_000
# The ordinary direct read is forward from this horizon until the session has a
# stored cursor; the tie-safe cursor then carries it unchanged.
_INBOX_DIRECT_HORIZON: Final[datetime] = datetime(1970, 1, 1)


@dataclass
class _Allowance:
    """Rows and bytes one section, or the whole read, may still emit."""

    rows: int
    size: int

    def admits(self, rows: int, size: int) -> bool:
        return rows <= self.rows and size <= self.size

    def spend(self, rows: int, size: int) -> None:
        self.rows -= rows
        self.size -= size


def _entry_bytes(entry: Mapping[str, Any]) -> int:
    return len(json.dumps(entry, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def _emitted_sizes(entries: list[Any], section: str) -> list[int]:
    return [_entry_bytes({**entry, "section": section}) for entry in entries]


def _fitting_prefix(sizes: list[int], allowance: _Allowance) -> tuple[int, int]:
    """The longest prefix ``allowance`` admits, as (rows, bytes)."""
    rows = size = 0
    for entry_size in sizes:
        if not allowance.admits(rows + 1, size + entry_size):
            break
        rows += 1
        size += entry_size
    return rows, size


@dataclass
class BoundedInbox:
    """The ordinary read: unshown rows of both sections, within the emission bound.

    Direct rows are read forward from the session's stored tie-safe cursor, so
    rows already shown are never emitted again; the cursor moves only after the
    output is flushed, and only past the last emitted row. Role rows are whole
    server pages, so each page token covers exactly emitted rows; unemitted
    role rows keep no read receipt and return on the next ordinary read.

    Neither section starves the other: direct reserves its head within half
    the bound, role takes the rest, direct fills what role left. An entry
    larger than half the byte bound is emitted alone, whole, and reported.
    """

    reader: InboxPageReader
    stored_cursor: str | None
    max_pages: int
    tokens: list[str] = field(default_factory=lambda: [])
    direct: list[Any] = field(default_factory=lambda: [])
    role: list[Any] = field(default_factory=lambda: [])
    oversized: dict[str, Any] | None = None
    direct_more: bool = False
    role_more: bool = False
    next_cursor: str | None = None

    def run(self) -> dict[str, Any]:
        candidates, unread_beyond = self._direct_candidates()
        sizes = _emitted_sizes(candidates, "direct")
        share = _Allowance(INBOX_EMIT_ROW_BUDGET // 2, INBOX_EMIT_BYTE_BUDGET // 2)
        if sizes and sizes[0] > share.size:
            self.direct = candidates[:1]
            self.oversized = {"section": "direct", "message_id": candidates[0]["message"]["id"], "bytes": sizes[0]}
            self.direct_more = len(candidates) > 1 or unread_beyond
            self.role_more = True
            return self._payload()
        claim_rows, claim_size = _fitting_prefix(sizes, share)
        self._read_role(_Allowance(INBOX_EMIT_ROW_BUDGET - claim_rows, INBOX_EMIT_BYTE_BUDGET - claim_size), share)
        if self.oversized is not None:
            self.direct_more = bool(candidates) or unread_beyond
            return self._payload()
        role_size = sum(_emitted_sizes(self.role, "role"))
        rows, _ = _fitting_prefix(sizes, _Allowance(INBOX_EMIT_ROW_BUDGET - len(self.role), INBOX_EMIT_BYTE_BUDGET - role_size))
        self.direct = candidates[:rows]
        self.direct_more = rows < len(candidates) or unread_beyond
        return self._payload()

    def committed_cursor(self) -> str | None:
        """The direct cursor just past the last emitted direct row, if any.

        Minted while the payload is built, so an entry that cannot carry a
        cursor fails the read before anything is emitted, never after.
        """
        return self.next_cursor

    def _direct_candidates(self) -> tuple[list[Any], bool]:
        """Up to the row bound of unshown direct rows; True when more may follow."""
        entries: list[Any] = []
        cursor = self.stored_cursor
        for _ in range(self.max_pages):
            page = self.reader.fetch(
                None,
                None,
                observe=True,
                since=_INBOX_DIRECT_HORIZON.isoformat() if cursor is None else None,
                since_cursor=cursor,
                limit=min(self.reader.limit, INBOX_EMIT_ROW_BUDGET - len(entries)),
            )
            entries.extend(inbox_section(page, "entries"))
            if page.get("instance_exhausted") is True:
                return entries, False
            nxt = page.get("next_since_cursor")
            if len(entries) >= INBOX_EMIT_ROW_BUDGET or not isinstance(nxt, str) or not nxt or nxt == cursor:
                return entries, True
            cursor = nxt
        return entries, True

    def _role_page(self, role_after: str | None, rows: int) -> tuple[dict[str, Any], list[Any], list[int]]:
        page = self.reader.fetch(None, role_after, observe=False, role_page=True, limit=min(self.reader.limit, rows))
        entries = inbox_section(page, "role_entries")
        return page, entries, _emitted_sizes(entries, "role")

    def _accept_role(self, page: dict[str, Any], entries: list[Any], sizes: list[int], allowance: _Allowance) -> None:
        self.role.extend(entries)
        allowance.spend(len(entries), sum(sizes))
        token = page.get("role_read_page_token")
        if isinstance(token, str) and token:
            self.tokens.append(token)

    def _read_role(self, allowance: _Allowance, share: _Allowance) -> None:
        role_after: str | None = None
        while allowance.rows > 0:
            page, entries, sizes = self._role_page(role_after, allowance.rows)
            if not entries:
                return
            if not self.role and sizes[0] > share.size:
                self._read_oversized_role(role_after, (page, entries, sizes), allowance, share)
                return
            rows, _ = _fitting_prefix(sizes, allowance)
            if rows < len(entries):
                # A token covers its whole page: refetch the prefix that fits
                # rather than acknowledge a row this read will not emit.
                self.role_more = True
                if rows:
                    page, entries, sizes = self._role_page(role_after, rows)
                    if allowance.admits(len(entries), sum(sizes)):
                        self._accept_role(page, entries, sizes, allowance)
                return
            self._accept_role(page, entries, sizes, allowance)
            cursor = page.get("next_role_cursor")
            if role_cursor_exhausted(cursor, role_after):
                return
            role_after = cast("str", cursor)
        self.role_more = True

    def _read_oversized_role(
        self,
        role_after: str | None,
        first: tuple[dict[str, Any], list[Any], list[int]],
        allowance: _Allowance,
        share: _Allowance,
    ) -> None:
        page, entries, sizes = first if len(first[1]) == 1 else self._role_page(role_after, 1)
        self.role_more = True
        if not entries:
            return
        self._accept_role(page, entries, sizes, allowance)
        if sizes[0] > share.size:
            self.oversized = {"section": "role", "message_id": entries[0]["message"]["id"], "bytes": sizes[0]}

    def _since_applied(self) -> dict[str, str | None] | None:
        """Disclose that rows already shown were left out of the direct section.

        With a stored cursor the direct section starts after the last row this
        session was shown, so an empty read is not an empty inbox. The horizon
        is that row's ``created_at`` (rows sharing it but later in id order are
        still read); the role section applies none here.
        """
        if self.stored_cursor is None:
            return None
        return {"direct": _shown_through(self.stored_cursor), "role": None}

    def _payload(self) -> dict[str, Any]:
        if self.direct:
            horizon = decode_peer_inbox_since_cursor(self.stored_cursor).horizon if self.stored_cursor else _INBOX_DIRECT_HORIZON
            self.next_cursor = _direct_cursor_after(self.direct[-1], horizon)
        payload = self.reader.payload(
            self.direct,
            self.role,
            direct_exhausted=not self.direct_more,
            role_exhausted=not self.role_more,
            since_applied=self._since_applied(),
        )
        payload["bounded"] = {
            "row_budget": INBOX_EMIT_ROW_BUDGET,
            "byte_budget": INBOX_EMIT_BYTE_BUDGET,
            "emitted_rows": len(payload["messages"]),
            "emitted_bytes": sum(_entry_bytes(message) for message in payload["messages"]),
            "oversized": self.oversized,
        }
        more = self.direct_more or self.role_more
        payload["continuation"] = (
            {
                "repeat": "solet-bridge inbox",
                "direct_remaining": self.direct_more,
                "role_remaining": self.role_more,
                "direct_since_cursor": self.next_cursor or self.stored_cursor,
                "role": "unshown role rows have no read receipt and return on the next ordinary read",
            }
            if more
            else None
        )
        return payload


def _shown_through(cursor: str) -> str:
    return decode_peer_inbox_since_cursor(cursor).after_created_at.isoformat()


def _direct_cursor_after(entry: object, horizon: datetime) -> str:
    """The server codec's tie-safe cursor just past ``entry`` under ``horizon``."""
    message = entry.get("message") if isinstance(entry, dict) else None
    created_at = message.get("created_at") if isinstance(message, dict) else None
    message_id = message.get("id") if isinstance(message, dict) else None
    if not isinstance(created_at, str) or not message_id:
        raise BridgeCallError(f"direct inbox entry has no created_at and id, so the direct read cursor cannot pass it: {entry!r}")
    return encode_peer_inbox_since_cursor(
        horizon=horizon,
        after_created_at=datetime.fromisoformat(created_at),
        after_id=str(message_id),
    )


def _parse_direct_cursor(text: str, path: Path) -> str | None:
    """The stored cursor, or None (with an advisory) when it is absent or unreadable."""
    if not text.strip():
        return None
    try:
        parsed = json.loads(text)
        cursor = parsed.get("since_cursor") if isinstance(parsed, dict) else None
        if not isinstance(cursor, str):
            raise ValueError("no since_cursor string")
        decode_peer_inbox_since_cursor(cursor)
    except ValueError as exc:
        click.echo(
            f"solet-bridge inbox: ADVISORY: direct read cursor {path} is unreadable ({exc}); reading the direct section from its start, so rows already shown can repeat.",
            err=True,
        )
        return None
    return cursor


def load_direct_cursor(path: Path) -> str | None:
    if not path.is_file():
        return None
    with path.open(encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        return _parse_direct_cursor(handle.read(), path)


def _cursor_key(cursor: str) -> tuple[datetime, str]:
    decoded = decode_peer_inbox_since_cursor(cursor)
    return decoded.after_created_at, decoded.after_id


def _commit_direct_cursor(path: Path, cursor: str) -> None:
    """Advance the stored direct cursor under an exclusive lock; never rewind it.

    Two concurrent reads of one session can both emit the same rows (shown
    twice, never lost); the later commit of the older cursor leaves the newer.
    """
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        current = _parse_direct_cursor(handle.read(), path)
        if current is not None and _cursor_key(current) >= _cursor_key(cursor):
            return
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps({"since_cursor": cursor}) + "\n")


def save_direct_progress(path: Path, cursor: str | None) -> bool:
    """Commit flushed direct progress; False, said loudly, when the file cannot be written."""
    if cursor is None:
        return True
    try:
        _commit_direct_cursor(path, cursor)
    except OSError as exc:
        click.echo(f"solet-bridge inbox: output succeeded but the direct read cursor {path} could not be saved ({exc}); the same direct rows will be shown again.", err=True)
        return False
    return True


_SHOWN_IDS_KEPT: Final[int] = 1000


def direct_shown_path(solet_name: str, agent_session_id: str) -> Path:
    """The ids of the direct messages this session has read, for its turn-end check."""
    return get_runtime_dir(solet_name) / f"{solet_name}.inbox-{watch_instance_digest(agent_session_id)}.direct-shown"


def load_direct_shown(path: Path) -> set[str]:
    try:
        with path.open(encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return set(handle.read().split())
    except FileNotFoundError:
        return set()


def _shown_entry_id(entry: Any) -> str | None:
    if not isinstance(entry, dict) or not isinstance(message := entry.get("message"), dict):
        return None
    message_id = message.get("id")
    if not isinstance(message_id, str) or not message_id or any(char.isspace() for char in message_id):
        return None
    return message_id


def save_direct_shown(path: Path, entries: list[Any]) -> None:
    """Add the ids of direct rows whose output was flushed; the newest ``_SHOWN_IDS_KEPT`` stay.

    A file that cannot be written costs one repeated notice, so it is said and
    the read stays a success.
    """
    ids = [message_id for entry in entries if (message_id := _shown_entry_id(entry))]
    if not ids:
        return
    try:
        with path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.seek(0)
            try:
                previous = handle.read().split()
            except UnicodeDecodeError as exc:
                click.echo(f"solet-bridge inbox: {path} contains unreadable ids ({exc}); replacing them with this read.", err=True)
                previous = []
            kept = [*dict.fromkeys([*previous, *ids])][-_SHOWN_IDS_KEPT:]
            handle.seek(0)
            handle.truncate()
            handle.write("\n".join(kept) + "\n")
    except OSError as exc:
        click.echo(
            f"solet-bridge inbox: output succeeded but {path} could not be saved ({exc}); the next turn end can name these messages once more.",
            err=True,
        )
