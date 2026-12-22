"""``AgentMessagingService`` — orchestrates threads, messages, and peer mail.

The service composes:

- :class:`AgentMessagingRepository` for SQL-backed thread/message
  persistence.
- :class:`AgentMessagingConfig` for policy (allowed backends, message
  size caps, timeouts).

``list_threads``/``read_thread_messages`` are the unscoped GAP-5/D1
substrate reads the session-ledger projection consumes; ``peer_send``/
``peer_inbox`` and the role-addressed delivery methods are the live
peer-messaging surface. This module is **not** an HTTP layer.
Validation errors raise typed exceptions; the calling plugin maps them
to HTTP responses.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final, Literal

from ananta.interfaces.state_management_interface import StateManagementInterface
from ananta.services.state_service.ordered_query import normalize_sort_value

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
    RoleCoveredMark,
    RoleMessagePersisted,
    RoleReadCoverage,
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
from .role_binding import (
    AGENT_ROLE_BINDING_NAMESPACE,
    COL_AGENT_INSTANCE_ID,
    COL_ROLE,
    TABLE_ROLE_BINDING,
)
from .role_cursor import (
    RoleCursorOutcome,
    RoleCursorRejectedError,
    RoleCursorScope,
    decode_role_cursor,
)
from .role_inbox import (
    ROLE_SECTION_BYTE_CEILING,
    build_role_section,
    merge_undelivered_oldest_first,
)
from .role_read_models import RoleReadAck, RoleReadPage, RoleReadReceiptResult
from .role_read_pages import (
    held_role_scope_hash,
    page_external_id,
    page_item_digest,
    page_item_external_id,
    page_token,
    token_digest,
)
from .role_read_receipts import receipt_external_id, watermark_external_id
from .schema import (
    COL_ACTIVITY_AT_EMISSION,
    COL_CONSUMED,
    COL_CONSUMED_AT,
    COL_EMIT_COUNT,
    COL_EMITTED_TO_AGENT_INSTANCE_ID,
    COL_EMITTED_TO_AGENT_SESSION_ID,
    COL_ESCALATED,
    COL_ESCALATED_AT,
    COL_ESCALATION_REASON,
    COL_LAST_EMITTED_AT,
    ESCALATION_REASON_CAP,
    RECIPIENT_KIND_ROLE,
    ROLE_THREAD_PREFIX,
    TABLE_AGENT_ROLE_MESSAGE,
    TABLE_ROLE_COVERED_MARK,
    TABLE_ROLE_READ_PAGE,
    TABLE_ROLE_READ_PAGE_ITEM,
    TABLE_ROLE_READ_RECEIPT,
    TABLE_ROLE_READ_WATERMARK,
    role_covered_mark_external_id,
)
from .schema import NAMESPACE as _ROLE_NAMESPACE
from .state_results import require_completed, require_records, require_updated
from .thread_cursor import decode_thread_cursor, encode_thread_cursor

logger = logging.getLogger(__name__)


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


# Receipt filtering may need to scan past a fully acknowledged prefix.  Keep
# that repair bounded; an exhausted budget is an explicit incomplete read, not
# a false "no older rows" answer that strands unserved mail.  The read returns
# the visible rows it already holds and marks the scan truncated
# (``RoleReadCoverage.scan_truncated`` plus a continuation cursor); it never
# raises, because a raise discards the unserved rows the budget was spent on.
_ROLE_RECEIPT_REFILL_MAX_PAGES = 100


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class AgentMessagingError(Exception):
    """Base error for the service surface.

    ``code`` is a stable string suitable for inclusion in HTTP error
    payloads (e.g. ``"agent_thread_busy"``).  ``http_status`` is a
    suggestion to the calling HTTP layer; the layer is free to remap.
    """

    code: str = "agent_messaging_error"
    http_status: int = 400


class AgentMessagingDisabledError(AgentMessagingError):
    code = "agent_messaging_disabled"
    http_status = 503


class AgentRequestInvalidError(AgentMessagingError):
    code = "agent_request_invalid"
    http_status = 400


# ---------------------------------------------------------------------------
# Config + dependencies
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AgentMessagingConfig:
    """Policy snapshot bound at service construction time."""

    enabled: bool = True
    allowed_backends: tuple[str, ...] = ("codex", "claude_code")
    allowed_working_directory_roots: tuple[str, ...] = ()
    max_message_bytes: int = 65_536
    max_thread_messages: int = 1_000
    default_timeout_seconds: int = 600
    max_timeout_seconds: int = 1_800


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


def role_message_external_id(
    recipient_kind: str,
    recipient_key: str,
    message_id: str,
) -> str:
    """Deterministic idempotency key for a role-addressed envelope.

    ``message_id`` is stable per logical send (not per transport attempt),
    so transport retries of the same send collapse to one row while
    distinct sends get distinct keys.
    """
    return f"{recipient_kind}:{recipient_key}:{message_id}"


def _serialize_role_content(content: MessageContent) -> list[dict[str, object]]:
    """Render the typed message parts to JSON-storable dicts for the envelope."""
    return [{"type": part.type, "text": part.text} for part in content]


def _result_records(result: object) -> list[dict[str, object]]:
    """Records from a COMPLETED query ActionResult — fails loud on a provider error.

    Delegates to :func:`require_records` (Codex BLOCKER-1): a non-completed
    ``action_status`` RAISES ``StateOperationError`` rather than masquerading as
    an empty result (which let a DB fault read as an empty-but-healthy section).
    """
    return require_records(result)


def _role_row_key(record: dict[str, object]) -> tuple[str, str]:
    """The tie-safe ``(created_at, id)`` sort key for one role-message row.

    Same shape and comparator (``normalize_sort_value``) as
    ``role_inbox._merge_sort_key`` — deliberately duplicated rather than
    imported, since importing it would put a private ``role_inbox`` symbol on
    a cross-module boundary for a two-line function.
    """
    return (
        normalize_sort_value(record.get("created_at")),
        normalize_sort_value(record.get("id")),
    )


def _apply_role_floor(
    records: list[dict[str, object]],
    mark: tuple[str, str] | None,
) -> tuple[list[dict[str, object]], bool]:
    """Drop rows at/below ``mark`` (design §5b.i — a post-fetch filter, not a
    query-level ``after`` bound; see the design doc for why those are NOT the
    same mechanism). Returns ``(kept, truncated)`` — ``truncated`` is True
    iff at least one row was dropped, the signal ``list_silent_for_roles``
    threads into ``build_role_section``'s floor-stop mint predicate.

    ``mark is None`` (no attestation yet for this role) is a no-op — §12.3's
    fail-direction: absent mark, unchanged query, over-page never under-page.
    """
    if mark is None:
        return records, False
    kept = [record for record in records if _role_row_key(record) > mark]
    return kept, len(kept) < len(records)


def _max_role_key(marks: Iterable[tuple[str, str]]) -> tuple[str, str] | None:
    """The MAX (newest) ``(created_at, id)`` pair across a set of marks.

    Design §5b.iii: the shared per-call ``role_after`` cursor is a single
    value applied to every held role's query, so a role-specific floor can't
    be resumed with one shared seed. MAX over-includes (a role whose own
    mark is older resurfaces some already-covered rows on the resume walk);
    MIN would under-include (a role whose own mark is newer would have
    not-yet-resumed pre-mark history silently skipped). Over-page is
    §12.3's fail direction, so MAX is the only safe choice.
    """
    values = list(marks)
    if not values:
        return None
    return max(
        values,
        key=lambda pair: (normalize_sort_value(pair[0]), normalize_sort_value(pair[1])),
    )


def _project_role_covered_mark(record: dict[str, object]) -> RoleCoveredMark:
    """Project a raw ``role_covered_mark`` row to the public dataclass."""
    return RoleCoveredMark(
        recipient_key=str(record.get("recipient_key", "")),
        covered_created_at=str(record.get("covered_created_at", "")),
        covered_id=str(record.get("covered_id", "")),
        covered_message_id=str(record.get("covered_message_id", "")),
        attested_at=str(record.get("attested_at", "")),
    )


ROLE_MESSAGE_VISIBLE: Final = "visible"
ROLE_MESSAGE_ABSENT: Final = "message_absent"
ROLE_MESSAGE_BELOW_COVERED_MARK: Final = "below_covered_mark"
ROLE_MESSAGE_ALREADY_RECEIPTED: Final = "already_receipted"
RoleMessageVisibilityVerdict = Literal["visible", "message_absent", "below_covered_mark", "already_receipted"]


@dataclass(frozen=True, slots=True)
class RoleMessageVisibility:
    """Whether a holder's ordinary role read can return one exact role message.

    ``verdict`` names the first ordinary-read rule that hides the row, in the
    order the read applies them: no live row, at or below the role's covered
    mark, already receipted by this holder. ``visible`` means none applies.
    ``row_key`` is the row's ``(created_at, id)`` and ``covered_mark`` the
    role's mark, each ``None`` when there is none to name.
    """

    verdict: RoleMessageVisibilityVerdict
    row_key: tuple[str, str] | None
    covered_mark: tuple[str, str] | None


# REL-05 re-emit window + cap defaults (plugin-config-surfaced; Q1). The window
# is the minimum gap between emissions of the same owed message (most sessions
# turn within it, so the first re-emit is genuine deafness, not impatience); the
# cap bounds total emissions (original + re-emits). The confirm that reaches the
# cap marks the row terminal (``escalated``, reason ``cap_reached``) in the same
# guarded update, and the poll filters ``emit_count < cap`` in the query.
DEFAULT_RE_EMIT_WINDOW_S = 300.0
DEFAULT_RE_EMIT_CAP = 3
# Guarded confirm tries: a confirm whose ``emit_count``-guarded update loses to
# a concurrent confirm re-reads and tries again, at most this many times in all,
# then reports False (nothing recorded) rather than raising.
_CONFIRM_TRIES = 3


def _parse_iso(value: object) -> datetime | None:
    """Parse a stored ISO-8601 timestamp cell to an aware (UTC) datetime, or ``None``.

    State-store ``DATETIME`` columns are ``timestamp without time zone``, so every
    stored cell reads back offset-NAIVE (UTC wall-clock) while this module's live
    datetimes (``_clock`` = ``datetime.now(UTC)``, the bridge activity stamp) are
    offset-AWARE UTC. Coerce a naive parse to UTC at this single boundary so every
    comparison in the module is aware-vs-aware (all values are UTC) and the
    owed-delivery sweep/drain never hits a naive-vs-aware ``TypeError``.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _as_int(value: object) -> int:
    """A state-row integer cell coerced to ``int`` (0 for a missing/other cell)."""
    return value if isinstance(value, int) else 0


