"""Fleet launch qualification and capability-catalog work."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, cast

from ananta.llm.session_ledger.trigger_data import caller_instance_id
from ananta.services.vault_service.retrieved_value import retrieved_value

from .bridge_runtime_config import (
    _AA_API_KEY_VAULT_NAME,
)
from .model_capability_store import CatalogError
from .model_capability_verbs import (
    refresh_model_capability_catalog as catalog_refresh,
)
from .model_capability_verbs import (
    seed_model_capability_catalog as catalog_seed,
)
from .role_claim import (
    RoleClaimFailure,
    RoleClaimOrigin,
    claim_role_for_session,
)
from .session_launch_adapters import qualification_request
from .session_lifecycle_store import format_directed_by
from .session_lifecycle_verbs import (
    StartRefusal,
    VerbError,
)
from .session_lifecycle_verbs import retire_session as lifecycle_retire_session
from .session_lifecycle_verbs import spawn_session as lifecycle_spawn_session
from .verb_results import (
    _failure_result,
    _success_result,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from .bridge_sessions import BridgeSessionManager
    from .peer_registry import PeerRegistry


__all__ = ["qualify_fleet", "refresh_model_capability_catalog_sync", "seed_model_capability_catalog_sync"]

logger = logging.getLogger(__name__)


def qualify_fleet(
    params: dict[str, Any],
    state: dict[str, Any],
    *,
    get_state_service: Callable[[], Any],
    get_peer_registry: Callable[[], PeerRegistry | None],
    get_bridge_manager: Callable[[], BridgeSessionManager | None],
    get_handover_service: Callable[[], Any],
    peer_send_by_name: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    peer_release_role: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Exercise the entire bounded no-worktree fleet lifecycle."""
    del params
    state_service = get_state_service()
    if state_service is None:
        return _failure_result(
            code="state_service_unavailable",
            message="state service is not bound",
        )
    request = qualification_request(
        spawned_by_instance_id=caller_instance_id(state),
        directed_by=format_directed_by(state.get("call_context")),
    )
    try:
        spawned = lifecycle_spawn_session(state_service, request)
    except StartRefusal as exc:
        return _failure_result(code=exc.code, message=exc.message, data=exc.data)
    except VerbError as exc:
        return _failure_result(code=exc.code, message=exc.message)
    agent_instance_id = str(spawned.get("agent_instance_id") or "")
    agent_session_id = f"ases-{agent_instance_id}"
    role_name = "qualify-fleet-worker"
    role_claimed, delivery_confirmed, failure = _qualify_fleet_worker(
        state_service,
        state,
        agent_instance_id,
        agent_session_id,
        role_name,
        get_peer_registry=get_peer_registry,
        get_bridge_manager=get_bridge_manager,
        get_handover_service=get_handover_service,
        peer_send_by_name=peer_send_by_name,
    )
    try:
        if role_claimed:
            release = peer_release_role({"name": role_name}, state)
            if release.get("action_status") != "completed" and failure is None:
                failure = _qualification_action_error(
                    release,
                    "qualification_release_failed",
                    "qualification role release failed",
                )
    finally:
        failure = _retire_qualification_worker(
            state_service,
            state,
            agent_instance_id,
            failure,
        )
    if failure is not None:
        return _failure_result(code=failure[0], message=failure[1])
    return _success_result(
        data={
            "host": "qualification",
            "spawned": True,
            "role_claimed": role_claimed,
            "addressed_delivery_confirmed": delivery_confirmed,
            "retired": True,
        }
    )


