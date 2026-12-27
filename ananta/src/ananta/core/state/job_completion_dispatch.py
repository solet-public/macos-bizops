from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ananta.constants import FRAMEWORK_NAMESPACE
from ananta.core.state.job_completion_route import (
    bridge_wait_attached,
    build_completion_action,
    build_completion_arguments,
    enrich_prompt_block,
    populate_state_args,
    route_completion_to_role,
)
from ananta.core.state.job_records import JobRecords
from ananta.core.state.registered_job_operations import RegisteredCompletion
from ananta.interfaces.state_service_protocol import StateServiceProtocol

if TYPE_CHECKING:
    from ananta.core.actions.action_factory import ActionFactory

logger = logging.getLogger(__name__)


def _optional_str(source: dict[str, object], key: str) -> str | None:
    """A non-empty string field, or None — "" and a wrong type read the same."""
    value = source.get(key)
    return value if isinstance(value, str) and value else None


class JobCompletionDispatch:
    def __init__(self, state_service: StateServiceProtocol, records: JobRecords) -> None:
        self.state_service = state_service
        self.records = records
        self._namespace = FRAMEWORK_NAMESPACE
        self.action_factory: ActionFactory | None = None
        self.registered_completion: RegisteredCompletion | None = None

    def set_action_factory(self, action_factory: ActionFactory) -> None:
        """Inject ActionFactory for automatic result routing."""
        self.action_factory = action_factory
        logger.debug("AsyncJobManager: ActionFactory reference injected")

    def set_registered_completion_handler(self, handler: RegisteredCompletion) -> None:
        """Wire the existing poller route before registered admission starts."""
        self.registered_completion = handler

    def route_completion_to_role(self, job_id: str, status: str, result_payload: dict[str, object] | None, error_payload: dict[str, object] | None) -> bool:
        """Consume attached-root delivery or replace its continuation with a role push."""
        factory = self.action_factory
        return route_completion_to_role(
            self.state_service, self._namespace, self.records.fetch_job_metadata(job_id), job_id=job_id, provider_name=self.records.fetch_job_provider_name(job_id) if factory else "", status=status, result=result_payload, error=error_payload, submit=factory.submit_action_definition if factory else None
        )

    def handle_completion_actions(
        self,
        job_id: str,
        status: str,
        result_payload: dict[str, object] | None,
        error_payload: dict[str, object] | None,
    ) -> None:
        """Submit configured completion or error actions when jobs finish."""
        if status not in {"completed", "error"}:
            return

        if self._route_registered_completion(job_id, status, result_payload, error_payload):
            return

        if not self.action_factory:
            return

        handler_data = self._get_completion_handler(job_id, status)
        if handler_data is None:
            return

        handler, metadata, handler_key = handler_data
        process_key = handler.get("process_key")
        assert isinstance(process_key, str)  # Validated in _get_completion_handler

        arguments = build_completion_arguments(handler, job_id, status, result_payload, error_payload)
        _, session_id, flow_id = populate_state_args(arguments, metadata, job_id)

        # Fail fast: flow_id is required for all actions
        if not flow_id:
            raise ValueError(f"Async job {job_id} completion handler missing flow_id in metadata - all actions require flow context")

        action_def = build_completion_action(handler, process_key, job_id, status, arguments, session_id, flow_id)

        params = arguments.get("params", {})
        if isinstance(params, dict):
            enrich_prompt_block(params, job_id, status, result_payload, error_payload)

        self._submit_completion_action(action_def, handler_key, job_id, process_key)

    def _route_registered_completion(self, job_id: str, status: str, result_payload: dict[str, object] | None, error_payload: dict[str, object] | None) -> bool:
        """Consume an attached root or route the registered original action."""
        metadata = self.records.fetch_job_metadata(job_id)
        if bridge_wait_attached(metadata):
            return True
        action_id = _optional_str(metadata, "registered_action_id")
        if action_id and self.registered_completion is not None and "completion_handlers" not in metadata:
            self.registered_completion(action_id, status, result_payload, error_payload)
            return True
        return False

    def _get_completion_handler(self, job_id: str, status: str) -> tuple[dict[str, object], dict[str, object], str] | None:
        """Retrieve completion handler from job metadata.

        Returns tuple of (handler, metadata, handler_key) or None if not found.
        """
        metadata = self.records.fetch_job_metadata(job_id)
        if not metadata:
            return None

        handlers = metadata.get("completion_handlers")
        if not isinstance(handlers, dict):
            return None

        handler_key = "result" if status == "completed" else "error"
        handler = handlers.get(handler_key)
        if not isinstance(handler, dict):
            return None

        process_key = handler.get("process_key")
        if not isinstance(process_key, str) or not process_key:
            return None

        return handler, metadata, handler_key

    def _submit_completion_action(self, action_def: dict[str, object], handler_key: str, job_id: str, process_key: str) -> None:
        """Submit action definition to action factory."""
        try:
            assert self.action_factory is not None
            self.action_factory.submit_action_definition(action_def)
            logger.debug(
                "AsyncJobManager: Submitted %s handler for job %s via %s",
                handler_key,
                job_id,
                process_key,
            )
        except Exception as exc:
            logger.error(
                "AsyncJobManager: Failed to submit completion handler for job %s: %s",
                job_id,
                exc,
                exc_info=True,
            )
            raise
