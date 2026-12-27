"""The parts every other service stands on: configuration, plugins, state, jobs and blobs."""

import logging
from typing import Protocol

from ananta.core.config.config_manager import ConfigManager, get_config
from ananta.core.plugins.plugin_manager import PluginManager
from ananta.core.state.async_job_manager import AsyncJobManager
from ananta.core.state.state_manager import StateManager
from ananta.error_handling import FrameworkError
from ananta.services.blob_storage_service import BlobStorageService
from ananta.services.state_service import StateService

logger = logging.getLogger(__name__)


class ServiceBindingsProtocol(Protocol):
    """Protocol for ServiceBindings to avoid circular imports."""

    def get_plugin_name(self, service_name: str) -> str | None: ...


class OrchestratorProtocol(Protocol):
    """Protocol for orchestrator reference with service resolution."""

    service_bindings: ServiceBindingsProtocol
    plugin_manager: PluginManager | None

    def get_service(self, service_name: str) -> object | None:
        """Get service instance by name."""
        ...


class ServiceFoundation:
    """Filled by the service manager, one part after the other."""

    def __init__(self) -> None:
        self.config: ConfigManager | None = None
        self.app_home: str | None = None
        self.plugin_manager: PluginManager | None = None
        self.state_service: StateService | None = None
        self.state_manager: StateManager[dict[str, object]] | None = None
        self.async_job_manager: AsyncJobManager | None = None
        self.blob_storage_service: BlobStorageService | None = None

    def initialize_configuration(self) -> None:
        """Initialize configuration with fail-fast error handling."""
        logger.debug("ServiceManager: Initializing configuration")
        try:
            self.config = get_config()
            self.app_home = self.config.APP_HOME
        except Exception as config_error:
            logger.error(f"ServiceManager: get_config() failed: {config_error}")
            raise FrameworkError(
                message=f"ServiceManager failed during config initialization: {config_error}",
                error_code="SERVICE_MANAGER_CONFIG_INIT_FAILED",
                details={
                    "original_error": str(config_error),
                    "initialization_phase": "initialize_configuration",
                    "fix_required": "Call initialize_config() before ServiceManager creation",
                },
                original_error=config_error,
                severity="CRITICAL",
            ) from config_error

    def initialize_plugin_system(self, orchestrator_ref: OrchestratorProtocol) -> None:
        """Initialize plugin system - use existing PluginManager from orchestrator.

        CRITICAL: The orchestrator already created a PluginManager during startup sequence.
        We MUST reuse that exact instance to ensure all plugins have services injected properly.
        Creating a new PluginManager here would create duplicate plugin instances that don't
        have services injected, causing failures when plugins try to use those services.
        """

        # Use the PluginManager that was already created by startup_sequence._init_plugin_manager()
        if not hasattr(orchestrator_ref, "plugin_manager") or orchestrator_ref.plugin_manager is None:
            raise RuntimeError("PluginManager not found on orchestrator. Ensure startup_sequence._init_plugin_manager() runs before ServiceManager initialization.")

        self.plugin_manager = orchestrator_ref.plugin_manager

        # CRITICAL: Prepare all plugins for readiness BEFORE schema initialization
        # This ensures StateAwarePlugins like default_inference_plugin can initialize
        # their providers and return schema definitions
        from ananta.core.plugins.capabilities import is_lifecycle_managed, is_service_provider

        readiness_results = self.plugin_manager.prepare_all_plugins_for_readiness()

        # Check readiness excluding lifecycle-managed and service provider plugins
        unready_plugins = []
        for plugin_name, plugin in self.plugin_manager.plugins.items():
            # Skip lifecycle-managed plugins - they're started by startup sequence
            if is_lifecycle_managed(plugin):
                continue
            # Skip service providers - they're validated during service wrapper creation
            if is_service_provider(plugin):
                continue
            if not plugin.is_ready():
                unready_plugins.append(plugin_name)

        if unready_plugins:
            logger.error(f"ServiceManager: Not all non-service plugins ready: {unready_plugins}")
            raise RuntimeError(f"Not all non-service plugins are ready for operation: {unready_plugins}. Readiness results: {readiness_results}")
        logger.debug("ServiceManager: All non-service plugins ready (service plugins will be started during runtime)")

    def initialize_state_services(self, orchestrator_ref: OrchestratorProtocol) -> None:
        """Initialize state services.

        CRITICAL: We MUST reuse the existing StateService from the orchestrator.
        The orchestrator's StateService already has the SchemaManager set (from _initialize_schemas).
        Creating a new StateService would lose the SchemaManager reference, causing id_prefix
        lookups to fail with 'schema_manager is None' errors.
        """
        logger.debug("ServiceManager: Initializing state services")
        try:
            # CRITICAL: Reuse the existing StateService from orchestrator
            # It already has SchemaManager wired up from _initialize_schemas step
            existing_state_service = orchestrator_ref.get_service("state_service")
            if existing_state_service is None:
                raise ValueError("StateService not found on orchestrator. Ensure startup_sequence._create_state_service_wrapper() runs before ServiceManager.")

            # Type-safe assignment - get_service returns object, we need StateService
            if not isinstance(existing_state_service, StateService):
                raise TypeError(f"Expected StateService, got {type(existing_state_service).__name__}")

            self.state_service = existing_state_service

            self.state_manager = StateManager()

            logger.debug("ServiceManager: State services initialized successfully")
        except Exception as e:
            logger.error(f"ServiceManager: Failed to initialize state services: {e}")
            raise

    def initialize_job_manager_and_blob_storage(self, orchestrator_ref: OrchestratorProtocol) -> None:
        """Make the async job manager, then the blob storage service."""
        if not self.state_service:
            raise ValueError("State service must be initialized before additional services")

        # StateService implements StateServiceProtocol via structural typing
        self.async_job_manager = AsyncJobManager(self.state_service)

        if not self.app_home:
            raise ValueError("APP_HOME must be set before initializing blob storage service")
        if not self.plugin_manager:
            raise ValueError("Plugin manager must be initialized before blob storage service")
        from ananta.core.orchestration.service_bindings import ServiceName

        blob_plugin_name = orchestrator_ref.service_bindings.get_plugin_name(ServiceName.BLOB_STORAGE_SERVICE)
        self.blob_storage_service = BlobStorageService(
            plugin_manager=self.plugin_manager,
            blob_storage_plugin_name=blob_plugin_name,
            app_home=self.app_home,
        )
