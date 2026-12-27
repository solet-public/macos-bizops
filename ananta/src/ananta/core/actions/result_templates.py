"""Prepare and submit action result templates."""

import json
import logging
from copy import deepcopy

from ananta.constants import (
    CONTEXT_KEY_FLOW_ID,
    CONTEXT_KEY_SESSION_ID,
    NOTES_MAX_LENGTH,
    TEMPLATE_VAR_ACTION_ARGUMENTS,
    TEMPLATE_VAR_ACTION_ID,
    TEMPLATE_VAR_AVAILABLE_ATTACHMENTS,
    TEMPLATE_VAR_FLOW_ID,
    TEMPLATE_VAR_NOTES,
    TEMPLATE_VAR_PROCESS_KEY,
    TEMPLATE_VAR_RESULT,
    TEMPLATE_VAR_SESSION_ID,
)
from ananta.core.actions import action_queue_types as queue_types
from ananta.core.prompts.stages.context import SKIP_SEMANTIC_RECALL_KEY

logger = logging.getLogger(__name__)


class ResultTemplates:
    def __init__(
        self,
        action_factory: queue_types.ActionFactoryProtocol,
    ) -> None:
        self.action_factory = action_factory

    def _handles_own_completion(self, process_key: str) -> bool:
        """
        Determine if an action handles its own result_processor completion.

        These plugins return ActionStatus.COMPLETED immediately but spawn background
        threads that call ActionFactory.submit_result_with_template() when work completes.
        Skipping result_processor here prevents double-processing race conditions.
        """
        self_completing_patterns = ["claude_code_plugin", "inference_request"]

        process_key_lower = process_key.lower()
        return any(pattern in process_key_lower for pattern in self_completing_patterns)

    def _is_sql_query_result(self, result_data: object) -> bool:
        """Check if result data contains SQL query results."""
        return isinstance(result_data, dict) and "data" in result_data and "records" in result_data["data"]

    def _extract_sql_records(self, result: dict[str, object]) -> dict[str, object] | list[object]:
        """Extract SQL query records from nested result structure."""
        data = result.get("data")
        if not isinstance(data, dict):
            return result

        if not self._is_sql_query_result(data):
            return result

        # SQL query result structure: result["data"]["data"]["records"]
        nested_data = data.get("data")
        if not isinstance(nested_data, dict):
            return result

        records = nested_data.get("records")
        if not isinstance(records, list):
            return result

        return self._format_sql_records(records)

    def _format_sql_records(self, records: list[object]) -> list[object]:
        """Format SQL records for user-friendly display."""
        # Convert list of tuples to readable format for process_keys
        if records and len(records) > 0 and isinstance(records[0], list):
            # Extract first column (typically process_key)
            formatted_records: list[object] = []
            for record in records:
                if isinstance(record, list) and len(record) > 0:
                    formatted_records.append(record[0])
            return formatted_records
        return records

    def _extract_success_based_data(self, result: dict[str, object]) -> dict[str, object]:
        """Extract data based on success indicator."""
        if "success" in result and result.get("success"):
            # Use the data field if available, otherwise use success indicator
            data = result.get("data", result)
            if isinstance(data, dict):
                return data
            return result
        return result

    def _extract_result_data_for_template(self, result: dict[str, object]) -> dict[str, object] | list[object]:
        """Extract useful data from result for template processing."""
        if "data" not in result:
            return result

        # Try SQL result extraction first
        sql_data = self._extract_sql_records(result)
        if sql_data is not result:
            return sql_data

        # Fall back to success-based extraction
        return self._extract_success_based_data(result)

    def _should_skip_result_processor(self, process_key: str | None) -> bool:
        """Check if action should skip result processor.

        Skips for:
        - self-completing processes that submit their own completion actions
        Owned jobs defer at completion by their actual token link, independently
        of the registration metadata.
        """
        if not process_key:
            return False

        if self._handles_own_completion(process_key):
            return True
        return False

    def _validate_result_processor_requirements(self, result_processor: str | None) -> bool:
        """Validate that result processor and required dependencies are available."""
        if not (result_processor and self.action_factory):
            return False
        return True

    @staticmethod
    def apply_result_processor_target_override(
        result_processor: str | None,
        result_processor_target: str | None,
    ) -> str | None:
        """Replace the process_key in a result_processor template with the override target.

        When an action carries ``result_processor_target``, the default
        target VERTEX in the template is replaced so results route to
        the override instead (e.g., ``process_planning_results`` instead
        of the default ``process_results``).

        Returns the modified JSON string, or the original if no override.
        """
        if not result_processor_target or not result_processor:
            return result_processor

        parsed = json.loads(result_processor)
        if isinstance(parsed, dict):
            parsed["process_key"] = result_processor_target
            return json.dumps(parsed)
        return result_processor

    def _inject_context_field_into_template(self, template_data: dict[str, object], field_name: str, field_value: str | None) -> None:
        """Inject action context into template metadata, never process arguments."""
        if not field_value or field_name in template_data:
            return

        template_data[field_name] = field_value

    def _inject_skip_semantic_recall_into_template(self, template_data: dict[str, object]) -> None:
        """Inject skip_semantic_recall=True into template metadata.

        Result processor actions should skip semantic recall because:
        1. They present action results, not respond to new user queries
        2. Semantic recall uses the original user input, which can pull stale memories
        3. Memory pollution causes the LLM to respond with unrelated context

        See: knowledge_base/2026-02-05_claude_memory_system_refactor_v2.md
        """
        template_data[SKIP_SEMANTIC_RECALL_KEY] = True

    def _prepare_template_data_and_context(
        self,
        result_processor: str | None,
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
    ) -> dict[str, object]:
        """Parse and prepare template data with inherited context."""
        import json

        if result_processor is None:
            raise ValueError("result_processor cannot be None")

        parsed = json.loads(result_processor)
        if not isinstance(parsed, dict):
            raise ValueError(f"result_processor must be a JSON object, got {type(parsed)}")

        template_data: dict[str, object] = parsed

        self._inject_context_field_into_template(template_data, CONTEXT_KEY_SESSION_ID, session_id)
        self._inject_context_field_into_template(template_data, CONTEXT_KEY_FLOW_ID, flow_id)
        self._inject_context_field_into_template(template_data, "context_id", context_id)

        # Skip semantic recall for result processor actions.
        # Result processors present action results to users - they don't need semantic memory
        # which can pollute context with stale/unrelated memories from previous conversations.
        # See: knowledge_base/2026-02-05_claude_memory_system_refactor_v2.md
        self._inject_skip_semantic_recall_into_template(template_data)

        return template_data

    def _build_results_data(
        self,
        action_id: str,
        result: dict[str, object],
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        process_key: str | None,
        notes: str | None,
        action_parameters: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Build results dictionary for template substitution."""
        result_data = self._extract_result_data_for_template(result)

        results_data: dict[str, object] = {
            TEMPLATE_VAR_RESULT: result_data,
            TEMPLATE_VAR_ACTION_ID: action_id,
            TEMPLATE_VAR_SESSION_ID: session_id,
            TEMPLATE_VAR_FLOW_ID: flow_id,
            TEMPLATE_VAR_PROCESS_KEY: process_key,
            TEMPLATE_VAR_ACTION_ARGUMENTS: action_parameters or {},
        }
        # Extract available_attachments for inline template resolution in user instructions.
        # Observation pipeline moved action_result to assistant message, so the attachment
        # list must be resolved directly in the user message via <<AVAILABLE_ATTACHMENTS>>.
        data = result.get("data")
        if isinstance(data, dict):
            available = data.get("available_attachments")
            if isinstance(available, list):
                results_data[TEMPLATE_VAR_AVAILABLE_ATTACHMENTS] = available

        # context_id for ResultTemplateFilling.inject_session_context to propagate to child actions
        if context_id:
            results_data["context_id"] = context_id
        if notes:
            results_data[TEMPLATE_VAR_NOTES] = notes

        if isinstance(result_data, dict):
            self._merge_result_variables(results_data, result_data)
        else:
            data_field = result.get("data")
            if isinstance(data_field, dict):
                self._merge_result_variables(results_data, data_field)

        return results_data

    def _prepare_template_copy(
        self,
        template: dict[str, object],
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        notes: str | None,
    ) -> dict[str, object]:
        """Prepare a template copy with session context injected."""
        template_copy = deepcopy(template)
        if session_id and CONTEXT_KEY_SESSION_ID not in template_copy:
            template_copy[CONTEXT_KEY_SESSION_ID] = session_id
        if flow_id and CONTEXT_KEY_FLOW_ID not in template_copy:
            template_copy[CONTEXT_KEY_FLOW_ID] = flow_id
        if context_id and "context_id" not in template_copy:
            template_copy["context_id"] = context_id
        if notes and "notes" not in template_copy:
            template_copy["notes"] = notes[:NOTES_MAX_LENGTH]
        return template_copy

    def _extract_templates_to_submit(
        self,
        template_data: dict[str, object],
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        notes: str | None,
    ) -> list[dict[str, object]]:
        """Extract list of templates to submit from template_data."""
        templates: list[dict[str, object]] = []

        actions = template_data.get("actions")
        if isinstance(actions, list):
            for idx, action_template in enumerate(actions):
                if not isinstance(action_template, dict):
                    logger.error(f"RESULT-PROCESSOR: Skipping invalid action template at index {idx}")
                    continue
                templates.append(self._prepare_template_copy(action_template, session_id, flow_id, context_id, notes))
        else:
            templates.append(self._prepare_template_copy(template_data, session_id, flow_id, context_id, notes))

        return templates

    def _execute_action_factory_template_processing(
        self,
        action_id: str,
        result: dict[str, object],
        template_data: dict[str, object],
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        notes: str | None,
        process_key: str | None = None,
        action_parameters: dict[str, object] | None = None,
    ) -> bool:
        """Execute template processing through ActionFactory and handle results.

        Raises:
            RuntimeError: If template submission fails
        """
        results_data = self._build_results_data(
            action_id,
            result,
            session_id,
            flow_id,
            context_id,
            process_key,
            notes,
            action_parameters,
        )
        templates = self._extract_templates_to_submit(template_data, session_id, flow_id, context_id, notes)

        # NOTE: oneOf schema injection REMOVED - it caused LM Studio hangs
        # The model reads process schemas from SYSTEM message (built-in) and
        # USER message (discovery results). The response_format should validate
        # structure only, not enumerate all possible processes.
        # See: knowledge_base/2026-02-02_inference_and_discord_troubleshooting.md

        for action_template in templates:
            template_result = self.action_factory.submit_result_with_template(results_data, action_template)
            if not template_result:
                raise RuntimeError(f"Template submission failed for action {action_id}")

        return True

    def _merge_result_variables(
        self,
        results_data: dict[str, object],
        payload: dict[str, object],
        visited: set[int] | None = None,
    ) -> None:
        """Recursively merge payload dict into results_data with lowercase and uppercase aliases."""
        if visited is None:
            visited = set()

        payload_id = id(payload)
        if payload_id in visited:
            return
        visited.add(payload_id)

        for key, value in payload.items():
            if key not in results_data:
                results_data[key] = value

            upper_key = key.upper()
            if upper_key not in results_data:
                results_data[upper_key] = value

            if isinstance(value, dict):
                self._merge_result_variables(results_data, value, visited)

    def process_result_processor_template(
        self,
        action_id: str,
        result: dict[str, object],
        process_key: str | None,
        notes: str | None,
        result_processor: str | None,
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
        action_parameters: dict[str, object] | None = None,
    ) -> None:
        """Process result_processor template if present (DATABASE-FIRST)."""
        if self._should_skip_result_processor(process_key):
            return

        # NOTE: no_matches discovery results now flow through to inference like other results.
        # The LLM can interpret context and retry discovery with better keywords.
        # See: knowledge_base/.archive/2026-01-16_claude_full_mar_prompting.md for analysis.

        if not self._validate_result_processor_requirements(result_processor):
            return

        template_data = self._prepare_template_data_and_context(result_processor, session_id, flow_id, context_id)
        self._execute_action_factory_template_processing(
            action_id,
            result,
            template_data,
            session_id,
            flow_id,
            context_id,
            notes,
            process_key,
            action_parameters,
        )
