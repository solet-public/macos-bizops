"""Prepare and execute claimed actions."""

import logging
from typing import TYPE_CHECKING

from ananta.core.actions import _measured_action_lane as measured_lane
from ananta.core.actions import action_queue_types as queue_types
from ananta.core.actions.action_arguments import ActionArguments
from ananta.core.actions.action_attachments import ActionAttachments
from ananta.core.actions.action_completion import ActionCompletion
from ananta.core.actions.action_failure import ActionFailure, typed_error_detail
from ananta.core.actions.flow_error_routing import FlowErrorRouting
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.core.runtime.loop_executors import run_action
from ananta.core.runtime.loop_lag import CURRENT_PROCESS_KEY
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph, TokenState

if TYPE_CHECKING:
    from ananta.core.orchestration.execution_context import ExecutionContextManager

logger = logging.getLogger(__name__)


class ActionExecution:
    def __init__(
        self,
        action_processor: queue_types.ActionProcessorProtocol,
        execution_context_manager: "ExecutionContextManager | None",
        flow_runtime_graph: FlowRuntimeGraph,
        arguments: ActionArguments,
        attachments: ActionAttachments,
        completion: ActionCompletion,
        failure: ActionFailure,
        flow_errors: FlowErrorRouting,
    ) -> None:
        self.action_processor = action_processor
        self.execution_context_manager = execution_context_manager
        self._flow_runtime_graph = flow_runtime_graph
        self.arguments = arguments
        self.attachments = attachments
        self.completion = completion
        self.failure = failure
        self.flow_errors = flow_errors

    def _requires_main_thread(self, process_key: str) -> bool:
        """Only an explicitly identified main-thread operation may run inline.

        No shipped queued handler installs signals: those hooks belong to
        runtime startup. Names containing terminal/vscode/console do not give
        arbitrary handler work permission to block the runtime loop.
        """
        main_thread_process_keys: frozenset[str] = frozenset()
        return process_key in main_thread_process_keys

    async def process_action(self, action: queue_types.QueuedAction) -> None:
        """
        Process a single action using fire-and-forget pattern.

        Actions are marked as 'completed' immediately after successful dispatch.
        Long-running operations (like inference) should create new actions for their responses.

        Phase 1: ExecutionContext lifecycle management integrated.
        Phase 2: FRG token lifecycle management.
        """
        # Note: Actions are already marked as 'processing' in _poll_once before this method is called

        # REL-03 swap-window guard: drop a result/error-processing sibling of an
        # already-terminated flow WITHOUT executing it. During a blue-green
        # cutover a failed flow's already-queued process_error/process_results
        # siblings would each re-hit ``_resolve_io_process_key`` (empty
        # source_namespace), emit a full traceback, and re-terminate the dead
        # flow — the observed burst. The first terminate tombstones the flow;
        # every later sibling short-circuits here. Checked before
        # ``_prepare_action_for_execution`` so no FRG token / ExecutionContext
        # work happens for a doomed action.
        if self.flow_errors.is_terminated_flow_sibling(action):
            await measured_lane.run_blocking(self.flow_errors.drop_terminated_flow_sibling, action)
            return

        if not await measured_lane.run_blocking(self._prepare_action_for_execution, action):
            return

        # Whether THIS execution's own completion write has landed. Result
        # processing runs after that write and can raise (e.g. a bridge
        # delivery over the payload bound, ae-2ppdpjk823r7d); the failure write
        # below must then expect ``completed``, not ``processing``, or its
        # status guard matches nothing and the row keeps ``completed`` with an
        # error result -- the #9 split envelope (review R1, uev_da66ccd7).
        completion_written = False

        def _note_completion_written() -> None:
            nonlocal completion_written
            completion_written = True

        process_key_token = CURRENT_PROCESS_KEY.set(action.process_key)
        try:
            await measured_lane.run_blocking(self.attachments.resolve_io_context, action)

            # Execute the action via ActionProcessor (dispatch only, don't wait for completion)
            # SMART FIX: Use thread pool for blocking actions, main thread for console actions
            if self._requires_main_thread(action.process_key):
                result = self.action_processor.execute_action(action)
            else:
                result = await run_action(action.process_key, self.action_processor.execute_action, action)

            # Actions are marked as 'completed' immediately after successful dispatch
            # The actual work (like inference) happens asynchronously and creates new actions for responses
            is_success = bool(result.get("success", False))
            if is_success:
                await measured_lane.run_blocking(
                    self.completion.mark_action_completed,
                    action.id,
                    result,
                    action.flow_token_id,
                    on_status_written=_note_completion_written,
                )
            else:
                # Only mark as failed if there was an immediate error during dispatch
                error_value = result.get("error", "Unknown error")
                error_msg = str(error_value) if error_value is not None else "Unknown error"
                # ``error_value`` is frequently a full plugin ErrorDetail dict;
                # str() above keeps the readable message, and the typed copy
                # rides alongside it instead of being thrown away.
                await measured_lane.run_blocking(
                    self.failure.mark_action_failed,
                    action.id,
                    error_msg,
                    action.flow_token_id,
                    error_detail=typed_error_detail(error_value),
                    error_data=result.get("data"),
                )
                logger.error(f"Action {action.id} failed to dispatch: {error_msg}")

            # Tool use recording disabled - context already contains tool execution info
            # and storing parameters risks overfitting on past usage patterns.
            # See: conversation with user about tool_use memory value
            # self._record_tool_use(action, result, is_success)

        except Exception as e:
            # Immediate dispatch failure, or result processing raising after
            # this execution already marked the row completed.
            logger.error(f"Failed to dispatch action {action.id}: {e}", exc_info=True)
            await measured_lane.run_blocking(
                self.failure.mark_action_failed,
                action.id,
                str(e),
                action.flow_token_id,
                error_detail=typed_error_detail(e),
                expected_status=(ActionStatus.COMPLETED if completion_written else ActionStatus.PROCESSING),
            )
        finally:
            CURRENT_PROCESS_KEY.reset(process_key_token)

    def _prepare_action_for_execution(self, action: queue_types.QueuedAction) -> bool:
        """Returns True if the action is ready for execution, False if it was rejected."""
        # FRG: Update token state to DISPATCHED before execution
        if action.flow_token_id:
            self._flow_runtime_graph.update_token_state(action.flow_token_id, TokenState.DISPATCHED)

        # PHASE 1: Create ExecutionContext for flow if it doesn't exist
        if self.execution_context_manager and action.flow_id:
            if not self.execution_context_manager.has_context(action.flow_id):
                self.execution_context_manager.create_context(action.flow_id)

        # Pre-execution validation: check arguments against canonical invocation_schema
        is_valid, validation_error, canonical_schema = self.arguments.validate_action_arguments(action)
        if not is_valid:
            logger.info(f"VALIDATION FAILED: {action.process_key} (id={action.id}) - routing to error processor")
            self.failure.mark_action_failed(
                action.id,
                validation_error or "Argument validation failed",
                action.flow_token_id,
                canonical_schema=canonical_schema,
            )
            return False

        return True
