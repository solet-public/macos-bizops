import json
import logging
import re
from collections.abc import Callable
from typing import Protocol, cast

from ananta.core.contexts.action_contexts import TemplateFunctionContext
from ananta.core.domain.types import ActionResult
from ananta.core.templates.template_exceptions import (
    TemplateFunctionError,
    UnknownTemplateFunctionError,
)
from ananta.interfaces.state_service_protocol import StateServiceProtocol

__all__ = [
    "PluginManagerProtocol",
    "PluginProtocol",
    "StateAwarePluginProtocol",
    "StateServiceProtocol",
    "TemplateFunctionRegistry",
]

logger = logging.getLogger(__name__)


class StateAwarePluginProtocol(Protocol):
    """Protocol for plugins that can receive state service injection."""

    def set_state_service(self, state_service: "StateServiceProtocol") -> None: ...


class PluginProtocol(Protocol):
    """Protocol for Plugin interface used by template functions."""

    def supports_template_functions(self) -> bool: ...

    def execute_template_function(self, function_name: str, args: str, context: TemplateFunctionContext) -> str: ...


class PluginManagerProtocol(Protocol):
    """Protocol for PluginManager interface used by template functions."""

    plugins: dict[str, object]

    def get_plugin(self, plugin_name: str) -> object: ...


