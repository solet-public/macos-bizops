"""D1 platform sweep (§3.4 / §6 rule 3 edge ownership) — an ``on_tick`` rider
that piggybacks the existing :class:`BridgeLifecycleSweeper` cadence (same
pattern as the INF-02 serve-timeout sweep / INF-06 forwarded-vertex re-drive /
REL-05 deaf-wake escalation composed in ``plugin_startup.py``'s ``_on_sweep_tick``),
rather than growing a new thread.

The sweep's helpers prune stale ``session_role_claim`` rows and read live
lifecycle rows. Nothing here checks on a session's own
report: no row is marked ``overdue`` by a clock and no steward is told about a
session's silence (a worker declares itself with ``report_alive``, and a late
report from an ``overdue`` row still recovers it).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ananta.llm.agent_messaging.role_binding import (
    AGENT_ROLE_BINDING_NAMESPACE,
)
from ananta.llm.agent_messaging.state_results import (
    require_deleted,
)
from ananta.services.state_service.bounded_read import iter_table_rows

from .peer_registry import PeerSessionAmbiguousError
from .schema import (
    LIFECYCLE_RETIRED,
    LIFECYCLE_TERMINATED,
    TABLE_SESSION_ROLE_CLAIM,
)
from .session_lifecycle_store import (
    list_managed_sessions,
)
from .session_lifecycle_verbs import (
    REPORT_BY_SOURCE_EXPLICIT_SELF_REPORT,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from ananta.interfaces.state_management_interface import StateManagementInterface

    from .peer_registry import PeerRegistry

logger = logging.getLogger(__name__)

# Longer than the binding-liveness window (90s, bridge_sessions.py's
# DEFAULT_BINDING_LIVENESS_WINDOW_S — 3x the long-poll cadence) and comfortably
# longer than a blue-green cutover's fleet-wide re-registration burst (the
# measured trap Architect ratification #3 names): a row absent for less than
# this is "mid-bounce", not stale.
DEFAULT_PRUNE_GRACE_WINDOW_S: float = 300.0

# The startup grace that ``rotation_self_notice`` reuses as its
# silent-registration grace (``GAUGE_SILENT_REGISTRATION_GRACE_S``).
GAUGE_COVERAGE_GRACE_S: float = 600.0


def _parse_iso(value: object) -> datetime | None:
    """Parse a stored ISO-8601 timestamp cell to an aware (UTC) datetime.

    Mirrors ``ananta.llm.agent_messaging.role_delivery.parse_iso`` exactly (state
    ``DATETIME`` columns read back offset-naive; live clocks are aware UTC —
    coerce once at this boundary so every comparison here is aware-vs-aware).
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _managed_sessions_in_state(
    state: StateManagementInterface,
    lifecycle_state: str,
) -> list[dict[str, Any]]:
    return list_managed_sessions(state, {"lifecycle_state": lifecycle_state})


def live_lifecycle_rows_by_instance(
    state: StateManagementInterface,
) -> dict[str, dict[str, Any]]:
    """Every ``live`` lifecycle row, indexed by ``agent_instance_id``.

    ONE QUERY PER SWEEP, not one per candidate. The L4c leg scans the gauge
    table -- which is never pruned and therefore carries the whole history of
    every session that ever reported -- so a per-row lifecycle lookup would put
    an unbounded query count on a leg whose entire eligibility problem is that
    its input is unbounded. Indexing once and looking up in memory keeps the
    leg's cost proportional to the LIVE fleet rather than to history.

    Rows with no ``agent_instance_id`` are dropped rather than keyed on the
    empty string: an empty key would collapse every such row onto one entry and
    hand the last one out as though it were a match, which is the confident-
    wrong-row failure the gauge store's own session-id join guards against.
    """
    rows: dict[str, dict[str, Any]] = {}
    for row in _managed_sessions_in_state(state, "live"):
        agent_instance_id = str(row.get("agent_instance_id") or "")
        if agent_instance_id:
            rows[agent_instance_id] = row
    return rows


