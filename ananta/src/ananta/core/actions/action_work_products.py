"""Record work products after successful actions."""

import json
import logging
import re

from ananta.core.actions import action_queue_types as queue_types
from ananta.core.plans import parse as parse_plan
from ananta.core.plans.windowing import (
    ACTIVE_WBS_HEADER_RE,
    ACTIVE_WORK_PRODUCT_RUN_RE,
)
from ananta.core.plans.work_product_policies import (
    get_all_owned_output_slots,
    get_audio_midi_policy,
)
from ananta.core.plans.work_product_runtime import record_successful_action_products
from ananta.core.plans.work_product_store import WorkProductStoreAdapter
from ananta.core.plans.work_products import WorkProductRegister
from ananta.core.prompts.context import ACTIVE_PLAN_MARKER
from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)


WBS_STEP_REF_RE = re.compile(r"WBS Step (\d+)")


class ActionWorkProducts:
    def __init__(
        self,
        state_service: StateServiceProtocol,
        memory_service: queue_types.MemoryServiceProtocol | None,
    ) -> None:
        self.state_service = state_service
        self.memory_service = memory_service  # For recording tool uses to memory

    def record_work_products_after_success(
        self,
        process_key: str,
        action_parameters: dict[str, object] | None,
        attachments: list[dict[str, object]],
        session_id: str | None,
    ) -> None:
        """Record WBS work products after a producing action succeeds."""
        if action_parameters is None:
            return

        argument_slots = frozenset(action_parameters)
        policies = get_audio_midi_policy()
        if not get_all_owned_output_slots(policies) & argument_slots:
            return

        context = self._resolve_work_product_context(session_id or "")
        if context is None:
            return

        wbs_id, wbs_step_number, run_id = context
        store = WorkProductStoreAdapter(
            self.state_service,
            work_product_run_id=run_id,
        )
        register_data = store.load_register(wbs_id)
        register = WorkProductRegister.deserialize(register_data) if register_data else WorkProductRegister()
        recorded = record_successful_action_products(
            register=register,
            wbs_run_id=wbs_id,
            step_number=wbs_step_number,
            process_key=process_key,
            arguments=action_parameters,
            attachments=attachments,
            process_argument_slots=argument_slots,
        )
        if recorded:
            store.save_register(wbs_id, register.serialize())

    def _resolve_work_product_context(
        self,
        session_id: str,
    ) -> tuple[str, int, str | None] | None:
        """Resolve active WBS identity and plan step number from focused memory.

        Keyed by the completed action's session (JOS-02 — focus is
        session-scoped; a session-less action has no plan).

        Returns ``(wbs_id, plan_step_number, work_product_run_id)``.
        ``work_product_run_id`` is the shared register key for joseki
        fragments (``None`` when not set).
        """
        if self.memory_service is None or not session_id:
            return None

        plan_text = self.extract_focused_plan_text(
            self.memory_service.get_focused(session_id=session_id)["memories"],
        )
        if plan_text is None:
            return None

        wbs_match = ACTIVE_WBS_HEADER_RE.search(plan_text)
        if not wbs_match:
            return None

        current = parse_plan(plan_text).current_step
        if current is None:
            return None

        step_match = WBS_STEP_REF_RE.search(current.full_text())
        if not step_match:
            return None

        run_match = ACTIVE_WORK_PRODUCT_RUN_RE.search(plan_text)
        run_id = run_match.group(1) if run_match else None

        return wbs_match.group(1), current.number, run_id

    @staticmethod
    def extract_focused_plan_text(
        focused_memories: list[dict[str, object]],
    ) -> str | None:
        """Extract active plan text from focused memories."""
        for memory in focused_memories:
            content = memory.get("content")
            if isinstance(content, str) and ACTIVE_PLAN_MARKER in content:
                return content
        return None

    def _record_tool_use(
        self,
        action: queue_types.QueuedAction,
        result: dict[str, object],
        is_success: bool,
    ) -> None:
        """Record tool execution to memory for future reference.

        Called after action completion to build tool use history.
        This enables memory-centric tool selection: the system can query
        past tool uses to inform future tool selections.

        Args:
            action: The executed action
            result: The execution result
            is_success: Whether the action succeeded
        """
        if not self.memory_service:
            return

        try:
            # Import at runtime to avoid circular imports
            from ananta.services.memory_service.domain_classifier import classify_domain
            from ananta.services.memory_service.tool_use_types import (
                ToolResultStatus,
                create_tool_use_record,
            )

            # Determine result status
            if is_success:
                status = ToolResultStatus.SUCCESS
            else:
                status = ToolResultStatus.FAILURE

            # Parse arguments from JSON parameters
            try:
                arguments = json.loads(action.parameters) if action.parameters else {}
            except (json.JSONDecodeError, TypeError):
                arguments = {"raw": str(action.parameters)[:200]}

            # Get result data
            result_data = result.get("data", result.get("error", ""))

            # Classify domain from process_key
            domain = classify_domain(action.process_key)

            # Create record with proper truncation
            arguments_as_object: dict[str, object] = dict(arguments)
            record = create_tool_use_record(
                process_key=action.process_key,
                arguments=arguments_as_object,
                result_status=status,
                result_data=result_data,
                domain=domain,
                session_id=action.session_id,
                flow_id=action.flow_id,
            )

            # Store to memory
            self.memory_service.remember(
                content=record.to_memory_content(),
                tags=record.get_tags(),
                session_id=action.session_id,
            )

        except Exception as e:
            # Non-fatal: log and continue
            logger.error(f"Failed to record tool use for {action.process_key}: {e}")