class TemplateFunctionRegistry:
    def __init__(
        self,
        state_service: StateServiceProtocol | None = None,
        plugin_manager: PluginManagerProtocol | None = None,
    ):
        self.state_service = state_service
        self.plugin_manager = plugin_manager

        # Initialize StateAware plugins for template functions
        if plugin_manager and state_service:
            for plugin_name, plugin in plugin_manager.plugins.items():
                if hasattr(plugin, "set_state_service") and callable(getattr(plugin, "set_state_service", None)):
                    try:
                        # Runtime-verified via hasattr check above
                        state_aware_plugin = cast(StateAwarePluginProtocol, plugin)
                        state_aware_plugin.set_state_service(state_service)
                    except Exception as e:
                        logger.error(f"Failed to initialize plugin '{plugin_name}' with state service: {e}")
        else:
            pass

    def execute_function(self, func_call: str, context: TemplateFunctionContext) -> str:
        """Execute a template function with typed context.

        Args:
            func_call: The function call string (e.g., "function_name(args)")
            context: Typed context with required flow_id and other execution data

        Returns:
            The result of the function execution as a string
        """
        name: str = "unknown"
        args: str = func_call
        try:
            name, args = self._parse_function_call(func_call)

            # Check if this is a process registry key format: provider_type::provider::function
            if "::" in name:
                return self._execute_process_function(name, args, context)

            # No plain function names are offered.
            raise UnknownTemplateFunctionError(name, [])

        except (UnknownTemplateFunctionError, TemplateFunctionError):
            raise
        except Exception as e:
            raise TemplateFunctionError(
                function_name=name,
                function_args=args,
                error_message=str(e),
            ) from e

    def _parse_function_call(self, func_call: str) -> tuple[str, str]:
        if func_call.startswith(":"):
            func_call = func_call[1:]

        match = re.match(r"^([a-zA-Z_][a-zA-Z0-9_:]*)\((.*)\)$", func_call, re.DOTALL)
        if not match:
            raise TemplateFunctionError(
                function_name="unknown",
                function_args=func_call,
                error_message=f"Invalid function call syntax: {func_call}. Expected: function_name(arguments)",
            )

        function_name = match.group(1)
        arguments = match.group(2)

        return function_name, arguments

    # Dispatch table: service provider name → method name for service_interface providers
    _SERVICE_DISPATCH: dict[str, str] = {
        "flow_service": "_execute_flow_service_function",
    }

    def _execute_process_function(self, process_key: str, args: str, context: TemplateFunctionContext) -> str:
        provider_type, provider, function_name = self._parse_process_key(process_key, args)

        logger.debug(f"TEMPLATE_FUNCTION_PROCESS: provider_type='{provider_type}', provider='{provider}', function_name='{function_name}'")

        if provider_type == "service_interface":
            method_name = self._SERVICE_DISPATCH.get(provider)
            if method_name is None:
                raise TemplateFunctionError(
                    function_name=process_key,
                    function_args=args,
                    error_message=f"Template execution not yet implemented for provider: {provider_type}::{provider}",
                )
            method: Callable[[str, str, str, TemplateFunctionContext], str] = getattr(
                self,
                method_name,
            )
            return method(process_key, function_name, args, context)

        if provider_type == "plugin":
            return self._execute_plugin_template_function(process_key, provider, function_name, args, context)

        raise TemplateFunctionError(
            function_name=process_key,
            function_args=args,
            error_message=f"Template execution not yet implemented for provider: {provider_type}::{provider}",
        )

    def _parse_process_key(self, process_key: str, args: str) -> tuple[str, str, str]:
        """Parse process key into provider_type, provider, and function_name components."""
        try:
            provider_type, provider, function_name = process_key.split("::", 2)
            return provider_type, provider, function_name
        except ValueError as e:
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message=f"Invalid process key format: '{process_key}'",
            ) from e

    def _execute_flow_service_function(self, process_key: str, function_name: str, args: str, context: TemplateFunctionContext) -> str:
        """Execute flow service template functions using state_service."""
        if not self.state_service:
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message="State service not available for flow service template function execution",
            )

        # Resolve template variables in args (e.g., FLOW_ID -> actual flow_id)
        resolved_args = self._resolve_template_variables_in_args(args, context)

        if function_name == "get_flow_input_for_presentation":
            return self._execute_get_flow_input_for_presentation(process_key, resolved_args, context)
        else:
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message=f"Flow service function '{function_name}' not supported in templates",
            )

    def _execute_get_flow_input_for_presentation(self, process_key: str, args: str, context: TemplateFunctionContext) -> str:
        """Execute get_flow_input_for_presentation: the input of the flow record, without attachments.

        Used in result/error presentation prompts to prevent LLM from confusing
        input attachments with output attachments.
        """
        if not self.state_service:
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message="State service not available",
            )

        flow_id = context.flow_id
        logger.debug(f"TEMPLATE_FLOW: Querying flow input for presentation, flow_id={flow_id}")

        try:
            result = self.state_service.read_state(
                namespace="core",
                query={"table": "flows", "filters": {"id": flow_id}},
            )
            return self._extract_user_input_from_flow_result_for_presentation(result, flow_id)

        except Exception as e:
            logger.error(f"TEMPLATE_FLOW: Error querying flow {flow_id}: {e}")
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message=f"Error querying flow {flow_id}: {e}",
            ) from e

    def _extract_user_input_from_flow_result_for_presentation(self, result: ActionResult, flow_id: str) -> str:
        """Extract user input from flow result, excluding attachments.

        Intentionally excludes attachments to prevent LLM confusion in result/error
        presentation prompts.
        """
        flow_record = self._validate_and_get_flow_record(result, flow_id)
        if flow_record is None:
            return ""

        trigger_data = self._parse_trigger_data(flow_record.get("trigger_data", {}))
        user_input = trigger_data.get("user_input") or trigger_data.get("input") or ""

        # Return only original_input, never attachments
        flow_input_data: dict[str, object] = {"original_input": str(user_input)}
        self._inject_io_metadata(trigger_data, flow_input_data)
        return json.dumps(flow_input_data)

    def _validate_and_get_flow_record(self, result: ActionResult, flow_id: str) -> dict[str, object] | None:
        """Validate flow result and extract flow record."""
        action_status = str(result.get("action_status", "")).lower()
        if action_status != "completed":
            logger.error(f"TEMPLATE_FLOW: Flow query failed for {flow_id} (status={action_status})")
            return None

        data = result.get("data", {})
        records = data.get("records", [])
        if not records or not isinstance(records, list):
            logger.error(f"TEMPLATE_FLOW: No flow record found for {flow_id}")
            return None

        flow_record = records[0]
        if not isinstance(flow_record, dict):
            logger.error(f"TEMPLATE_FLOW: Malformed flow record for {flow_id}")
            return None

        return flow_record

    @staticmethod
    def _inject_io_metadata(
        trigger_data: dict[str, object],
        flow_input_data: dict[str, object],
    ) -> None:
        """Inject IO source metadata from trigger_data into the flow_input dict.

        Adds source_namespace, source, sender_name, and session_id when present
        in trigger_data.  These fields are used by the inference plugin to build
        event metadata for context event trailers (namespace, source/destination,
        session_id, posted_at).
        """
        source_namespace = trigger_data.get("source_namespace", "")
        if source_namespace:
            flow_input_data["source_namespace"] = str(source_namespace)
        source = trigger_data.get("source", "")
        if source:
            flow_input_data["source"] = str(source)
        sender_name = trigger_data.get("sender_name", "")
        if sender_name:
            flow_input_data["sender_name"] = str(sender_name)
        session_id = trigger_data.get("session_id", "")
        if session_id:
            flow_input_data["session_id"] = str(session_id)

    def _parse_trigger_data(self, trigger_data_raw: object) -> dict[str, object]:
        """Parse trigger_data from raw value (may be JSON string or dict)."""
        if isinstance(trigger_data_raw, dict):
            return trigger_data_raw
        if isinstance(trigger_data_raw, str):
            try:
                parsed = json.loads(trigger_data_raw)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        return {}

    def _execute_plugin_template_function(
        self,
        process_key: str,
        provider: str,
        function_name: str,
        args: str,
        context: TemplateFunctionContext,
    ) -> str:
        """Execute plugin template functions with validation and error handling.

        Note: Plugin interface still uses dict context (P1 task to update).
        We convert the typed context to dict for plugin calls.
        """
        if not self.plugin_manager:
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message="Plugin manager not available for template function execution",
            )

        plugin = self.plugin_manager.get_plugin(provider)
        if not plugin:
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message=f"Plugin '{provider}' not found",
            )

        # Type narrow plugin to ensure it has template function support
        if not hasattr(plugin, "supports_template_functions") or not callable(getattr(plugin, "supports_template_functions", None)):
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message=f"Plugin '{provider}' does not implement template function protocol",
            )

        # Cast to PluginProtocol after validation
        typed_plugin: PluginProtocol = plugin  # type: ignore[assignment]
        supports_templates: bool = typed_plugin.supports_template_functions()
        if not supports_templates:
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message=f"Plugin '{provider}' does not support template functions",
            )

        # Type narrow plugin to ensure it has execute_template_function method
        if not hasattr(plugin, "execute_template_function") or not callable(getattr(plugin, "execute_template_function", None)):
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message=f"Plugin '{provider}' does not implement execute_template_function method",
            )

        try:
            logger.debug(f"TEMPLATE_FUNCTION_EXECUTE: Calling {provider}.execute_template_function('{function_name}', '{args}')")

            resolved_args = self._resolve_template_variables_in_args(args, context)
            logger.debug(f"TEMPLATE_FUNCTION_ARGS_RESOLVED: '{args}' -> '{resolved_args}'")

            # Pass typed context directly to plugin
            result: str = typed_plugin.execute_template_function(function_name, resolved_args, context)
            logger.debug(f"TEMPLATE_FUNCTION_RESULT: {provider}::{function_name} returned: {str(result)[:100]}...")
            return result
        except NotImplementedError as e:
            raise TemplateFunctionError(function_name=process_key, function_args=args, error_message=str(e)) from e
        except Exception as e:
            logger.error(f"TEMPLATE_FUNCTION_ERROR: Plugin '{provider}' function '{function_name}' failed: {str(e)}")
            raise TemplateFunctionError(
                function_name=process_key,
                function_args=args,
                error_message=f"Plugin template function execution failed: {str(e)}",
            ) from e

    def _resolve_template_variables_in_args(self, args: str, context: TemplateFunctionContext) -> str:
        """Resolve template variables like SESSION_ID, FLOW_ID in function arguments.

        Uses typed context attributes directly - no dict access needed.
        IMPORTANT: Placeholders are UPPERCASE (SESSION_ID, FLOW_ID) and must NOT be
        matched case-insensitively, because parameter names like 'session_id=' would
        also match.
        """
        resolved_args = self._resolve_session_id_placeholder(args, context)
        resolved_args = self._resolve_flow_id_placeholder(resolved_args, context)
        return resolved_args

    def _resolve_session_id_placeholder(self, args: str, context: TemplateFunctionContext) -> str:
        """Replace uppercase SESSION_ID placeholder with actual session_id from typed context."""
        session_id_pattern = re.compile(r"\bSESSION_ID\b")
        if not session_id_pattern.search(args):
            return args

        # Use typed context attribute directly
        if not context.session_id:
            return args

        return session_id_pattern.sub(context.session_id, args)

    def _resolve_flow_id_placeholder(self, args: str, context: TemplateFunctionContext) -> str:
        """Replace uppercase FLOW_ID placeholder with actual flow_id from typed context.

        Note: flow_id is required in TemplateFunctionContext, so this should always succeed.
        """
        flow_id_pattern = re.compile(r"\bFLOW_ID\b")
        if not flow_id_pattern.search(args):
            return args

        # Use typed context attribute directly - flow_id is required
        return flow_id_pattern.sub(context.flow_id, args)
