"""State reads that the role-message parts share."""

from __future__ import annotations

from ananta.interfaces.state_management_interface import StateManagementInterface

from .role_binding import (
    AGENT_ROLE_BINDING_NAMESPACE,
    COL_AGENT_INSTANCE_ID,
    COL_ROLE,
    TABLE_ROLE_BINDING,
)
from .schema import NAMESPACE as _ROLE_NAMESPACE
from .schema import (
    TABLE_ROLE_COVERED_MARK,
    role_covered_mark_external_id,
)
from .state_results import require_records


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


def result_records(result: object) -> list[dict[str, object]]:
    """Records from a COMPLETED query ActionResult — fails loud on a provider error.

    Delegates to :func:`require_records` (Codex BLOCKER-1): a non-completed
    ``action_status`` RAISES ``StateOperationError`` rather than masquerading as
    an empty result (which let a DB fault read as an empty-but-healthy section).
    """
    return require_records(result)


def as_int(value: object) -> int:
    """A state-row integer cell coerced to ``int`` (0 for a missing/other cell)."""
    return value if isinstance(value, int) else 0


class RoleRows:
    """Single-row, held-role and covered-mark reads over the state interface."""

    def __init__(self, state_service: StateManagementInterface) -> None:
        self._state = state_service

    def read_owed_row(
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

    def enumerate_held_roles(self, agent_instance_id: str) -> list[str]:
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
        for record in result_records(result):
            role = record.get(COL_ROLE)
            if isinstance(role, str) and role:
                roles.append(role)
        return roles

    def read_role_covered_marks(
        self,
        held_roles: list[str],
    ) -> dict[str, tuple[str, str]]:
        """Point-lookup of the covered mark for each held role, by
        ``external_id`` (the design §1 index: one row per role, point
        lookups only — no range/IN-list query, so this reuses
        ``read_owed_row`` exactly as every other single-row read on this
        service does, rather than a list-valued filter the state interface's
        ``query_state`` grammar has no established contract for here).

        A role absent from the returned dict has no mark — the floor applies
        no bound for it (§12.3 fail-direction: absent mark ⇒ query unchanged
        from today, over-page never under-page).
        """
        marks: dict[str, tuple[str, str]] = {}
        for role in held_roles:
            row = self.read_owed_row(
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


__all__ = [
    "RoleRows",
    "as_int",
    "result_records",
    "role_message_external_id",
]
