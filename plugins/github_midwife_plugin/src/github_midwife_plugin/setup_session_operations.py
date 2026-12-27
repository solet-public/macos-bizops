"""Session-ledger source registration operations."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import cast

from ananta.llm.session_ledger.root_uri import canonicalize_root_uri_for_storage

from .installation_state_doctor import partition_session_roots, session_retrieval
from .setup_adapter_contract import AdapterRequest, JsonObject, JsonValue, planned_action, result
from .setup_adapter_runtime import (
    _STRUCTURED_OUTPUT_LIMIT,
    CommandOutcome,
    Runtime,
    read_json_object,
)
from .setup_operations import (
    _SESSION_ROOTS,
    _blocked,
    _failed_outcome,
    _kickstart,
    _solet_success_payload,
    command_failure_reason,
    wait_for_target_health,
)

# Measured on a real guest (2026-09-19): a `launchctl kickstart -k` restart
# returns immediately, but the actual solet child needs ~29s to cold-start
# Python, establish its Postgres pool, and register with the blue-green
# router before `solet-bridge health` reports healthy. 60s keeps a >2x margin.
_KICKSTART_HEALTH_BUDGET_SECONDS = 60
# The Manager kills the adapter at ``request.timeout_seconds`` with a result that names no step,
# so the adapter stops itself this long before and says which step it was in.
_ANSWER_MARGIN_SECONDS = 10


def session_source(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    source_rows = _SESSION_ROOTS[request.operation_ref]
    absolute_rows = [(kind, runtime.home / relative) for kind, relative in source_rows]
    config_path = request.target / "profile/config/plugins/session_ledger_service.json"
    if request.phase == "probe":
        return _session_source_preview(request, runtime, absolute_rows, config_path)
    return _apply_session_source(request, runtime, absolute_rows, config_path)


def _session_source_preview(
    request: AdapterRequest,
    runtime: Runtime,
    absolute_rows: list[tuple[str, Path]],
    config_path: Path,
) -> JsonObject:
    # Absent roots fall through deliberately: the agent CLIs create these trees on
    # first use, and registering a not-yet-existing root is a supported ingest
    # case. Only a root that exists and cannot be read is a permission problem.
    _absent, unreadable = partition_session_roots([path for _kind, path in absolute_rows])
    if unreadable:
        return _blocked(request, "session_roots_unreadable", "Approved session roots are not readable.")
    roots = sorted({str(path) for _kind, path in absolute_rows})
    configured = read_json_object(config_path)
    if configured is not None and configured.get("ledger_allowed_roots") == roots:
        qualification = session_retrieval(request, runtime)
        if qualification["checkpoint_status"] == "verified":
            return qualification
    actions = [
        planned_action(
            action_id="sessions.write_allowed_roots",
            title="Write only the approved session-ledger roots",
            mutation_kind="config_write",
            target=str(config_path),
            evidence_ref="session_source_not_verified",
        ),
        planned_action(
            action_id="sessions.restart_target",
            title="Restart the target through its LaunchAgent owner",
            mutation_kind="service_restart",
            target=f"launchagent:local.solet.{request.name}",
            evidence_ref="session_config_requires_restart",
        ),
        planned_action(
            action_id="sessions.register_sources",
            title="Switch the approved sources on; past sessions are imported afterwards, in the background",
            mutation_kind="session_ingestion",
            target=",".join(roots),
            evidence_ref="session_source_not_verified",
        ),
    ]
    return result(request, status="pending", actions=actions, repair="Approve only the displayed roots.")


def _restart_target(request: AdapterRequest, runtime: Runtime) -> JsonObject | None:
    """Restart the target and wait until it answers healthy; the failure result otherwise."""

    started = _kickstart(request, runtime)
    if started.timed_out:
        return _step_timeout(request, "restart the target", started)
    if not started.ok:
        return _failed_outcome(request, started, "session_source_restart_failed")
    if not wait_for_target_health(request, runtime, budget_seconds=_KICKSTART_HEALTH_BUDGET_SECONDS):
        return result(
            request,
            status="failed",
            error_kind="session_source_restart_not_ready",
            retry_safe=True,
            repair=(f"The restarted target did not report healthy within {_KICKSTART_HEALTH_BUDGET_SECONDS}s. Retry setup once the platform LaunchAgent has finished starting."),
        )
    return None


def _apply_session_source(
    request: AdapterRequest,
    runtime: Runtime,
    absolute_rows: list[tuple[str, Path]],
    config_path: Path,
) -> JsonObject:
    deadline = time.monotonic() + request.timeout_seconds - _ANSWER_MARGIN_SECONDS
    current = read_json_object(config_path) or {}
    roots = sorted({str(path) for _kind, path in absolute_rows})
    updated = dict(current)
    updated["ledger_allowed_roots"] = cast(JsonValue, roots)
    runtime.atomic_write(config_path, json.dumps(updated, indent=2, sort_keys=True) + "\n", mode=0o600)
    restart_failure = _restart_target(request, runtime)
    if restart_failure is not None:
        return restart_failure
    listed = _session_call(request, runtime, "list_sources", {}, deadline=deadline)
    if listed is None or listed.timed_out:
        return _step_timeout(request, "list_sources", listed)
    if _solet_success_payload(listed) is None:
        return _failed_outcome(request, listed, "session_source_register_failed")
    if not _sources_enabled(listed, absolute_rows):
        return result(
            request,
            status="failed",
            error_kind="session_source_register_failed",
            retry_safe=True,
            repair=(
                "The restarted target has no enabled "
                f"{', '.join(kind for kind, _path in absolute_rows)} source at the "
                "approved root. Boot registers a filesystem session root only when "
                "ledger_allowed_roots in profile/config/plugins/session_ledger_service.json "
                "contains it, and logs every root it skips. Confirm the approved root "
                "is listed there, then retry."
            ),
        )
    # The solet's periodic poll imports from here on; a busy host only makes that slower.
    return result(request, status="applied", retry_safe=True)


def _session_call(
    request: AdapterRequest,
    runtime: Runtime,
    verb: str,
    arguments: JsonObject,
    *,
    deadline: float,
) -> CommandOutcome | None:
    """One ledger call with all the time the operation has left; ``None`` when it has none."""

    remaining = int(deadline - time.monotonic())
    if remaining < 1:
        return None
    return runtime.run(
        (
            str(request.target / ".venv/bin/solet-bridge"),
            "call",
            f"service_interface::session_ledger_service::{verb}",
            json.dumps(arguments, separators=(",", ":")),
            "--wait",
        ),
        timeout_seconds=remaining,
        cwd=request.target,
        extra_env={"SOLET_NAME": request.name},
        output_limit=_STRUCTURED_OUTPUT_LIMIT,
    )


def _step_timeout(request: AdapterRequest, step: str, outcome: CommandOutcome | None) -> JsonObject:
    waited = "no time was left to start it" if outcome is None else f"it did not finish in {outcome.duration_ms // 1000}s"
    return result(
        request,
        status="failed",
        error_kind="adapter_timeout",
        retry_safe=True,
        exit_code=None,
        timed_out=True,
        duration_ms=0 if outcome is None else outcome.duration_ms,
        reason=None if outcome is None else command_failure_reason(outcome),
        repair=f"Session source setup ran out of time at step {step}: {waited}. Retry setup.",
    )


def _sources_enabled(outcome: CommandOutcome, absolute_rows: list[tuple[str, Path]]) -> bool:
    """Read back that boot registered every approved source and that each is enabled.

    Setup writes the allow-list and restarts the target; boot then registers the
    declared pulling sources through the trusted internal seam.  The setup
    adapter is an external bridge caller, so it must verify those rows rather
    than re-invoking the authorization-gated public registration verb.
    """
    payload = _solet_success_payload(outcome)
    sources = payload.get("sources") if payload is not None else None
    if not isinstance(sources, list):
        return False
    enabled = {key for source in sources if (key := _enabled_source(source)) is not None}
    return enabled.issuperset((kind, canonicalize_root_uri_for_storage(str(root))) for kind, root in absolute_rows)


def _enabled_source(source: object) -> tuple[str, str] | None:
    if not isinstance(source, dict) or source.get("enabled") is not True or not source.get("source_id"):
        return None
    source_kind, root_uri = source.get("source_kind"), source.get("root_uri")
    return (source_kind, root_uri) if isinstance(source_kind, str) and isinstance(root_uri, str) else None
