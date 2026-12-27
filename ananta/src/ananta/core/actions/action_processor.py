"""
ActionProcessor - Executes individual actions via the plugin system.

Simple, reliable action execution that replaces the complex trigger-based approach.

Phase 1 Enhancement: ExecutionContext integration for runtime placeholder resolution.
"""

import logging
from typing import TYPE_CHECKING, Protocol

from ananta.core.actions.action_call_context import ActionCallContext
from ananta.core.actions.action_output import ActionOutput
from ananta.core.actions.action_results import ActionResults
from ananta.core.actions.action_services import ActionServices
from ananta.core.actions.argument_preparation import ArgumentPreparation
from ananta.core.actions.plugin_calls import PluginCalls
from ananta.core.actions.registered_admission import RegisteredAdmission
from ananta.core.actions.registered_operations import deferred_registered_action
from ananta.core.actions.service_calls import ServiceCalls
from ananta.core.domain.enums import ActionStatus
from ananta.core.plugins.plugin_manager import PluginManager
from ananta.core.state.async_job_manager import AsyncJobManager, RegisteredCompletion, registered_action_context
from ananta.core.state.execution_token_context import action_execution_context
from ananta.core.state.registered_job_operations import THINKING_REGISTERED_OPERATIONS
from ananta.services.state_service import StateService

if TYPE_CHECKING:
    from ananta.core.orchestration.execution_context import ExecutionContextManager


class IOInterfaceRegistryProtocol(Protocol):
    """Protocol for IOInterfaceRegistry used for IO plugin detection."""

    def is_registered(self, namespace: str) -> bool:
        """Check if namespace is a registered IO interface plugin."""
        ...


logger = logging.getLogger(__name__)


class ActionRecorderProtocol(Protocol):
    """Protocol for action recorder interface."""

    def update_action_result(self, action_id: str, result: dict[str, object]) -> None:
        """Update action result in database."""
        ...


class OrchestratorProtocol(Protocol):
    """Protocol for Orchestrator interface - enables service-agnostic architecture."""

    @property
    def APP_HOME(self) -> str:  # noqa: N802
        """Application home directory."""
        ...

    @property
    def action_recorder(self) -> ActionRecorderProtocol | None:
        """Action recorder for correlation tracking."""
        ...

    def get_service(self, service_name: str) -> object | None:
        """Get service instance by name."""
        ...


class InferenceServiceProtocol(Protocol):
    """Protocol for InferenceService interface.

    Note: process_inference_request was removed per no-back-compat policy.
    Use process_error or process_results instead.
    """


# Protocol for action parameter type to avoid circular imports
class QueuedActionProtocol(Protocol):
    """Protocol for queued action objects."""

    id: str
    process_key: str
    parameters: str
    created_at: str
    session_id: str | None
    flow_id: str | None
    context_id: str | None  # Platform context ID for OUTPUT event correlation
    result_processor: str | None
    template_namespace: str | None
    flow_token_id: str | None
    # W-VAULT-INTERFACE-EXTEND (P0 Tier 1): plugin-originated enqueue paths
    # stamp the submitting plugin's identity here. External / operator MCP
    # calls leave None and the principal_kind derives from the
    # authenticated_principal injected via state. CallContext.calling_plugin
    # is NEVER inferred from the process key's provider.
    source_plugin: str | None


