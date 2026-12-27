"""Who a role-addressed send is from, and the checks a role name passes first."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ananta.llm.session_ledger.trigger_data import extract_authenticated_principal

from .constants import SYSTEM_AGENT_ID, SYSTEM_SCHEDULER_ID, SYSTEM_SCHEDULER_LABEL
from .retired_role_registry import (
    RetiredRoleRegistryError,
    RetireRoleCall,
    RoleRetiredError,
    refuse_if_retired,
)
from .role_binding_store import resolve_role_binding
from .role_claim import live_holder_of
from .sender_provenance import (
    SENDER_PRINCIPAL_KIND_OAUTH_CLIENT,
    SENDER_PRINCIPAL_KIND_STDIO_AGENT,
)
from .verb_results import _failure_result, _now_iso

if TYPE_CHECKING:  # pragma: no cover — type-only references
    from collections.abc import Mapping

    from .bridge_sessions import BridgeSessionManager
    from .peer_registry import PeerRegistry


def _coerce_role_receipt_candidates(raw_candidates: object) -> list[tuple[str, str]]:
    """Validate bounded, exact wake receipt lookup candidates."""
    if not isinstance(raw_candidates, list):
        raise ValueError("candidates must be a list.")
    encoded = json.dumps(raw_candidates, separators=(",", ":"))
    if len(raw_candidates) > 1000 or len(encoded.encode()) > 256 * 1024:
        raise ValueError("receipt candidates exceed fixed bounds.")
    candidates: list[tuple[str, str]] = []
    for item in raw_candidates:
        if not isinstance(item, dict):
            raise ValueError("every candidate must be an object.")
        key, row_id = item.get("recipient_key"), item.get("role_row_id")
        if not isinstance(key, str) or not key or not isinstance(row_id, str) or not row_id:
            raise ValueError("candidates require recipient_key and role_row_id.")
        candidates.append((key, row_id))
    return candidates


def _retire_role_call(raw: Mapping[str, Any], state: Mapping[str, Any]) -> RetireRoleCall:
    """``retire_role`` arguments plus the SERVER-derived caller instance (never ``raw``)."""

    def text(source: Mapping[str, Any], key: str) -> str:
        value = source.get(key)
        return str(value) if value else ""

    return RetireRoleCall(
        caller_instance_id=(text(state, "inference_vertex_session_id") or text(state, "caller_attribution_instance_id")),
        name=text(raw, "name"),
        reason=text(raw, "reason"),
        authority=text(raw, "authority"),
        successor=text(raw, "successor"),
        retired_at=_now_iso(),
    )


def _live_holder_label(
    state_service: Any,
    bridge_manager: BridgeSessionManager,
    peer_registry: PeerRegistry,
    name: str,
) -> str | None:
    """The live holder of ``name`` as a display label, or ``None`` (claim-gate liveness)."""
    holder = live_holder_of(
        state_service=state_service,
        bridge_manager=bridge_manager,
        peer_registry=peer_registry,
        name=name,
    )
    if holder is None:
        return None
    return f"{holder.session_label!r} ({holder.agent_instance_id})"


def _retired_role_refusal(state_service: Any, name: str) -> dict[str, Any] | None:
    """The failed result for a send naming a retired role, else ``None`` (iss_d9c955a2).

    A registry that cannot answer refuses the send too: the send would need the
    same state service to persist, and "unknown" is never read as "not retired".
    """
    try:
        refuse_if_retired(state_service, name)
    except RoleRetiredError as exc:
        return _failure_result(code=exc.code, message=str(exc), data=exc.to_public())
    except RetiredRoleRegistryError as exc:
        return _failure_result(code=exc.code, message=exc.message)
    return None


@dataclass(frozen=True, slots=True)
class _RoleSendSender:
    """Sender identity for a role-addressed (``peer_send_by_name``) dispatch.

    ``reply_to_role`` is the load-bearing field: when non-empty the recipient's
    envelope surfaces a role reply-to (``peer_send_by_name name=<role>``) so the
    return leg is durable (reconnect-surviving), closing the KB-08 §4 wart. The
    other fields are sender provenance (envelope display + persisted message).
    """

    agent_id: str
    agent_instance_id: str
    session_label: str
    bridge_id: str
    reply_to_role: str


def _str_field(value: object) -> str:
    """Return ``value`` if it is a non-empty string, else ``""``."""
    return value if isinstance(value, str) and value else ""


def _sender_principal_kind_from_state(state: dict[str, Any]) -> str:
    """Classify a role send from server-authenticated process context only."""
    try:
        extract_authenticated_principal(state)
    except PermissionError:
        return SENDER_PRINCIPAL_KIND_STDIO_AGENT
    return SENDER_PRINCIPAL_KIND_OAUTH_CLIENT


def _sender_from_role(
    role_name: str,
    origin_instance: str,
    state_service: Any,
    *,
    fallback_agent_id: str = SYSTEM_AGENT_ID,
    fallback_label: str = "",
) -> _RoleSendSender:
    """Sender identity for a role-stamped send: role reply-to + best-effort provenance.

    The role NAME is the durable reply-to address (survives a holder reconnect).
    The current binding supplies honest sender provenance when resolvable;
    resolution is best-effort (degrade-silent) so a provenance fault never breaks
    the send — ``reply_to_role`` is set regardless, so two-way still works.

    The fallbacks matter on the §34.6 attribution rung: there the caller's
    ``agent_id`` and label were ALREADY resolved out of the peer registry, so
    degrading them to the ``system`` sentinel when the separate role-binding
    read faults would throw away identity we hold. Callers with no better
    material keep the pre-existing defaults.
    """
    agent_id = fallback_agent_id or SYSTEM_AGENT_ID
    instance = origin_instance
    label = fallback_label or role_name
    try:
        binding = resolve_role_binding(state_service, role_name)
    except Exception:  # provenance is best-effort; never break the send
        binding = None
    if binding is not None:
        agent_id = binding.agent_id or agent_id
        instance = binding.agent_instance_id or origin_instance
        label = binding.session_label or label
    return _RoleSendSender(
        agent_id=agent_id,
        agent_instance_id=instance,
        session_label=label,
        bridge_id=SYSTEM_SCHEDULER_ID,
        reply_to_role=role_name,
    )


def _resolve_role_send_sender(
    state: dict[str, Any],
    state_service: Any,
) -> _RoleSendSender:
    """REL-01 Fork 4 resolution ladder for a role-addressed send's sender identity.

    Prefers the caller's DURABLE role (lifted into ``state`` from the flow
    trigger_data by ``ActionCallContext.lift_inference_vertex_identity``) so a role
    reply routes back to whoever holds it, surviving a holder reconnect. Ladder:

      1. role present → :func:`_sender_from_role` (role reply-to + provenance).
      2. else originating agent_instance_id present → fire-and-forget by instance,
         honestly labelled, no reply-to-role.
      3. else CALLER ATTRIBUTION present (§34.6) → an unregistered caller — the
         local CLI — whose opaque session key the SERVER already resolved
         against the peer registry in
         ``ProcessSubmission.resolve_caller_attribution``. Its role rung is
         preferred over its instance rung for the same reconnect-survival
         reason as rung 1. Nothing here is caller-asserted: an unresolvable
         key arrives all-empty and falls through to rung 4.
      4. else → genuine scheduler-originated send → the system scheduler sentinel
         (pre-REL-01 behaviour, now reached ONLY when no caller identity rode the
         flow, e.g. scheduler / heartbeat-originated sends).
    """
    role_name = _str_field(state.get("inference_vertex_role"))
    origin_instance = _str_field(state.get("inference_vertex_session_id"))
    if role_name:
        return _sender_from_role(role_name, origin_instance, state_service)
    if origin_instance:
        return _RoleSendSender(
            agent_id=SYSTEM_AGENT_ID,
            agent_instance_id=origin_instance,
            session_label="",
            bridge_id=SYSTEM_SCHEDULER_ID,
            reply_to_role="",
        )
    attributed_role = _str_field(state.get("caller_attribution_role"))
    attributed_instance = _str_field(state.get("caller_attribution_instance_id"))
    if attributed_role:
        return _sender_from_role(
            attributed_role,
            attributed_instance,
            state_service,
            fallback_agent_id=_str_field(state.get("caller_attribution_agent_id")),
            fallback_label=_str_field(state.get("caller_attribution_label")),
        )
    if attributed_instance:
        return _RoleSendSender(
            agent_id=(_str_field(state.get("caller_attribution_agent_id")) or SYSTEM_AGENT_ID),
            agent_instance_id=attributed_instance,
            session_label=_str_field(state.get("caller_attribution_label")),
            bridge_id=SYSTEM_SCHEDULER_ID,
            reply_to_role="",
        )
    return _RoleSendSender(
        agent_id=SYSTEM_AGENT_ID,
        agent_instance_id=SYSTEM_SCHEDULER_ID,
        session_label=SYSTEM_SCHEDULER_LABEL,
        bridge_id=SYSTEM_SCHEDULER_ID,
        reply_to_role="",
    )


__all__ = [
    "_coerce_role_receipt_candidates",
    "_live_holder_label",
    "_resolve_role_send_sender",
    "_retire_role_call",
    "_retired_role_refusal",
    "_sender_principal_kind_from_state",
    "_str_field",
]
