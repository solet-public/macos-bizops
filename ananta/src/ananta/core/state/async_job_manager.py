from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

from ananta.constants import (
    FRAMEWORK_ASYNC_JOBS_TABLE,
    FRAMEWORK_NAMESPACE,
)
from ananta.core.state.async_job_persistence import extract_update_fields, update_job_and_payloads
from ananta.core.state.job_completion_dispatch import JobCompletionDispatch
from ananta.core.state.job_completion_reach import record_completion_reach
from ananta.core.state.job_completion_route import (
    JobWaiterLocks,
    clear_bridge_waiter,
)
from ananta.core.state.job_creation import JobCreation
from ananta.core.state.job_records import JobRecords
from ananta.core.state.job_token_settlement import JobTokenSettlement
from ananta.core.state.registered_job_operations import (
    REGISTERED_JOB_RETURN_SCHEMA as REGISTERED_JOB_RETURN_SCHEMA,
)
from ananta.core.state.registered_job_operations import (
    OwnedOperation as OwnedOperation,
)
from ananta.core.state.registered_job_operations import (
    RegisteredCompletion as RegisteredCompletion,
)
from ananta.core.state.registered_job_operations import (
    RegisteredOperationOwner,
)
from ananta.core.state.registered_job_operations import (
    registered_action_context as registered_action_context,
)
from ananta.core.state.registered_job_operations import (
    registered_job_return_schema as registered_job_return_schema,
)
from ananta.interfaces.state_service_protocol import StateServiceProtocol

if TYPE_CHECKING:
    from ananta.core.actions.action_factory import ActionFactory
    from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph

logger = logging.getLogger(__name__)