class ActionProcessor:
    """
    Processes individual actions by executing them via the plugin system.

    Much simpler than the previous trigger-based execution.
    """

    def __init__(
        self,
        plugin_manager: PluginManager,
        state_service: StateService | None = None,
        action_factory: object | None = None,
        discovery_service: object | None = None,
        execution_context_manager: "ExecutionContextManager | None" = None,
        blob_storage_service: object | None = None,
        orchestrator: OrchestratorProtocol | None = None,
        process_registry: dict[str, object] | None = None,
        app_home: str | None = None,
        io_interface_registry: "IOInterfaceRegistryProtocol | None" = None,
    ) -> None:
        """Initialize ActionProcessor with service-agnostic architecture.

        Services (inference, embedding, vector) are resolved dynamically via
        orchestrator.get_service() instead of being passed as constructor parameters.

        Args:
            app_home: Application home directory. Injected via DI, never read from os.environ.
        """
        self.services = ActionServices(
            plugin_manager=plugin_manager,
            state_service=state_service,
            action_factory=action_factory,
            discovery_service=discovery_service,
            execution_context_manager=execution_context_manager,
            blob_storage_service=blob_storage_service,
            orchestrator=orchestrator,
            process_registry=process_registry or {"processes": {}},
            app_home=app_home,
            io_interface_registry=io_interface_registry,
        )
        self.arguments = ArgumentPreparation(self.services)
        self.call_context = ActionCallContext(self.services)
        self.results = ActionResults(self.services)
        self.output = ActionOutput(self.services, self.call_context)
        self.service_calls = ServiceCalls(self.services, self.call_context, self.output)
        self.admission = RegisteredAdmission(self.services, self.arguments, self.results, self.call_context, self.service_calls)
        self.plugin_calls = PluginCalls(self.services, self.admission, self.call_context, self.output)

    def execute_action(self, action: QueuedActionProtocol) -> dict[str, object]:
        """Execute a queued action and return the result."""
        try:
            provider_type, provider, method_name = self._parse_process_key(action.process_key)

            if provider_type == "service_interface" and provider == "thinking_service" and method_name in THINKING_REGISTERED_OPERATIONS:
                return self.admission.admit_thinking_action(method_name, action)

            result = self._execute_action_body(provider_type, provider, method_name, action)

            error_value = result.get("error")
            if error_value:
                data = result.get("data")
                return {"success": False, "error": error_value, **({"data": data} if data else {})}

            self.results.store_result_in_context(action, result)
            # Inject action_status="completed" as the canonical success
            # marker. ``**result`` comes last so a service that explicitly
            # sets its own action_status keeps that value (e.g. a service
            # returning {"action_status": "error", ...} as a soft failure).
            # The default exists so service-interface methods that return a
            # plain payload dict — e.g. ``register_source`` returning
            # {"source_id", "outcome"} — pass the result-contract validator
            # at ``contracts.py:_check_result_status_completed`` instead of
            # tripping ``result_status_not_completed`` on a missing field.
            # Without this default, every service method that doesn't
            # hand-wrap an ActionResult envelope explodes at the validator
            # boundary (2026-05-31: ledger boot cascade traced here).
            return {
                "success": True,
                "action_status": ActionStatus.COMPLETED.value,
                **result,
            }

        except Exception as e:
            logger.error(f"Error executing action {action.id}: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    def _execute_action_body(self, provider_type: str, provider: str, method_name: str, action: QueuedActionProtocol) -> dict[str, object]:
        if deferred_registered_action(provider_type, provider, method_name):
            if provider in {"knowledge_service", "vault_service"}:
                return {"knowledge_service": self.admission.admit_knowledge_action, "vault_service": self.admission.admit_vault_action}[provider](method_name, action)
            if provider in {"quality_service", "repo_service"}:
                return self.admission.admit_registered_dev_surface(provider, method_name, action)
            if provider == "plugin_schema_service":
                return self.admission.admit_registered_schema(method_name, action)
            return self.admission.admit_deferred_scheduler(provider_type, provider, method_name, action)
        if self.admission.defers_owned_service_arguments(action.process_key):
            with action_execution_context(action.flow_token_id):
                return self._execute_by_provider_type(provider_type, provider, method_name, {}, action)
        arguments = self.arguments.prepare_arguments(action)
        if arguments is None:
            return {"error": "Failed to parse action parameters"}
        resolved = self.results.resolve_placeholders(arguments, action)
        if isinstance(resolved, str):
            return {"error": resolved}
        with action_execution_context(action.flow_token_id):
            return self._execute_by_provider_type(provider_type, provider, method_name, resolved, action)

    def _execute_by_provider_type(
        self,
        provider_type: str,
        provider: str,
        method_name: str,
        arguments: dict[str, object],
        action: QueuedActionProtocol,
    ) -> dict[str, object]:
        """Execute action based on provider type."""
        with registered_action_context(action.id, action.flow_id, action.session_id):
            return self._execute_registered_provider(provider_type, provider, method_name, arguments, action)

    def _execute_registered_provider(self, provider_type: str, provider: str, method_name: str, arguments: dict[str, object], action: QueuedActionProtocol) -> dict[str, object]:
        if provider_type == "service_interface":
            admitted = self.admission.execute_selected_service(provider, method_name, arguments, action)
            if admitted is not None:
                return admitted
        elif provider_type == "plugin" and provider == "postgres_state_management_plugin" and method_name == "execute_sql":
            return self.admission.admit_registered_owner(self.services.plugin_manager.get_plugin(provider), method_name, arguments, action)
        if provider_type == "plugin":
            return self.plugin_calls.execute_plugin_action(provider, method_name, arguments, action)
        if provider_type == "service_interface":
            return self.service_calls.execute_service_interface_action(provider, method_name, arguments, action)
        return {"success": False, "error": f"Unsupported provider_type '{provider_type}'"}

    def _parse_process_key(self, process_key: str) -> tuple[str, str, str]:
        """
        Parse process_key format: 'provider_type::provider::method_name'
        Supports both 'plugin::plugin_name::method_name' and 'service_interface::service_name::method_name'

        Returns:
            (provider_type, provider, method_name)
        """
        parts = process_key.split("::")
        if len(parts) != 3:
            raise ValueError(f"Invalid process_key format: {process_key} - expected 'provider_type::provider::method_name'")

        provider_type, provider, method_name = parts

        # Validate provider_type is supported
        if provider_type not in ["plugin", "service_interface"]:
            raise ValueError(f"Invalid provider_type '{provider_type}' in process_key: {process_key} - must be 'plugin' or 'service_interface'")

        return provider_type, provider, method_name

    def bind_registered_completion_handler(self, handler: RegisteredCompletion) -> None:
        manager = getattr(self.services.orchestrator, "async_job_manager", None)
        if isinstance(manager, AsyncJobManager):
            manager.set_registered_completion_handler(handler)
