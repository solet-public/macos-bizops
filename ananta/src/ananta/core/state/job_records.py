from __future__ import annotations

import json
import logging

from ananta.constants import FRAMEWORK_ASYNC_JOBS_TABLE, FRAMEWORK_NAMESPACE
from ananta.core.domain.enums import ActionStatus
from ananta.core.domain.status import is_status_match
from ananta.core.domain.types import ActionResult
from ananta.core.state.registered_job_operations import registered_job_owner_filters
from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)


class JobRecords:
    def __init__(self, state_service: StateServiceProtocol) -> None:
        self.state_service = state_service
        self._namespace = FRAMEWORK_NAMESPACE
        self._table = FRAMEWORK_ASYNC_JOBS_TABLE

    def get_job(self, job_id: str) -> dict[str, object]:
        """Get a job by ID.

        Returns:
            Result dict with job record in data.job on success.
        """
        if not self.state_service:
            return {
                "action_status": "error",
                "error": {"message": "State service not available"},
            }

        try:
            result = self.state_service.read_state(
                namespace=self._namespace,
                query={"table": self._table, "filters": {"id": job_id}, "limit": 1},
            )

            if not is_status_match(result.get("action_status"), ActionStatus.COMPLETED):
                return {"action_status": "error", "error": {"message": f"Job not found: {job_id}"}}

            data = result.get("data")
            if not isinstance(data, dict):
                return {"action_status": "error", "error": {"message": f"Job not found: {job_id}"}}

            # State service returns records directly in data, not nested under result
            records = data.get("records")
            if not isinstance(records, list) or not records:
                return {"action_status": "error", "error": {"message": f"Job not found: {job_id}"}}

            job = records[0]
            if not isinstance(job, dict):
                return {
                    "action_status": "error",
                    "error": {"message": f"Invalid job record: {job_id}"},
                }

            return {"action_status": "completed", "data": {"job": job}}

        except Exception as e:
            logger.error("Error getting async job %s: %s", job_id, e)
            return {
                "action_status": "error",
                "error": {"message": f"Exception getting job: {e!s}"},
            }

    def get_job_payload(self, job_id: str, payload_type: str = "request") -> dict[str, object]:
        """Get payload data for a job.

        Args:
            job_id: The job ID to fetch payload for.
            payload_type: Type of payload to fetch ('request', 'result', or 'error').

        Returns:
            Result dict with payload data in data.payload on success.
        """
        if not self.state_service:
            return {
                "action_status": "error",
                "error": {"message": "State service not available"},
            }

        try:
            result = self.state_service.read_state(
                namespace=self._namespace,
                query={
                    "table": "job_payload",
                    "filters": {"job_id": job_id, "payload_type": payload_type},
                    "order_by": "sequence DESC",
                    "limit": 1,
                },
            )

            payload_record = self._extract_first_record(result)
            if payload_record is None:
                return {
                    "action_status": "error",
                    "error": {"message": f"No {payload_type} payload found for job {job_id}"},
                }

            payload_data = self._parse_payload_data(payload_record, job_id)
            return {"action_status": "completed", "data": {"payload": payload_data}}

        except Exception as e:
            logger.error("Error getting payload for job %s: %s", job_id, e)
            return {
                "action_status": "error",
                "error": {"message": f"Exception getting payload: {e!s}"},
            }

    def list_jobs(
        self,
        status: str | None = None,
        provider_name: str | None = None,
        limit: int = 10,
        order_by: str = "created_at DESC",
    ) -> dict[str, object]:
        """List jobs matching the specified filters.

        Args:
            status: Filter by job status (e.g., 'queued', 'processing', 'completed').
            provider_name: Filter by provider name (e.g., 'plugin_name.action_name').
            limit: Maximum number of jobs to return.
            order_by: Sort order (default: 'created_at DESC').

        Returns:
            Result dict with list of jobs in data.jobs on success.
        """
        if not self.state_service:
            return {
                "action_status": "error",
                "error": {"message": "State service not available"},
            }

        filters: dict[str, object] = {}
        if status:
            filters["status"] = status
        if provider_name:
            filters["provider_name"] = provider_name

        try:
            result = self.state_service.read_state(
                namespace=self._namespace,
                query={
                    "table": self._table,
                    "filters": filters,
                    "order_by": order_by,
                    "limit": limit,
                },
            )

            if not is_status_match(result.get("action_status"), ActionStatus.COMPLETED):
                return {
                    "action_status": "error",
                    "error": {"message": "Failed to query jobs", "details": result},
                }

            data = result.get("data")
            if not isinstance(data, dict):
                return {"action_status": "completed", "data": {"jobs": []}}

            # State service returns records directly in data, not nested under result
            records = data.get("records")
            if not isinstance(records, list):
                return {"action_status": "completed", "data": {"jobs": []}}

            # Filter to valid job dicts only
            jobs = [r for r in records if isinstance(r, dict)]
            return {"action_status": "completed", "data": {"jobs": jobs}}

        except Exception as e:
            logger.error("Error listing jobs: %s", e)
            return {
                "action_status": "error",
                "error": {"message": f"Exception listing jobs: {e!s}"},
            }

    def released_job_payload(self, job_id: str, kind: str) -> dict[str, object] | None:
        result = self.get_job_payload(job_id, kind)
        data = result.get("data")
        payload = data.get("payload") if isinstance(data, dict) else None
        return payload if isinstance(payload, dict) else None

    def _parse_payload_data(self, payload_record: dict[str, object], job_id: str) -> dict[str, object]:
        """Parse payload_data field from a payload record."""
        payload_data_raw = payload_record.get("payload_data", "{}")

        if isinstance(payload_data_raw, str):
            try:
                parsed = json.loads(payload_data_raw)
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                logger.error("Invalid JSON in payload for job %s", job_id)
                return {}

        return payload_data_raw if isinstance(payload_data_raw, dict) else {}

    def fetch_job_metadata(self, job_id: str) -> dict[str, object]:
        """Load job metadata dict from database."""
        result = self.state_service.read_state(
            namespace=self._namespace,
            query={"table": self._table, "filters": {"id": job_id}, "limit": 1},
        )
        record = self._extract_first_record(result)
        if record is None:
            return {}

        return self._decode_metadata(record.get("metadata"))

    def _decode_metadata(self, metadata_value: object) -> dict[str, object]:
        if isinstance(metadata_value, dict):
            return metadata_value
        if isinstance(metadata_value, str) and metadata_value.strip():
            try:
                parsed = json.loads(metadata_value)
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                logger.error("AsyncJobManager: Invalid metadata JSON; ignoring")
        return {}

    def fetch_job_provider_name(self, job_id: str) -> str:
        """The job's ``provider_name`` (``plugin.verb``), or "" when unreadable.

        Envelope provenance only — it names what produced the result in the
        delivered message. Never load-bearing for routing, so an unreadable row
        degrades to "" instead of suppressing a delivery.
        """
        result = self.state_service.read_state(
            namespace=self._namespace,
            query={"table": self._table, "filters": {"id": job_id}, "limit": 1},
        )
        record = self._extract_first_record(result)
        if record is None:
            return ""
        provider_name = record.get("provider_name")
        return provider_name if isinstance(provider_name, str) else ""

    def job_for_token_resolution(self, job_id: str) -> dict[str, object]:
        """Read and validate the exact durable job before changing its token."""
        from ananta.error_handling import FrameworkError

        # Get this job's flow_token_id
        job_result = self.state_service.read_state(
            namespace=self._namespace,
            query={"table": self._table, "filters": {"id": job_id}, "limit": 1},
        )

        if not is_status_match(job_result.get("action_status"), ActionStatus.COMPLETED):
            raise FrameworkError(
                message=f"Failed to read job {job_id} for token resolution",
                error_code="async_job_manager.job_read_failed",
                details={"job_id": job_id, "result": dict(job_result)},
            )

        data = job_result.get("data")
        if not isinstance(data, dict):
            raise FrameworkError(
                message=f"Invalid job data structure for job {job_id}",
                error_code="async_job_manager.invalid_job_data",
                details={"job_id": job_id, "data": data},
            )

        # State service returns records directly in data, not nested under result
        records = data.get("records")
        if not isinstance(records, list) or not records:
            raise FrameworkError(
                message=f"Job {job_id} not found in database",
                error_code="async_job_manager.job_not_found",
                details={"job_id": job_id},
            )

        job = records[0]
        if not isinstance(job, dict):
            raise FrameworkError(
                message=f"Invalid job record format for job {job_id}",
                error_code="async_job_manager.invalid_record",
                details={"job_id": job_id, "record": job},
            )

        return job

    def owner_jobs_exist(self, job: dict[str, object], statuses: list[str]) -> bool:
        result = self.state_service.query_state(self._namespace, {"table": self._table, "filters": {**registered_job_owner_filters(job), "status": statuses}, "limit": 1})
        data = result.get("data")
        records = data.get("records") if isinstance(data, dict) else None
        if result.get("action_status") != "completed" or not isinstance(records, list):
            raise RuntimeError(f"Cannot read linked job states for owner {job['id']}")
        return bool(records)

    def _extract_first_record(self, result: ActionResult) -> dict[str, object] | None:
        """Extract first record from state service result, or None if not found."""
        if not is_status_match(result.get("action_status"), ActionStatus.COMPLETED):
            return None

        data = result.get("data")
        if not isinstance(data, dict):
            return None

        # State service returns records directly in data, not nested under result
        records = data.get("records")
        if not isinstance(records, list) or not records:
            return None

        first_record = records[0]
        return first_record if isinstance(first_record, dict) else None