class AsyncJobManager:
    def __init__(
        self,
        state_service: StateServiceProtocol,
        flow_runtime_graph: FlowRuntimeGraph | None = None,
    ) -> None:
        self.state_service = state_service
        self.records = JobRecords(state_service)
        self.creation = JobCreation(state_service)
        self._namespace = FRAMEWORK_NAMESPACE
        self._table = FRAMEWORK_ASYNC_JOBS_TABLE
        self.completion = JobCompletionDispatch(state_service, self.records)
        self.tokens = JobTokenSettlement(self.records, flow_runtime_graph)
        self._owners_lock = threading.Lock()
        self._owners: dict[str | tuple[str, str], RegisteredOperationOwner] = {}
        self._waiter_locks = JobWaiterLocks()

    def set_registered_completion_handler(self, handler: RegisteredCompletion) -> None:
        """Wire the existing poller route before registered admission starts."""
        self.completion.set_registered_completion_handler(handler)

    def submit_registered_operation(self, owner: str, action_name: str, parameters: dict[str, object], operation: OwnedOperation, *, worker_lane: str | None = None) -> dict[str, object]:
        """Admit an operation, optionally on a separate FIFO under the same provider name."""
        return self.operation_owner(owner, worker_lane=worker_lane).submit(action_name, parameters, operation)

    def run_registered_serial_body(self, owner: str, parameters: dict[str, object], operation: OwnedOperation) -> dict[str, object]:
        """Preserve an existing synchronous fence without creating another job."""
        return self.operation_owner(owner).call(parameters, operation)

    def operation_owner(self, owner: str, *, worker_lane: str | None = None) -> RegisteredOperationOwner:
        key = owner if worker_lane is None else (owner, worker_lane)
        with self._owners_lock:
            return self._owners.setdefault(key, RegisteredOperationOwner(self, owner))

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
        return self.creation.create_job(plugin_name, action_name, request_data, job_id, name, description, flow_id_trace, job_metadata)

    def get_job(self, job_id: str) -> dict[str, object]:
        return self.records.get_job(job_id)

    def get_job_payload(self, job_id: str, payload_type: str = "request") -> dict[str, object]:
        return self.records.get_job_payload(job_id, payload_type)

    def list_jobs(
        self,
        status: str | None = None,
        provider_name: str | None = None,
        limit: int = 10,
        order_by: str = "created_at DESC",
    ) -> dict[str, object]:
        return self.records.list_jobs(status, provider_name, limit, order_by)

    def update_job(self, job_id: str, updates: dict[str, object]) -> dict[str, object]:
        """Serialize this job's outcome route with release, preserving sibling writes."""
        with self._waiter_locks.for_job(job_id):
            return self._update_job(job_id, updates)

    def release_bridge_waiter(self, job_id: str, *, bridge_id: str, session_id: str) -> dict[str, object]:
        """Clear one owner binding; a suppressed terminal result now routes once."""
        with self._waiter_locks.for_job(job_id):
            changed, job = clear_bridge_waiter(self.state_service, self._namespace, job_id, bridge_id=bridge_id, session_id=session_id)
            status = str(job.get("status"))
            if changed and status in {"completed", "error"}:
                result = self.records.released_job_payload(job_id, "result")
                error = self.records.released_job_payload(job_id, "error")
                if not self.completion.route_completion_to_role(job_id, status, result, error):
                    self.completion.handle_completion_actions(job_id, status, result, error)
            return {"job_id": job_id, "released": changed, "bridge_wait_attached": False}

    def _update_job(self, job_id: str, updates: dict[str, object]) -> dict[str, object]:
        """Update job in unified ledger with support for payload fields."""
        outcome_committed = False
        routing_token: str | None = None
        try:
            if not self.state_service:
                return {
                    "action_status": "error",
                    "error": {"message": "State service not available"},
                }

            if updates.get("status") in {"completed", "error", "cancelled"}:
                routing_token = self.tokens.begin_terminal_route(job_id)
            ledger_updates, result_payload, error_payload = extract_update_fields(updates)

            update_job_and_payloads(
                self.state_service,
                job_id,
                ledger_updates,
                result_payload,
                error_payload,
            )
            new_status = updates.get("status")
            outcome_committed = new_status in ("completed", "error", "cancelled")
            if new_status in ("completed", "error", "cancelled"):
                # Stamped BEFORE the continuation is submitted, deliberately:
                # handle_completion_actions can raise (a missing flow_id in
                # metadata is the concrete case), and a job whose continuation
                # never ran is exactly the one a reader most needs to find.
                #
                # Lane W: this pre-stamp is ALSO the push path's failure
                # fallback. It says "unreached" until the delivery verb
                # measures a successful hand-off and upgrades it, so a push
                # that never lands leaves the drain marker exactly where a
                # reader will find it. Losing both the push and the marker is
                # the one outcome that must be impossible.
                try:
                    record_completion_reach(
                        self.state_service,
                        self._namespace,
                        self._table,
                        job_id,
                        self.records.fetch_job_metadata(job_id),
                    )
                    if not self.completion.route_completion_to_role(job_id, str(new_status), result_payload, error_payload):
                        self.completion.handle_completion_actions(
                            job_id,
                            str(new_status),
                            result_payload,
                            error_payload,
                        )
                finally:
                    # Delivery failure stays drainable; it cannot strand the token.
                    self.tokens.end_terminal_route(routing_token)
                    routing_token = None
                    self.tokens.resolve_job_token(job_id, success=(new_status == "completed"))

            return {
                "action_status": "completed",
                "data": {
                    "job_id": job_id,
                    "updated": True,
                    "outcome_committed": outcome_committed,
                },
            }

        except Exception as e:
            logger.error(f"Error updating async job {job_id}: {e}")
            return {
                "action_status": "error",
                "data": {"job_id": job_id, "outcome_committed": outcome_committed},
                "error": {"message": f"Exception updating job: {str(e)}"},
            }
        finally:
            self.tokens.end_terminal_route(routing_token)

    def set_flow_runtime_graph(self, graph: FlowRuntimeGraph) -> None:
        """Wire token settlement after ServiceManager creates the flow graph."""
        self.tokens.flow_runtime_graph = graph

    def set_action_factory(self, action_factory: ActionFactory) -> None:
        """Inject ActionFactory for automatic result routing."""
        self.completion.set_action_factory(action_factory)