def _within_reemit_window(
    last_emitted_at: object,
    now: datetime,
    re_emit_window_s: float,
) -> bool:
    """True iff an emission happened too recently to re-emit yet.

    A row never emitted (``last_emitted_at`` NULL) is NOT within the window — it
    is eligible immediately (the role original's first drain). Otherwise the row
    must wait ``re_emit_window_s`` from its last emission before re-emit.
    """
    emitted = _parse_iso(last_emitted_at)
    if emitted is None:
        return False
    return (now - emitted).total_seconds() < re_emit_window_s


def _owed_after_window(
    rows: list[dict[str, object]],
    *,
    now: datetime,
    re_emit_window_s: float,
) -> list[dict[str, object]]:
    """Keep only rows outside the re-emit window. Order-preserving.

    The cap is already a query filter (``emit_count < cap``); the window stays
    here because it needs ``last_emitted_at IS NULL OR last_emitted_at <=
    now - window`` and the state filter grammar has no OR.
    """
    return [row for row in rows if not _within_reemit_window(row.get(COL_LAST_EMITTED_AT), now, re_emit_window_s)]


def _confirm_updates(
    *,
    emit_count: int,
    cap: int,
    now_iso: str,
    agent_instance_id: str,
    agent_session_id: str,
    activity_at_emission: str | None,
) -> dict[str, object]:
    """Column writes of one emission confirm for a row read at ``emit_count``.

    The count rises by one up to ``cap`` and never past it: a row read at or
    past the cap (counted before the terminal mark existed) keeps its count.
    The confirm that leaves the count at the cap also writes the terminal mark,
    in the same update.
    """
    confirmed_count = emit_count + 1 if emit_count < cap else emit_count
    updates: dict[str, object] = {
        "delivered": True,
        COL_EMIT_COUNT: confirmed_count,
        COL_LAST_EMITTED_AT: now_iso,
        COL_EMITTED_TO_AGENT_INSTANCE_ID: agent_instance_id,
        COL_EMITTED_TO_AGENT_SESSION_ID: agent_session_id,
        COL_ACTIVITY_AT_EMISSION: activity_at_emission,
    }
    if confirmed_count >= cap:
        updates[COL_ESCALATED] = True
        updates[COL_ESCALATED_AT] = now_iso
        updates[COL_ESCALATION_REASON] = ESCALATION_REASON_CAP
    return updates


