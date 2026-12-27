"""Record successful actions and dispatch result processing."""

import logging
from collections.abc import Callable

from ananta.core.actions import action_queue_types as queue_types
from ananta.core.actions.action_attachments import ActionAttachments
from ananta.core.actions.action_failure import ActionFailure, typed_error_detail
from ananta.core.actions.action_records import ActionRecords
from ananta.core.actions.action_status_writes import ActionStatusWrites
from ananta.core.actions.action_work_products import ActionWorkProducts
from ananta.core.actions.flow_error_routing import FlowErrorRouting
from ananta.core.actions.result_templates import ResultTemplates
from ananta.core.actions.returned_actions import ReturnedActions
from ananta.core.result_processing.coordinator import (
    CompletedAction,
    DispatchOutcome,
    SuccessfulResultCoordinator,
)
from ananta.core.result_processing.enums import (
    ErrorProcessorKind,
    ResultProcessorKind,
)
from ananta.core.state.execution_token_context import result_processor_context
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph, TokenState
from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)


class ActionCompletion:
    def __init__(
        self,
        state_service: StateServiceProtocol,
        flow_runtime_graph: FlowRuntimeGraph,
        memory_service: queue_types.MemoryServiceProtocol | None,
        attachments: ActionAttachments,
        records: ActionRecords,
        status_writes: ActionStatusWrites,
        failure: ActionFailure,
        flow_errors: FlowErrorRouting,
        returned_actions: ReturnedActions,
        work_products: ActionWorkProducts,
        result_templates: ResultTemplates,
    ) -> None:
        self.state_service = state_service
        self._flow_runtime_graph = flow_runtime_graph
        self.memory_service = memory_service
        self.attachments = attachments
        self.records = records
        self.status_writes = status_writes
        self.failure = failure
        self.flow_errors = flow_errors
        self.returned_actions = returned_actions
        self.work_products = work_products
        self.result_templates = result_templates
        # Deterministic-continuation plan advancement: resolves the
        # plan-lifecycle service LAZILY (this poller is built before plugin
        # bindings exist; the orchestrator wires the resolver in
        # _delegate_action_attributes alongside the color getter). The
        # deterministic path FAILS LOUD when unresolvable — a chain without
        # marker advancement is guaranteed to violate the step contract on
        # its second hop (proven live, Track-A first production run).
        self.plan_lifecycle_resolver: Callable[[], object | None] | None = None

        # Result-processing coordinator: lazy-built on first dispatch so the
        # AQP can still be constructed when ``memory_service`` is wired up
        # after init (e.g. during plugin lifecycle setup).
        self._result_processing_coordinator: SuccessfulResultCoordinator | None = None

    def complete_registered_job(
        self,
        action_id: str,
        status: str,
        result: dict[str, object] | None,
        error: dict[str, object] | None,
    ) -> None:
        """Route a committed owner outcome through the original action exactly once."""
        lookup = self.state_service.query_state("core", {"table": "action_events", "filters": {"id": action_id}, "limit": 1})
        record = self.records.first_record(lookup)
        if record is None:
            raise RuntimeError(f"Owned completion cannot read its original action {action_id}")
        token_id = self.records.opt_str(record, "flow_token_id")
        if status == "completed":
            self.mark_action_completed(
                action_id,
                {"success": True, "action_status": "completed", **(result or {})},
                token_id,
                owned_job_completion=True,
            )
        else:
            detail = error or (result or {}).get("error") or {"message": "Owned operation failed"}
            message = detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail)
            self.failure.mark_action_failed(
                action_id,
                str(message),
                token_id,
                error_detail=typed_error_detail(detail),
                owned_job_completion=True,
            )

    def mark_action_completed(
        self,
        action_id: str,
        result: dict[str, object],
        flow_token_id: str | None = None,
        on_status_written: Callable[[], None] | None = None,
        *,
        owned_job_completion: bool = False,
    ) -> None:
        """
        Mark action as successfully completed with pure database-first result storage and template processing.

        ``on_status_written`` is called right after the completed status write,
        before result processing, so ``_process_action`` knows its own write
        landed if a later step raises (review R1).

        ARCHITECTURAL SIMPLIFICATION: This method handles all result processing directly without events.
        REFACTORED: Extracted helper methods to reduce complexity from E(31) to manageable level.
        Phase 2: FRG token completion integrated.
        """

        # Step 1: Update action status to completed
        if not owned_job_completion:
            self.status_writes.update_action_status_to_completed(action_id, on_status_written)

        # An admitted receipt needs only routing headers. Decoding the original
        # caller-sized body here would put worker preparation back on the
        # serial dispatch path. Terminal completion retains its full decode.
        receipt_token_id = self.records.owned_job_receipt_token(flow_token_id, owned_job_completion=owned_job_completion)

        # Step 2: Get action details for result processing
        action_details = self.records.retrieve_action_details(action_id, parse_parameters=False) if receipt_token_id else self.records.retrieve_action_details(action_id)
        if not action_details:
            return

        (
            process_key,
            notes,
            result_processor,
            result_processor_target,
            session_id,
            flow_id,
            context_id,
            action_parameters,
            result_processor_kind,
            error_processor,
            error_processor_kind,
        ) = action_details

        # Log action completion at INFO level for visibility
        logger.debug(f"ACTION COMPLETED: {process_key} (id={action_id})")

        # Step 3: Store the result data in core__action_results table
        if not owned_job_completion:
            self.status_writes.store_action_result(action_id, result, process_key)
            if receipt_token_id:
                self.returned_actions.submit_returned_actions(result, notes, session_id, flow_id, context_id)
                self._flow_runtime_graph.update_token_state(receipt_token_id, TokenState.WAITING_JOB)
                return

        # Step 3.5: Extract attachments if blob_fields configured
        # This populates _pending_attachments and injects available_attachments
        attachments = self.attachments.extract_and_store_attachments(process_key, result, flow_id)

        # Step 3.6: Record WBS work products only after successful execution
        self.work_products.record_work_products_after_success(
            process_key,
            action_parameters,
            attachments,
            session_id,
        )

        # Step 4: Submit actions returned by the plugin (Pattern 6a support)
        # If any returned action fails validation, it is routed to process_error.
        # In that case, skip Step 5 — the error flow handles the response.
        actions_submitted = self.returned_actions.submit_returned_actions(result, notes, session_id, flow_id, context_id)

        dispatch_outcome = self._maybe_dispatch_result_processing(
            action_id=action_id,
            process_key=process_key,
            result=result,
            notes=notes,
            result_processor=result_processor,
            result_processor_target=result_processor_target,
            error_processor=error_processor,
            result_processor_kind=result_processor_kind,
            error_processor_kind=error_processor_kind,
            session_id=session_id,
            flow_id=flow_id,
            context_id=context_id,
            action_parameters=action_parameters,
            flow_token_id=flow_token_id,
            actions_submitted=actions_submitted,
        )
        # Step 6: FRG token completion
        # Generic gate: if the result carries blocks_continuation=True,
        # mark the token as failed to prevent automatic plan advancement.
        # Contract violations also block — the result row stays
        # completed, but the parent flow must not auto-advance until
        # the process-level error handler resolves the violation.
        blocked = bool(result.get("blocks_continuation", False)) or dispatch_outcome is DispatchOutcome.CONTRACT_VIOLATION_DISPATCHED
        if blocked:
            logger.info(f"BLOCKED: {process_key} (id={action_id}) — result blocks_continuation={result.get('blocks_continuation', False)}, dispatch_outcome={dispatch_outcome}")

        if owned_job_completion and not blocked:
            # AsyncJobManager resolves successful owners after this route.
            return
        self.status_writes.complete_action_token(flow_token_id, blocked, result, owned_job_completion=owned_job_completion)

    def _maybe_dispatch_result_processing(
        self,
        *,
        action_id: str,
        process_key: str,
        result: dict[str, object],
        notes: str | None,
        result_processor: str | None,
        result_processor_target: str | None,
        error_processor: str | None,
        result_processor_kind: str | None,
        error_processor_kind: str | None,
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        action_parameters: dict[str, object] | None,
        flow_token_id: str | None,
        actions_submitted: bool,
    ) -> DispatchOutcome | None:
        """Decide whether the completed action needs result-processing dispatch.

        Skips dispatch when:
        * the plugin returned ``actions`` but submission failed (the
          process_error flow is handling routing already); or
        * the action is EDGE_SINK — terminal, carries no routing fields.

        Otherwise delegates to :meth:`_dispatch_result_processing`.
        """
        if actions_submitted is False and result.get("actions"):
            logger.info(f"Skipping result_processor for {process_key}: returned action submission failed, routed to process_error")
            return None
        # EDGE_SINK actions (e.g. ``deliver_result``, ``deliver_error``,
        # plugin ``start_interface``) carry no result-side routing — they
        # are terminal on success.  The coordinator's common-success
        # validator demands a kind, so route terminal actions around the
        # success dispatch entirely.  ``error_processor`` may still be
        # attached for failure handling; that path runs from
        # ``_mark_action_failed`` and is not gated here.
        if result_processor_kind is None and result_processor is None:
            logger.debug(f"EDGE_SINK_SKIP: {process_key} (id={action_id}) — terminal action, no dispatch")
            return None
        if result_processor_kind == ResultProcessorKind.INFERENCE and self.flow_errors.flow_inference_route(flow_id, process_key) == "action_or_job":
            return None
        logger.debug(f"FRG_CONTEXT_SET: Setting parent context to flow_token_id={flow_token_id}")
        with result_processor_context(flow_token_id):
            return self._dispatch_result_processing(
                action_id=action_id,
                process_key=process_key,
                result=result,
                notes=notes,
                result_processor=result_processor,
                result_processor_target=result_processor_target,
                error_processor=error_processor,
                result_processor_kind=result_processor_kind,
                error_processor_kind=error_processor_kind,
                session_id=session_id,
                flow_id=flow_id,
                context_id=context_id,
                action_parameters=action_parameters,
                flow_token_id=flow_token_id,
            )

    def _dispatch_result_processing(
        self,
        *,
        action_id: str,
        process_key: str,
        result: dict[str, object],
        notes: str | None,
        result_processor: str | None,
        result_processor_target: str | None,
        error_processor: str | None,
        result_processor_kind: str | None,
        error_processor_kind: str | None,
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        action_parameters: dict[str, object] | None,
        flow_token_id: str | None,
    ) -> DispatchOutcome:
        """Dispatch a successful tool result through the coordinator.

        Owns:

        * coordinator lazy-construction (memory_service may be wired
          after :meth:`__init__`);
        * :class:`CompletedAction` snapshot assembly;
        * single delegation call to
          :meth:`SuccessfulResultCoordinator.handle_successful_result`.

        The coordinator decides whether the success path needs inference
        (existing ``process_results`` template), deterministic
        continuation, or bridge delivery.  Returns the
        :class:`DispatchOutcome` so the caller can gate parent-token
        completion (contract violations block continuation).
        """
        coordinator = self._get_result_processing_coordinator()
        completed = CompletedAction(
            action_id=action_id,
            process_key=process_key,
            parameters=action_parameters or {},
            notes=notes,
            result_processor=result_processor,
            error_processor=error_processor,
            result_processor_kind=(ResultProcessorKind(result_processor_kind) if result_processor_kind else None),
            error_processor_kind=(ErrorProcessorKind(error_processor_kind) if error_processor_kind else None),
            result_processor_target=result_processor_target,
            session_id=session_id,
            flow_id=flow_id,
            context_id=context_id,
        )
        return coordinator.handle_successful_result(
            completed=completed,
            result=result,
            # Pattern 6a actions have already been submitted by Step 4;
            # the coordinator's common-success validator must see an
            # empty list so the deterministic invariant is preserved
            # without breaking the inference path.
            plugin_returned_actions=(),
            flow_token_id=flow_token_id,
        )

    def _get_result_processing_coordinator(self) -> SuccessfulResultCoordinator:
        """Lazy-build the result-processing coordinator on first dispatch."""
        if self._result_processing_coordinator is None:
            from ananta.core.actions.result_processing_glue import (
                build_result_processing_coordinator,
            )

            self._result_processing_coordinator = build_result_processing_coordinator(
                state_service=self.state_service,
                action_factory=self.result_templates.action_factory,
                flow_runtime_graph=self._flow_runtime_graph,
                memory_service=self.memory_service,
                result_templates=self.result_templates,
                flow_errors=self.flow_errors,
                plan_lifecycle_resolver=lambda: None if self.plan_lifecycle_resolver is None else self.plan_lifecycle_resolver(),
            )
        return self._result_processing_coordinator
