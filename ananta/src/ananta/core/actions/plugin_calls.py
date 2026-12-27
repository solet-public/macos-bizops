"""Calls to plugin methods."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ananta.core.runtime.loop_invariant import record_handler_entry
from ananta.core.state.execution_token_context import action_execution_context

if TYPE_CHECKING:
    from ananta.core.actions.action_call_context import ActionCallContext
    from ananta.core.actions.action_output import ActionOutput
    from ananta.core.actions.action_processor import QueuedActionProtocol
    from ananta.core.actions.action_services import ActionServices
    from ananta.core.actions.registered_admission import RegisteredAdmission
    from ananta.services.state_service import StateService


class PluginCalls:
    """Runs a plugin action and enforces the plugin result contract."""

    def __init__(self, services: ActionServices, admission: RegisteredAdmission, call_context: ActionCallContext, output: ActionOutput) -> None:
        self._services = services
        self._admission = admission
        self._call_context = call_context
        self._output = output

    def execute_plugin_action(
        self,
        provider: str,
        method_name: str,
        arguments: dict[str, object],
        action: QueuedActionProtocol,
    ) -> dict[str, object]:
        plugin = self._services.plugin_manager.get_plugin(provider)
        if not plugin:
            return {"success": False, "error": f"Plugin '{provider}' not found"}

        result: object = self._admission.admit_registered_owner(plugin, method_name, arguments, action, allow_unselected=True)
        if result is None:
            result = self.execute_plugin_method(plugin, method_name, arguments, action)

        if not isinstance(result, dict):
            raise RuntimeError(f"PLUGIN CONTRACT VIOLATION: Plugin '{provider}.{method_name}' must return dict, got {type(result).__name__}")

        required_fields = ["action_status", "data", "actions", "error", "timestamp"]
        missing_fields = [f for f in required_fields if f not in result]

        if missing_fields:
            raise RuntimeError(f"PLUGIN CONTRACT VIOLATION: Plugin '{provider}.{method_name}' missing required fields: {missing_fields}. Required: {required_fields}")

        if not isinstance(result["data"], dict):
            raise RuntimeError(f"PLUGIN CONTRACT VIOLATION: Plugin '{provider}.{method_name}' field 'data' must be dict, got {type(result['data']).__name__}")

        if not isinstance(result["actions"], list):
            raise RuntimeError(f"PLUGIN CONTRACT VIOLATION: Plugin '{provider}.{method_name}' field 'actions' must be list, got {type(result['actions']).__name__}")

        self._output.handle_plugin_post_message_output(provider, method_name, result, action)

        return result

    def execute_plugin_method(
        self,
        plugin: object,
        method_name: str,
        arguments: dict[str, object],
        action: QueuedActionProtocol,
    ) -> object:
        # A typed ABC contract takes the verb's name; its ``(params, state)`` dispatch
        # wrapper is then the decorated ``<verb>_action``, which is preferred.
        action_wrapper_name = f"{method_name}_action"
        wrapper_candidate = getattr(plugin, action_wrapper_name, None)
        if wrapper_candidate is not None and hasattr(wrapper_candidate, "_platform_process_metadata"):
            method_name = action_wrapper_name

        method = getattr(plugin, method_name)

        self.setup_plugin_context(plugin, action)

        params = arguments
        state: dict[str, object] = {
            "session_id": action.session_id,
            "flow_id": action.flow_id,
        }
        if action.context_id:
            state["context_id"] = action.context_id

        self._call_context.lift_inference_vertex_identity(state, action)

        # Slice-C §6.1: the principal a verb may trust; caller params are spoofable.
        state["call_context"] = self._call_context.build_call_context(action)

        flow_token_id = getattr(action, "flow_token_id", None)

        # FRG: a job created inside this scope records the action's flow token.
        with action_execution_context(flow_token_id):
            record_handler_entry(action.process_key, "handler")
            result = method(params=params, state=state)

        return result

    def setup_plugin_context(self, plugin: object, action: QueuedActionProtocol) -> None:
        if hasattr(plugin, "set_state_service") and self._services.state_service:
            wrapped_service = self._create_state_service_wrapper()
            self._inject_service_if_supported(plugin, "set_state_service", wrapped_service, "state_service")

        self._inject_service_if_supported(plugin, "set_action_factory", self._services.action_factory, "action_factory")
        self._inject_service_if_supported(plugin, "set_discovery_service", self._services.discovery_service, "discovery_service")

        setter = getattr(plugin, "set_session_context", None)
        if callable(setter):
            session_context: dict[str, object] = {
                "session_id": action.session_id,
                "flow_id": action.flow_id,
                "action_id": action.id,
            }
            if action.context_id:
                session_context["context_id"] = action.context_id
            setter(session_context)

    def _create_state_service_wrapper(self) -> object:
        if not self._services.state_service:
            raise RuntimeError("state_service not available for wrapping")

        outer_service = self._services.state_service

        class ActionProcessorStateService:
            def __init__(self, wrapped_service: StateService) -> None:
                self._wrapped = wrapped_service

            def __getattr__(self, name: str) -> object:
                attr = getattr(self._wrapped, name)
                if callable(attr) and name in ["write_state", "execute_sql"]:

                    def wrapper(*args: object, **kwargs: object) -> object:
                        if "calling_service" not in kwargs:
                            kwargs["calling_service"] = "ActionProcessor"
                        if "calling_namespace" not in kwargs:
                            kwargs["calling_namespace"] = "ananta.core.action_processor"
                        return attr(*args, **kwargs)

                    return wrapper
                return attr

        return ActionProcessorStateService(outer_service)

    def _inject_service_if_supported(self, plugin: object, method_name: str, service: object | None, service_name: str) -> None:
        if not hasattr(plugin, method_name) or not service:
            return

        setter = getattr(plugin, method_name)
        if callable(setter):
            setter(service)
