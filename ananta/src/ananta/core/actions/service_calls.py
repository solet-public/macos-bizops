"""Calls to service-interface methods."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import TYPE_CHECKING

from ananta.core.runtime.loop_invariant import record_handler_entry
from ananta.core.state.execution_token_context import action_execution_context
from ananta.error_handling import FrameworkError

if TYPE_CHECKING:
    from ananta.core.actions.action_call_context import ActionCallContext
    from ananta.core.actions.action_output import ActionOutput
    from ananta.core.actions.action_processor import QueuedActionProtocol
    from ananta.core.actions.action_services import ActionServices


class ServiceCalls:
    """Resolves a service and runs one of its methods."""

    def __init__(self, services: ActionServices, call_context: ActionCallContext, output: ActionOutput) -> None:
        self._services = services
        self._call_context = call_context
        self._output = output

    def resolve_service(self, provider: str) -> object:
        if provider == "state_service":
            if not self._services.state_service:
                raise FrameworkError(f"Service '{provider}' not available")
            return self._services.state_service

        if provider == "discovery_service":
            if not self._services.discovery_service:
                raise FrameworkError(f"Service '{provider}' not available")
            return self._services.discovery_service

        if provider == "blob_storage_service":
            if not self._services.blob_storage_service:
                raise FrameworkError(f"Service '{provider}' not available")
            return self._services.blob_storage_service

        if not self._services.orchestrator:
            raise FrameworkError(f"Service '{provider}' requested but orchestrator not available")

        resolved = self._services.orchestrator.get_service(provider)
        if not resolved:
            raise FrameworkError(f"Service '{provider}' not available in orchestrator")
        return resolved

    def validate_process_registration(self, process_key: str) -> dict[str, object]:
        processes = self._services.process_registry.get("processes", {})
        if not isinstance(processes, dict):
            raise FrameworkError("Invalid process registry structure")

        if process_key not in processes:
            raise FrameworkError(f"Service method '{process_key}' not registered in process registry.")

        process_def = processes[process_key]
        if not isinstance(process_def, dict):
            raise FrameworkError(f"Invalid process definition for {process_key}")

        return process_def

    def execute_service_interface_action(
        self,
        provider: str,
        method_name: str,
        arguments: dict[str, object],
        action: QueuedActionProtocol,
    ) -> dict[str, object]:
        process_key = f"service_interface::{provider}::{method_name}"
        process_def = self.validate_process_registration(process_key)
        service = self.resolve_service(provider)

        if provider == "inference_service":
            return self._dispatch_inference_action(service, method_name, arguments, action)

        return self.execute_standard_service_method(service, provider, method_name, process_def, arguments, action)

    def _dispatch_inference_action(
        self,
        service: object,
        method_name: str,
        arguments: dict[str, object],
        action: QueuedActionProtocol,
    ) -> dict[str, object]:
        vertex_methods = {"process_error", "process_results"}
        if method_name in vertex_methods:
            return self.execute_vertex_inference(service, method_name, arguments, action)

        if method_name == "process_inference_request":
            raise FrameworkError(
                message="process_inference_request was removed - use process_error or process_results",
                error_code="action_processor.deprecated_method_removed",
                details={"method_name": method_name},
            )

        process_key = f"service_interface::inference_service::{method_name}"
        process_def = self.validate_process_registration(process_key)
        return self.execute_standard_service_method(service, "inference_service", method_name, process_def, arguments, action)

    def execute_vertex_inference(
        self,
        service: object,
        method_name: str,
        arguments: dict[str, object],
        action: QueuedActionProtocol,
        *,
        bound_method: Callable[..., object] | None = None,
    ) -> dict[str, object]:
        # Async completion handlers wrap the arguments in ``params``.
        params_candidate = arguments.get("params")
        if isinstance(params_candidate, dict) and "model" in params_candidate and "prompt" in params_candidate:
            args = params_candidate
        else:
            args = arguments
        state_dict: dict[str, object] = {
            "session_id": action.session_id,
            "flow_id": action.flow_id,
        }
        if action.context_id:
            state_dict["context_id"] = action.context_id
        method = bound_method if bound_method is not None else getattr(service, method_name)

        # Only process_error gets action_name: advancement.py then skips plan advancement.
        # inference_transaction.py reads "process_results" as flow completion when no plan is focused.
        if method_name == "process_error":
            args["action_name"] = method_name

        record_handler_entry(action.process_key, "handler")
        result = method(params=args, state=state_dict)

        if not isinstance(result, dict):
            raise FrameworkError(f"Service method 'inference_service.{method_name}' must return dict")
        return dict(result)

    def execute_standard_service_method(
        self,
        service: object,
        provider: str,
        method_name: str,
        process_def: dict[str, object],
        arguments: dict[str, object],
        action: QueuedActionProtocol,
    ) -> dict[str, object]:
        parameters_schema_raw = process_def.get("parameters", {})
        parameters_schema = parameters_schema_raw if isinstance(parameters_schema_raw, dict) else {}

        filtered_args = self._call_context.filter_and_inject_arguments(
            arguments,
            parameters_schema,
            action,
            process_def=process_def,
        )
        function_name = process_def.get("function_name")
        if not isinstance(function_name, str) or not function_name:
            raise FrameworkError(f"Service process '{provider}.{method_name}' has no function_name")
        method = getattr(service, function_name, None)
        if not callable(method):
            raise FrameworkError(f"Registered service target '{provider}.{function_name}' is not callable")
        return self.invoke_standard_service_target(method, provider, method_name, filtered_args, action)

    def invoke_standard_service_target(self, method: Callable[..., object], provider: str, method_name: str, filtered_args: dict[str, object], action: QueuedActionProtocol) -> dict[str, object]:
        with action_execution_context(action.flow_token_id):
            record_handler_entry(action.process_key, "handler")
            result = method(**filtered_args)

        # Some plugins return frozen dataclass DTOs; the dispatch contract is dict only.
        if dataclasses.is_dataclass(result) and not isinstance(result, type):
            result = dataclasses.asdict(result)

        if not isinstance(result, dict):
            raise FrameworkError(f"Service method '{provider}.{method_name}' must return dict")

        return result
