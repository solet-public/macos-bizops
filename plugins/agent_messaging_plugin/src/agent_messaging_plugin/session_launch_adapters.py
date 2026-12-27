"""Public launch admission; the existing Python operations keep final results.

A launch call is refused here, before a job row exists, when its request cannot
start (blank runtime, model, effort or first message, a workspace that is not an
existing directory, an unresolvable host, a model cell a policy rule turned off).
Nothing here reads a register, a caller authority or a work contract.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from ananta.core.actions.process_arguments import reject_retired_session_arguments
from ananta.error_handling import FrameworkError
from ananta.llm.session_ledger.trigger_data import caller_instance_id

from . import session_spawn_params
from .bridge_runtime_config import _build_session_lifecycle_policy_config
from .choreography_verbs import validate_flow_session_context
from .session_hosts import QUALIFICATION_HOST
from .session_launch_jobs import LaunchRefusal, _require_success, launch_fault_text
from .session_launch_store import LaunchBusyError
from .session_lifecycle_store import format_directed_by
from .session_lifecycle_verbs import (
    SpawnSessionRequest,
    StartRefusal,
    VerbError,
    find_started_session,
    started_session_result,
    validate_spawn_admission,
    validate_spawn_fields,
)
from .tmux_launch_fault import fault_text
from .verb_results import _failure_result, _success_result

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface

    from .plugin import AgentMessagingPlugin


def _with_provider_env(raw: dict[str, Any], provider_env: Any) -> dict[str, Any]:
    """Re-attach the in-process provider overlay to a copy of the parameters.

    The copy keeps the persisted ``raw`` free of the overlay. A missing overlay
    returns ``raw`` unchanged, so ordinary spawns see no difference.
    """
    if provider_env is None:
        return raw
    return {**raw, "provider_env": provider_env}


def submit_launch(
    plugin: AgentMessagingPlugin,
    action_name: str,
    params: dict[str, Any],
    state: dict[str, Any],
    operation: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Only server-injected context reaches admission; no host work runs here."""

    try:
        raw = deepcopy(params.get("parameters", params))
        # A per-spawn provider overlay may carry credentials. The job payload
        # is persisted (request_data), so the overlay is taken out of the
        # persisted parameters here and re-attached only to the in-process
        # operation closure below. No recovery path re-runs a job from its
        # persisted parameters, so the overlay is never replayed from the row.
        provider_env = raw.pop("provider_env", None) if action_name == "spawn_session" else None
        context = deepcopy(state)
        session_id, flow_id = validate_flow_session_context(context)
        reject_retired_session_arguments(f"plugin::agent_messaging_plugin::{action_name}", raw)
        state_service = plugin._get_state_service()
        manager = plugin._try_acquire_async_job_manager()
        if state_service is None or manager is None:
            raise LaunchRefusal("Launch submission requires StateService and AsyncJobManager")
        repeat = _find_spawn_repeat(plugin, action_name, raw, context, state_service)
        if repeat is not None:
            return _success_result(data=started_session_result(repeat, ends_when_done=raw.get("ends_when_done") is True))
        _preflight(plugin, action_name, raw, context)
        durable_context = _completion_context(context, session_id, flow_id)
        receipt = plugin._launch_jobs.submit(
            manager=manager,
            state=state_service,
            action_name=action_name,
            parameters=raw,
            context=durable_context,
            operation=lambda: operation(_with_provider_env(raw, provider_env), context),
        )
        return _success_result(data=_require_success(receipt))
    except LaunchBusyError as exc:
        return _failure_result(code="launch_busy", message=str(exc), data=exc.owner)
    except StartRefusal as exc:
        result = _failure_result(code=exc.code, message=exc.message, data=exc.data)
        # Queued dispatch retains the typed error on failure. Keep the same
        # structured refusal available to callers of that path.
        result["error"]["details"] = dict(exc.data)
        return result
    except VerbError as exc:
        return _failure_result(code=exc.code, message=exc.message)
    except FrameworkError as exc:
        return _failure_result(code=str(exc.error_code), message=_framework_fault_message(exc))
    except (RuntimeError, ValueError, TypeError) as exc:
        return _failure_result(code="launch_submission_failed", message=launch_fault_text(exc))


def _framework_fault_message(exc: FrameworkError) -> str:
    """The retired-argument refusal is worded from fixed words; any other framework fault is not."""
    return str(exc) if exc.error_code == "retired_session_ttl_argument" else fault_text(exc)


def _completion_context(context: dict[str, Any], session_id: str, flow_id: str) -> dict[str, object]:
    captured: dict[str, object] = {
        "session_id": session_id,
        "flow_id": flow_id,
        "directed_by": format_directed_by(context.get("call_context")),
    }
    for key in ("context_id", "inference_vertex_id", "inference_vertex_session_id", "caller_attribution_instance_id"):
        value = context.get(key)
        if isinstance(value, str) and value:
            captured[key] = value
    return captured


def _find_spawn_repeat(
    plugin: AgentMessagingPlugin,
    action_name: str,
    raw: dict[str, Any],
    context: dict[str, Any],
    state_service: StateManagementInterface,
) -> dict[str, Any] | None:
    """Resolve a spawn repeat before preflight and job reservation."""
    if action_name != "spawn_session":
        return None
    if not session_spawn_params._param_text(raw, "asker").strip() or not session_spawn_params._param_text(raw, "label").strip():
        return None
    req = session_spawn_params._spawn_session_request_from_params(raw, context, _build_session_lifecycle_policy_config(plugin._resolve_config_provider()))
    validate_spawn_fields(req)
    return find_started_session(state_service, req)


def _preflight(
    plugin: AgentMessagingPlugin,
    action_name: str,
    raw: dict[str, Any],
    state: dict[str, Any],
) -> None:
    """Refuse an unstartable request before a job row exists; touch no register."""
    if action_name == "qualify_fleet":
        req = qualification_request(
            spawned_by_instance_id=caller_instance_id(state),
            directed_by=format_directed_by(state.get("call_context")),
        )
    else:
        req = session_spawn_params._spawn_session_request_from_params(raw, state, _build_session_lifecycle_policy_config(plugin._resolve_config_provider()))
    validate_spawn_admission(plugin._get_state_service(), req)


def qualification_request(*, spawned_by_instance_id: str, directed_by: str) -> SpawnSessionRequest:
    """The fleet qualifier's request: the bounded watch host, started like any other session.

    The qualification host runs no model and no CLI, so its model and effort
    are labels, its workspace is the system temp directory (the host takes no
    working directory) and its first message is the probe text.
    """
    return SpawnSessionRequest(
        model="qualification",
        effort="none",
        workspace=tempfile.gettempdir(),
        first_message="fleet qualification probe",
        label="qualify-fleet",
        # Qualification is its own runtime: its watch registers as --agent-id qualification.
        agent_runtime=QUALIFICATION_HOST,
        host=QUALIFICATION_HOST,
        local_name="qualify-fleet-worker",
        spawned_by_instance_id=spawned_by_instance_id,
        directed_by=directed_by,
    )
