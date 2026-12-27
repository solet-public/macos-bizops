"""Session launch parameter resolution and related lifecycle operations."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any

from ananta.core.actions.process_arguments import reject_retired_session_arguments
from ananta.error_handling import FrameworkError
from ananta.llm.session_ledger.trigger_data import caller_instance_id

from .bridge_runtime_config import (
    _build_session_lifecycle_policy_config,
    _SessionLifecyclePolicyConfig,
)
from .peer_registry import (
    PeerRegistry,
)
from .session_claude_mapping_ingest import (
    drain_session_claude_mapping_spool as lifecycle_drain_session_claude_mapping_spool,
)
from .session_lifecycle_control import report_teardown
from .session_lifecycle_store import format_directed_by
from .session_lifecycle_verbs import (
    SpawnSessionRequest,
    StartRefusal,
    VerbError,
)
from .session_lifecycle_verbs import spawn_session as lifecycle_spawn_session
from .session_lifecycle_verbs import terminate_session as lifecycle_terminate_session
from .session_stop import StopRequestError, stop_sessions
from .verb_results import (
    _failure_result,
    _opt_str,
    _success_result,
)

if TYPE_CHECKING:  # pragma: no cover — type-only references
    from ananta.core.config.config_provider import ConfigProvider


__all__ = ["_heartbeat_failure_first_at", "_param_text", "_run_session_claude_mapping_riders", "_spawn_session_request_from_params", "_stop_by_mode", "spawn_session"]

logger = logging.getLogger(__name__)


def spawn_session(
    params: dict[str, Any],
    state: dict[str, Any],
    *,
    get_state_service: Callable[[], Any],
    resolve_config_provider: Callable[[], ConfigProvider | None],
) -> dict[str, Any]:
    """§4 ``spawn_session`` — validate, write the ledger row (spawning,
    BEFORE host dispatch), dispatch through the resolved host driver.

    ``operator`` (degenerate, cannot spawn), ``headless`` (D1, the
    registered default), and ``tmux`` (D2) all ship registered — see
    ``session_hosts.py`` for the current registry. A call with
    ``host="operator"`` (or an unconfigured ``headless``/``tmux``
    environment) still ends in ``host_cannot_spawn``, with the specific
    remedies in the error; an undeclared/typo'd host name ends in
    ``host_mechanism_missing``.
    """
    raw = params.get("parameters", params)
    try:
        reject_retired_session_arguments("plugin::agent_messaging_plugin::spawn_session", raw)
    except FrameworkError as exc:
        return _failure_result(code=str(exc.error_code), message=str(exc))
    state_service = get_state_service()
    if state_service is None:
        return _failure_result(
            code="state_service_unavailable",
            message="state_service is not bound on this solet.",
        )
    try:
        req = _spawn_session_request_from_params(raw, state, _build_session_lifecycle_policy_config(resolve_config_provider()))
        result = lifecycle_spawn_session(state_service, req)
    except StartRefusal as exc:
        return _failure_result(code=exc.code, message=exc.message, data=exc.data)
    except VerbError as exc:
        return _failure_result(code=exc.code, message=exc.message)
    return _success_result(data=result)


def _stop_by_mode(state_service: Any, raw: dict[str, Any], directed_by: str, get_peer_registry: Callable[[], PeerRegistry | None]) -> dict[str, Any]:
    """Run id mode or selector mode; any other combination is ``parameter_invalid``."""
    grace_raw = raw.get("grace_seconds")
    grace = {"grace_seconds": int(grace_raw)} if grace_raw is not None else {}
    agent_instance_id, asker, label, kind = (_opt_str(raw.get(key)) for key in ("agent_instance_id", "asker", "label", "kind"))
    finish = partial(_report_terminate_teardown, get_peer_registry=get_peer_registry)
    if agent_instance_id and not (label or kind):
        result = lifecycle_terminate_session(state_service, agent_instance_id=agent_instance_id, directed_by=directed_by, asker=asker, **grace)
        finish(result, agent_instance_id)
        return result
    if not agent_instance_id and (label or kind):
        return stop_sessions(state_service, asker=asker, label=label, kind=kind, directed_by=directed_by, finish=finish, **grace)
    raise StopRequestError(
        "parameter_invalid",
        "terminate_session takes agent_instance_id alone (asker optional), or asker with label and/or kind and no agent_instance_id.",
    )


def _report_terminate_teardown(result: dict[str, Any], agent_instance_id: str, *, get_peer_registry: Callable[[], PeerRegistry | None]) -> None:
    """Add the peer-registry observation to one stop result."""
    registry = get_peer_registry()
    registration = registry.resolve_by_agent_instance_id(agent_instance_id) if registry is not None else None
    report_teardown(result, registration, registry_checked=registry is not None)


def _run_session_claude_mapping_riders(state_service: Any) -> None:
    """Split out of ``_run_session_lifecycle_sweep`` to keep it under the
    radon cc threshold (mirrors ``_spawn_session_request_from_params``
    above -- same "thin dispatch" rationale) -- the T1 usage-capture
    rider that has no peer_registry/bridge_manager dependency:
    ``drain_session_claude_mapping_spool`` (ruling 2026-08-05, Q1(d)) runs
    every tick regardless of bridge availability.
    A verb nobody calls is bound-in-name-only. A module-level function
    (not a method) -- it touches no instance state, only ``state_service``."""
    drain_result = lifecycle_drain_session_claude_mapping_spool(state_service)
    if drain_result["upserted"] or drain_result["skipped_malformed"]:
        logger.info(
            "D1 sweep: session_claude_mapping spool drain -- files_seen=%d upserted=%d skipped_malformed=%d",
            drain_result["files_seen"],
            drain_result["upserted"],
            drain_result["skipped_malformed"],
        )


def _param_text(raw: dict[str, Any], name: str) -> str:
    value = raw.get(name)
    return str(value) if value else ""


def _param_positive_int(raw: dict[str, Any], name: str) -> int:
    value = raw.get(name)
    return int(value) if value else 0


def _spawn_session_request_from_params(
    raw: dict[str, Any],
    state: dict[str, Any],
    policy: _SessionLifecyclePolicyConfig,
) -> SpawnSessionRequest:
    """Build the ``spawn_session`` verb's typed request from raw transport
    params, with lineage from the call itself (else the caller's stated
    ``spawned_by_instance_id``), then fill the omitted permission fields from
    plugin.yaml. The transport shim stays a thin dispatch (radon cc)."""
    req = SpawnSessionRequest(
        agent_runtime=_param_text(raw, "agent_runtime"),
        model=_param_text(raw, "model"),
        effort=_param_text(raw, "effort"),
        workspace=_param_text(raw, "workspace"),
        first_message=_param_text(raw, "first_message"),
        label=_param_text(raw, "label"),
        asker=_param_text(raw, "asker").strip(),
        kind=_param_text(raw, "kind").strip(),
        host=(str(raw["host"]) if raw.get("host") else None),
        visibility=_param_text(raw, "visibility"),
        local_name=_param_text(raw, "local_name"),
        report_by_seconds=_param_positive_int(raw, "report_by_seconds"),
        spawned_by_instance_id=caller_instance_id(state) or _param_text(raw, "spawned_by_instance_id"),
        directed_by=format_directed_by(state.get("call_context")),
        allowed_tools=_explicit_allowed_tools(raw),
        permission_mode=_param_text(raw, "permission_mode"),
        transport=_param_text(raw, "transport"),
        allow_askuserquestion=bool(raw.get("allow_askuserquestion", False)),
        provider_env=_spawn_provider_env_from_params(raw),
        degraded_hooks_acknowledged=bool(raw.get("degraded_hooks_acknowledged")),
        ends_when_done=raw.get("ends_when_done") is True,
    )
    return _apply_spawn_session_policy(req, policy)


def _explicit_allowed_tools(raw: dict[str, Any]) -> tuple[str, ...] | None:
    """The caller's ``allowed_tools`` as stated: ``None`` when omitted, so the
    policy may fill it; an explicit empty list stays empty (no tool allowed)."""
    value = raw.get("allowed_tools")
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value)
    return (str(value),)


def _spawn_provider_env_from_params(raw: dict[str, Any]) -> dict[str, str]:
    """Parse the optional per-spawn ``provider_env`` overlay into a fresh dict.

    A new dict per call keeps two requests from sharing one mutable overlay.
    Values are never echoed in the error text: they may be credentials.
    """
    overlay = raw.get("provider_env")
    if overlay is None:
        return {}
    if not isinstance(overlay, dict) or not all(isinstance(key, str) and isinstance(value, str) for key, value in overlay.items()):
        raise VerbError(
            "provider_env_invalid",
            "provider_env must be an object whose keys and values are strings.",
        )
    return dict(overlay)


def _apply_default_tool_allowlist(
    req: SpawnSessionRequest,
    allowlist: tuple[str, ...],
) -> SpawnSessionRequest:
    """§6 permission-mode ruling (2026-08-03) — fill an OMITTED
    ``allowed_tools`` from the operator-configured ``default_allowed_tools``
    (``plugin.yaml``). Never overrides an explicit caller value, and an
    explicit empty list is an explicit value (no tool allowed), not an omission.
    Shipped empty, the spawn is STILL gated (``headless_adapter.py`` always
    injects the PreToolUse hook), just with nothing extra allowed, never an open
    default."""
    if req.allowed_tools is not None:
        return req
    return replace(req, allowed_tools=allowlist)


def _resolve_permission_mode(req: SpawnSessionRequest, policy_mode: str) -> SpawnSessionRequest:
    """§6 permission-mode design — fill an OMITTED ``permission_mode`` from
    ``policy_mode`` (``plugin.yaml``'s ``headless_permission_mode``), never
    overriding an explicit caller value. Per the 2026-08-03 operator ruling
    ("we don't have any restrictions now"), no resolved value is rejected
    here — ``headless_adapter.py.verify_config()`` still refuses a spawn if
    this and the config both resolve to nothing at all, which is
    operational sanity (the process needs SOME argv value), not a
    restriction on which value."""
    if req.permission_mode:
        return req
    return replace(req, permission_mode=policy_mode)


def _resolve_transport(req: SpawnSessionRequest, policy_transport: str) -> SpawnSessionRequest:
    """fleet-watch-transport-migration phase 2 slice 1 (2026-08-06) — fill
    an OMITTED ``transport`` from ``policy_transport`` (``plugin.yaml``'s
    ``default_fleet_transport``), never overriding an explicit caller
    value. Mirrors :func:`_resolve_permission_mode` exactly: the same
    fill-never-override shape, one field later."""
    if req.transport:
        return req
    return replace(req, transport=policy_transport)


def _apply_spawn_session_policy(
    req: SpawnSessionRequest,
    policy: _SessionLifecyclePolicyConfig,
) -> SpawnSessionRequest:
    """The three spawn-config-resolution steps every ``spawn_session``
    dispatch runs — tool allowlist, permission mode, transport — factored out
    so every caller shares exactly ONE resolution path (a field a request
    leaves empty is filled from plugin.yaml, never silently dropped)."""
    req = _apply_default_tool_allowlist(req, policy.default_allowed_tools)
    req = _resolve_permission_mode(req, policy.headless_permission_mode)
    req = _resolve_transport(req, policy.default_fleet_transport)
    return req


def _heartbeat_failure_first_at(*, status: str, raw: object) -> str | None:
    """Preserve an omitted healthy failure timestamp as typed ``NULL``.

    A supplied empty string is distinct from omission: it is an invalid
    timestamp that must fail before it can reach the database serializer.
    """
    if status != "heartbeat" or raw is None:
        return None
    if isinstance(raw, str) and raw.strip():
        return raw
    raise VerbError(
        "invalid_heartbeat_failure_first_at",
        "heartbeat_failure_first_at must be omitted for a healthy heartbeat or be a non-empty failure timestamp; empty strings are not timestamps.",
    )