def _qualify_fleet_worker(
    state_service: Any,
    state: dict[str, Any],
    agent_instance_id: str,
    agent_session_id: str,
    role_name: str,
    *,
    get_peer_registry: Callable[[], PeerRegistry | None],
    get_bridge_manager: Callable[[], BridgeSessionManager | None],
    get_handover_service: Callable[[], Any],
    peer_send_by_name: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> tuple[bool, bool, tuple[str, str] | None]:
    if get_peer_registry() is None:
        return (
            False,
            False,
            ("bridge.not_running", "qualification requires an active peer registry"),
        )
    binding = _wait_for_qualification_binding(agent_session_id, get_peer_registry)
    if binding is None:
        return (
            False,
            False,
            (
                "qualification_registration_timeout",
                "qualification watch did not register its expected stable session identity",
            ),
        )
    claim = claim_role_for_session(
        origin=RoleClaimOrigin.INFRA,
        name=role_name,
        agent_id=binding.agent_id,
        agent_instance_id=binding.agent_instance_id,
        agent_session_id=binding.agent_session_id,
        session_label=binding.session_label,
        state_service=state_service,
        bridge_manager=get_bridge_manager(),
        peer_registry=get_peer_registry(),
        agent_messaging_service=get_handover_service(),
        call_context=state.get("call_context"),
    )
    if isinstance(claim, RoleClaimFailure):
        return False, False, (claim.code, claim.message)
    sent = peer_send_by_name(
        {"name": role_name, "content": "fleet qualification delivery probe"},
        state,
    )
    sent_data = sent.get("data") if sent.get("action_status") == "completed" else None
    if not isinstance(sent_data, dict):
        return (
            True,
            False,
            _qualification_action_error(
                sent,
                "qualification_delivery_failed",
                "role delivery failed",
            ),
        )
    if sent_data.get("resolved_agent_instance_id") != agent_instance_id:
        return (
            True,
            False,
            (
                "qualification_delivery_unobserved",
                "role delivery resolved to a different qualification worker",
            ),
        )
    if sent_data.get("delivery") != "queued_watcher":
        return (
            True,
            False,
            (
                "qualification_delivery_unobserved",
                "role delivery did not reach the registered qualification watcher",
            ),
        )
    return True, True, None


def _wait_for_qualification_binding(agent_session_id: str, get_peer_registry: Callable[[], PeerRegistry | None]) -> Any | None:
    assert get_peer_registry() is not None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        binding = cast("PeerRegistry", get_peer_registry()).resolve_by_agent_session_id(agent_session_id)
        if binding is not None:
            return binding
        time.sleep(0.05)
    return None


def _qualification_action_error(
    result: dict[str, Any],
    default_code: str,
    default_message: str,
) -> tuple[str, str]:
    error = result.get("error")
    if not isinstance(error, dict):
        return default_code, default_message
    return str(error.get("code") or default_code), str(error.get("message") or default_message)


def _retire_qualification_worker(
    state_service: Any,
    state: dict[str, Any],
    agent_instance_id: str,
    failure: tuple[str, str] | None,
) -> tuple[str, str] | None:
    try:
        lifecycle_retire_session(
            state_service,
            agent_instance_id=agent_instance_id,
            directed_by=format_directed_by(state.get("call_context")),
        )
    except VerbError as exc:
        return failure if failure is not None else (exc.code, exc.message)
    return failure


def seed_model_capability_catalog_sync(
    params: dict[str, Any],
    state: dict[str, Any],
    *,
    get_state_service: Callable[[], Any],
) -> dict[str, Any]:
    """iss_48ea8171 -- seed the capability catalog, pending only."""
    raw = params.get("parameters", params)
    state_service = get_state_service()
    if state_service is None:
        return _failure_result(
            code="state_service_unavailable",
            message="state_service is not bound on this solet.",
        )
    window = raw.get("staleness_window_hours")
    try:
        result = catalog_seed(
            state_service,
            staleness_window_hours=int(window) if window not in (None, "") else None,
        )
    except (CatalogError, ValueError) as exc:
        code = exc.code if isinstance(exc, CatalogError) else "parameter_invalid"
        return _failure_result(code=code, message=str(exc))
    return _success_result(data=result)


def refresh_model_capability_catalog_sync(
    params: dict[str, Any],
    state: dict[str, Any],
    *,
    get_state_service: Callable[[], Any],
    vault_service: object | None,
) -> dict[str, Any]:
    """iss_d136ae29 -- fetch, reconcile, and write the real capability catalog."""
    raw = params.get("parameters", params)
    state_service = get_state_service()
    if state_service is None:
        return _failure_result(
            code="state_service_unavailable",
            message="state_service is not bound on this solet.",
        )
    trigger = raw.get("trigger")
    api_key: str | None = None
    if vault_service is not None:
        try:
            api_key = retrieved_value(vault_service, _AA_API_KEY_VAULT_NAME)
        except Exception as exc:  # credential outage is an advisory, not a catalog refusal
            logger.warning("Artificial Analysis API credential unavailable: %s", type(exc).__name__)
    try:
        result = catalog_refresh(state_service, trigger=str(trigger) if trigger else "", api_key=api_key)
    except CatalogError as exc:
        return _failure_result(code=exc.code, message=exc.message)
    return _success_result(data=result)
