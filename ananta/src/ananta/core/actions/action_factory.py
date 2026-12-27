from __future__ import annotations

import logging
from typing import Any, Protocol

from ananta.constants import (
    CONTEXT_KEY_FLOW_ID,
    CONTEXT_KEY_PROCESS_KEY,
    CONTEXT_KEY_SESSION_ID,
    TEMPLATE_VAR_FLOW_ID,
    TEMPLATE_VAR_SESSION_ID,
)
from ananta.core.actions.action_building import ActionBuilder, StateService, TemplateEngine
from ananta.core.actions.process_definitions import ProcessDefinitions
from ananta.core.actions.processor_customizations import ProcessorCustomizations
from ananta.core.actions.result_template_filling import ResultTemplateFilling
from ananta.core.contexts.normalization import normalize_flow_id, normalize_session_id
from ananta.core.domain.error_codes import ErrorCode
from ananta.error_handling import FrameworkError

logger = logging.getLogger(__name__)

# Type alias for JSON-like config/template data that is dynamically typed at runtime
JsonDict = dict[str, Any]


class ActionEventRecorder(Protocol):
    """Protocol for action event recorder interface."""

    def store_action_event(self, action: dict[str, object]) -> str:
        """Store an action event and return its ID."""
        ...


class ActionFactory:
    def __init__(
        self,
        process_registry: dict[str, object] | None = None,
        template_engine: TemplateEngine | None = None,
        state_service: StateService | None = None,
        action_event_recorder: ActionEventRecorder | None = None,
        app_home: str = "",
    ) -> None:
        self.definitions = ProcessDefinitions(process_registry or {})
        self.customizations = ProcessorCustomizations(self.definitions)
        self.builder = ActionBuilder(self.definitions, self.customizations, template_engine, state_service, app_home)
        self.filling = ResultTemplateFilling(self.definitions, self.builder)
        self.action_event_recorder = action_event_recorder

    @property
    def process_registry(self) -> dict[str, object]:
        return self.definitions.process_registry

    def update_process_registry(self, process_registry: dict[str, object]) -> None:
        self.definitions.update_process_registry(process_registry)

    def get_process_customizations(self, process_key: str) -> dict[str, object] | None:
        return self.definitions.get_process_customizations(process_key)

    def create_action(self, action_def: dict[str, object], context: dict[str, object] | None = None) -> dict[str, object]:
        return self.builder.create_action(action_def, context)

    def submit_action_definition(self, action_definition: dict[str, object], context: dict[str, object] | None = None) -> str:
        """Submit action definition with fail-fast semantics.

        Args:
            action_definition: The action definition to submit (must include flow_id)
            context: Optional context for template substitution

        Returns:
            str: The action_id of the submitted action

        Raises:
            FrameworkError: If services are not ready or submission fails
        """
        # Fail fast: services must be ready
        if not self._is_ready():
            raise FrameworkError(
                message="ActionFactory services not ready - cannot submit action",
                error_code="action_factory.services_not_ready",
                details={"action_name": action_definition.get("name", "unknown")},
            )

        # Submit immediately - let exceptions propagate
        return self._submit_immediate(action_definition, context)

    def _is_ready(self) -> bool:
        """Check if all required services are available for action submission."""
        return self.action_event_recorder is not None and bool(self.process_registry) and self.builder.template_engine is not None and self.builder.state_service is not None

    def _enforce_flow_id(self, action_definition: dict[str, object]) -> str:
        """Enforce that a valid flow_id is present in action_definition. Fail fast if missing.

        All actions require flow_id in action_definition. No context fallback.

        Args:
            action_definition: The action definition dict (must contain flow_id)

        Returns:
            The normalized flow_id

        Raises:
            FrameworkError: If flow_id is missing or invalid in action_definition
        """
        flow_id_raw = action_definition.get(CONTEXT_KEY_FLOW_ID)
        normalized = normalize_flow_id(flow_id_raw)
        if normalized:
            action_definition[CONTEXT_KEY_FLOW_ID] = normalized
            return normalized

        # No valid flow_id found - fail fast
        process_key = action_definition.get(CONTEXT_KEY_PROCESS_KEY, "unknown")
        raise FrameworkError(
            message="Action requires flow_id in action_definition - no context fallback",
            error_code="action.flow_id_required",
            details={
                CONTEXT_KEY_PROCESS_KEY: process_key,
                "action_definition_keys": list(action_definition.keys()),
            },
        )

    def _submit_immediate(self, action_definition: dict[str, object], context: dict[str, object] | None = None) -> str:
        """Submit action immediately when all services are available."""
        context = context or {}

        # PHASE 0: Enforce flow_id BEFORE any processing (fail fast)
        # flow_id must be in action_definition - no context fallback
        flow_id = self._enforce_flow_id(action_definition)
        # Propagate flow_id to context for template resolution
        context[CONTEXT_KEY_FLOW_ID] = flow_id

        # Normalize session_id (optional, unlike flow_id) and propagate to context
        session_id_raw = action_definition.get(CONTEXT_KEY_SESSION_ID) or context.get(CONTEXT_KEY_SESSION_ID)
        normalized_session = normalize_session_id(session_id_raw)
        if normalized_session:
            action_definition[CONTEXT_KEY_SESSION_ID] = normalized_session
            context[CONTEXT_KEY_SESSION_ID] = normalized_session

        # Resolve process_key for required-arg validation
        process_key = self.definitions.resolve_process_key(action_definition)
        arguments = action_definition.get("arguments", {})
        if isinstance(arguments, dict):
            self.definitions.validate_required_arguments(process_key, arguments)

        # Apply existing template substitution + validation via create_action
        action = self.builder.create_action(action_definition, context)

        # Store via ActionEventRecorder
        if not self.action_event_recorder:
            raise FrameworkError(
                message="ActionEventRecorder not available",
                error_code=ErrorCode.SYSTEM_GENERIC,
                details={"action": action},
            )

        return self.action_event_recorder.store_action_event(action)

    def submit_result_with_template(self, results: dict[str, object], processor_template: dict[str, object]) -> str:
        """Submit action with result processor template variable substitution."""

        if not self.action_event_recorder:
            raise FrameworkError(
                message="ActionEventRecorder not available for template submission",
                error_code=ErrorCode.SYSTEM_GENERIC,
                details={"processor_template": processor_template},
            )

        try:
            merged_template = self.filling.merge_template_with_base(processor_template)
            resolved_obj = self.filling.substitute_result_variables(merged_template, results)

            if not isinstance(resolved_obj, dict):
                raise FrameworkError(
                    message="Resolved template must be a dictionary",
                    error_code=ErrorCode.ACTION_INVALID_DEFINITION,
                    details={"resolved_obj": resolved_obj},
                )

            self.filling.ensure_action_name(resolved_obj)
            self.filling.inject_session_context(resolved_obj, results)
            self.filling.resolve_notes_field(resolved_obj, results)

            # Build context with session_id, flow_id, and local_variables for template resolution
            # This ensures flow_id propagates and function templates can access result data
            submission_context: dict[str, object] = {}
            if TEMPLATE_VAR_SESSION_ID in results:
                submission_context[CONTEXT_KEY_SESSION_ID] = results[TEMPLATE_VAR_SESSION_ID]
            if TEMPLATE_VAR_FLOW_ID in results:
                submission_context[CONTEXT_KEY_FLOW_ID] = results[TEMPLATE_VAR_FLOW_ID]
            # Pass result data as local_variables for function template resolution
            # This allows <<<:...>>> templates to access RESULT, ACTION_STATUS, etc.
            submission_context["local_variables"] = results

            # submit_action_definition returns str action_id and raises on failure
            return self.submit_action_definition(resolved_obj, submission_context)

        except Exception as e:
            logger.error(f"Result processor template submission failed: {e}")
            raise FrameworkError(
                message=f"Result processor template submission failed: {e}",
                error_code=ErrorCode.ACTION_EXECUTION_FAILED,
                details={"template": processor_template, "results": results},
            ) from e
