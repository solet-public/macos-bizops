"""Result storage and placeholder resolution against the ExecutionContext."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ananta.core.actions.registered_operations import OPAQUE_RELAY_PROCESS_KEYS
from ananta.core.orchestration import placeholder_utils
from ananta.error_handling import FrameworkError

if TYPE_CHECKING:
    from ananta.core.actions.action_processor import QueuedActionProtocol
    from ananta.core.actions.action_services import ActionServices

# Not __name__: log level, handlers and printed name stay the processor's.
logger = logging.getLogger("ananta.core.actions.action_processor")


class ActionResults:
    """Reads and writes the flow's ExecutionContext for an action."""

    def __init__(self, services: ActionServices) -> None:
        self._services = services

    def store_result_in_context(self, action: QueuedActionProtocol, result: dict[str, object]) -> None:
        if not self._services.execution_context_manager:
            raise FrameworkError(
                message="Result storage requires execution_context_manager",
                error_code="action_processor.store_result_missing_context_manager",
                details={"action_id": action.id},
            )

        if not action.flow_id:
            raise FrameworkError(
                message="Result storage requires flow_id",
                error_code="action_processor.store_result_missing_flow_id",
                details={"action_id": action.id},
            )

        context = self._services.execution_context_manager.get_context(action.flow_id)
        if not context:
            raise FrameworkError(
                message=f"ExecutionContext not found for flow_id={action.flow_id}",
                error_code="action_processor.store_result_context_not_found",
                details={"action_id": action.id, "flow_id": action.flow_id},
            )

        schema = self._get_return_value_schema(action.process_key)
        schema_dict = self._convert_schema_to_dict(schema)

        context.store_result(
            step_id=action.id,
            result=self._build_execution_context_payload(result, schema_dict),
            schema=schema_dict,
        )

    def resolve_placeholders(self, arguments: dict[str, object], action: QueuedActionProtocol) -> dict[str, object]:
        if action.process_key in OPAQUE_RELAY_PROCESS_KEYS:
            return arguments

        if not self._services.execution_context_manager:
            raise FrameworkError(
                message="Placeholder resolution requires execution_context_manager",
                error_code="action_processor.placeholder_missing_context_manager",
                details={"action_id": action.id},
            )

        if not action.flow_id:
            raise FrameworkError(
                message="Placeholder resolution requires flow_id",
                error_code="action_processor.placeholder_missing_flow_id",
                details={"action_id": action.id},
            )

        context = self._services.execution_context_manager.get_context(action.flow_id)
        if not context:
            raise FrameworkError(
                message=f"ExecutionContext not found for flow_id={action.flow_id}",
                error_code="action_processor.placeholder_context_not_found",
                details={"action_id": action.id, "flow_id": action.flow_id},
            )

        resolved = placeholder_utils.replace_placeholders_recursive(arguments, context, stop_at_action_boundary=True)
        if not isinstance(resolved, dict):
            raise FrameworkError(
                message=f"Placeholder resolution returned invalid type: {type(resolved)}",
                error_code="action_processor.placeholder_invalid_result_type",
                details={"action_id": action.id, "result_type": str(type(resolved))},
            )
        return resolved

    def _convert_schema_to_dict(self, schema: object) -> dict[str, object] | None:
        to_dict_method = getattr(schema, "to_dict", None)
        if callable(to_dict_method):
            result = to_dict_method()
            if isinstance(result, dict):
                return result
            return None
        return schema if isinstance(schema, dict) else None

    def _get_return_value_schema(self, process_key: str) -> dict[str, object] | None:
        try:
            get_process_method = self._services.discovery_service.get_process_by_key  # type: ignore[union-attr]
            process_data = get_process_method(process_key)

            if not process_data:
                return None

            if not isinstance(process_data, dict):
                logger.error(f"ActionProcessor: process_data is not dict: {type(process_data)}")
                return None

            schema = process_data.get("return_value_schema")
            if schema:
                if isinstance(schema, dict):
                    return schema
                else:
                    return schema  # type: ignore[no-any-return]
            else:
                return None

        except Exception as e:
            logger.error(f"ActionProcessor: Error getting schema for {process_key}: {e}")
            return None

    def _build_execution_context_payload(
        self,
        action_result: dict[str, object],
        schema: dict[str, object] | None,
    ) -> dict[str, object]:
        data_value = action_result.get("data", {})
        if isinstance(data_value, dict):
            data_dict: dict[str, object] = dict(data_value)
        else:
            data_dict = {"result": data_value}

        payload: dict[str, object] = dict(data_dict)
        payload.setdefault("data", data_value if isinstance(data_value, dict) else data_dict)

        if not schema:
            return payload

        properties = schema.get("properties")
        if not isinstance(properties, dict):
            return payload

        for prop_name in properties.keys():
            if prop_name in payload:
                continue
            if prop_name in action_result:
                payload[prop_name] = action_result[prop_name]

        return payload
