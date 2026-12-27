"""Validate and prepare queued action arguments."""

import json
import logging
from typing import TYPE_CHECKING

from ananta.core.actions import action_queue_types as queue_types
from ananta.core.actions.action_work_products import ActionWorkProducts
from ananta.core.plans import parse as parse_plan

if TYPE_CHECKING:
    from ananta.services.discovery_service import DiscoveryService

logger = logging.getLogger(__name__)


class ActionArguments:
    # Platform routing fields that the model or inference plugin may include
    # in action arguments but are not part of the process's functional interface.
    # Nothing reads this set: an undeclared argument is refused, these included.
    _PLATFORM_ROUTING_FIELDS = frozenset({"session_id", "flow_id"})

    def __init__(
        self,
        discovery_service: "DiscoveryService | None",
        memory_service: queue_types.MemoryServiceProtocol | None,
        work_products: ActionWorkProducts,
    ) -> None:
        self._discovery_service = discovery_service
        self.memory_service = memory_service
        self.work_products = work_products

    def get_canonical_arguments_schema(self, process_key: str) -> dict[str, object] | None:
        """Look up the canonical arguments sub-schema for a process from discovery service.

        Returns the arguments schema from the invocation_schema, or None if unavailable.
        """
        if not self._discovery_service:
            return None

        process_data = self._discovery_service.get_process_by_key(process_key)
        if not process_data:
            return None

        invocation_schema = process_data.get("invocation_schema")
        if not isinstance(invocation_schema, dict):
            return None

        properties = invocation_schema.get("properties")
        if not isinstance(properties, dict):
            return None

        arguments_schema = properties.get("arguments")
        if not isinstance(arguments_schema, dict):
            return None

        return arguments_schema

    def _prepare_action_parameters(
        self,
        action: queue_types.QueuedAction,
        arguments_schema: dict[str, object],
    ) -> dict[str, object] | None:
        """Parse, repair, strip, and clamp action parameters against schema.

        Returns None when the raw parameters cannot be parsed (caller should
        skip validation and let ActionProcessor handle the parse error).
        """
        try:
            parameters: dict[str, object] = json.loads(action.parameters) if action.parameters else {}
        except json.JSONDecodeError:
            return None

        parameters = self._repair_argument_aliases(action.process_key, parameters)
        parameters = self._inject_layer_policy(
            action.process_key,
            parameters,
            action.session_id or "",
        )
        schema_properties = arguments_schema.get("properties", {})
        if isinstance(schema_properties, dict) and arguments_schema.get("additionalProperties") is False:
            parameters = {k: v for k, v in parameters.items() if k in schema_properties}
        if isinstance(schema_properties, dict):
            parameters = self._clamp_schema_properties(
                action.process_key,
                parameters,
                schema_properties,
            )
        return parameters

    def validate_action_arguments(
        self,
        action: queue_types.QueuedAction,
    ) -> tuple[bool, str | None, dict[str, object] | None]:
        """Validate action arguments against canonical invocation_schema from process registry.

        Returns:
            Tuple of (is_valid, error_message, canonical_arguments_schema).
            is_valid is True if arguments pass validation or no schema is available.
        """
        if action.process_key.startswith("service_interface::inference_service::"):
            return (True, None, None)

        arguments_schema = self.get_canonical_arguments_schema(action.process_key)
        if not arguments_schema:
            return (True, None, None)

        parameters = self._prepare_action_parameters(action, arguments_schema)
        if parameters is None:
            return (True, None, None)

        from ananta.platform.json_schema_validator import JSONSchemaValidator

        result = JSONSchemaValidator().validate_against_schema(parameters, arguments_schema)
        if result.valid:
            action.parameters = json.dumps(parameters)
            return (True, None, None)

        error_msg = self._build_validation_error_message(
            action.process_key,
            result.errors,
            arguments_schema,
        )
        return (False, error_msg, arguments_schema)

    _LAYER_POLICY_TARGET_SUFFIX = "knowledge_service::search"

    _LAYER_POLICY_KEYS: tuple[str, ...] = (
        "knowledge_layers",
        "min_knowledge_layer",
        "max_knowledge_layer",
        "include_unlayered",
    )

    def _current_step_layer_policy(self, session_id: str) -> object | None:
        """The acting session's current-step layer policy, or None (JOS-02)."""
        if self.memory_service is None or not session_id:
            return None
        plan_text = self.work_products.extract_focused_plan_text(
            self.memory_service.get_focused(session_id=session_id)["memories"],
        )
        if plan_text is None:
            return None
        try:
            current = parse_plan(plan_text).current_step
        except Exception:  # noqa: BLE001 — never block dispatch on parse failure
            return None
        return None if current is None else current.layer_policy

    def _inject_layer_policy(
        self,
        process_key: str,
        parameters: dict[str, object],
        session_id: str,
    ) -> dict[str, object]:
        """Inject the active plan step's ``LAYER_POLICY`` into search args.

        Reads the ACTING session's focused plan (JOS-02), locates the current
        step, and copies any layer-policy fields that the model didn't
        already set into the search action's arguments. Model-supplied values
        win; the platform only fills gaps.

        Silent no-op for non-search actions and when no focused plan or
        no active layer policy exists.
        """
        if not process_key.endswith(self._LAYER_POLICY_TARGET_SUFFIX):
            return parameters
        layer_policy = self._current_step_layer_policy(session_id)
        if layer_policy is None:
            return parameters

        injected: dict[str, object] = {}
        for k, v in layer_policy.as_arguments().items():  # type: ignore[attr-defined]
            if k in parameters:
                continue
            parameters[k] = v
            injected[k] = v
        if injected:
            logger.info(
                "LAYER_POLICY: injected %s into %s",
                injected,
                process_key,
            )
        return parameters

    # Narrow, process-specific alias map.  Each entry maps
    # (process_key_suffix) → {wrong_arg: correct_arg}.
    _ARGUMENT_ALIAS_MAP: dict[str, dict[str, str]] = {
        "knowledge_service::search": {"content": "query"},
    }

    def _repair_argument_aliases(
        self,
        process_key: str,
        parameters: dict[str, object],
    ) -> dict[str, object]:
        """Apply deterministic argument-name aliases for known model confusions.

        Returns parameters (possibly mutated) with corrected keys.
        Only fires when the canonical name is absent and the alias is present as a str.
        """
        for suffix, aliases in self._ARGUMENT_ALIAS_MAP.items():
            if not process_key.endswith(suffix):
                continue
            for wrong, correct in aliases.items():
                if correct not in parameters and wrong in parameters and isinstance(parameters[wrong], str):
                    parameters[correct] = parameters.pop(wrong)
                    logger.info(
                        "ALIAS REPAIR: %s — renamed argument '%s' → '%s'",
                        process_key,
                        wrong,
                        correct,
                    )
        return parameters

    def _clamp_schema_properties(
        self,
        process_key: str,
        parameters: dict[str, object],
        schema_properties: dict[str, object],
    ) -> dict[str, object]:
        """Clamp numeric parameter values to their schema min/max bounds."""
        result = dict(parameters)
        for key, prop_schema in schema_properties.items():
            if not isinstance(prop_schema, dict) or key not in result:
                continue
            val = result[key]
            if not isinstance(val, (int, float)):
                continue
            mn = prop_schema.get("minimum")
            mx = prop_schema.get("maximum")
            if isinstance(mn, (int, float)) and val < mn:
                logger.warning(
                    "VALIDATION_CLAMP: %s.%s clamped %r → %r (minimum)",
                    process_key,
                    key,
                    val,
                    mn,
                )
                result[key] = type(val)(mn)
            elif isinstance(mx, (int, float)) and val > mx:
                logger.warning(
                    "VALIDATION_CLAMP: %s.%s clamped %r → %r (maximum)",
                    process_key,
                    key,
                    val,
                    mx,
                )
                result[key] = type(val)(mx)
        return result

    def _build_validation_error_message(
        self,
        process_key: str,
        errors: list[str],
        schema: dict[str, object],
    ) -> str:
        error_lines = [
            f"Argument validation failed for process '{process_key}':",
            "",
        ]
        for error in errors:
            error_lines.append(f"  - {error}")
        error_lines.append("")
        error_lines.append("Canonical argument schema:")
        error_lines.append(json.dumps(schema, default=str))
        error_lines.append("")
        error_lines.append("Retry the action with arguments that conform to this schema.")
        return "\n".join(error_lines)
