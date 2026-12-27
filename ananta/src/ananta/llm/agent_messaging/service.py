"""``AgentMessagingService`` — orchestrates threads, messages, and peer mail.

The service composes:

- :class:`AgentMessagingRepository` for SQL-backed thread/message
  persistence.
- :class:`AgentMessagingConfig` for policy (allowed backends, message
  size caps, timeouts).
- Four parts, one per job, each held as an attribute: ``role_rows``
  (:class:`RoleRows`, shared state reads), ``page_acks``
  (:class:`RolePageAcks`, read pages and receipts), ``role_reading``
  (:class:`RoleReading`, the role inbox section) and ``role_delivery``
  (:class:`RoleDelivery`, role envelopes and the owed drain).

``list_threads``/``read_thread_messages`` are the unscoped GAP-5/D1
substrate reads the session-ledger projection consumes; ``peer_send``/
``peer_inbox``, with the role parts above, are the live peer-messaging
surface. This module is **not** an HTTP layer.
Validation errors raise typed exceptions; the calling plugin maps them
to HTTP responses.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from ananta.interfaces.state_management_interface import StateManagementInterface
from ananta.services.state_service.ordered_query import normalize_sort_value

from .messaging_policy import (
    AgentMessagingConfig,
    AgentMessagingDisabledError,
    AgentMessagingError,
    AgentRequestInvalidError,
    require_enabled,
)
from .models import (
    AgentMessageRow,
    AgentThreadMessagesPage,
    AgentThreadRow,
    AgentThreadsPage,
    InboxReadCoverage,
    InboxReturnedKey,
    InboxSectionCoverage,
    ListAgentThreadsRequest,
    MessageContent,
    MessageKind,
    MessageRole,
    OriginatorType,
    PeerInbox,
    PeerInboxEntry,
    PeerInboxRequest,
    PeerSendRequest,
    PeerSendResult,
    ReadThreadMessagesRequest,
    RoleSectionStatus,
    RoleTruncationReason,
    ThreadStatus,
)
from .peer_inbox_cursor import (
    PeerInboxCursorRejectedError,
    PeerInboxSinceCursor,
    decode_peer_inbox_since_cursor,
    encode_peer_inbox_since_cursor,
)
from .repository import (
    AgentMessagingRepository,
    NewMessage,
    ThreadStatusUpdate,
)
from .role_delivery import RoleDelivery
from .role_inbox import (
    ROLE_SECTION_BYTE_CEILING,
)
from .role_page_acks import RolePageAcks
from .role_reading import RoleReading
from .role_rows import RoleRows
from .thread_cursor import decode_thread_cursor, encode_thread_cursor


def _inbox_iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _inbox_key(entries: tuple[PeerInboxEntry, ...], index: int) -> InboxReturnedKey | None:
    if not entries:
        return None
    message = entries[index].message
    return InboxReturnedKey(message.created_at.isoformat(), message.id)


def _inbox_mode(continuation: PeerInboxSinceCursor | None, *, forward: bool) -> tuple[str, str, str | None]:
    if continuation is not None:
        return "since_cursor", "tie_safe", None
    if forward:
        return "since", "horizon_only", "Use next_since_cursor; timestamp reuse can skip tied rows."
    return "after", "timestamp_only", "Timestamp-only backward paging can skip tied rows."


def _role_page_coverage(direct: InboxSectionCoverage, page: PeerInbox) -> InboxSectionCoverage:
    role_ok = page.role_section_status is RoleSectionStatus.OK
    return replace(
        direct,
        status=page.role_section_status.value,
        effective_since=direct.effective_since if role_ok else None,
        direction="backward",
        cursor_mode="role_after",
        continuation_safety="tie_safe" if role_ok else "unknown",
        advisory=None if role_ok else page.role_section_error,
        continuation_after=None,
        first=_inbox_key(page.role_entries, 0),
        last=_inbox_key(page.role_entries, -1),
        count=len(page.role_entries) if role_ok else None,
        next_cursor=page.next_role_cursor,
        exhausted=(page.next_role_cursor is None) if role_ok else None,
        role_floor_applied=page.role_floor_applied if role_ok else None,
        role_history_cursor=page.role_history_cursor,
        role_read_coverage=page.role_read_coverage,
        scope="role_rows_with_existing_floor_and_receipt_rules",
    )


class AgentMessagingService:
    """Public façade for the agent-messaging layer.

    Construct once at plugin readiness; reused for the lifetime of the
    plugin.  All methods are synchronous; the underlying turn execution
    runs in the action queue (so HTTP callers see a queued response,
    not a blocked socket).
    """

    def __init__(
        self,
        *,
        repository: AgentMessagingRepository,
        state_service: StateManagementInterface,
        config: AgentMessagingConfig,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._repo = repository
        # The v10 role-addressed delivery store (core__agent_role_message)
        # is written + read ONLY through the high-level state interface
        # (upsert_state / query_ordered / update_state) — never raw SQL.
        self._state = state_service
        self._config = config
        resolved_clock = clock or (lambda: datetime.now(UTC))
        self.role_rows = RoleRows(state_service)
        self.page_acks = RolePageAcks(state_service=state_service, clock=resolved_clock, role_rows=self.role_rows)
        self.role_reading = RoleReading(state_service=state_service, clock=resolved_clock, role_rows=self.role_rows, page_acks=self.page_acks)
        self.role_delivery = RoleDelivery(state_service=state_service, clock=resolved_clock, config=config, role_rows=self.role_rows)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def list_threads(
        self,
        request: ListAgentThreadsRequest,
    ) -> AgentThreadsPage:
        """Enumerate threads globally, cursor-paginated by ``(created_at, id)``.

        Unscoped by design (no ``bridge_id`` / ``_require_owned_thread``): this
        is the GAP-5/D1 substrate read consumed by structural typing for
        downstream projection (e.g. the session ledger), not a per-bridge
        owned-thread read like ``list_messages``. Only the enablement gate
        applies. The composite cursor is carried verbatim across pages; an
        empty page returns the request's own cursor (the caller stops when a
        page is short or empty).
        """
        require_enabled(self._config)
        after = decode_thread_cursor(request.after_cursor) if request.after_cursor is not None else None
        rows = self._repo.list_threads(
            after=after,
            limit=request.limit,
            include_deleted=request.include_deleted,
        )
        if rows:
            last = rows[-1]
            next_cursor: str | None = encode_thread_cursor(
                created_at_iso=normalize_sort_value(last.created_at),
                row_id=last.id,
            )
        else:
            next_cursor = request.after_cursor
        return AgentThreadsPage(
            threads=tuple(rows),
            next_cursor=next_cursor,
        )

    def read_thread_messages(
        self,
        request: ReadThreadMessagesRequest,
    ) -> AgentThreadMessagesPage:
        """Unscoped per-thread message read (no bridge-ownership gate).

        Identical to ``list_messages``'s repository read — same
        ``self._repo.list_messages`` (the repo layer is pure persistence, NOT
        ownership-scoped) and the same int-cursor pagination — but WITHOUT
        ``_require_owned_thread``: the session-ledger projection (the only
        consumer) reads threads it does not own. Returns a minimal page (no
        thread ``status``: the owned-thread fetch is intentionally skipped).
        Only the enablement gate applies.
        """
        require_enabled(self._config)
        rows = self._repo.list_messages(
            request.thread_id,
            after_cursor=max(0, request.after_cursor),
            limit=request.limit,
        )
        next_cursor = rows[-1].cursor if rows else request.after_cursor
        return AgentThreadMessagesPage(
            thread_id=request.thread_id,
            messages=tuple(rows),
            next_cursor=next_cursor,
        )

    def peer_send(self, request: PeerSendRequest) -> PeerSendResult:
        """Persist a peer-message and return what the caller should deliver.

        Cross-bridge addressing (live MCP session ↔ MCP session)
        layers on top of the existing thread/message tables: one
        durable thread per ``(sender_bridge, peer_agent_id)`` pair,
        identified by ``target_backend = 'peer:<peer_agent_id>'``.
        Each ``peer_send`` allocates a cursor and appends a message
        the same way ``send_message`` does.

        The actual event enqueue on the *target* bridge happens in
        ``agent_messaging_plugin``'s bridge surface: this method just
        records the outgoing side and returns the structured payload
        the plugin should fan out.  Service-level routing keeps things
        decoupled from the bridge's in-memory peer registry.
        """
        require_enabled(self._config)
        if not request.sender_bridge_id:
            raise AgentRequestInvalidError("sender_bridge_id is required")
        if not request.sender_agent_id:
            raise AgentRequestInvalidError("sender_agent_id is required")
        if not request.sender_agent_instance_id:
            raise AgentRequestInvalidError("sender_agent_instance_id is required")
        if not request.peer_agent_id:
            raise AgentRequestInvalidError("peer_agent_id is required")
        if not request.peer_agent_instance_id:
            raise AgentRequestInvalidError("peer_agent_instance_id is required")
        # Same-instance self-send is invalid regardless of agent_id.
        # The instance_id is the durable UUID; if both sides resolve to
        # the same instance it is a self-send no matter what agent_id
        # either side currently advertises (e.g. after a manual
        # peer_register that mutated agent_id).  Same-kind cross-instance
        # sends (codex_A -> codex_B) are valid.
        if request.sender_agent_instance_id == request.peer_agent_instance_id:
            raise AgentRequestInvalidError(
                f"cannot peer_send to your own instance ({request.sender_agent_instance_id})",
            )
        self._validate_content(request.content)

        thread = self._repo.find_peer_thread(
            originator_bridge_id=request.sender_bridge_id,
            peer_agent_id=request.peer_agent_id,
            peer_agent_instance_id=request.peer_agent_instance_id,
        )
        if thread is None:
            thread = self._create_peer_thread(request)
        appended = self._repo.append_message(
            thread_id=thread.id,
            message=NewMessage(
                role=MessageRole.ORIGINATOR,
                kind=MessageKind.MESSAGE,
                content=request.content,
                metadata={
                    "peer": True,
                    "sender_agent_id": request.sender_agent_id,
                    "sender_agent_instance_id": (request.sender_agent_instance_id),
                    "sender_session_label": request.sender_session_label,
                    "peer_agent_id": request.peer_agent_id,
                    "peer_agent_instance_id": request.peer_agent_instance_id,
                    # ``important`` discriminates wake-bound messages
                    # (sender used the IMPORTANT marker) from silent FYIs.
                    # peer_inbox uses it for explicit silent-only filters while
                    # leaving the public default as durable catch-up.
                    "important": request.important,
                },
            ),
            require_status_in=(
                ThreadStatus.OPEN,
                ThreadStatus.IDLE,
                ThreadStatus.INTERRUPTED,
            ),
            update=ThreadStatusUpdate(status=ThreadStatus.IDLE),
        )
        return PeerSendResult(
            thread_id=thread.id,
            message_id=appended.id,
            cursor=appended.cursor,
            # The plugin overrides this after looking up the target's
            # current bridge_id from the registry; we don't track it
            # here (service stays bridge-agnostic).
            delivered_to_bridge_id="",
        )

    def peer_inbox(self, request: PeerInboxRequest) -> PeerInbox:
        """Return originator peer messages addressed to ``recipient_agent_id``.

        Lets a receiver pull messages that were persisted silently
        (no IMPORTANT marker, so no notification fired).  Spans
        every peer thread targeting this agent regardless of which
        bridge owns the thread — peer threads get a small carve-out
        from strict bridge-bound ownership because the recipient is,
        by definition, not the originator.

        Pagination uses ``after_created_at`` as the backward cursor
        (per-thread cursor wouldn't span multiple threads cleanly).
        Caller passes the previous page's ``next_after_created_at``
        back on the next call. Both direct and role sections return
        newest-first pages and walk toward older rows.

        ``since_created_at`` is the opposite, first-page forward horizon for
        the instance section: rows strictly newer than it, oldest-first,
        continued by echoing ``next_since_cursor`` as ``since_cursor``. The
        opaque token carries the original horizon and last emitted
        ``(created_at, id)`` pair. The horizon also bounds the role
        section, which keeps its own newest-first ``role_after`` paging but
        returns only rows strictly newer than it, so a row created before the
        horizon never comes back as new on either section and
        ``role_since_created_at`` says the role section applied it. Naming both
        instance cursors is a contradiction and is refused rather than
        resolved by guessing.
        """
        require_enabled(self._config)
        self._validate_peer_inbox_request(request)
        effective_request, since_cursor = self._effective_peer_inbox_request(request)
        rows, instance_exhausted = self._repo.list_peer_messages_for(
            recipient_agent_id=effective_request.recipient_agent_id,
            recipient_agent_instance_id=(effective_request.recipient_agent_instance_id),
            recipient_agent_session_id=effective_request.recipient_agent_session_id,
            after_created_at=effective_request.after_created_at,
            since_created_at=effective_request.since_created_at,
            since_after=((since_cursor.after_created_at, since_cursor.after_id) if since_cursor is not None else None),
            limit=effective_request.limit,
            silent_only=not effective_request.include_important,
        )
        entries = tuple(
            PeerInboxEntry(
                thread_id=message.thread_id,
                sender_agent_id=str(
                    message.metadata.get("sender_agent_id", ""),
                ),
                sender_agent_instance_id=str(
                    message.metadata.get("sender_agent_instance_id", ""),
                ),
                sender_session_label=str(
                    message.metadata.get("sender_session_label", ""),
                ),
                message=message,
            )
            for message in rows
        )
        next_at, next_since, next_since_cursor = self._instance_cursors(
            effective_request,
            rows,
        )
        # v10 Control #1a: the role section is ADDITIVE — the instance section
        # above (entries + next_after_created_at + its raw-SQL read) is
        # untouched, so existing peer messaging is byte-for-byte unaffected.
        #
        # v10 Q1 fault-domain boundary (Architect-ruled 2026-06-19): the role
        # section is computed AFTER + INDEPENDENTLY of the instance section, and
        # ONLY its single seam (enumerate-held-roles + per-role query + k-way
        # merge) is wrapped. A role-side fault — a client's malformed
        # ``role_after`` (fails closed by contract), a k-way-merge edge, a
        # transient role-table read error — must NOT cost the caller its already
        # computed INSTANCE messages. This is NOT defensive swallowing: it is
        # loud (ERROR + traceback) and surfaced (``role_section_status=error`` +
        # the error repr) — correct partial-failure semantics for a two-section
        # response. A genuine SHARED fault (state store down) still fails the
        # instance read above first, so this never masks a total outage.
        (
            role_entries,
            next_role_cursor,
            role_floor_applied,
            role_history_cursor,
            role_status,
            role_error,
            role_read_coverage,
        ) = self.role_reading.collect_role_section(effective_request)
        role_page_truncated = role_status is RoleSectionStatus.OK and next_role_cursor is not None
        role_truncation_reason: RoleTruncationReason | None = None
        role_byte_ceiling: int | None = None
        if role_page_truncated:
            if len(role_entries) < effective_request.limit:
                role_truncation_reason = RoleTruncationReason.BYTE_CEILING
                role_byte_ceiling = ROLE_SECTION_BYTE_CEILING
            else:
                role_truncation_reason = RoleTruncationReason.ROW_LIMIT
        role_read_page_token, role_read_page_status = self.role_reading.role_read_page_outcome(
            request=effective_request,
            role_status=role_status,
            role_entries=role_entries,
        )
        page = PeerInbox(
            recipient_agent_id=effective_request.recipient_agent_id,
            entries=entries,
            next_after_created_at=next_at,
            instance_exhausted=instance_exhausted,
            role_entries=role_entries,
            next_role_cursor=next_role_cursor,
            role_section_status=role_status,
            role_section_error=role_error,
            role_floor_applied=role_floor_applied,
            role_history_cursor=role_history_cursor,
            role_limit=effective_request.limit,
            role_page_truncated=role_page_truncated,
            role_truncation_reason=role_truncation_reason,
            role_byte_ceiling=role_byte_ceiling,
            role_read_page_token=role_read_page_token,
            role_read_page_status=role_read_page_status,
            next_since_created_at=next_since,
            next_since_cursor=next_since_cursor,
            role_since_created_at=(effective_request.since_created_at if role_status is RoleSectionStatus.OK else None),
            role_read_coverage=role_read_coverage,
        )
        return replace(page, read_coverage=self._inbox_read_coverage(request, effective_request, since_cursor, page))

    @staticmethod
    def _inbox_read_coverage(
        request: PeerInboxRequest,
        effective: PeerInboxRequest,
        continuation: PeerInboxSinceCursor | None,
        page: PeerInbox,
    ) -> InboxReadCoverage:
        """Describe returned rows and input provenance without further reads."""
        forward = effective.since_created_at is not None
        horizon = _inbox_iso(effective.since_created_at)
        mode, safety, advisory = _inbox_mode(continuation, forward=forward)
        common = InboxSectionCoverage(
            status="ok",
            direction="forward" if forward else "backward",
            cursor_mode=mode,
            continuation_safety=safety,
            advisory=advisory,
            requested_since=_inbox_iso(request.since_created_at),
            effective_since=horizon,
            after=_inbox_iso(request.after_created_at),
            since_cursor=request.since_cursor,
            role_after=request.role_after,
            continuation_after=(InboxReturnedKey(continuation.after_created_at.isoformat(), continuation.after_id) if continuation is not None else None),
            first=None,
            last=None,
            count=len(page.entries),
            limit=effective.limit,
            next_cursor=page.next_since_cursor if forward else _inbox_iso(page.next_after_created_at),
            exhausted=page.instance_exhausted,
            observer=request.observer,
            include_covered=request.include_covered,
            include_important=request.include_important,
            role_floor_applied=None,
            role_history_cursor=None,
            role_read_coverage=(),
        )

        direct = replace(common, first=_inbox_key(page.entries, 0), last=_inbox_key(page.entries, -1))
        return InboxReadCoverage(direct=direct, role=_role_page_coverage(direct, page))

    @staticmethod
    def _validate_peer_inbox_request(request: PeerInboxRequest) -> None:
        if not request.recipient_agent_id:
            raise AgentRequestInvalidError("recipient_agent_id is required")
        if not request.recipient_agent_instance_id:
            raise AgentRequestInvalidError(
                "recipient_agent_instance_id is required",
            )
        if request.after_created_at is not None and (request.since_created_at is not None or request.since_cursor is not None):
            raise AgentRequestInvalidError(
                "after (backward, newest-first) and since (forward, oldest-first) are opposite cursors; send one",
            )
        if request.since_created_at is not None and request.since_cursor is not None:
            raise AgentRequestInvalidError(
                "since and since_cursor are the first-page and continuation forms of the same forward read; send one",
            )

    @staticmethod
    def _effective_peer_inbox_request(
        request: PeerInboxRequest,
    ) -> tuple[PeerInboxRequest, PeerInboxSinceCursor | None]:
        """Decode a continuation and restore its fixed role/direct horizon."""
        if request.since_cursor is None:
            return request, None
        try:
            decoded = decode_peer_inbox_since_cursor(request.since_cursor)
        except PeerInboxCursorRejectedError as exc:
            raise AgentRequestInvalidError(str(exc)) from exc
        return replace(request, since_created_at=decoded.horizon), decoded

    @staticmethod
    def _instance_cursors(
        request: PeerInboxRequest,
        rows: list[AgentMessageRow],
    ) -> tuple[datetime | None, datetime | None, str | None]:
        """Return backward mark, timestamp observation, and tie-safe cursor."""
        if request.since_created_at is not None:
            if not rows:
                return None, request.since_created_at, request.since_cursor
            last = rows[-1]
            return (
                None,
                last.created_at,
                encode_peer_inbox_since_cursor(
                    horizon=request.since_created_at,
                    after_created_at=last.created_at,
                    after_id=last.id,
                ),
            )
        return rows[-1].created_at if rows else request.after_created_at, None, None

    # ------------------------------------------------------------------
    # Internals — validation / lookup
    # ------------------------------------------------------------------

    def _create_peer_thread(self, request: PeerSendRequest) -> AgentThreadRow:
        """Snapshot session_labels + agent_instance_ids onto a new peer thread.

        Per 2026-05-31 Architect ruling §2: the 4 actor-snapshot columns
        and the title format are written ONCE at create_thread time and
        NEVER repeated on append_message. A later ``/rename`` on either
        endpoint does NOT propagate to historical rows.
        """
        sender_label = request.sender_session_label or request.sender_agent_id
        peer_label = request.peer_session_label or request.peer_agent_id
        return self._repo.create_thread(
            originator_type=OriginatorType.MCP_BRIDGE,
            originator_bridge_id=request.sender_bridge_id,
            originator_session_id=request.sender_bridge_id,
            target_backend=f"peer:{request.peer_agent_id}",
            target_plugin_name="agent_messaging_plugin",
            status=ThreadStatus.IDLE,
            title=f"peer: {sender_label} -> {peer_label}",
            metadata={
                "sender_agent_id": request.sender_agent_id,
                "peer_agent_id": request.peer_agent_id,
            },
            recipient_agent_instance_id=request.peer_agent_instance_id,
            recipient_agent_session_id=request.peer_agent_session_id,
            originator_session_label=(request.sender_session_label or None),
            originator_agent_instance_id=(request.sender_agent_instance_id or None),
            recipient_session_label=(request.peer_session_label or None),
        )

    def _validate_content(self, content: MessageContent) -> None:
        if not content:
            raise AgentRequestInvalidError("content must contain at least one part")
        size = sum(len(part.text.encode("utf-8")) for part in content)
        if size > self._config.max_message_bytes:
            raise AgentRequestInvalidError(
                f"content exceeds max_message_bytes ({size} > {self._config.max_message_bytes})",
            )


__all__ = [
    "AgentMessagingConfig",
    "AgentMessagingDisabledError",
    "AgentMessagingError",
    "AgentMessagingService",
    "AgentRequestInvalidError",
]