def escalate_capped_role_messages(
    state: StateManagementInterface,
    *,
    cap: int,
    now: datetime,
) -> int:
    """Write the terminal cap mark on every owed role message already at the cap.

    Rows counted to the cap before the confirm wrote the mark in the same update
    still carry ``escalated=false``. This marks every important, unconsumed,
    unescalated row with ``emit_count >= cap`` in ONE ``update_state`` statement:
    ``escalated=true``, ``escalated_at=now``, ``escalation_reason='cap_reached'``.
    ``consumed`` and the mail are untouched and nothing is deleted. Idempotent:
    a marked row no longer matches ``escalated=false``. Returns the rows marked.
    """
    return require_updated(
        state.update_state(
            _ROLE_NAMESPACE,
            {
                "table": TABLE_AGENT_ROLE_MESSAGE,
                "filters": {
                    "important": True,
                    COL_CONSUMED: False,
                    COL_ESCALATED: False,
                    COL_EMIT_COUNT: {"op": "gte", "value": cap},
                },
            },
            {
                COL_ESCALATED: True,
                COL_ESCALATED_AT: now.isoformat(),
                COL_ESCALATION_REASON: ESCALATION_REASON_CAP,
            },
        ),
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
        self._clock = clock or (lambda: datetime.now(UTC))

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
        self._require_enabled()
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
        self._require_enabled()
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
        self._require_enabled()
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
        self._require_enabled()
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
        ) = self._collect_role_section(effective_request)
        role_page_truncated = role_status is RoleSectionStatus.OK and next_role_cursor is not None
        role_truncation_reason: RoleTruncationReason | None = None
        role_byte_ceiling: int | None = None
        if role_page_truncated:
            if len(role_entries) < effective_request.limit:
                role_truncation_reason = RoleTruncationReason.BYTE_CEILING
                role_byte_ceiling = ROLE_SECTION_BYTE_CEILING
            else:
                role_truncation_reason = RoleTruncationReason.ROW_LIMIT
        role_read_page_token, role_read_page_status = self._role_read_page_outcome(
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

    def _role_read_page_outcome(
        self,
        *,
        request: PeerInboxRequest,
        role_status: RoleSectionStatus,
        role_entries: tuple[PeerInboxEntry, ...],
    ) -> tuple[str | None, str]:
        """Issue a pending page only for a successful non-observer role page."""
        if role_status is RoleSectionStatus.ERROR:
            return None, "error"
        if request.observer or not request.recipient_agent_session_id:
            return None, "disabled"
        if not role_entries:
            return None, "no_entries"
        try:
            if self._is_role_history_read(request):
                return None, "disabled"
            issued = self.issue_role_read_page(
                agent_session_id=request.recipient_agent_session_id,
                agent_instance_id=request.recipient_agent_instance_id,
                held_roles=tuple(self._enumerate_held_roles(request.recipient_agent_instance_id)),
                include_important=request.include_important,
                entries=role_entries,
            )
        except Exception:  # noqa: BLE001 - rows remain visible on issuance fault
            logger.exception("role read page issuance failed; preserving inbox rows")
            return None, "error"
        return issued.token, issued.status

    def _is_role_history_read(self, request: PeerInboxRequest) -> bool:
        if request.role_after is None:
            return False
        held = tuple(self._enumerate_held_roles(request.recipient_agent_instance_id))
        scope = RoleCursorScope(
            include_important=request.include_important,
            held_roles=held,
            agent_instance_id=request.recipient_agent_instance_id,
        )
        _, history = self._decode_role_after(request.role_after, scope)
        return history

    def _collect_role_section(
        self,
        request: PeerInboxRequest,
    ) -> tuple[
        tuple[PeerInboxEntry, ...],
        str | None,
        bool,
        str | None,
        RoleSectionStatus,
        str | None,
        tuple[RoleReadCoverage, ...],
    ]:
        """Compute the role section inside the Q1 fault-domain boundary.

        Returns ``(role_entries, next_role_cursor, role_floor_applied,
        role_history_cursor, status, error, role_read_coverage)``. On success:
        the merged page + cursor + the pull-surface-boundary floor signal
        (design §3/§5b) + ``OK`` + ``None`` + the per-role read coverage. On ANY
        role-side failure: empty page, no cursor, no floor signal, ``ERROR`` +
        ``repr(exc)`` (logged at ERROR with traceback), no coverage. The broad ``except`` is the deliberate fault-domain boundary
        — its scope is this one seam, so it cannot hide a fault anywhere else.
        """
        try:
            (
                (
                    role_entries,
                    next_role_cursor,
                    role_floor_applied,
                    role_history_cursor,
                ),
                role_read_coverage,
            ) = self._read_role_section(
                agent_instance_id=request.recipient_agent_instance_id,
                include_important=request.include_important,
                limit=request.limit,
                role_after=request.role_after,
                observer=request.observer,
                include_covered=request.include_covered,
                since=request.since_created_at,
            )
        except Exception as exc:  # noqa: BLE001 — the Q1 fault-domain boundary
            logger.exception(
                "peer_inbox role section failed for instance %s (role_after=%r); serving instance section only",
                request.recipient_agent_instance_id,
                request.role_after,
            )
            return (), None, False, None, RoleSectionStatus.ERROR, repr(exc), ()
        return (
            role_entries,
            next_role_cursor,
            role_floor_applied,
            role_history_cursor,
            RoleSectionStatus.OK,
            None,
            role_read_coverage,
        )

    # ------------------------------------------------------------------
    # Role-addressed delivery store (v10 Control #1) — state-interface ONLY
    #
    # core__agent_role_message is the single authoritative delivery envelope
    # for role-addressed peer messages. Every access below goes through the
    # high-level state interface (upsert_state / query_ordered / update_state);
    # there is deliberately NO raw SQL and NO core__agent_message projection.
    # ------------------------------------------------------------------

    def persist_role_message(
        self,
        *,
        recipient_kind: str,
        recipient_key: str,
        message_id: str,
        sender_agent_id: str,
        sender_agent_instance_id: str,
        sender_session_label: str | None,
        important: bool,
        content: MessageContent,
        sender_principal_kind: str = "unknown",
        sender_transport_principal: str = "unknown",
        sender_identity_trust: str = "unknown",
    ) -> RoleMessagePersisted:
        """Single authoritative write for a role-addressed message (B2 keystone).

        Exactly ONE persistence write — an idempotent ``upsert_state`` into
        ``core__agent_role_message`` keyed on the deterministic
        ``external_id``. No second table, no thread row, no
        ``core__agent_message`` projection — so there is no non-atomic
        dual-write and no "durable message with no delivery record" gap.

        Returns the ``message_id`` (the durable handle the caller surfaces)
        AND the persisted row's ``created_at``, read back after the write.
        The read-back is required, not incidental: ``upsert_state`` returns
        only ``{"generated_id", "upserted"}``, the column is set by the state
        standardizer rather than written here, and ``created_at`` is the exact
        quantity the role-inbox section orders and pages on — so it is the only
        value a watcher may advance its ``role_high_water`` mark against.
        See :class:`RoleMessagePersisted` for why a clock reading taken beside
        the write is NOT an acceptable substitute.
        """
        self._require_enabled()
        external_id = role_message_external_id(
            recipient_kind,
            recipient_key,
            message_id,
        )
        record: dict[str, object] = {
            "external_id": external_id,
            "recipient_kind": recipient_kind,
            "recipient_key": recipient_key,
            "message_id": message_id,
            "sender_agent_id": sender_agent_id,
            "sender_agent_instance_id": sender_agent_instance_id,
            "sender_session_label": sender_session_label,
            "sender_principal_kind": sender_principal_kind,
            "sender_transport_principal": sender_transport_principal,
            "sender_identity_trust": sender_identity_trust,
            # Synthetic, deterministic role-channel handle — display only,
            # never dereferenced as a live thread.
            "thread_id": f"{ROLE_THREAD_PREFIX}{recipient_key}",
            "important": important,
            "delivered": False,
            # REL-05 (Q5): a fresh role message is un-consumed. Written EXPLICITLY
            # (like ``delivered``) so the consumed-gated drain predicate matches it
            # under an equality filter, not only via the column's DB default.
            COL_CONSUMED: False,
            # RIDER-1: a fresh role message is not escalated. Explicit (same
            # reason as ``consumed``) so the drain's ``escalated=false`` filter
            # matches it under the equality grammar.
            COL_ESCALATED: False,
            # A fresh role message has not been emitted. Explicit (same reason
            # as ``consumed``) so the drain's ``emit_count < cap`` filter
            # matches it whatever store applies the column default; a NULL
            # count would compare UNKNOWN and drop the row from the drain.
            COL_EMIT_COUNT: 0,
            "content": _serialize_role_content(content),
        }
        require_completed(
            self._state.upsert_state(
                _ROLE_NAMESPACE,
                {
                    "table": TABLE_AGENT_ROLE_MESSAGE,
                    "record": record,
                    "conflict_columns": ["external_id"],
                },
            ),
            "upsert agent_role_message",
        )
        row = self._read_owed_row(TABLE_AGENT_ROLE_MESSAGE, external_id)
        if row is None:
            # The row was just written under this exact external_id; its absence
            # means the write did not land as reported. Fail loudly rather than
            # dispatching with an empty timestamp — a caller that received ""
            # would silently stop advancing the watcher mark, which is a wake
            # storm rather than a visible error.
            raise AgentMessagingError(
                f"role message {external_id!r} not readable immediately after its own upsert reported success",
            )
        created_at = normalize_sort_value(row.get("created_at"))
        role_row_id = str(row.get("id", ""))
        if not role_row_id:
            raise AgentMessagingError("role message row omitted its durable envelope id")
        return RoleMessagePersisted(
            message_id=message_id,
            created_at=created_at,
            role_row_id=role_row_id,
        )

    def list_undelivered_for(
        self,
        *,
        recipient_kind: str,
        recipient_key: str,
        limit: int,
        after: tuple[object, object] | None = None,
        cap: int = DEFAULT_RE_EMIT_CAP,
    ) -> list[dict[str, object]]:
        """Oldest-first page of un-CONSUMED IMPORTANT messages under the cap.

        The at-least-once drain (Control #5) calls this repeatedly until the
        page is empty. REL-05 (Q5): the stop predicate is ``consumed = false``
        (equality) — NOT ``delivered = false``. ``delivered`` stays the
        emission-bookkeeping bit (flipped on emission), but a message that was
        emitted yet never entered a turn context (Vector B) has
        ``consumed=false`` and is re-owed here. The CAP is part of the query
        (``emit_count < cap``), so a capped row never reaches Python however
        many there are; ``idx_agent_role_message_owed`` covers the equality
        prefix and the order, so the page stops at ``limit``. The re-emit
        WINDOW (which needs an OR the filter grammar lacks) is applied in Python
        by the caller (:meth:`list_undelivered_for_instance`). The composite
        ``(created_at, id)`` ascending order is genuinely oldest-first (the
        primitive rejects a non-composite order), so an old row's wait is
        bounded by its FIFO position and never starves under newer arrivals. A
        role recipient keys on ``recipient_key`` only → cross-kind takeover.
        """
        query: dict[str, object] = {
            "table": TABLE_AGENT_ROLE_MESSAGE,
            "filters": {
                "recipient_kind": recipient_kind,
                "recipient_key": recipient_key,
                "important": True,
                COL_CONSUMED: False,
                # RIDER-1 (starvation fix): terminal-escalated rows drop from
                # the owed query, so a capped-dormant row can no longer fill
                # the oldest limit-page and starve a genuinely-owed newer row.
                COL_ESCALATED: False,
                # A row emitted ``cap`` times is no longer owed. Filtering it
                # here, not in Python, keeps a capped backlog off every poll.
                COL_EMIT_COUNT: {"op": "lt", "value": cap},
            },
            "order_by": [("created_at", "asc"), ("id", "asc")],
            "limit": limit,
        }
        if after is not None:
            query["after"] = after
        result = self._state.query_ordered(_ROLE_NAMESPACE, query)
        return _result_records(result)

    def mark_delivered(self, *, external_id: str) -> None:
        """Flip ``delivered = true`` once the holder's transport emitted it.

        A single atomic ``update_state`` — idempotent (re-setting ``true`` is a
        no-op), so a dedup-suppressed re-encounter that still re-marks is
        safe. The row PERSISTS (audit); it is never deleted to signal delivery.
        REL-05 note: this flips ONLY ``delivered`` (the emission bit); the
        consumption stop (``consumed``) is stamped separately by
        :meth:`reconcile_role_consumption`, and the emit bookkeeping (F3 +
        cap) rides :meth:`mark_delivered_for_instance`.
        """
        require_completed(
            self._state.update_state(
                _ROLE_NAMESPACE,
                {
                    "table": TABLE_AGENT_ROLE_MESSAGE,
                    "filters": {"external_id": external_id},
                },
                {"delivered": True},
            ),
            "update agent_role_message.delivered",
        )

    def mark_delivered_for_instance(
        self,
        *,
        external_id: str,
        recipient_key: str,
        agent_instance_id: str,
        agent_session_id: str,
        activity_at_emission: str | None,
        cap: int = DEFAULT_RE_EMIT_CAP,
    ) -> bool:
        """Ownership-fenced, count-guarded emission confirm (Control #5 + REL-05 F3).

        Records an emission ONLY if ``agent_instance_id`` currently holds
        ``recipient_key`` — a displaced/zombie holder cannot mark deliveries or
        suppress another holder's drain. Flips ``delivered=true`` (the emission
        bit) AND records the REL-05 bookkeeping: ``emit_count + 1``,
        ``last_emitted_at = now``, and (F3) ``emitted_to_agent_instance_id =
        agent_instance_id`` — so the consumption stamp later requires activity
        from THIS instance, and displacement re-owes to the new holder.

        Compare-and-set: the row's ``emit_count`` n is read, then ONE update
        guarded by ``external_id``, ``escalated=false`` and ``emit_count=n``
        writes the confirmation. The confirmation that brings the count to
        ``cap`` writes the terminal mark (``escalated``, ``escalated_at``,
        ``escalation_reason='cap_reached'``) in that same update, so the row
        leaves the owed poll as it reaches the cap and no later confirm counts
        it again. A row already past the cap without the mark keeps its count
        and gets the mark. A guarded update that loses to a concurrent confirm
        (0 rows) re-reads and tries again, ``_CONFIRM_TRIES`` times in all.

        Returns ``True`` when the emission was recorded; ``False`` when the
        fence rejected, the row is missing or already terminal, or every
        guarded try lost. A lost race is never raised; a state fault is.

        QUIET-GAP binding (a): ``activity_at_emission`` — the recipient's
        ``last_model_activity_at`` as of THIS emission — is re-captured on every
        confirm, so each emission is tested against its own quiet gap rather than
        against a pair that keeps sliding forward after the fact.

        emit_count precision note: every confirm is counted once (the guard
        serialises concurrent confirms), so a caller that confirms one emission
        twice still counts it twice; the cap and its mark bound the total.
        """
        if recipient_key not in self._enumerate_held_roles(agent_instance_id):
            return False
        for _ in range(_CONFIRM_TRIES):
            row = self._read_owed_row(TABLE_AGENT_ROLE_MESSAGE, external_id)
            if row is None or row.get(COL_ESCALATED):
                return False
            emit_count = _as_int(row.get(COL_EMIT_COUNT))
            updated = require_updated(
                self._state.update_state(
                    _ROLE_NAMESPACE,
                    {
                        "table": TABLE_AGENT_ROLE_MESSAGE,
                        "filters": {
                            "external_id": external_id,
                            COL_ESCALATED: False,
                            COL_EMIT_COUNT: emit_count,
                        },
                    },
                    _confirm_updates(
                        emit_count=emit_count,
                        cap=cap,
                        now_iso=self._clock().isoformat(),
                        agent_instance_id=agent_instance_id,
                        agent_session_id=agent_session_id,
                        activity_at_emission=activity_at_emission,
                    ),
                ),
            )
            if updated > 0:
                return True
        return False

    def list_undelivered_for_instance(
        self,
        *,
        agent_instance_id: str,
        limit: int,
        now: datetime | None = None,
        re_emit_window_s: float = DEFAULT_RE_EMIT_WINDOW_S,
        cap: int = DEFAULT_RE_EMIT_CAP,
    ) -> list[dict[str, object]]:
        """Oldest-first repair-drain page across every role the instance holds.

        The Control #5 repair loop (and the ``POST /peer/drain`` route) call
        this each pass: enumerate the roles bound to ``agent_instance_id`` (the
        fence — only roles this instance currently holds), gather their
        un-CONSUMED IMPORTANT rows oldest-first, and global-merge to the oldest
        ``limit``. REL-05 (Q5): a row is owed while ``consumed=false``,
        ``escalated=false`` and under the CAP (``emit_count < cap``, filtered
        in the query); the re-emit WINDOW (no re-emit sooner than
        ``re_emit_window_s`` after the last emission) is applied in Python here,
        PER ROLE before the merge so a within-window row never occupies a merge
        slot ahead of an eligible one. Returns ``[]`` for a holder with no roles.
        """
        held_roles = self._enumerate_held_roles(agent_instance_id)
        if not held_roles:
            return []
        cutoff = now or self._clock()
        per_role = [
            self._eligible_undelivered_for_role(
                role=role,
                limit=limit,
                now=cutoff,
                re_emit_window_s=re_emit_window_s,
                cap=cap,
            )
            for role in held_roles
        ]
        return merge_undelivered_oldest_first(per_role, limit)

    def _eligible_undelivered_for_role(
        self,
        *,
        role: str,
        limit: int,
        now: datetime,
        re_emit_window_s: float,
        cap: int,
    ) -> list[dict[str, object]]:
        """Collect one role's first ``limit`` eligible owed rows by keyset scan.

        The cap is in the query, so a capped row is never read here. The re-emit
        window is not: it needs an OR the state filter grammar lacks. Applying a
        raw ``limit`` before that Python filter would re-read the same
        within-window prefix forever and hide a newer eligible row, so advance
        on the raw oldest-first ``(created_at, id)`` key until enough eligible
        rows are found or the role is exhausted; only then does the global merge
        apply its limit. The rows this loop reads beyond the eligible ones are
        the role's emissions inside the window, not its backlog.
        """
        eligible: list[dict[str, object]] = []
        after: tuple[object, object] | None = None
        while len(eligible) < limit:
            raw_page = self.list_undelivered_for(
                recipient_kind=RECIPIENT_KIND_ROLE,
                recipient_key=role,
                limit=limit,
                after=after,
                cap=cap,
            )
            if not raw_page:
                break
            eligible.extend(
                _owed_after_window(
                    raw_page,
                    now=now,
                    re_emit_window_s=re_emit_window_s,
                )
            )
            if len(raw_page) < limit:
                break
            last = raw_page[-1]
            after = (last.get("created_at"), last.get("id"))
        return eligible[:limit]

    def mark_role_consumed_on_ack(self, *, external_id: str) -> bool:
        """Watcher events-ack consumption for ONE role row.

        A no-MCP watcher acknowledged the bridge event carrying this role
        delivery — its long-poll cursor moved past it, so the bytes are
        provably streamed into the watch output. That is the pull-recipient
        equivalent of entering a turn: stamp ``consumed`` (drops the row from
        the owed drain and the escalation sweep) and flip ``delivered`` (the
        ack IS the emission confirm a forwarder would otherwise POST).
        Predicated on ``important=true AND consumed=false`` so re-acks and
        silent rows are no-ops. Returns True when a row was stamped.
        """
        return 0 < require_updated(
            self._state.update_state(
                _ROLE_NAMESPACE,
                {
                    "table": TABLE_AGENT_ROLE_MESSAGE,
                    "filters": {
                        "external_id": external_id,
                        "important": True,
                        COL_CONSUMED: False,
                    },
                },
                {
                    "delivered": True,
                    COL_CONSUMED: True,
                    COL_CONSUMED_AT: self._clock().isoformat(),
                },
            ),
        )

    # A4 (2026-08-04): the REL-05 direct-IMPORTANT-send outbox
    # (core__agent_direct_wake) and the ESCALATION half of the role delivery
    # apparatus (list_escalatable_direct/role, mark_direct_escalated,
    # mark_role_escalated, _stamp_consumed_rows, reconcile_direct_consumption,
    # persist_direct_wake, rehome_owed_direct_wakes, list_owed_direct_for_instance,
    # mark_direct_emitted_for_instance, mark_direct_consumed_on_ack) retired
    # here — Guard 1 ("no model-initiated call since emission") was blind to
    # local-only work; no sweep replaced it (nothing on a clock watches a
    # session; state is read on demand). The ROLE delivery
    # durability guarantee (list_undelivered_for/list_undelivered_for_instance,
    # mark_delivered_for_instance, mark_role_consumed_on_ack, persist_role_message)
    # is untouched. core__agent_direct_wake and the role message's
    # escalation-only columns (escalated/escalated_at/escalation_reason,
    # emitted_to_agent_instance_id/emitted_to_agent_session_id) are left in
    # the schema, code-only retirement per operator ruling — tracked as
    # follow-on debt, not dropped this slice. Since then the role confirm
    # (mark_delivered_for_instance) writes escalated/escalated_at/
    # escalation_reason again: the confirm that reaches the re-emit cap marks
    # the row terminal ('cap_reached') in the same guarded update. No sweep or
    # sender signal came back with it.

    def _read_owed_row(
        self,
        table: str,
        external_id: str,
    ) -> dict[str, object] | None:
        """Read one row by ``external_id`` from ``table`` (or ``None``)."""
        result = self._state.query_state(
            _ROLE_NAMESPACE,
            {"table": table, "filters": {"external_id": external_id}},
        )
        rows = require_records(result)
        return rows[0] if rows else None

    def list_silent_for_roles(
        self,
        *,
        agent_instance_id: str,
        include_important: bool,
        limit: int,
        role_after: str | None,
        observer: bool = False,
        include_covered: bool = False,
        since: datetime | None = None,
    ) -> tuple[tuple[PeerInboxEntry, ...], str | None, bool, str | None]:
        """The role-inbox section — a global ``(created_at, id)`` k-way merge.

        The page, cursor, floor signal and history cursor of
        :meth:`_read_role_section`, which also returns the per-role coverage
        ``peer_inbox`` reports.
        """
        return self._read_role_section(
            agent_instance_id=agent_instance_id,
            include_important=include_important,
            limit=limit,
            role_after=role_after,
            observer=observer,
            include_covered=include_covered,
            since=since,
        )[0]

    def _read_role_section(
        self,
        *,
        agent_instance_id: str,
        include_important: bool,
        limit: int,
        role_after: str | None,
        observer: bool = False,
        include_covered: bool = False,
        since: datetime | None = None,
    ) -> tuple[
        tuple[tuple[PeerInboxEntry, ...], str | None, bool, str | None],
        tuple[RoleReadCoverage, ...],
    ]:
        """The role-inbox section and its per-role coverage.

        Enumerates the roles ``agent_instance_id`` currently holds from
        ``agent_role_binding`` (NOT ``resolve_role``, which is per-name and
        cannot enumerate — Codex check #2), runs a per-role recent-first
        ``query_ordered`` over ``agent_role_message``, applies the
        pull-surface-boundary floor (design §3/§5b — post-fetch, per role,
        against ``role_covered_mark``), k-way merges into the global
        top-``limit`` (with the byte ceiling, §4), and pages by an opaque
        scope-bound cursor.

        Default ``include_important=True`` is the catch-up/recovery view: it
        OMITS both the ``important`` and ``delivered`` filters so already-
        delivered IMPORTANT rows resurface (there is deliberately no
        ``core__agent_message`` projection to fall back on).
        ``include_covered=True`` reads with no floor, so a consumer that must
        see every row (the authorization helper) is never blinded by a mark
        any reader advanced; it is observer-only because it is a read of rows
        the caller may already have been shown.
        ``include_important=False`` is an explicit silent-only status view.
        ``since`` is the time horizon: a strict ``created_at`` range on the
        per-role query, so a row at or before it is never read and the page
        cursor and exhaustion stay truthful inside the window. It is independent
        of the covered-mark floor, and a row newer than both is returned.
        Returns ``(((), None, False, None), ())`` for a holder with no roles.
        The coverage names every role read and counts, per role, the rows the
        floor and a read receipt hid inside the window this call scanned (no
        extra query: the counts fall out of the floor and receipt steps below).
        Re-readable + durable (rows are never consumed on read).
        """
        if include_covered and not observer:
            raise AgentRequestInvalidError("include_covered requires observer")
        held_roles = self._enumerate_held_roles(agent_instance_id)
        if not held_roles:
            return ((), None, False, None), ()
        scope = RoleCursorScope(
            include_important=include_important,
            held_roles=tuple(held_roles),
            agent_instance_id=agent_instance_id,
        )
        after, history_read = self._decode_role_after(role_after, scope)
        skip_floor = history_read or include_covered
        marks = {} if skip_floor else self._read_role_covered_marks(held_roles)
        per_role_records: list[list[dict[str, object]]] = []
        any_floor_truncated = False
        coverage: list[RoleReadCoverage] = []
        truncated_scans: list[tuple[object, ...] | None] = []
        for role in held_roles:
            records, receipt_hidden, truncated_at = self._query_visible_role_page(
                recipient_key=role,
                include_important=include_important,
                limit=limit,
                after=after,
                agent_instance_id=agent_instance_id,
                filter_receipts=not observer and not skip_floor,
                since=since,
            )
            visible_count = len(records)
            records, truncated = _apply_role_floor(records, marks.get(role))
            any_floor_truncated = any_floor_truncated or truncated
            per_role_records.append(records)
            truncated_scans.append(truncated_at)
            coverage.append(
                RoleReadCoverage(
                    role=role,
                    covered_mark_present=role in marks,
                    floor_hidden=visible_count - len(records),
                    receipt_hidden=receipt_hidden,
                    scan_truncated=truncated_at is not None,
                )
            )
        resume_seed = _max_role_key(marks.values()) if marks else None
        section = build_role_section(
            per_role_records,
            scope=scope,
            limit=limit,
            history_read=history_read,
            any_floor_truncated=any_floor_truncated,
            resume_seed=resume_seed,
            truncated_scans=tuple(truncated_scans),
        )
        return section, tuple(coverage)

    def _query_visible_role_page(
        self,
        *,
        recipient_key: str,
        include_important: bool,
        limit: int,
        after: tuple[object, ...] | None,
        agent_instance_id: str,
        filter_receipts: bool,
        since: datetime | None = None,
    ) -> tuple[list[dict[str, object]], int, tuple[object, ...] | None]:
        """Refill through acknowledged rows without crossing an unserved row.

        Returns ``(visible, receipt_hidden, truncated_at)``: the second is how
        many scanned rows a read receipt hid, counted in the loop that already
        tests each row for one. ``truncated_at`` is ``None`` unless the scan
        spent ``_ROLE_RECEIPT_REFILL_MAX_PAGES`` pages before it held
        ``limit + 1`` visible rows; then it is the ``(created_at, id)`` the scan
        stopped after, so the caller can mark the read incomplete and continue
        from it. The rows already found are returned, never discarded.
        """
        visible: list[dict[str, object]] = []
        receipt_hidden = 0
        scan_after = after
        scanned_pages = 0
        while len(visible) < limit + 1:
            if scanned_pages >= _ROLE_RECEIPT_REFILL_MAX_PAGES:
                return visible, receipt_hidden, scan_after
            raw = self._query_role_page(
                recipient_key=recipient_key,
                include_important=include_important,
                limit=limit,
                after=scan_after,
                since=since,
            )
            scanned_pages += 1
            for record in raw:
                if not filter_receipts or not self._has_role_read_receipt(
                    recipient_key=recipient_key,
                    agent_instance_id=agent_instance_id,
                    role_row_id=str(record.get("id", "")),
                ):
                    visible.append(record)
                    if len(visible) == limit + 1:
                        return visible, receipt_hidden, None
                else:
                    receipt_hidden += 1
            if len(raw) < limit + 1:
                return visible, receipt_hidden, None
            scan_after = (raw[-1].get("created_at"), raw[-1].get("id"))
        return visible, receipt_hidden, None

    def _enumerate_held_roles(self, agent_instance_id: str) -> list[str]:
        """Roles currently bound to ``agent_instance_id`` (single state read).

        Touches the plugin-owned ``agent_role_binding`` namespace — the state
        interface is namespace-per-call, so one ``peer_inbox`` legitimately
        spans the ``core`` envelope namespace and this binding namespace.
        """
        result = self._state.query_state(
            AGENT_ROLE_BINDING_NAMESPACE,
            {
                # §9 CUTOVER: the role-inbox enumeration reads the v4 table.
                "table": TABLE_ROLE_BINDING,
                "filters": {COL_AGENT_INSTANCE_ID: agent_instance_id},
            },
        )
        roles: list[str] = []
        for record in _result_records(result):
            role = record.get(COL_ROLE)
            if isinstance(role, str) and role:
                roles.append(role)
        return roles

    def _has_role_read_receipt(
        self,
        *,
        recipient_key: str,
        agent_instance_id: str,
        role_row_id: str,
    ) -> bool:
        """Receipt existence is the sole weak-suppression authority."""
        if not role_row_id:
            return False
        row = self._read_owed_row(
            TABLE_ROLE_READ_RECEIPT,
            receipt_external_id(recipient_key, agent_instance_id, role_row_id),
        )
        return row is not None

    def issue_role_read_page(
        self,
        *,
        agent_session_id: str,
        agent_instance_id: str,
        held_roles: tuple[str, ...],
        include_important: bool,
        entries: tuple[PeerInboxEntry, ...],
    ) -> RoleReadPage:
        """Persist a pending exact page before returning its opaque token.

        This writes no receipts.  It is intentionally called only after the
        normal role page has been assembled, so cursor input can never choose
        page item content.
        """
        if not agent_session_id:
            raise AgentRequestInvalidError("recipient_agent_session_id is required for role page issuance")
        item_specs = [self._role_read_item_spec(entry) for entry in entries]
        if len(item_specs) > 1000:
            raise AgentRequestInvalidError("role read page exceeds 1000 issued items")
        token = page_token()
        digest = token_digest(token)
        external_id = page_external_id(digest)
        now = self._clock().isoformat()
        require_completed(
            self._state.upsert_state(
                _ROLE_NAMESPACE,
                {
                    "table": TABLE_ROLE_READ_PAGE,
                    "record": {
                        "external_id": external_id,
                        "token_hash": digest,
                        "agent_session_id": agent_session_id,
                        "agent_instance_id": agent_instance_id,
                        "held_role_scope_hash": held_role_scope_hash(held_roles),
                        "include_important": include_important,
                        "status": "pending",
                        "expected_item_count": len(item_specs),
                        "item_digest": page_item_digest(item_specs),
                        "issued_at": now,
                    },
                    "conflict_columns": ["external_id"],
                },
            ),
            "issue role_read_page",
        )
        for recipient_key, role_row_id, message_id, created_at in item_specs:
            require_completed(
                self._state.upsert_state(
                    _ROLE_NAMESPACE,
                    {
                        "table": TABLE_ROLE_READ_PAGE_ITEM,
                        "record": {
                            "external_id": page_item_external_id(external_id, role_row_id),
                            "page_external_id": external_id,
                            "recipient_key": recipient_key,
                            "role_row_id": role_row_id,
                            "role_message_id": message_id,
                            "role_created_at": created_at,
                        },
                        "conflict_columns": ["external_id"],
                    },
                ),
                "issue role_read_page_item",
            )
        return RoleReadPage(token=token, status="pending_ack", item_count=len(item_specs))

    @staticmethod
    def _role_read_item_spec(entry: PeerInboxEntry) -> tuple[str, str, str, str]:
        metadata = entry.message.metadata
        recipient_key = str(metadata.get("recipient_key", ""))
        role_row_id = str(metadata.get("role_row_id", ""))
        created_at = str(metadata.get("role_created_at", ""))
        if not recipient_key or not role_row_id or not created_at:
            raise AgentMessagingError("role page entry omitted immutable envelope identity")
        return recipient_key, role_row_id, entry.message.id, created_at

    def acknowledge_role_read_page(
        self,
        *,
        agent_session_id: str,
        agent_instance_id: str,
        token: str,
    ) -> RoleReadAck:
        """Convert immutable server-issued items to exact display receipts."""
        if not token:
            raise AgentRequestInvalidError("page_token is required")
        page = self._read_owed_row(TABLE_ROLE_READ_PAGE, page_external_id(token_digest(token)))
        if page is None:
            raise AgentRequestInvalidError("unknown role read page token")
        if page.get("agent_session_id") != agent_session_id or page.get("agent_instance_id") != agent_instance_id:
            raise AgentRequestInvalidError("role read page token belongs to another session or instance")
        current_roles = tuple(self._enumerate_held_roles(agent_instance_id))
        if page.get("held_role_scope_hash") != held_role_scope_hash(current_roles):
            raise AgentRequestInvalidError("role read page scope changed since issuance")
        items = self._read_complete_role_read_page_items(page)
        if str(page.get("status")) == "acked":
            return RoleReadAck(status="already_acked", receipt_count=len(items))
        for item in items:
            recipient_key = str(item.get("recipient_key", ""))
            row_id = str(item.get("role_row_id", ""))
            if not self._has_role_read_receipt(
                recipient_key=recipient_key,
                agent_instance_id=agent_instance_id,
                role_row_id=row_id,
            ):
                require_completed(
                    self._state.upsert_state(
                        _ROLE_NAMESPACE,
                        {
                            "table": TABLE_ROLE_READ_RECEIPT,
                            "record": {
                                "external_id": receipt_external_id(recipient_key, agent_instance_id, row_id),
                                "recipient_key": recipient_key,
                                "agent_instance_id": agent_instance_id,
                                "role_row_id": row_id,
                                "role_message_id": str(item.get("role_message_id", "")),
                                "role_created_at": str(item.get("role_created_at", "")),
                                "acknowledged_at": self._clock().isoformat(),
                            },
                            "conflict_columns": ["external_id"],
                            "on_conflict": "do_nothing",
                        },
                    ),
                    "insert role_read_receipt",
                )
            self._advance_role_read_watermark(
                recipient_key=recipient_key,
                agent_instance_id=agent_instance_id,
                created_at=str(item.get("role_created_at", "")),
                row_id=row_id,
                message_id=str(item.get("role_message_id", "")),
            )
        require_completed(
            self._state.update_state(
                _ROLE_NAMESPACE,
                {"table": TABLE_ROLE_READ_PAGE, "filters": {"external_id": str(page.get("external_id", "")), "status": "pending"}},
                {"status": "acked", "acked_at": self._clock().isoformat()},
            ),
            "ack role_read_page",
        )
        return RoleReadAck(status="acked", receipt_count=len(items))

    def _read_complete_role_read_page_items(
        self,
        page: dict[str, object],
    ) -> list[dict[str, object]]:
        expected_count = page.get("expected_item_count")
        expected_digest = page.get("item_digest")
        if not isinstance(expected_count, int) or not isinstance(expected_digest, str):
            raise AgentMessagingError("role read page is missing completeness metadata")
        if expected_count < 0 or expected_count > 1000:
            raise AgentMessagingError("role read page item count is out of bounds")
        items = require_records(
            self._state.query_ordered(
                _ROLE_NAMESPACE,
                {"table": TABLE_ROLE_READ_PAGE_ITEM, "filters": {"page_external_id": str(page.get("external_id", ""))}, "order_by": [("role_row_id", "asc"), ("external_id", "asc")], "limit": 1001, "unbounded": True},
            )
        )
        item_specs = [(str(item.get("recipient_key", "")), str(item.get("role_row_id", "")), str(item.get("role_message_id", "")), str(item.get("role_created_at", ""))) for item in items]
        if len(items) != expected_count or page_item_digest(item_specs) != expected_digest:
            raise AgentMessagingError("role read page items are incomplete or malformed")
        return items

    def _advance_role_read_watermark(
        self,
        *,
        recipient_key: str,
        agent_instance_id: str,
        created_at: str,
        row_id: str,
        message_id: str,
    ) -> None:
        """Bounded compare-and-swap update; receipts remain authoritative."""
        external_id = watermark_external_id(recipient_key, agent_instance_id)
        proposed = (created_at, row_id)
        for _ in range(8):
            old = self._read_owed_row(TABLE_ROLE_READ_WATERMARK, external_id)
            if old is None:
                require_completed(
                    self._state.upsert_state(
                        _ROLE_NAMESPACE,
                        {
                            "table": TABLE_ROLE_READ_WATERMARK,
                            "record": {
                                "external_id": external_id,
                                "recipient_key": recipient_key,
                                "agent_instance_id": agent_instance_id,
                                "read_created_at": created_at,
                                "read_id": row_id,
                                "read_message_id": message_id,
                                "observed_at": self._clock().isoformat(),
                            },
                            "conflict_columns": ["external_id"],
                            "on_conflict": "do_nothing",
                        },
                    ),
                    "insert role_read_watermark",
                )
                # A lower concurrent writer may have won the insert. Re-read
                # before deciding the proposed boundary is already stored.
                old = self._read_owed_row(TABLE_ROLE_READ_WATERMARK, external_id)
                if old is None:
                    raise AgentMessagingError("role read watermark vanished after insert")
            current = (str(old.get("read_created_at", "")), str(old.get("read_id", "")))
            if current >= proposed:
                return
            updated = require_updated(
                self._state.update_state(
                    _ROLE_NAMESPACE,
                    {
                        "table": TABLE_ROLE_READ_WATERMARK,
                        "filters": {
                            "external_id": external_id,
                            "read_created_at": current[0],
                            "read_id": current[1],
                        },
                    },
                    {"read_created_at": created_at, "read_id": row_id, "read_message_id": message_id, "observed_at": self._clock().isoformat()},
                )
            )
            if updated == 1:
                return
        raise AgentMessagingError("role read watermark compare-and-swap exhausted")

    def role_read_receipts(
        self,
        *,
        agent_instance_id: str,
        candidates: list[tuple[str, str]],
    ) -> tuple[RoleReadReceiptResult, ...]:
        """Read-only exact receipt lookup for a caller's currently held roles."""
        held = set(self._enumerate_held_roles(agent_instance_id))
        if len(candidates) > 1000:
            raise AgentRequestInvalidError("too many role receipt candidates")
        if len(json.dumps(candidates, separators=(",", ":")).encode()) > 256 * 1024:
            raise AgentRequestInvalidError("role receipt candidates exceed 256KiB")
        results: list[RoleReadReceiptResult] = []
        for recipient_key, role_row_id in candidates:
            if recipient_key not in held:
                raise AgentRequestInvalidError("receipt candidate is outside the caller's held roles")
            results.append(
                RoleReadReceiptResult(
                    recipient_key=recipient_key,
                    role_row_id=role_row_id,
                    served=self._has_role_read_receipt(
                        recipient_key=recipient_key,
                        agent_instance_id=agent_instance_id,
                        role_row_id=role_row_id,
                    ),
                )
            )
        return tuple(results)

    def role_message_visibility(
        self,
        *,
        recipient_key: str,
        message_id: str,
        agent_instance_id: str,
    ) -> RoleMessageVisibility:
        """Whether ``agent_instance_id``'s ordinary role read can return ``message_id``.

        The exact predicates of :meth:`_read_role_section` for one row, read
        from current state: the live envelope row (the ordinary page uses
        ``query_ordered``, which hides a soft-deleted row), the role's covered
        mark through :func:`_apply_role_floor`, and the holder's read receipt
        through :meth:`_has_role_read_receipt`. Observer, ``include_covered``,
        history and ``since`` reads are not ordinary reads and are not modeled.
        The ``consumed`` flag is not a predicate of that read, so it is not
        consulted. Read-only; a state fault raises.
        """
        row = self._read_owed_row(
            TABLE_AGENT_ROLE_MESSAGE,
            role_message_external_id(RECIPIENT_KIND_ROLE, recipient_key, message_id),
        )
        if row is None or _as_int(row.get("is_deleted")):
            return RoleMessageVisibility(ROLE_MESSAGE_ABSENT, None, None)
        row_key = _role_row_key(row)
        mark = self._read_role_covered_marks([recipient_key]).get(recipient_key)
        if not _apply_role_floor([row], mark)[0]:
            return RoleMessageVisibility(ROLE_MESSAGE_BELOW_COVERED_MARK, row_key, mark)
        if self._has_role_read_receipt(
            recipient_key=recipient_key,
            agent_instance_id=agent_instance_id,
            role_row_id=str(row.get("id", "")),
        ):
            return RoleMessageVisibility(ROLE_MESSAGE_ALREADY_RECEIPTED, row_key, mark)
        return RoleMessageVisibility(ROLE_MESSAGE_VISIBLE, row_key, mark)

    def _decode_role_after(
        self,
        role_after: str | None,
        scope: RoleCursorScope,
    ) -> tuple[tuple[object, ...] | None, bool]:
        """Decode the inbound ``role_after`` cursor against the current scope.

        Returns ``(after_cursor, skip_floor)``. ``None`` (no cursor) or a
        scope change (held-role set / visibility mode differs from issue
        time) → first page (``after=None``), so a newly-visible row is never
        silently skipped. A malformed/forged token fails closed as
        :class:`AgentRequestInvalidError`.

        ``skip_floor`` is True ONLY when ``role_after`` decodes to a VALID
        history token for the CURRENT scope (design §5b.ii) — the sole route
        by which a caller disables the pull-surface-boundary floor. An
        absent cursor, an ordinary continuation cursor, and a scope-changed
        reset all leave the floor enabled: fail toward the floor being
        applied (over-page-protected), never toward silently skipping it.
        """
        if role_after is None:
            return None, False
        try:
            decoded = decode_role_cursor(role_after, scope)
        except RoleCursorRejectedError as exc:
            raise AgentRequestInvalidError(str(exc)) from exc
        if decoded.outcome is RoleCursorOutcome.SCOPE_CHANGED:
            return None, False
        return (
            decoded.created_at_iso or decoded.created_at,
            decoded.row_id,
        ), decoded.is_history_token

    def _query_role_page(
        self,
        *,
        recipient_key: str,
        include_important: bool,
        limit: int,
        after: tuple[object, ...] | None,
        since: datetime | None = None,
    ) -> list[dict[str, object]]:
        """One per-role newest-first page plus a truthful-exhaustion lookahead."""
        filters: dict[str, object] = {
            "recipient_kind": RECIPIENT_KIND_ROLE,
            "recipient_key": recipient_key,
        }
        if since is not None:
            filters["created_at"] = {"op": "gt", "value": since}
        if not include_important:
            # Silent bucket only. include_important=True omits BOTH the
            # important and delivered filters (catch-up resurfaces delivered
            # IMPORTANT rows).
            filters["important"] = False
        query: dict[str, object] = {
            "table": TABLE_AGENT_ROLE_MESSAGE,
            "filters": filters,
            "order_by": [("created_at", "desc"), ("id", "desc")],
            # Each role supplies one extra row.  The global merge needs only
            # the top ``limit`` rows plus one lookahead to know whether a
            # continuation actually exists; limit+1 per role is sufficient
            # for that global top-(limit+1) result.
            "limit": limit + 1,
            "unbounded": True,
        }
        if after is not None:
            query["after"] = after
        result = self._state.query_ordered(_ROLE_NAMESPACE, query)
        return _result_records(result)

    def _read_role_covered_marks(
        self,
        held_roles: list[str],
    ) -> dict[str, tuple[str, str]]:
        """Point-lookup of the covered mark for each held role, by
        ``external_id`` (the design §1 index: one row per role, point
        lookups only — no range/IN-list query, so this reuses
        ``_read_owed_row`` exactly as every other single-row read on this
        service does, rather than a list-valued filter the state interface's
        ``query_state`` grammar has no established contract for here).

        A role absent from the returned dict has no mark — the floor applies
        no bound for it (§12.3 fail-direction: absent mark ⇒ query unchanged
        from today, over-page never under-page).
        """
        marks: dict[str, tuple[str, str]] = {}
        for role in held_roles:
            row = self._read_owed_row(
                TABLE_ROLE_COVERED_MARK,
                role_covered_mark_external_id(role),
            )
            if row is None:
                continue
            created_at = row.get("covered_created_at")
            row_id = row.get("covered_id")
            if isinstance(created_at, str) and isinstance(row_id, str):
                marks[role] = (created_at, row_id)
        return marks

    def mark_role_covered(
        self,
        *,
        recipient_key: str,
        message_id: str,
        attested_by_agent_instance_id: str,
        attested_by_agent_session_id: str,
        attested_by_session_label: str,
    ) -> RoleCoveredMark:
        """Attest ``recipient_key`` covered through ``message_id`` (design §2).

        Attest-BY-``message_id``, never by a caller-asserted ``(created_at,
        id)`` pair: looks the row up via ``role_message_external_id`` — the
        same deterministic key ``_read_owed_row`` already uses for the drain
        — and stores THAT ROW's own pair. A caller can only ever name a pair
        that corresponds to a row that exists; this is structural, not a
        validation branch that could be skipped or gotten wrong later.

        Monotonic: an attestation at or below the stored mark is a no-op,
        returning the PRE-EXISTING mark unchanged. Compared via
        ``normalize_sort_value`` on the ``(created_at, id)`` tuple — the same
        comparator ``_merge_sort_key``/the floor filter already use, so this
        can never disagree with them on an edge value.

        Identity fencing (R1) is the CALLER's responsibility — this method
        trusts its three ``attested_by_*`` arguments as already server-
        sourced from the calling route's live ``peer_binding``, never from a
        caller-supplied argument. See
        ``plugin::agent_messaging_plugin::peer_mark_role_covered`` for the
        registered-route-only fence and the live role-ownership re-check.
        """
        external_id = role_message_external_id(
            RECIPIENT_KIND_ROLE,
            recipient_key,
            message_id,
        )
        row = self._read_owed_row(TABLE_AGENT_ROLE_MESSAGE, external_id)
        if row is None:
            raise AgentRequestInvalidError(
                f"no role message {message_id!r} found for role {recipient_key!r} — cannot attest a row that does not exist",
            )
        new_key = (
            normalize_sort_value(row.get("created_at")),
            normalize_sort_value(row.get("id")),
        )
        mark_external_id = role_covered_mark_external_id(recipient_key)
        existing = self._read_owed_row(TABLE_ROLE_COVERED_MARK, mark_external_id)
        if existing is not None:
            existing_key = (
                normalize_sort_value(existing.get("covered_created_at")),
                normalize_sort_value(existing.get("covered_id")),
            )
            if existing_key >= new_key:
                return _project_role_covered_mark(existing)
        attested_at = self._clock().isoformat()
        record: dict[str, object] = {
            "external_id": mark_external_id,
            "recipient_key": recipient_key,
            "covered_created_at": new_key[0],
            "covered_id": new_key[1],
            "covered_message_id": message_id,
            "attested_by_agent_instance_id": attested_by_agent_instance_id,
            "attested_by_agent_session_id": attested_by_agent_session_id,
            "attested_by_session_label": attested_by_session_label,
            "attested_at": attested_at,
        }
        require_completed(
            self._state.upsert_state(
                _ROLE_NAMESPACE,
                {
                    "table": TABLE_ROLE_COVERED_MARK,
                    "record": record,
                    "conflict_columns": ["external_id"],
                },
            ),
            "upsert role_covered_mark",
        )
        return RoleCoveredMark(
            recipient_key=recipient_key,
            covered_created_at=new_key[0],
            covered_id=new_key[1],
            covered_message_id=message_id,
            attested_at=attested_at,
        )

    # ------------------------------------------------------------------
    # Internals — validation / lookup
    # ------------------------------------------------------------------

    def _require_enabled(self) -> None:
        if not self._config.enabled:
            raise AgentMessagingDisabledError(
                "agent_messaging is disabled in plugin config",
            )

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
    "ROLE_MESSAGE_ABSENT",
    "ROLE_MESSAGE_ALREADY_RECEIPTED",
    "ROLE_MESSAGE_BELOW_COVERED_MARK",
    "ROLE_MESSAGE_VISIBLE",
    "RoleMessageVisibility",
    "escalate_capped_role_messages",
    "role_message_external_id",
]
