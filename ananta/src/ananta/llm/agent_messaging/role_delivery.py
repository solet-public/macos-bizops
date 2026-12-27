"""Role message envelopes: the single write, the owed drain and its confirms."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from ananta.interfaces.state_management_interface import StateManagementInterface
from ananta.services.state_service.ordered_query import normalize_sort_value

from .messaging_policy import (
    AgentMessagingConfig,
    AgentMessagingError,
    require_enabled,
)
from .models import (
    MessageContent,
    RoleMessagePersisted,
)
from .role_inbox import merge_undelivered_oldest_first
from .role_rows import RoleRows, as_int, result_records, role_message_external_id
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
)
from .schema import NAMESPACE as _ROLE_NAMESPACE
from .state_results import require_completed, require_updated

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


def _serialize_role_content(content: MessageContent) -> list[dict[str, object]]:
    """Render the typed message parts to JSON-storable dicts for the envelope."""
    return [{"type": part.type, "text": part.text} for part in content]


def parse_iso(value: object) -> datetime | None:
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


def within_reemit_window(
    last_emitted_at: object,
    now: datetime,
    re_emit_window_s: float,
) -> bool:
    """True iff an emission happened too recently to re-emit yet.

    A row never emitted (``last_emitted_at`` NULL) is NOT within the window — it
    is eligible immediately (the role original's first drain). Otherwise the row
    must wait ``re_emit_window_s`` from its last emission before re-emit.
    """
    emitted = parse_iso(last_emitted_at)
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
    return [row for row in rows if not within_reemit_window(row.get(COL_LAST_EMITTED_AT), now, re_emit_window_s)]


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


class RoleDelivery:
    """Writes and drains ``core__agent_role_message`` through the state interface."""

    def __init__(
        self,
        *,
        state_service: StateManagementInterface,
        clock: Callable[[], datetime],
        config: AgentMessagingConfig,
        role_rows: RoleRows,
    ) -> None:
        self._state = state_service
        self._clock = clock
        self._config = config
        self._rows = role_rows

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
        require_enabled(self._config)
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
        row = self._rows.read_owed_row(TABLE_AGENT_ROLE_MESSAGE, external_id)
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
        return result_records(result)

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
        if recipient_key not in self._rows.enumerate_held_roles(agent_instance_id):
            return False
        for _ in range(_CONFIRM_TRIES):
            row = self._rows.read_owed_row(TABLE_AGENT_ROLE_MESSAGE, external_id)
            if row is None or row.get(COL_ESCALATED):
                return False
            emit_count = as_int(row.get(COL_EMIT_COUNT))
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
        held_roles = self._rows.enumerate_held_roles(agent_instance_id)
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


__all__ = [
    "DEFAULT_RE_EMIT_CAP",
    "DEFAULT_RE_EMIT_WINDOW_S",
    "RoleDelivery",
    "escalate_capped_role_messages",
]
