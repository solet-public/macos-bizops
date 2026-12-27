"""Route failed actions and track terminated flows."""

import json
import logging
from collections import OrderedDict
from copy import deepcopy
from typing import Final, Literal

from ananta.constants import (
    CONTEXT_KEY_FLOW_ID,
    CONTEXT_KEY_PROCESS_KEY,
    CONTEXT_KEY_SESSION_ID,
    TEMPLATE_VAR_ACTION_ARGUMENTS,
    TEMPLATE_VAR_CANONICAL_SCHEMA,
    TEMPLATE_VAR_ERROR,
    TEMPLATE_VAR_FAILED_ACTION,
    TEMPLATE_VAR_FAILED_PROCESS_KEY,
    TEMPLATE_VAR_FLOW_ID,
    TEMPLATE_VAR_NOTES,
    TEMPLATE_VAR_SESSION_ID,
)
from ananta.core.actions import action_queue_types as queue_types
from ananta.core.actions.action_records import (
    COMPLETED_READ_STATUSES,
    INFERENCE_PROCESS_ERROR_KEY,
    ActionRecords,
)
from ananta.core.actions.action_status_writes import ActionStatusWrites
from ananta.core.prompts.stages.context import SKIP_SEMANTIC_RECALL_KEY
from ananta.core.state.job_completion_reach import BRIDGE_PROCESS_CALL_TRIGGER
from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)


# REL-03 swap-window guard. The two VERTEX result/error-PROCESSING process
# keys — the ONLY action class that produced the mid-cutover
# ``Empty source_namespace`` traceback burst (each of a flow's already-queued
# process_error/process_results siblings re-hits ``_resolve_io_process_key``
# and re-terminates an already-failed flow). Scoping the terminated-flow drop
# to exactly these keys lets terminal EDGE_SINK deliveries, bridge
# deliver_error escape-valve actions, and cleanup pass through untouched.

_INFERENCE_PROCESS_RESULTS_KEY: Final[str] = "service_interface::inference_service::process_results"

_COMPLETE_SWAP_PROCESS_KEY: Final[str] = "service_interface::local_self_deployment_service::complete_swap"

_RESULT_ERROR_PROCESSING_KEYS: Final[frozenset[str]] = frozenset({INFERENCE_PROCESS_ERROR_KEY, _INFERENCE_PROCESS_RESULTS_KEY})

# Bounded FIFO tombstone of terminated flow_ids. flow_ids are never reused, so
# a stale entry can only ever match a genuinely-terminated flow — the cap
# bounds memory without a TTL. Mirrors the deferred-vertex LRU cap style.
_TERMINATED_FLOW_TOMBSTONE_CAP: Final[int] = 2048


