from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

from ananta.core.state.job_records import JobRecords
from ananta.core.state.registered_job_operations import registered_job_owner_key

if TYPE_CHECKING:
    from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph

logger = logging.getLogger(__name__)


class JobTokenSettlement:
    def __init__(self, records: JobRecords, flow_runtime_graph: FlowRuntimeGraph | None) -> None:
        self.records = records
        self.flow_runtime_graph = flow_runtime_graph
        self._completion_lock = threading.RLock()
        self._routing_owners: dict[str, int] = {}
        self._pending_token_resolutions: dict[str, str] = {}

    def begin_terminal_route(self, job_id: str) -> str | None:
        """Register routing before the outcome commit can be observed by a sibling."""
        job = self.records.job_for_token_resolution(job_id)
        owner_key = registered_job_owner_key(job) if job.get("flow_token_id") else None
        if owner_key:
            with self._completion_lock:
                self._routing_owners[owner_key] = self._routing_owners.get(owner_key, 0) + 1
        return owner_key

    def end_terminal_route(self, owner_key: str | None) -> None:
        pending_job: str | None = None
        if owner_key:
            with self._completion_lock:
                count = self._routing_owners[owner_key] - 1
                if count:
                    self._routing_owners[owner_key] = count
                else:
                    del self._routing_owners[owner_key]
                    pending_job = self._pending_token_resolutions.pop(owner_key, None)
        if pending_job is not None:
            try:
                self.resolve_job_token(pending_job)
            except Exception:
                assert owner_key is not None
                with self._completion_lock:
                    self._pending_token_resolutions[owner_key] = pending_job
                logger.exception("Committed job %s still needs token reconciliation", pending_job)

    def resolve_job_token(self, job_id: str, success: bool = True) -> None:
        """Resolve the FRG token linked to this job when it reaches terminal state.

        Token resolution triggers flow completion check via FlowRuntimeGraph.
        Fails fast if FRG not available or job not linked to token.
        """
        from ananta.error_handling import FrameworkError

        if not self.flow_runtime_graph:
            raise FrameworkError(
                message="FlowRuntimeGraph not initialized - cannot resolve job token",
                error_code="async_job_manager.frg_not_initialized",
                details={"job_id": job_id},
            )

        job = self.records.job_for_token_resolution(job_id)
        flow_token_id = job.get("flow_token_id")
        if not flow_token_id:
            # Job not linked to a token - this is valid for jobs created
            # outside action context (e.g., direct API calls)
            return

        token_id = str(flow_token_id)
        if self.records.owner_jobs_exist(job, ["queued", "processing"]):
            return
        success = success and not self.records.owner_jobs_exist(job, ["error", "cancelled"])

        # Resolve the token (triggers flow completion check)
        result_summary = {"job_id": job_id, "success": success}
        owner_key = registered_job_owner_key(job)
        with self._completion_lock:
            if self._routing_owners.get(owner_key, 0):
                self._pending_token_resolutions[owner_key] = job_id
                return
            self.flow_runtime_graph.complete_token(token_id, success=success, result_summary=result_summary)
