"""Record failed actions and dispatch failure processing."""

import json
import logging
from collections.abc import Mapping
from copy import deepcopy

from ananta.constants import (
    CONTEXT_KEY_FLOW_ID,
    CONTEXT_KEY_PROCESS_KEY,
    CONTEXT_KEY_SESSION_ID,
    NOTES_MAX_LENGTH,
    TEMPLATE_VAR_ACTION_ARGUMENTS,
    TEMPLATE_VAR_ACTION_ID,
    TEMPLATE_VAR_CANONICAL_SCHEMA,
    TEMPLATE_VAR_ERROR,
    TEMPLATE_VAR_ERROR_DETAILS,
    TEMPLATE_VAR_ERROR_MESSAGE,
    TEMPLATE_VAR_FAILED_ACTION,
    TEMPLATE_VAR_FAILED_PROCESS_KEY,
    TEMPLATE_VAR_FLOW_ID,
    TEMPLATE_VAR_NOTES,
    TEMPLATE_VAR_PROCESS_KEY,
    TEMPLATE_VAR_SESSION_ID,
)
from ananta.core.actions import action_queue_types as queue_types
from ananta.core.actions.action_records import INFERENCE_PROCESS_ERROR_KEY, ActionRecords
from ananta.core.actions.action_status_writes import ActionStatusWrites, storable_failure_data
from ananta.core.actions.flow_error_routing import FlowErrorRouting
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.core.result_processing.coordinator import (
    CompletedAction,
)
from ananta.core.result_processing.enums import (
    ErrorProcessorKind,
)
from ananta.core.result_processing.error_dispatch import (
    ResultProcessingErrorDispatcher,
)
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph

logger = logging.getLogger(__name__)


def typed_error_detail(value: object) -> Mapping[str, object] | None:
    """Extract a typed ``ErrorDetail`` mapping from a failure, or ``None``.

    The failure paths into ``_mark_action_failed`` carry one of three things:
    an :class:`AnantaError` subclass (which already renders itself via
    ``to_dict()``), a plugin's ``ErrorDetail`` dict lifted off a failed
    ActionResult, or a bare string / arbitrary exception with no typing at all.
    Only the first two can contribute a code; the third legitimately yields
    ``None`` and keeps the generic constant.

    Returning ``None`` rather than a synthesized stub is deliberate: a fabricated
    code would be indistinguishable from a real one downstream, which is the
    failure this whole change exists to end.
    """
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        rendered = to_dict()
        if isinstance(rendered, Mapping) and rendered.get("code"):
            return rendered
        return None
    if isinstance(value, Mapping) and value.get("code"):
        return value
    return None


