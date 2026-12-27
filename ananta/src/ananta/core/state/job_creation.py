from __future__ import annotations

import json
import logging

from ananta.constants import FRAMEWORK_NAMESPACE, NOTES_MAX_LENGTH
from ananta.core.state.async_job_persistence import create_job_and_request
from ananta.core.state.execution_token_context import get_current_flow_token_id
from ananta.core.state.job_completion_route import stamp_bridge_waiter
from ananta.core.state.registered_job_operations import registered_job_record, require_registered_job_flow_token
from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)


class JobCreation:
    def __init__(self, state_service: StateServiceProtocol) -> None:
        self.state_service = state_service
        self._namespace = FRAMEWORK_NAMESPACE

    def create_job(
        self,
        plugin_name: str,
        action_name: str,
        request_data: dict[str, object] | None = None,
        job_id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        flow_id_trace: str | None = None,
        job_metadata: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Create a new job in the unified job ledger with optional payload.

        Args:
            plugin_name: Name of the plugin creating the job
            action_name: Name of the action being executed
            request_data: Optional request payload data
            job_id: Optional external job identifier (maps to external_id column)
            name: Optional user-friendly job name (defaults to ID if not provided)
            description: Optional job description (defaults to auto-generated)
            flow_id_trace: Optional flow ID for tracing

        Returns:
            Result dict with job_id and status
        """
        if not self.state_service:
            return {
                "action_status": "error",
                "error": {"message": "State service not available"},
            }

        request_payload = request_data or {}
        notes_error = self._validate_notes(request_payload)
        if notes_error:
            return notes_error

        provider_name = f"{plugin_name}.{action_name}"
        job_record = self._build_job_record(provider_name, request_payload, job_id, name, description, flow_id_trace, job_metadata)

        try:
            return self._create_job_with_payload(provider_name, job_record, request_payload)
        except Exception as e:
            logger.error("Error creating async job: %s", e)
            return {
                "action_status": "error",
                "error": {"message": f"Exception creating job: {e!s}"},
            }

    def _validate_notes(self, request_payload: dict[str, object]) -> dict[str, object] | None:
        """Validate notes field in request payload. Returns error dict or None."""
        notes_value = ""
        notes_candidate = request_payload.get("notes")
        if isinstance(notes_candidate, str):
            notes_value = notes_candidate.strip()

        if not notes_value:
            return {
                "action_status": "error",
                "error": {"message": "AsyncJobManager.create_job requires a non-empty notes field"},
            }

        if len(notes_value) > NOTES_MAX_LENGTH:
            return {
                "action_status": "error",
                "error": {
                    "message": f"notes exceeds maximum length of {NOTES_MAX_LENGTH} characters",
                    "details": {"notes_length": len(notes_value)},
                },
            }

        # Normalize notes value in payload
        request_payload["notes"] = notes_value

        return None

    def _build_job_record(
        self,
        provider_name: str,
        request_payload: dict[str, object],
        job_id: str | None,
        name: str | None,
        description: str | None,
        flow_id_trace: str | None,
        job_metadata: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Build job record for insertion."""
        notes_value = request_payload.get("notes", "")
        job_record: dict[str, object] = {
            "provider_type": "plugin",
            "provider_name": provider_name,
            "description": description or f"Async job for {provider_name}",
            "status": "queued",
            "progress_percent": 0,
            "notes": notes_value,
        }

        if job_id:
            job_record["external_id"] = job_id
        if name:
            job_record["name"] = name
        if flow_id_trace:
            job_record["flow_id_trace"] = flow_id_trace

        # Link to FRG token from execution context
        flow_token_id = get_current_flow_token_id()
        require_registered_job_flow_token(flow_token_id, provider_name)
        if flow_token_id:
            job_record["flow_token_id"] = flow_token_id

        metadata = dict(job_metadata or {})
        if metadata:
            try:
                job_record["metadata"] = json.dumps(metadata)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"job_metadata must be JSON serializable: {exc}") from exc

        return job_record

    def _create_job_with_payload(
        self,
        provider_name: str,
        job_record: dict[str, object],
        request_payload: dict[str, object],
    ) -> dict[str, object]:
        """Create job record and write payload. Assumes state_service is available."""
        assert self.state_service is not None  # Caller must verify

        with registered_job_record(job_record) as owner:
            stamp_bridge_waiter(self.state_service, self._namespace, job_record)
            generated_id = create_job_and_request(self.state_service, job_record, request_payload)
            if owner is not None and owner.root_job_id is None:
                owner.root_job_id = generated_id
        logger.debug("Created async job %s for %s", generated_id, provider_name)
        return {
            "action_status": "completed",
            "data": {"job_id": generated_id, "status": "queued"},
        }
