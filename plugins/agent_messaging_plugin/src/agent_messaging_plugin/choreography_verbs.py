"""The flow-context check and the choreography job status read.

Deferred-completion design:
`workbench/2026-08-09_sync_verb_d03_deferred_completion_doctrine_syncverb-doctrine.md`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .session_lifecycle_verbs import VerbError

if TYPE_CHECKING:
    from ananta.core.state.async_job_manager import AsyncJobManager

PROVIDER_PLUGIN_NAME = "agent_messaging_plugin"
JOB_STATUS_QUEUED = "queued"
JOB_STATUS_PROCESSING = "processing"
JOB_STATUS_COMPLETED = "completed"
JOB_STATUS_ERROR = "error"


def validate_flow_session_context(state: dict[str, Any]) -> tuple[str, str]:
    """Extract + validate ``(session_id, flow_id)`` from a platform_process
    handler's ``state`` dict. Raises :class:`VerbError` (``missing_flow_context``)
    on either being absent — the architect-pass's binding requirement, so a
    job is never created with a hole a background completion could later
    strand on."""
    session_id = state.get("session_id")
    flow_id = state.get("flow_id")
    if not isinstance(session_id, str) or not session_id:
        raise VerbError(
            "missing_flow_context",
            "session_id missing from state context — refusing to dispatch a choreography job with no flow context to strand.",
        )
    if not isinstance(flow_id, str) or not flow_id:
        raise VerbError(
            "missing_flow_context",
            "flow_id missing from state context — refusing to dispatch a choreography job with no flow context to strand.",
        )
    return session_id, flow_id


def _error_message(result: dict[str, Any]) -> str:
    """The ``error.message`` field from an AsyncJobManager result envelope,
    or a stringified fallback — shared by every call site here that surfaces
    a non-completed result as a :class:`VerbError` message."""
    error_info = result.get("error", {})
    if isinstance(error_info, dict):
        return str(error_info.get("message", "unknown"))
    return str(error_info)


def _extract_job_row(job_result: dict[str, Any]) -> dict[str, Any]:
    """The nested ``data.job`` row from an ``AsyncJobManager.get_job`` result,
    or ``{}`` on any unexpected shape — split out of
    :func:`check_choreography_job_status` to keep it a straight-line
    dispatcher (radon cc)."""
    data = job_result.get("data", {})
    job = data.get("job") if isinstance(data, dict) else None
    return job if isinstance(job, dict) else {}


def _attach_terminal_payload(
    async_job_manager: AsyncJobManager,
    envelope: dict[str, Any],
    job_id: str,
    status: str,
) -> None:
    """Mutates ``envelope`` in place with the result/error payload for a
    terminal job — split out of :func:`check_choreography_job_status` to
    keep it a straight-line dispatcher (radon cc). A no-op for a non-terminal
    status or an unreadable payload (the status/progress fields alone are
    still a valid, honest answer)."""
    if status not in (JOB_STATUS_COMPLETED, JOB_STATUS_ERROR):
        return
    payload_type = "result" if status == JOB_STATUS_COMPLETED else "error"
    payload_result = async_job_manager.get_job_payload(job_id, payload_type)
    if payload_result.get("action_status") != "completed":
        return
    payload_data = payload_result.get("data", {})
    envelope[payload_type] = payload_data.get("payload") if isinstance(payload_data, dict) else None


def check_choreography_job_status(
    async_job_manager: AsyncJobManager,
    job_id: str,
) -> dict[str, Any]:
    """§2.1/§2.2 caller-side polling verb (the ``check_generation_status``
    precedent) — the sole way a direct caller learns a choreography job's
    outcome, since these jobs configure no ``completion_handlers``. Reads the
    job ledger row; on a terminal status also reads back the result/error
    payload written by the worker. Errors: ``missing_argument``, ``job_not_found``."""
    if not job_id.strip():
        raise VerbError(
            "missing_argument",
            "check_choreography_job_status requires a non-empty job_id.",
        )
    job_result = async_job_manager.get_job(job_id)
    if job_result.get("action_status") != "completed":
        raise VerbError(
            "job_not_found",
            f"check_choreography_job_status: {_error_message(job_result)}",
        )
    job = _extract_job_row(job_result)
    status = str(job.get("status") or "")
    envelope: dict[str, Any] = {
        "job_id": job_id,
        "status": status,
        "progress_percent": job.get("progress_percent"),
        # Always present, even when unset: return_value_schema declares both
        # as properties, and ExecutionContext.store_result (core platform)
        # requires every declared property to be a present key regardless of
        # the schema's own per-property `required` flag — an absent key, not
        # just a falsy value, raises PlaceholderResolutionError. Never omit
        # either key, only ever narrow its value.
        "result": None,
        "error": None,
    }
    _attach_terminal_payload(async_job_manager, envelope, job_id, status)
    return envelope


__all__ = [
    "JOB_STATUS_COMPLETED",
    "JOB_STATUS_ERROR",
    "JOB_STATUS_PROCESSING",
    "JOB_STATUS_QUEUED",
    "PROVIDER_PLUGIN_NAME",
    "check_choreography_job_status",
    "validate_flow_session_context",
]