class ActionFailure:
    def __init__(
        self,
        flow_runtime_graph: FlowRuntimeGraph,
        action_factory: queue_types.ActionFactoryProtocol,
        records: ActionRecords,
        status_writes: ActionStatusWrites,
        flow_errors: FlowErrorRouting,
    ) -> None:
        self._flow_runtime_graph = flow_runtime_graph
        self.action_factory = action_factory
        self.records = records
        self.status_writes = status_writes
        self.flow_errors = flow_errors
        # Shared process-level error-handler dispatcher (Assignment 4); reused
        # by both contract violations and execution failures.
        self._result_processing_error_dispatcher: ResultProcessingErrorDispatcher | None = None

    def _get_error_dispatcher(self) -> ResultProcessingErrorDispatcher:
        """Lazy-build the shared error dispatcher.

        Used by execution-failure routing so it shares a structurally
        identical process-level error-handler submission path with the
        contract-violation route.
        """
        if self._result_processing_error_dispatcher is None:
            from ananta.core.actions.result_processing_glue import (
                build_error_dispatcher,
            )

            self._result_processing_error_dispatcher = build_error_dispatcher(
                state_service=self.records.state_service,
                action_factory=self.action_factory,
                flow_runtime_graph=self._flow_runtime_graph,
                flow_errors=self.flow_errors,
            )
        return self._result_processing_error_dispatcher

    def mark_action_failed(
        self,
        action_id: str,
        error_message: str,
        flow_token_id: str | None = None,
        canonical_schema: dict[str, object] | None = None,
        error_detail: Mapping[str, object] | None = None,
        expected_status: ActionStatus = ActionStatus.PROCESSING,
        *,
        owned_job_completion: bool = False,
        error_data: object = None,
    ) -> None:
        """Mark action as failed with error message and invoke error_processor if present.

        ``error_detail`` carries the caller's TYPED failure information — a
        plugin's ``ErrorDetail`` mapping (``{type, code, message, details,
        severity, timestamp}``) or an :class:`AnantaError`'s ``to_dict()``.
        Without it this method could only ever store a constant
        ``code="action_failed"``, because ``error_message`` is a string and the
        typing had already been destroyed at the call site. Every
        ``/process/call`` consumer platform-wide reads that code, so the
        constant made failure classes indistinguishable — against the
        fast-fail / no-silent-fallback rules.

        Omitting it is legitimate and keeps the historical constant: some
        failures genuinely have no typing to carry. The parameter ADDS typing
        where typing exists; it never invents it.

        ``error_data`` is what the failed handler returned beside its error. It
        is stored as the result's ``data``; see :func:`_storable_failure_data`.
        """
        if not owned_job_completion:
            self.status_writes.update_action_status_to_failed(action_id, error_message, expected_status)

        details = self.records.retrieve_failed_action_details(action_id)
        if not details:
            return

        (
            process_key,
            parameters_raw,
            notes,
            error_processor,
            session_id,
            flow_id,
            context_id,
            error_processor_kind,
        ) = details

        # Log action failure at INFO level for visibility
        logger.info(f"ACTION FAILED: {process_key} (id={action_id}) - {error_message}")
        failed_arguments = self.records.parse_failed_arguments(parameters_raw)

        # Store error result for console display. The typed detail wins when the
        # caller had one; the generic code remains the honest answer when it did
        # not. ``message`` is always the operator-facing string this method was
        # called with, so typing never costs readability.
        stored_error: dict[str, object] = {"message": error_message, "code": "action_failed"}
        if error_detail is not None:
            stored_error = {**dict(error_detail), "message": error_message}
            stored_error.setdefault("code", "action_failed")
        error_result: dict[str, object] = {
            "action_status": "failed",
            "error": stored_error,
            "data": storable_failure_data(error_data, action_id),
        }
        if not owned_job_completion:
            self.status_writes.store_action_result(action_id, error_result, process_key)

        # Process error_processor template if present
        self._process_error_processor_template(
            action_id,
            error_message,
            process_key,
            notes,
            error_processor,
            session_id,
            flow_id,
            context_id,
            canonical_schema=canonical_schema,
            failed_arguments=failed_arguments,
        )

        # Route to inference for recovery if no error_processor attached.
        # Funneled through the shared error dispatcher so execution
        # failures and contract violations submit structurally identical
        # process-level error-handler actions (handoff 2026-05-03
        # Section 11).  The dispatcher branches on
        # ``error_processor_kind`` to route bridge-delivery actions to
        # the bridge instead of inference (handoff 2026-05-10 Section 10).
        if not error_processor:
            completed = CompletedAction(
                action_id=action_id,
                process_key=process_key,
                parameters=failed_arguments or {},
                notes=notes,
                result_processor=None,
                error_processor=error_processor,
                result_processor_kind=None,
                error_processor_kind=(ErrorProcessorKind(error_processor_kind) if error_processor_kind else None),
                result_processor_target=None,
                session_id=session_id,
                flow_id=flow_id,
                context_id=context_id,
            )
            self._get_error_dispatcher().dispatch_execution_failure(
                error_message=error_message,
                process_key=process_key,
                failed_arguments=failed_arguments,
                notes=notes,
                session_id=session_id,
                flow_id=flow_id,
                context_id=context_id,
                canonical_schema=canonical_schema,
                completed=completed,
                flow_token_id=flow_token_id,
            )

        # FRG token failure handling
        if flow_token_id and not owned_job_completion:
            self._flow_runtime_graph.complete_token(flow_token_id, success=False, result_summary={"error": error_message})

    def _inject_ids_into_template(
        self,
        template: dict[str, object],
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
    ) -> None:
        """Inject session_id, flow_id, and context_id into template metadata."""
        if session_id and CONTEXT_KEY_SESSION_ID not in template:
            template[CONTEXT_KEY_SESSION_ID] = session_id

        if flow_id and CONTEXT_KEY_FLOW_ID not in template:
            template[CONTEXT_KEY_FLOW_ID] = flow_id

        if context_id and "context_id" not in template:
            template["context_id"] = context_id

    def _prepare_error_recovery_templates(
        self,
        template_data: dict[str, object],
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        notes: str | None,
    ) -> list[dict[str, object]]:
        """Prepare error recovery templates with IDs and notes injected."""
        templates: list[dict[str, object]] = []
        actions_list = template_data.get("actions")

        if isinstance(actions_list, list):
            for idx, action_template in enumerate(actions_list):
                if not isinstance(action_template, dict):
                    logger.error(f"ERROR-PROCESSOR: Skipping invalid action template at index {idx}")
                    continue
                template_copy = deepcopy(action_template)
                self._inject_ids_into_template(template_copy, session_id, flow_id, context_id)
                if notes and "notes" not in template_copy:
                    template_copy["notes"] = f"Error recovery: {notes[:200]}"[:NOTES_MAX_LENGTH]
                templates.append(template_copy)
        else:
            template_copy = deepcopy(template_data)
            self._inject_ids_into_template(template_copy, session_id, flow_id, context_id)
            if notes and "notes" not in template_copy:
                template_copy["notes"] = f"Error recovery: {notes[:200]}"[:NOTES_MAX_LENGTH]
            templates.append(template_copy)

        return templates

    def _process_error_processor_template(
        self,
        action_id: str,
        error_message: str,
        process_key: str,
        notes: str | None,
        error_processor: str | None,
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        canonical_schema: dict[str, object] | None = None,
        failed_arguments: dict[str, object] | None = None,
    ) -> None:
        """Process error_processor template if present.

        Raises:
            json.JSONDecodeError: If error_processor is not valid JSON
            RuntimeError: If template submission fails
        """
        if not error_processor:
            return

        # Parse error_processor as JSON template
        parsed = json.loads(error_processor)
        if not isinstance(parsed, dict):
            raise ValueError(f"error_processor must be a JSON object, got {type(parsed).__name__}")

        template_data: dict[str, object] = parsed
        self._inject_ids_into_template(template_data, session_id, flow_id, context_id)

        # Prepare error data for template substitution
        error_data: dict[str, object] = {
            TEMPLATE_VAR_ERROR: error_message,
            TEMPLATE_VAR_ERROR_MESSAGE: error_message,
            TEMPLATE_VAR_ERROR_DETAILS: error_message,
            TEMPLATE_VAR_ACTION_ID: action_id,
            TEMPLATE_VAR_PROCESS_KEY: process_key,
            TEMPLATE_VAR_ACTION_ARGUMENTS: failed_arguments or {},
            TEMPLATE_VAR_FAILED_ACTION: {
                CONTEXT_KEY_PROCESS_KEY: process_key,
                "arguments": failed_arguments or {},
            },
            TEMPLATE_VAR_FAILED_PROCESS_KEY: process_key,
            TEMPLATE_VAR_CANONICAL_SCHEMA: canonical_schema or {},
            TEMPLATE_VAR_SESSION_ID: session_id,
            TEMPLATE_VAR_FLOW_ID: flow_id,
        }
        if context_id:
            error_data["context_id"] = context_id
        if notes:
            error_data[TEMPLATE_VAR_NOTES] = notes

        # Prepare and submit error recovery templates
        templates = self._prepare_error_recovery_templates(template_data, session_id, flow_id, context_id, notes)
        self._submit_error_recovery_templates(action_id, process_key, flow_id, error_data, templates)

    def _submit_error_recovery_templates(
        self,
        action_id: str,
        process_key: str,
        flow_id: str | None,
        error_data: dict[str, object],
        templates: list[dict[str, object]],
    ) -> None:
        for action_template in templates:
            if action_template.get("process_key") == INFERENCE_PROCESS_ERROR_KEY and self.flow_errors.flow_inference_route(flow_id, process_key) == "action_or_job":
                continue
            if not self.action_factory.submit_result_with_template(error_data, action_template):
                raise RuntimeError(f"Failed to submit error recovery template for action {action_id}")
