"""The role section of an inbox read, its visibility rules and the covered mark."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from ananta.interfaces.state_management_interface import StateManagementInterface
from ananta.services.state_service.ordered_query import normalize_sort_value

from .messaging_policy import (
    AgentRequestInvalidError,
)
from .models import (
    PeerInboxEntry,
    PeerInboxRequest,
    RoleCoveredMark,
    RoleReadCoverage,
    RoleSectionStatus,
)
from .role_cursor import (
    RoleCursorOutcome,
    RoleCursorRejectedError,
    RoleCursorScope,
    decode_role_cursor,
)
from .role_inbox import build_role_section
from .role_page_acks import RolePageAcks
from .role_rows import RoleRows, as_int, result_records, role_message_external_id
from .schema import NAMESPACE as _ROLE_NAMESPACE
from .schema import (
    RECIPIENT_KIND_ROLE,
    TABLE_AGENT_ROLE_MESSAGE,
    TABLE_ROLE_COVERED_MARK,
    role_covered_mark_external_id,
)
from .state_results import require_completed

logger = logging.getLogger(__name__)

# Receipt filtering may need to scan past a fully acknowledged prefix.  Keep
# that repair bounded; an exhausted budget is an explicit incomplete read, not
# a false "no older rows" answer that strands unserved mail.  The read returns
# the visible rows it already holds and marks the scan truncated
# (``RoleReadCoverage.scan_truncated`` plus a continuation cursor); it never
# raises, because a raise discards the unserved rows the budget was spent on.
_ROLE_RECEIPT_REFILL_MAX_PAGES = 100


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
    iff at least one row was dropped, the signal ``read_role_section``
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


class RoleReading:
    """Reads role mail for a holder; rows are never consumed on read."""

    def __init__(
        self,
        *,
        state_service: StateManagementInterface,
        clock: Callable[[], datetime],
        role_rows: RoleRows,
        page_acks: RolePageAcks,
    ) -> None:
        self._state = state_service
        self._clock = clock
        self._rows = role_rows
        self._page_acks = page_acks

    def collect_role_section(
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
            ) = self.read_role_section(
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

    def read_role_section(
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
        held_roles = self._rows.enumerate_held_roles(agent_instance_id)
        if not held_roles:
            return ((), None, False, None), ()
        scope = RoleCursorScope(
            include_important=include_important,
            held_roles=tuple(held_roles),
            agent_instance_id=agent_instance_id,
        )
        after, history_read = self._decode_role_after(role_after, scope)
        skip_floor = history_read or include_covered
        marks = {} if skip_floor else self._rows.read_role_covered_marks(held_roles)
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
                if not filter_receipts or not self._page_acks.has_role_read_receipt(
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
        return result_records(result)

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

    def _is_role_history_read(self, request: PeerInboxRequest) -> bool:
        if request.role_after is None:
            return False
        held = tuple(self._rows.enumerate_held_roles(request.recipient_agent_instance_id))
        scope = RoleCursorScope(
            include_important=request.include_important,
            held_roles=held,
            agent_instance_id=request.recipient_agent_instance_id,
        )
        _, history = self._decode_role_after(request.role_after, scope)
        return history

    def role_read_page_outcome(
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
            issued = self._page_acks.issue_role_read_page(
                agent_session_id=request.recipient_agent_session_id,
                agent_instance_id=request.recipient_agent_instance_id,
                held_roles=tuple(self._rows.enumerate_held_roles(request.recipient_agent_instance_id)),
                include_important=request.include_important,
                entries=role_entries,
            )
        except Exception:  # noqa: BLE001 - rows remain visible on issuance fault
            logger.exception("role read page issuance failed; preserving inbox rows")
            return None, "error"
        return issued.token, issued.status

    def role_message_visibility(
        self,
        *,
        recipient_key: str,
        message_id: str,
        agent_instance_id: str,
    ) -> RoleMessageVisibility:
        """Whether ``agent_instance_id``'s ordinary role read can return ``message_id``.

        The exact predicates of :meth:`read_role_section` for one row, read
        from current state: the live envelope row (the ordinary page uses
        ``query_ordered``, which hides a soft-deleted row), the role's covered
        mark through :func:`_apply_role_floor`, and the holder's read receipt
        through :meth:`RolePageAcks.has_role_read_receipt`. Observer, ``include_covered``,
        history and ``since`` reads are not ordinary reads and are not modeled.
        The ``consumed`` flag is not a predicate of that read, so it is not
        consulted. Read-only; a state fault raises.
        """
        row = self._rows.read_owed_row(
            TABLE_AGENT_ROLE_MESSAGE,
            role_message_external_id(RECIPIENT_KIND_ROLE, recipient_key, message_id),
        )
        if row is None or as_int(row.get("is_deleted")):
            return RoleMessageVisibility(ROLE_MESSAGE_ABSENT, None, None)
        row_key = _role_row_key(row)
        mark = self._rows.read_role_covered_marks([recipient_key]).get(recipient_key)
        if not _apply_role_floor([row], mark)[0]:
            return RoleMessageVisibility(ROLE_MESSAGE_BELOW_COVERED_MARK, row_key, mark)
        if self._page_acks.has_role_read_receipt(
            recipient_key=recipient_key,
            agent_instance_id=agent_instance_id,
            role_row_id=str(row.get("id", "")),
        ):
            return RoleMessageVisibility(ROLE_MESSAGE_ALREADY_RECEIPTED, row_key, mark)
        return RoleMessageVisibility(ROLE_MESSAGE_VISIBLE, row_key, mark)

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
        same deterministic key ``read_owed_row`` already uses for the drain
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
        row = self._rows.read_owed_row(TABLE_AGENT_ROLE_MESSAGE, external_id)
        if row is None:
            raise AgentRequestInvalidError(
                f"no role message {message_id!r} found for role {recipient_key!r} — cannot attest a row that does not exist",
            )
        new_key = (
            normalize_sort_value(row.get("created_at")),
            normalize_sort_value(row.get("id")),
        )
        mark_external_id = role_covered_mark_external_id(recipient_key)
        existing = self._rows.read_owed_row(TABLE_ROLE_COVERED_MARK, mark_external_id)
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


__all__ = [
    "ROLE_MESSAGE_ABSENT",
    "ROLE_MESSAGE_ALREADY_RECEIPTED",
    "ROLE_MESSAGE_BELOW_COVERED_MARK",
    "ROLE_MESSAGE_VISIBLE",
    "RoleMessageVisibility",
    "RoleReading",
]
