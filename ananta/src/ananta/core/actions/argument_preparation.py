"""Parsing and template resolution of an action's arguments."""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING

from ananta.core.actions.registered_operations import OPAQUE_RELAY_PROCESS_KEYS
from ananta.core.domain.enums import ActionStatus
from ananta.core.templates.template_functions import TemplateFunctionRegistry
from ananta.error_handling import FrameworkError

if TYPE_CHECKING:
    from ananta.core.actions.action_processor import QueuedActionProtocol
    from ananta.core.actions.action_services import ActionServices

# Not __name__: log level, handlers and printed name stay the processor's.
logger = logging.getLogger("ananta.core.actions.action_processor")


class ArgumentPreparation:
    """Parses an action's parameter string and resolves its templates."""

    def __init__(self, services: ActionServices) -> None:
        self._services = services

        try:
            plugin_manager_arg: object = services.plugin_manager
            self.template_registry = TemplateFunctionRegistry(
                state_service=services.state_service,
                plugin_manager=plugin_manager_arg,  # type: ignore[arg-type]
            )
        except Exception as e:
            logger.critical(f"TemplateFunctionRegistry initialization failed: {e}")
            raise

    @property
    def app_home(self) -> str:
        """Injected; this class does not read os.environ."""
        if self._services.app_home:
            return self._services.app_home

        if self._services.orchestrator:
            return self._services.orchestrator.APP_HOME

        raise RuntimeError("APP_HOME not available - ActionProcessor requires app_home injection or orchestrator with APP_HOME attribute")

    def prepare_arguments(self, action: QueuedActionProtocol) -> dict[str, object] | None:
        parse_result = self.parse_action_parameters(action)
        if "error" in parse_result:
            return None

        arguments_value = parse_result["data"]
        if not isinstance(arguments_value, dict):
            return None

        arguments = arguments_value

        # The action's ``notes`` column is not injected: it would collide with a process
        # that declares its own ``notes`` parameter.

        arguments = self.apply_templates_if_needed(arguments, action)

        return arguments

    def parse_action_parameters(self, action: QueuedActionProtocol) -> dict[str, object]:
        try:
            arguments = json.loads(action.parameters) if action.parameters else {}
            return {"data": arguments}
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON parameters: {e}")
            return {"error": f"Invalid JSON parameters: {e}"}

    def apply_templates_if_needed(self, arguments: dict[str, object], action: QueuedActionProtocol) -> dict[str, object]:
        if action.process_key in OPAQUE_RELAY_PROCESS_KEYS:
            return arguments

        if not self._has_template_patterns(arguments):
            return arguments

        resolved = self._resolve_all_templates(arguments, action)
        if isinstance(resolved, dict):
            return resolved
        else:
            raise FrameworkError(
                message=f"Template resolution returned unexpected type: {type(resolved)}",
                error_code="action_processor.template_resolution_invalid_type",
                details={"action_id": action.id, "result_type": str(type(resolved))},
            )

    def _has_template_patterns(self, data: object) -> bool:
        data_str = json.dumps(data) if not isinstance(data, str) else data

        patterns = [
            r"<<[A-Z_][A-Z0-9_]*>>",
            r"<<<[A-Z_][A-Z0-9_]*>>>",
            r"<<<@[^>]*>>>",
            r"<<<:[^>]*>>>",
        ]

        for pattern in patterns:
            if re.search(pattern, data_str):
                return True
        return False

    def _resolve_all_templates(self, data: object, action: QueuedActionProtocol) -> object:
        if isinstance(data, dict):
            return self._resolve_dict_templates(data, action)
        elif isinstance(data, list):
            return self._resolve_list_templates(data, action)
        elif isinstance(data, str):
            return self._resolve_string_templates(data, action)
        else:
            return data

    def _resolve_dict_templates(self, data: dict[str, object], action: QueuedActionProtocol) -> dict[str, object]:
        dict_result: dict[str, object] = {}
        for key, value in data.items():
            dict_result[key] = self._resolve_all_templates(value, action)
        return dict_result

    def _resolve_list_templates(self, data: list[object], action: QueuedActionProtocol) -> list[object]:
        list_result: list[object] = []
        for item in data:
            list_result.append(self._resolve_all_templates(item, action))
        return list_result

    def _resolve_string_templates(self, data: str, action: QueuedActionProtocol) -> str:
        str_result = data

        str_result = self._apply_local_variables(str_result, action)
        str_result = self.apply_global_variables(str_result, action)
        str_result = self._apply_template_functions(str_result, action)

        return str_result

    def _apply_local_variables(self, text: str, action: QueuedActionProtocol) -> str:
        local_variables = self._resolve_local_variables(action)
        for var_name, var_value in local_variables.items():
            local_pattern = f"<<{var_name}>>"
            if local_pattern in text:
                text = text.replace(local_pattern, str(var_value))
        return text

    def _resolve_local_variables(self, action: QueuedActionProtocol) -> dict[str, object]:
        plugin_context: dict[str, object] = {}

        if action.parameters:
            try:
                parameters = json.loads(action.parameters)
                if not isinstance(parameters, dict):
                    logger.error(f"Expected parameters to be dict, got {type(parameters)}")
                    return {}

                plugin_context_value = parameters.get("plugin_context", {})
                if isinstance(plugin_context_value, dict):
                    plugin_context = plugin_context_value

                if plugin_context:
                    return plugin_context
                else:
                    pass

            except json.JSONDecodeError as e:
                logger.error(f"Failed to parse action.parameters JSON: {e}")

        return {}

    def apply_global_variables(self, text: str, action: QueuedActionProtocol) -> str:
        global_variables = self.get_template_variables(action.template_namespace)
        for var_name, var_value in global_variables.items():
            global_pattern = f"<<<{var_name}>>>"
            if global_pattern in text:
                if isinstance(var_value, dict | list):
                    rendered = json.dumps(var_value)
                else:
                    rendered = str(var_value) if var_value is not None else ""
                text = text.replace(global_pattern, rendered)
        return text

    def get_template_variables(self, action_namespace: str | None = None) -> dict[str, object]:
        if not action_namespace:
            return {}

        if not self._services.state_service:
            logger.error("state_service not available - cannot retrieve GLOBAL variables")
            return {}

        try:
            result = self._services.state_service.key_values.list_key_values(namespace=action_namespace)
            return self._parse_template_variable_records(dict(result), action_namespace)

        except Exception as e:
            # A DB failure must raise, not read as "no GLOBAL variables".
            logger.error(f"Failed to get GLOBAL variables from namespace {action_namespace}: {e}")
            raise

    def _parse_template_variable_records(self, result: dict[str, object], action_namespace: str) -> dict[str, object]:
        if result.get("action_status") != ActionStatus.COMPLETED.value:
            raise RuntimeError(f"list_key_values did not complete for namespace {action_namespace!r}: {result.get('error')!r}")

        data = result.get("data")
        if not isinstance(data, dict):
            raise RuntimeError(f"list_key_values returned malformed data for namespace {action_namespace!r}: {data!r}")

        values = data.get("values")
        if not isinstance(values, list):
            raise RuntimeError(f"list_key_values returned malformed values for namespace {action_namespace!r}: {values!r}")

        variables: dict[str, object] = {}
        for record in values:
            if not isinstance(record, dict):
                raise RuntimeError(f"list_key_values returned a non-dict record for namespace {action_namespace!r}: {record!r}")
            key = record.get("key")
            if not isinstance(key, str):
                raise RuntimeError(f"list_key_values returned a record without a string key for namespace {action_namespace!r}: {record!r}")
            variables[key] = record.get("value")

        return variables

    def _apply_template_functions(self, text: str, action: QueuedActionProtocol) -> str:
        from ananta.core.contexts.action_contexts import TemplateFunctionContext

        if not action.flow_id:
            raise FrameworkError(
                message="Template functions require flow_id but none available",
                error_code="action_processor.template_function_missing_flow_id",
                details={"action_id": action.id, "process_key": action.process_key},
            )

        function_pattern = r"<<<:((service_interface|plugin)::[^>]*?)>>>"
        function_matches = re.finditer(function_pattern, text)

        replacements: list[tuple[str, str]] = []
        for match_obj in function_matches:
            full_match = match_obj.group(0)
            inner_match = match_obj.group(1)
            replacements.append((full_match, inner_match))

        template_context = TemplateFunctionContext(
            action_id=action.id,
            process_key=action.process_key,
            session_id=action.session_id,
            flow_id=action.flow_id,
            app_home=self.app_home,
            context_id=action.context_id,
            local_variables={},
            global_variables={},
        )

        for full_pattern, match in reversed(replacements):
            resolved_value = self.template_registry.execute_function(match, template_context)
            text = text.replace(full_pattern, str(resolved_value))

        return text