class SessionRoleClaimPruner:
    """Architect ratification #3 — prunes ``session_role_claim`` rows whose
    session maps to no live/managed session, WITHOUT the one-sided-guard flaw
    the ratification named ("session id maps to no managed or registered
    session" pruned on instantaneous absence — but a blue-green cutover
    bounces bridges into a fleet-wide re-registration burst, so a genuinely
    LIVE session can transiently map to nothing; the recorded 156-phantom-
    orphans shape).

    A row is pruned ONLY when:

    1. a ``managed_session`` row exists for its ``agent_session_id`` and is
       terminal (``terminated``/``retired``) — ledger-authoritative, no grace
       window needed; or
    2. NO ``managed_session`` row and NO live registry binding exist for it,
       AND that absence has persisted past :data:`DEFAULT_PRUNE_GRACE_WINDOW_S`
       — never on one missed lookup.

    Absence duration is tracked in-memory (first-observed-absent timestamp
    per ``agent_session_id``) rather than a new schema column: a process
    restart resets tracking, which conservatively RESTARTS the grace window
    instead of risking a premature prune from stale duration data recovered
    from disk. Stateful (unlike the two module-level sweep functions above)
    because the grace-window clock needs to survive across ticks within one
    process lifetime — mirrored the same config+clock-holding shape the
    now-retired ``DirectWakeReconciler`` (A4, 2026-08-04) used.
    """

    def __init__(
        self,
        *,
        grace_window_s: float = DEFAULT_PRUNE_GRACE_WINDOW_S,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._grace_window_s = grace_window_s
        self._clock = clock or (lambda: datetime.now(UTC))
        self._first_absent_at: dict[str, datetime] = {}

    def sweep(
        self,
        state: StateManagementInterface,
        *,
        peer_registry: PeerRegistry,
    ) -> int:
        now = self._clock()
        pruned = 0
        seen: set[str] = set()
        for row in iter_table_rows(
            state,
            namespace=AGENT_ROLE_BINDING_NAMESPACE,
            table=TABLE_SESSION_ROLE_CLAIM,
            filters={},
            ceiling=1_000_000,
            reason=("one live role-claim row per session is required by the pruner; 135 rows measured on 2026-09-14"),
        ):
            agent_session_id = str(row.get("agent_session_id") or "")
            if not agent_session_id:
                continue
            seen.add(agent_session_id)
            if self._should_prune(state, peer_registry, agent_session_id, now):
                deleted = state.delete_records(
                    AGENT_ROLE_BINDING_NAMESPACE,
                    {
                        "table": TABLE_SESSION_ROLE_CLAIM,
                        "filters": {"agent_session_id": agent_session_id},
                        "soft_delete": False,
                    },
                )
                if require_deleted(deleted):
                    pruned += 1
                self._first_absent_at.pop(agent_session_id, None)
        # Forget grace-window tracking for rows no longer present at all
        # (already pruned, or the row vanished by some other path) so the
        # dict does not grow unboundedly across a long process lifetime.
        for stale_key in set(self._first_absent_at) - seen:
            self._first_absent_at.pop(stale_key, None)
        return pruned

    def _should_prune(
        self,
        state: StateManagementInterface,
        peer_registry: PeerRegistry,
        agent_session_id: str,
        now: datetime,
    ) -> bool:
        managed_rows = list_managed_sessions(state, {"agent_session_id": agent_session_id})
        if managed_rows:
            if managed_rows[0].get("lifecycle_state") in (
                LIFECYCLE_TERMINATED,
                LIFECYCLE_RETIRED,
            ):
                return True
            # A non-terminal managed_session row is ledger-authoritative
            # "alive" — never absent, regardless of registry state.
            self._first_absent_at.pop(agent_session_id, None)
            return False
        try:
            binding = peer_registry.resolve_by_agent_session_id(agent_session_id)
        except PeerSessionAmbiguousError:
            # Ambiguous is "more than one live binding", i.e. present — not absence.
            self._first_absent_at.pop(agent_session_id, None)
            return False
        if binding is not None:
            self._first_absent_at.pop(agent_session_id, None)
            return False
        first_seen = self._first_absent_at.setdefault(agent_session_id, now)
        return (now - first_seen).total_seconds() > self._grace_window_s


def last_report_alive(row: dict[str, Any]) -> datetime | None:
    """The moment ``report_alive`` last landed for this lifecycle row, or
    ``None`` when the row carries no evidence either way.

    ★ THE ONE COPY OF THE IDENTITY, and the reason it is a module-level public
    name rather than three private re-derivations. ``_rearm_report_by`` writes
    ``report_by = <the moment of the call> + report_by_seconds`` on EVERY
    report_alive, so ``report_by - report_by_seconds`` IS the last call's
    timestamp -- an identity, not an estimate. Verified live 2026-08-18 against
    three running lanes, where the derived value matched each row's
    ``updated_at`` to sub-millisecond (22:20:31.681054 derived vs .681320
    stored, and two more).

    SEVERAL READERS WANT IT (``fleet_status``, ``gauge_series`` and the L4c
    self-notice leg's eligibility bound), which is exactly when a shared rule
    has to stop being copied: two copies of a liveness rule drift apart, and
    the drift is silent -- each copy keeps returning a plausible answer.

    TRI-STATE PRESERVED AT THE SOURCE. ``None`` is not "never reported": a row
    whose ``report_by_seconds`` is 0 -- which a spawn may legitimately request,
    and which ``_spawn_live`` DEFAULTS to -- carries no window, and absence of
    the WINDOW is not evidence of absence of a TICK. Returning a datetime there
    would let a missing column speak as though it were a measurement, which is
    the failure mode this whole entry is about. Callers must keep the
    distinction; none of them may treat ``None`` as "did not tick".
    """
    if row.get("report_by_source") != REPORT_BY_SOURCE_EXPLICIT_SELF_REPORT:
        return None
    report_by = _parse_iso(row.get("report_by"))
    window_s = row.get("report_by_seconds")
    if report_by is None or not isinstance(window_s, (int, float)):
        return None
    if window_s <= 0:
        return None
    return report_by - timedelta(seconds=float(window_s))


# ---------------------------------------------------------------------------


__all__ = [
    "DEFAULT_PRUNE_GRACE_WINDOW_S",
    "GAUGE_COVERAGE_GRACE_S",
    "SessionRoleClaimPruner",
]
