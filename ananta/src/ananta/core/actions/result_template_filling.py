from __future__ import annotations

import logging
import re
from typing import Any

from ananta.constants import (
    CONTEXT_KEY_FLOW_ID,
    CONTEXT_KEY_SESSION_ID,
    NOTES_MAX_LENGTH,
    TEMPLATE_VAR_FLOW_ID,
    TEMPLATE_VAR_NOTES,
    TEMPLATE_VAR_SESSION_ID,
)
from ananta.core.actions.action_building import ActionBuilder
from ananta.core.actions.inference_processor_templates import merge_processor_template
from ananta.core.actions.process_definitions import ProcessDefinitions
from ananta.core.contexts.normalization import normalize_flow_id, normalize_session_id
from ananta.core.domain.error_codes import ErrorCode
from ananta.error_handling import FrameworkError

logger = logging.getLogger(__name__)

# Type alias for JSON-like config/template data that is dynamically typed at runtime
JsonDict = dict[str, Any]


class ResultTemplateFilling:
    def __init__(self, definitions: ProcessDefinitions, builder: ActionBuilder) -> None:
        self.definitions = definitions
        self.builder = builder

    def merge_template_with_base(self, processor_template: dict[str, object]) -> dict[str, object]:
        """Merge processor_template with base action_definition_template if available."""
        process_key = processor_template.get("process_key")
        if not isinstance(process_key, str):
            return processor_template

        base_template = self.definitions.get_action_definition_template(process_key)
        if not base_template:
            return processor_template

        return merge_processor_template(base_template, processor_template)

    def ensure_action_name(self, resolved_obj: dict[str, object]) -> None:
        """Ensure resolved action has a name field."""
        if "name" in resolved_obj:
            return

        unique_suffix = self.builder.generate_unique_suffix()
        process_key = resolved_obj.get("process_key")

        if isinstance(process_key, str):
            function_name = self.builder.extract_function_name_from_process_key(process_key)
            resolved_obj["name"] = f"result_processor_{function_name}_{unique_suffix}"
        else:
            resolved_obj["name"] = f"result_processor_action_{unique_suffix}"

    def inject_session_context(self, resolved_obj: dict[str, object], results: dict[str, object]) -> None:
        """Inject session_id, flow_id, and context_id from results into resolved action."""
        # Normalize IDs to prevent empty string propagation
        normalized_session = normalize_session_id(results.get(TEMPLATE_VAR_SESSION_ID))
        if normalized_session:
            resolved_obj[CONTEXT_KEY_SESSION_ID] = normalized_session

        normalized_flow = normalize_flow_id(results.get(TEMPLATE_VAR_FLOW_ID))
        if normalized_flow:
            resolved_obj[CONTEXT_KEY_FLOW_ID] = normalized_flow

        # Propagate context_id for platform context event correlation
        context_id = results.get("context_id")
        if context_id and isinstance(context_id, str):
            resolved_obj["context_id"] = context_id

    def resolve_notes_field(self, resolved_obj: dict[str, object], results: dict[str, object]) -> None:
        """Resolve and validate the notes field."""
        notes_value = resolved_obj.get("notes")
        if isinstance(notes_value, str) and notes_value.strip():
            resolved_obj["notes"] = notes_value.strip()[:NOTES_MAX_LENGTH]
            return

        for key in ("notes", TEMPLATE_VAR_NOTES):
            candidate = results.get(key)
            if isinstance(candidate, str) and candidate.strip():
                resolved_obj["notes"] = candidate.strip()[:NOTES_MAX_LENGTH]
                return

        raise FrameworkError(
            message="Result processor template must provide a notes field",
            error_code=ErrorCode.ACTION_INVALID_DEFINITION,
            details={"resolved_obj": resolved_obj},
        )

    def _get_required_result_variable(self, var_name: str, results: dict[str, object]) -> object:
        """Get a required variable from results, raising error if missing."""
        if var_name not in results:
            raise FrameworkError(
                message=f"Missing result variable: {var_name}",
                error_code=ErrorCode.ACTION_INVALID_DEFINITION,
                details={"variable": var_name, "available_results": list(results.keys())},
            )
        return results[var_name]

    def _substitute_embedded_variables(self, template: str, results: dict[str, object]) -> str:
        """Substitute embedded <<VARIABLE>> patterns within a string."""
        import json

        def substitute_match(match: re.Match[str]) -> str:
            var_name = match.group(1)
            value = self._get_required_result_variable(var_name, results)
            if isinstance(value, dict | list):
                return json.dumps(value)
            return str(value)

        return re.sub(r"<<(\w+)>>", substitute_match, template)

    def substitute_result_variables(self, template: object, results: dict[str, object]) -> object:
        """Safe recursive substitution for <<VARIABLE>> patterns."""
        if isinstance(template, dict):
            # Don't substitute inside nested result_processor fields
            return {key: template[key] if key == "result_processor" else self.substitute_result_variables(value, results) for key, value in template.items()}

        if isinstance(template, list):
            return [self.substitute_result_variables(item, results) for item in template]

        if isinstance(template, str):
            match = re.match(r"^<<(\w+)>>$", template)
            if match:
                return self._get_required_result_variable(match.group(1), results)
            if "<<" in template and ">>" in template:
                return self._substitute_embedded_variables(template, results)

        return template
