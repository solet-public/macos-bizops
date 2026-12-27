from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any, Protocol

from ananta.constants import (
    CONTEXT_KEY_APP_HOME,
    CONTEXT_KEY_PROCESS_KEY,
    NOTES_MAX_LENGTH,
)
from ananta.core.actions.instance_pin import CLAIM_PIN_KEY
from ananta.core.actions.process_definitions import ProcessDefinitions
from ananta.core.actions.processor_customizations import ProcessorCustomizations
from ananta.core.domain.error_codes import ErrorCode
from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.error_handling import FrameworkError

logger = logging.getLogger(__name__)

# Type alias for JSON-like config/template data that is dynamically typed at runtime
JsonDict = dict[str, Any]


class TemplateEngine(Protocol):
    """Protocol for template engine interface."""

    def resolve_templates(self, action_def: dict[str, object], context: dict[str, object]) -> dict[str, object]:
        """Resolve templates in action definition with context."""
        ...


class RecordFields(Protocol):
    def generate_unique_string(self, length: int, encoding: str) -> ActionResult:
        """Generate a unique random string."""
        ...


class StateService(Protocol):
    """Protocol for state service interface."""

    @property
    def fields(self) -> RecordFields: ...


class ActionBuilder:
    def __init__(self, definitions: ProcessDefinitions, customizations: ProcessorCustomizations, template_engine: TemplateEngine | None, state_service: StateService | None, app_home: str) -> None:
        self.definitions = definitions
        self.customizations = customizations
        self.template_engine = template_engine
        self.state_service = state_service
        self.app_home = app_home

    def validate_action_legacy(self, action_def: dict[str, object]) -> str:
        """Validate action using legacy path (no compiler) and return process key."""
        validated_process_key = self.definitions.resolve_process_key(action_def)
        self.definitions.validate_process_exists(validated_process_key)

        # Bridge-delivery actions (handoff 2026-05-10) route results and
        # errors through the bridge dispatcher, not through inference
        # templates.  Skip attachment of the corresponding processor
        # templates so the AQP failure path's
        # ``_process_error_processor_template`` short-circuits and the
        # shared error dispatcher's ``dispatch_execution_failure`` branch
        # fires (which routes by ``error_processor_kind`` to the bridge).
        rpk = action_def.get("result_processor_kind")
        rpk_value = getattr(rpk, "value", rpk)
        # A ``result_processor_kind`` of ``None`` is the terminal EDGE_SINK /
        # memory-tag-heartbeat shape (e.g. a cron dispatching
        # ``get_memories_by_tag``): there is no kind to route the result by,
        # so the action must stay terminal and ride the poller's
        # EDGE_SINK_SKIP branch (``result_processor_kind is None and
        # result_processor is None``, action_queue_poller.py). Stamping a
        # registry-default ``result_processor`` here anyway breaks that
        # both-None condition, dropping the action into result-contract
        # validation where it trips ``result_processor_kind_missing`` and
        # dies — the REL-12 platform-wide dead-cron-lane defect. Only attach a
        # result processor when a kind that consumes one is actually declared.
        if rpk_value is not None and rpk_value != "bridge_delivery":
            result_processor = self.customizations.get_result_processor_from_customizations(
                validated_process_key,
            )
            if result_processor:
                action_def["result_processor"] = result_processor
                action_def["processor_depth"] = 0
                action_def["processor_origin"] = "REGISTRY_DEFAULT"

        epk = action_def.get("error_processor_kind")
        epk_value = getattr(epk, "value", epk)
        if epk_value != "bridge_delivery":
            error_processor = self.customizations.get_error_processor_from_customizations(
                validated_process_key,
            )
            if error_processor and "error_processor" not in action_def:
                action_def["error_processor"] = error_processor

        self._require_error_processor_for_deterministic(action_def, validated_process_key)

        return validated_process_key

    def _require_error_processor_for_deterministic(
        self,
        action_def: dict[str, object],
        process_key: str,
    ) -> None:
        """Fail submission if a deterministic step lacks a process-level error handler.

        Per 2026-05-03 handoff Section 16: ``deterministic_continuation``
        steps need a configured error handler so contract violations have
        somewhere to route.  Inference steps and unannotated steps remain
        unconstrained.  When the action declares
        ``error_processor_kind = "bridge_delivery"`` the bridge dispatcher
        owns failure routing — no inference error handler is needed.
        """
        kind = action_def.get("result_processor_kind")
        kind_value = getattr(kind, "value", kind)
        if kind_value != "deterministic_continuation":
            return
        if action_def.get("error_processor"):
            return
        err_kind = action_def.get("error_processor_kind")
        err_kind_value = getattr(err_kind, "value", err_kind)
        if err_kind_value == "bridge_delivery":
            return
        raise FrameworkError(
            message=(f"Deterministic-continuation action requires a process-level error handler; no error_processor_customizations declared for {process_key!r}"),
            error_code="action_factory.error_processor_required",
            details={
                "process_key": process_key,
                "result_processor_kind": kind_value,
            },
        )

    def _build_runtime_action(
        self,
        action_def: dict[str, object],
        validated_process_key: str,
        context: dict[str, object],
    ) -> dict[str, object]:
        """Build the runtime action dictionary from validated action definition."""
        arguments = action_def.get("arguments", {})

        function_name = self.extract_function_name_from_process_key(validated_process_key)
        unique_suffix = self.generate_unique_suffix()
        unique_action_name = f"{function_name}_{unique_suffix}"

        action: dict[str, object] = {
            "name": unique_action_name,
            "process_key": validated_process_key,
            "parameters": arguments,
            "notes": action_def["notes"],
            "action_status": ActionStatus.QUEUED.value,
            "timestamp": datetime.now(UTC).isoformat(),
        }

        self.preserve_action_metadata(action, action_def)

        if context:
            action["plugin_context"] = context

        return action

    # Metadata keys copied from action_def to runtime action.
    # Includes session/flow/context routing, processor config, and the
    # ``parent_id`` link the recorder stores as ``core__action_events_id``
    # (parent provenance for child actions submitted by dispatchers), and the
    # instance pin the recorder writes into ``excluded_versions``.
    _METADATA_KEYS = (
        "session_id",
        "flow_id",
        "context_id",
        "result_processor",
        "result_processor_target",
        "error_processor",
        "processor_depth",
        "processor_origin",
        "result_processor_kind",
        "error_processor_kind",
        "job_result_ref",
        "parent_id",
        CLAIM_PIN_KEY,
    )

    def preserve_action_metadata(
        self,
        action: dict[str, object],
        action_def: dict[str, object],
    ) -> None:
        """Preserve session, flow, context, and processor metadata in the action."""
        for key in self._METADATA_KEYS:
            if key in action_def:
                action[key] = action_def[key]

    def create_action(self, action_def: dict[str, object], context: dict[str, object] | None = None) -> dict[str, object]:
        context = context or {}

        # Validate against live process registry and default processor customizations.
        validated_process_key = self.validate_action_legacy(action_def)

        # PHASE 2: Template substitution
        action_def = self._substitute_templates(action_def, context)

        # PHASE 3: Structure validation
        self._validate_action_structure(action_def)

        # PHASE 4: Build runtime action
        return self._build_runtime_action(action_def, validated_process_key, context)

    def _substitute_templates(self, action_def: dict[str, object], context: dict[str, object]) -> dict[str, object]:
        # Preserve original name field to prevent corruption
        original_name = action_def.get("name")

        # OPTIMIZATION: Skip template resolution if no template patterns are detected
        action_def_str = str(action_def)
        has_templates = any(pattern in action_def_str for pattern in ["__", "<<", ">>", "{{", "}}", "@include"])

        if not has_templates:
            return action_def

        if not self.template_engine:
            raise FrameworkError(
                message="Template engine not available for action template resolution",
                error_code=ErrorCode.SYSTEM_GENERIC,
                details={"action_def": action_def, "context": context},
            )

        # Inject required context keys for template resolution
        # process_key is extracted from action_def
        process_key = self.definitions.resolve_process_key(action_def)
        context[CONTEXT_KEY_PROCESS_KEY] = process_key
        context[CONTEXT_KEY_APP_HOME] = self.app_home

        resolved_action = self.template_engine.resolve_templates(action_def, context)

        # Restore original name if template engine corrupted it
        resolved_name = resolved_action.get("name")
        if original_name and (resolved_name != original_name):
            resolved_action["name"] = original_name

        return resolved_action

    def _validate_action_structure(self, action_def: dict[str, object]) -> None:
        # Generate default name if missing (using process_key or UUID)
        if "name" not in action_def:
            process_key = action_def.get("process_key")
            if process_key and isinstance(process_key, str):
                # Extract action name from process_key (e.g., "plugin::actr_memory_plugin::remember" -> "remember")
                parts = process_key.split("::")
                action_name = parts[-1] if parts else process_key
                generated_name = f"{action_name}_{uuid.uuid4().hex[:8]}"
            else:
                generated_name = f"action_{uuid.uuid4().hex[:8]}"
            action_def["name"] = generated_name

        # Handle notes field - provide default if missing
        notes_value = action_def.get("notes")
        if notes_value is None:
            # Provide default notes based on action name
            action_name = str(action_def.get("name", "action"))
            default_notes = f"Execute {action_name}"
            action_def["notes"] = default_notes
            notes_value = default_notes

        if not isinstance(notes_value, str):
            # Try to convert to string
            notes_str = str(notes_value)
            action_def["notes"] = notes_str
            notes_value = notes_str

        normalized_notes = notes_value.strip()
        if not normalized_notes:
            # Empty notes - use default
            action_name = str(action_def.get("name", "action"))
            default_notes = f"Execute {action_name}"
            action_def["notes"] = default_notes
            normalized_notes = default_notes

        if len(normalized_notes) > NOTES_MAX_LENGTH:
            # Truncate instead of failing
            truncated_notes = normalized_notes[:NOTES_MAX_LENGTH]
            action_def["notes"] = truncated_notes
            logger.error(f"ACTION_FACTORY: Notes truncated from {len(normalized_notes)} to {NOTES_MAX_LENGTH} chars for action '{action_def.get('name')}'")
            normalized_notes = truncated_notes

        # Persist normalized notes back onto the action definition for downstream persistence
        action_def["notes"] = normalized_notes

        if not isinstance(action_def.get("parameters", {}), dict):
            raise FrameworkError(
                message="Action parameters must be a dictionary",
                error_code=ErrorCode.ACTION_INVALID_DEFINITION,
                details={"action_def": action_def},
            )

    def extract_function_name_from_process_key(self, process_key: str) -> str:
        """Extract function name from process_key for consistent action naming.

        Args:
            process_key: Process key in format "provider_type::provider::function_name"

        Returns:
            str: Function name from the process key

        Examples:
            "service_interface::inference_service::process_results" -> "process_results"
            "service_interface::state_service::generate_unique_string" -> "generate_unique_string"
        """
        parts = process_key.split("::")
        if len(parts) >= 3:
            return parts[2]  # function_name is the third part
        raise ValueError(f"Malformed process_key '{process_key}': expected 'provider_type::provider::function_name' (3+ segments), got {len(parts)} segment(s)")

    def generate_unique_suffix(self) -> str:
        """Generate unique suffix using the service interface for DRY compliance.

        Returns:
            str: Unique random string suffix (default 13 characters, base36 encoding)

        Raises:
            FrameworkError: If state_service is not available or string generation fails
        """
        if not self.state_service:
            raise FrameworkError(
                message="StateService not available for unique string generation",
                error_code=ErrorCode.SYSTEM_GENERIC,
                details={"context": "ActionFactory._generate_unique_suffix"},
            )

        result = self.state_service.fields.generate_unique_string(length=13, encoding="base36")

        action_status = result.get("action_status")
        if action_status != "completed":
            raise FrameworkError(
                message="StateService failed to generate unique string for action suffix",
                error_code=ErrorCode.ACTION_EXECUTION_FAILED,
                details={"state_service_result": result},
            )

        data_obj = result.get("data")
        if not isinstance(data_obj, dict):
            raise FrameworkError(
                message="StateService returned invalid data format",
                error_code=ErrorCode.ACTION_EXECUTION_FAILED,
                details={"state_service_result": result},
            )

        random_string_obj = data_obj.get("random_string")
        if not isinstance(random_string_obj, str):
            raise FrameworkError(
                message="StateService returned invalid random_string type",
                error_code=ErrorCode.ACTION_EXECUTION_FAILED,
                details={"state_service_result": result},
            )

        return random_string_obj