class FlowErrorRouting:
    def __init__(
        self,
        state_service: StateServiceProtocol,
        action_factory: queue_types.ActionFactoryProtocol,
        inference_model_name: str | None,
        records: ActionRecords,
        status_writes: ActionStatusWrites,
    ) -> None:
        self.state_service = state_service
        self.action_factory = action_factory
        self.records = records
        self.status_writes = status_writes
        self.inference_model_name = inference_model_name  # For error routing model config
        self._max_flow_errors: int = 3  # Safety net for unrecoverable errors only
        self._max_recoverable_retries: int = 3  # Per-process consecutive retry bound
        self._recoverable_error_counts: dict[str, int] = {}  # flow_id:process_key → count
        # REL-03: bounded FIFO tombstone of terminated flow_ids. Populated at
        # the single ``_terminate_flow`` choke point; read only on the
        # result/error-processing dispatch path to drop doomed siblings of an
        # already-terminated flow before they re-hit ``_resolve_io_process_key``
        # (the blue-green swap-window burst). In-memory only — NO DB read on
        # the universal dequeue path.
        self._terminated_flow_ids: OrderedDict[str, None] = OrderedDict()

    def _should_skip_error_routing(
        self,
        process_key: str | None,
        error_message: str = "",
    ) -> bool:
        """Check if error routing should be skipped for this process.

        Inference service errors are generally terminal (model unavailable,
        truncation) and cannot be recovered by retrying through
        ``process_error``.  The exception is **step contract violations**,
        which indicate the model emitted valid JSON but picked the wrong
        process — a recoverable mistake that ``process_error`` can correct
        by re-prompting with the violation details.
        """
        if process_key and "inference_service" in process_key:
            recoverable_patterns = (
                "Step contract violation",
                "Planning-extension rewrite rejected",
                "LLM response parsing failed",
            )
            if any(p in error_message for p in recoverable_patterns):
                return False  # Recoverable — let error routing retry
            return True

        startup_keywords = ["start_console", "start_jsonrpc", "start_interface"]
        if process_key and any(x in process_key for x in startup_keywords):
            return True

        return False

    def _is_recoverable_error(
        self,
        process_key: str | None,
        error_message: str = "",
    ) -> bool:
        """Check if an error is recoverable via process_error retry.

        Any error that reaches error processing inference is recoverable
        by definition — ``_should_skip_error_routing`` already filtered
        out terminal errors (inference service failures, startup errors).
        Recoverable errors bypass the error budget so the model can
        self-correct with the failure visible in its conversation context.

        The error budget only catches infrastructure failures that slip
        through without matching any known recoverable pattern.
        """
        # Argument validation failures — the error message includes the
        # canonical schema so the model can retry with corrected arguments.
        if "Argument validation failed" in error_message:
            return True

        # Step contract violations — model picked wrong process, can retry.
        if "Step contract violation" in error_message:
            return True

        # Planning-extension rejections — model can adjust plan text.
        if "Planning-extension rewrite rejected" in error_message:
            return True

        # Plugin execution failures — runtime errors from audio processing,
        # synthesis, etc. that the model can recover from by adjusting
        # arguments or choosing a different approach.
        if process_key and "plugin::" in process_key:
            return True

        # Service interface errors (except inference_service, which is
        # handled as terminal by _should_skip_error_routing).
        if process_key and "service_interface::" in process_key:
            return True

        return False

    def _prepare_error_template(
        self,
        template: dict[str, object],
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        process_key: str,
    ) -> dict[str, object]:
        """Prepare error template with session context and model config.

        Template function resolution (<<<:...>>> patterns) is handled by ActionFactory
        via NewTemplateEngine, ensuring a single template resolution path.

        IMPORTANT: We use 'failed_process_key' instead of 'process_key' to avoid
        triggering ResultTemplateFilling.merge_template_with_base which would incorrectly merge the
        failed action's template with the error handler template.

        FAIL-FAST: Requires inference_model_name to be set - no fallback to 'default'.
        """
        template_copy = deepcopy(template)

        # Skip semantic recall — error recovery needs the error + plan,
        # not memories recalled against the original user query.
        template_copy[SKIP_SEMANTIC_RECALL_KEY] = True

        # Inject session context for propagation
        if session_id:
            template_copy[CONTEXT_KEY_SESSION_ID] = session_id
        if flow_id:
            template_copy[CONTEXT_KEY_FLOW_ID] = flow_id
        if context_id:
            template_copy["context_id"] = context_id

        # Inject failed_process_key for context (NOT process_key to avoid template merge)
        template_copy["failed_process_key"] = process_key

        # Inject model config - required for inference (FAIL-FAST: no defaults)
        if not self.inference_model_name:
            raise ValueError("ActionQueuePoller requires inference_model_name for error routing. Cannot route errors without explicit model configuration.")

        arguments = template_copy.get("arguments", {})
        if isinstance(arguments, dict):
            params = arguments.get("params")
            if not isinstance(params, dict):
                raise ValueError("process_error template must declare an object arguments.params")
            # Only specify model name - inference plugin provides temperature/max_tokens from config
            params["model"] = {
                "name": self.inference_model_name,
            }
            template_copy["arguments"] = arguments

        return template_copy

    def route_failed_edge_to_inference(
        self,
        error_message: str,
        process_key: str,
        failed_arguments: dict[str, object] | None,
        notes: str | None,
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        canonical_schema: dict[str, object] | None = None,
    ) -> bool:
        """Route failed edge/tool action to process_error inference for recovery.

        Raises:
            ValueError: If flow_id is missing
            RuntimeError: If template fetch or submission fails
        """

        # Fail fast: flow_id is required for template resolution
        if not flow_id:
            raise ValueError("ERROR-ROUTING: flow_id is required for template context")

        # Terminal errors: skip error routing entirely
        if self._should_skip_error_routing(process_key, error_message):
            logger.error(
                "ERROR-ROUTING: Skipping error routing for %s — terminating flow. Error: %s",
                process_key,
                error_message,
            )
            self._terminate_flow(flow_id)
            return False

        route = self.flow_inference_route(flow_id, process_key)
        if route == "action_or_job":
            return False
        if route == "unbound":
            logger.warning(
                "ERROR-ROUTING: Flow %s has no IO origin — terminating flow without process_error (programmatic submission failed: %s). Error: %s",
                flow_id,
                process_key,
                error_message,
            )
            self._terminate_flow(flow_id)
            return False

        # Recoverable errors bypass the flow-level circuit breaker but
        # are bounded per-process to prevent infinite retry loops.
        is_recoverable = self._is_recoverable_error(process_key, error_message)
        if is_recoverable:
            retry_key = f"{flow_id}:{process_key}"
            count = self._recoverable_error_counts.get(retry_key, 0) + 1
            self._recoverable_error_counts[retry_key] = count
            if count > self._max_recoverable_retries:
                logger.error(
                    "ERROR-ROUTING: Process %s exceeded max recoverable retries (%d/%d) in flow %s — terminating flow. Latest: %s",
                    process_key,
                    count,
                    self._max_recoverable_retries,
                    flow_id,
                    error_message,
                )
                self._terminate_flow(flow_id)
                return False
        else:
            error_count = self.records.get_flow_error_count(flow_id)
            if error_count >= self._max_flow_errors:
                logger.error(
                    "ERROR-ROUTING: Flow %s exceeded max errors (%d/%d) — terminating flow. Latest: %s",
                    flow_id,
                    error_count,
                    self._max_flow_errors,
                    error_message,
                )
                self._terminate_flow(flow_id)
                return False

        template = self.records.fetch_process_error_template()
        if not template:
            raise RuntimeError("ERROR-ROUTING: Failed to fetch process_error template")

        # process_key validated above
        error_data = self._build_error_routing_data(
            error_message,
            process_key,
            failed_arguments,
            canonical_schema,
            session_id,
            flow_id,
            context_id,
            notes,
        )

        prepared_template = self._prepare_error_template(template, session_id, flow_id, context_id, process_key)

        # Submit through ActionFactory - template functions resolved via NewTemplateEngine
        submitted_id = self.action_factory.submit_result_with_template(error_data, prepared_template)
        if submitted_id:
            return True

        raise RuntimeError("ERROR-ROUTING: Failed to submit process_error action")

    def _build_error_routing_data(
        self,
        error_message: str,
        process_key: str,
        failed_arguments: dict[str, object] | None,
        canonical_schema: dict[str, object] | None,
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        notes: str | None,
    ) -> dict[str, object]:
        error_data: dict[str, object] = {
            TEMPLATE_VAR_ERROR: error_message,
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
        return error_data

    def _terminate_flow(self, flow_id: str) -> None:
        """Mark a flow as failed in the database.

        Called when the error circuit breaker fires or error routing is
        skipped.  The flow status is the canonical record — REST clients
        can poll it to learn that the flow ended in an error.

        Also tombstones the flow (REL-03) so any of its already-queued
        result/error-processing siblings are dropped before execution rather
        than each re-hitting ``_resolve_io_process_key`` and re-terminating the
        dead flow (the blue-green swap-window burst). This is the single
        terminate choke point for all four error-routing branches, so the
        tombstone covers every path that fails a flow here.
        """
        _ = self.state_service.update_state(
            namespace="core",
            query={"table": "flows", "filters": {"id": flow_id}},
            updates={"status": "failed"},
        )
        self._remember_terminated_flow(flow_id)

    def _remember_terminated_flow(self, flow_id: str) -> None:
        """Record ``flow_id`` in the bounded-FIFO terminated-flow tombstone."""
        self._terminated_flow_ids.pop(flow_id, None)
        self._terminated_flow_ids[flow_id] = None
        while len(self._terminated_flow_ids) > _TERMINATED_FLOW_TOMBSTONE_CAP:
            self._terminated_flow_ids.popitem(last=False)

    def is_terminated_flow_sibling(self, action: queue_types.QueuedAction) -> bool:
        """True when ``action`` is a result/error-processing action
        (``process_error`` / ``process_results``) whose flow has already been
        terminated.

        Scoped to exactly the two VERTEX inference keys in
        ``_RESULT_ERROR_PROCESSING_KEYS`` so terminal EDGE_SINK deliveries,
        bridge deliver_error escape-valve actions, and cleanup for a failed
        flow all pass through untouched. Pure in-memory membership — the
        process_key frozenset test short-circuits for the vast majority of
        actions, and only these two keys pay the tombstone lookup, so the
        universal dequeue path takes on no DB read.
        """
        return action.process_key in _RESULT_ERROR_PROCESSING_KEYS and action.flow_id is not None and action.flow_id in self._terminated_flow_ids

    def drop_terminated_flow_sibling(self, action: queue_types.QueuedAction) -> None:
        """Mark a doomed result/error-processing sibling failed WITHOUT
        executing it or routing it back through error handling.

        Executing it would re-hit the same empty-source_namespace resolution,
        emit another full traceback, and re-terminate the already-failed flow
        (the swap-window burst this guard exists to collapse). ``FAILED`` is
        terminal, so the row is never re-polled. The FRG token is deliberately
        left alone: the flow already carries the canonical ``status=failed``
        record, continuation for a dead flow is moot, and skipping the token
        write avoids a missing-row raise inside the serial poll loop.
        """
        reason = f"SWAP-GUARD: flow {action.flow_id} already terminated — dropping queued {action.process_key} sibling (id={action.id}) without execution (REL-03 swap-window burst guard)"
        logger.info(reason)
        self.status_writes.update_action_status_to_failed(action.id, reason)

    def _extract_trigger_data_from_flow_row(
        self,
        row: dict[str, object],
    ) -> dict[str, object] | None:
        """Return the flow's parsed trigger data, when available."""
        raw = row.get("trigger_data")
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                return None
            return parsed if isinstance(parsed, dict) else None
        return None

    def flow_inference_route(self, flow_id: str | None, process_key: str) -> Literal["action_or_job", "recipient", "unbound"]:
        """Recognize direct outcomes while retaining the generic error fallback for unbound flows."""
        if not flow_id:
            return "unbound"
        result = self.state_service.read_state(
            namespace="core",
            query={"table": "flows", "filters": {"id": flow_id}},
        )
        if result.get("action_status") not in COMPLETED_READ_STATUSES:
            logger.warning("Could not read inference route for flow %s: %r", flow_id, result.get("error"))
            return "unbound"
        data = result.get("data")
        if not isinstance(data, dict):
            return "unbound"
        if process_key == _COMPLETE_SWAP_PROCESS_KEY and data.get("records") == []:
            # The durable handoff uses a correlation ID without a flow row.
            # This includes actions the prior colour queued before cutover.
            return "action_or_job"
        row = self.records.first_record(result)
        if row is None:
            return "unbound"
        return self._classify_flow_inference_route(row)

    def _classify_flow_inference_route(self, row: dict[str, object]) -> Literal["action_or_job", "recipient", "unbound"]:
        """An explicit vertex is a recipient even for MCP-originated flows."""
        trigger_data = self._extract_trigger_data_from_flow_row(row)
        if trigger_data is None:
            return "unbound"
        vertex_fields = ("inference_vertex_session_id", "inference_vertex_role")
        if any(self.records.opt_str(trigger_data, key) for key in vertex_fields):
            return "recipient"
        trigger_type = row.get("trigger_type")
        if trigger_type == BRIDGE_PROCESS_CALL_TRIGGER:
            # The bridge namespace identifies transport, not a chat channel.
            return "action_or_job"
        if self.records.opt_str(trigger_data, "source_namespace"):
            return "recipient"
        if trigger_type == "system_startup" and trigger_data.get("starting_prompt") == "":
            return "action_or_job"
        return "unbound"
