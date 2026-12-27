import logging
from pathlib import Path

from ananta.core.orchestration.correlation_managers import CorrelationManagers
from ananta.core.orchestration.service_foundation import OrchestratorProtocol, ServiceFoundation
from ananta.platform import PlatformServicesManager
from ananta.services.context_management import ContextManagementService
from ananta.services.embedding_service import EmbeddingService
from ananta.services.flow_service import FlowService
from ananta.services.inference_service import InferenceService
from ananta.services.job_service import JobService
from ananta.services.lifecycle_management_service import LifecycleManagementService
from ananta.services.scheduling_service import SchedulingService

logger = logging.getLogger(__name__)


class ServiceManager:
    """
    Manages initialization and configuration of all core services.
    Extracted from EventOrchestrator to reduce complexity.
    """

    def __init__(self, session_timeout_hours: int = 1):
        self._session_timeout_hours = session_timeout_hours

        # What everything stands on, and the correlation managers
        self.foundation = ServiceFoundation()
        self.correlation = CorrelationManagers()

        # Services to be initialized
        self.scheduling_service: SchedulingService | None = None
        self.job_service: object | None = None
        self.flow_service: object | None = None
        self.lifecycle_management_service: object | None = None
        self.context_management_service: ContextManagementService | None = None
        self.prompt_assembly_service: object | None = None
        self.plan_lifecycle_service: object | None = None
        self.wbs_lifecycle_service: object | None = None
        self.platform_services_manager: PlatformServicesManager | None = None

    def initialize_all_services(self, orchestrator_ref: OrchestratorProtocol) -> None:
        """Initialize all services in the correct dependency order."""
        logger.debug("ServiceManager: Starting service initialization")

        # Store orchestrator reference for services that need it
        self._orchestrator_ref = orchestrator_ref

        self.foundation.initialize_configuration()
        self.foundation.initialize_plugin_system(orchestrator_ref)
        self.foundation.initialize_state_services(orchestrator_ref)
        self._initialize_additional_services()
        self._initialize_correlation_managers()
        self._initialize_platform_services()

        logger.debug("ServiceManager: All services initialized successfully")

    def _initialize_additional_services(self) -> None:
        """Initialize additional services like job manager and file service."""
        logger.debug("ServiceManager: Initializing additional services")
        try:
            self.foundation.initialize_job_manager_and_blob_storage(self._orchestrator_ref)
            state_service = self.foundation.state_service
            plugin_manager = self.foundation.plugin_manager
            app_home = self.foundation.app_home
            async_job_manager = self.foundation.async_job_manager
            assert state_service is not None and plugin_manager is not None
            assert app_home is not None and async_job_manager is not None

            # Initialize job service
            # AsyncJobManager (constructed above) is passed so the staleness
            # sweep can terminate a dead job through the manager's own
            # update_job path — completion routing + FRG token resolution
            # included — instead of writing a terminal status behind its back.
            self.job_service = JobService(state_service, async_job_manager)

            # Initialize lifecycle management service
            self.lifecycle_management_service = LifecycleManagementService(orchestrator_ref=self._orchestrator_ref)
            logger.debug("ServiceManager: LifecycleManagementService initialized")

            # Initialize inference service (wraps default_inference_plugin)
            # Plugin names resolved via service bindings in orchestrator
            from ananta.core.orchestration.service_bindings import ServiceName

            service_bindings = self._orchestrator_ref.service_bindings

            inference_plugin_name = service_bindings.get_plugin_name(ServiceName.INFERENCE_SERVICE)
            self.inference_service = InferenceService(
                plugin_manager=plugin_manager,
                inference_plugin_name=inference_plugin_name,
                app_home=app_home,
                state_service=state_service,
                orchestrator=self._orchestrator_ref,
            )
            logger.debug(f"ServiceManager: InferenceService initialized (plugin: {inference_plugin_name})")

            # PromptAssemblyService is the same InferenceService instance —
            # it implements PromptAssemblyServiceInterface via assemble_prompt().
            self.prompt_assembly_service = self.inference_service

            # Lifecycle services delegate to the thinking plugin (Slice 11A
            # transitional — the thinking plugin structurally satisfies both
            # PlanLifecycleServiceInterface and WbsLifecycleServiceInterface).
            # Resolved lazily since the thinking plugin may not be ready yet.
            thinking_plugin_name = service_bindings.get_plugin_name(
                ServiceName.THINKING_SERVICE,
            )
            if thinking_plugin_name and plugin_manager:
                thinking_plugin = plugin_manager.get_plugin(thinking_plugin_name)
                self.plan_lifecycle_service = thinking_plugin
                self.wbs_lifecycle_service = thinking_plugin
                logger.debug(
                    "ServiceManager: Lifecycle services bound to %s",
                    thinking_plugin_name,
                )

            # Initialize embedding service (wraps local_embeddings_plugin)
            embedding_plugin_name = service_bindings.get_plugin_name(ServiceName.EMBEDDING_SERVICE)
            self.embedding_service = EmbeddingService(plugin_manager=plugin_manager, embedding_plugin_name=embedding_plugin_name)
            logger.debug(f"ServiceManager: EmbeddingService initialized (plugin: {embedding_plugin_name})")

            self.scheduling_service = SchedulingService(
                plugin_manager=plugin_manager,
                app_home=app_home,
            )
            logger.debug("ServiceManager: SchedulingService initialized")

            # Initialize context management service with shared content storage
            self.context_management_service = ContextManagementService(
                state_service=state_service,
                app_home=app_home,
            )
            logger.debug("ServiceManager: ContextManagementService initialized")

            # Wire inference service to context management for compaction
            # InferenceService inherits from InferenceServiceInterface, satisfying the type contract.
            # InferenceService handles lazy initialization via _ensure_ready() on first use.
            if self.inference_service:
                self.context_management_service.set_inference_service(self.inference_service)
                logger.debug("ServiceManager: InferenceService wired to ContextManagementService")

            logger.debug("ServiceManager: Additional services initialized")
        except Exception as e:
            logger.error(f"ServiceManager: Failed to initialize additional services: {e}")
            raise

    def _initialize_correlation_managers(self) -> None:
        """Initialize correlation managers for session and flow management."""
        logger.debug("ServiceManager: Initializing correlation managers")
        try:
            state_service = self.foundation.state_service
            if not state_service:
                raise ValueError("State service must be initialized before correlation managers")
            self.correlation.initialize(state_service, self.foundation.async_job_manager, self._session_timeout_hours)
            flow_manager = self.correlation.flow_manager

            # Initialize flow service (requires FlowManager)
            if flow_manager:
                self.flow_service = FlowService(flow_manager, state_service, app_home=self.foundation.app_home)
                logger.debug("ServiceManager: FlowService initialized")
            else:
                raise ValueError("FlowManager not available for flow_service initialization")

            logger.debug("ServiceManager: Correlation managers initialized successfully")
        except Exception as e:
            logger.error(f"ServiceManager: Failed to initialize correlation managers: {e}")
            raise

    def _initialize_platform_services(self) -> None:
        """Initialize platform services."""
        logger.debug("ServiceManager: Initializing platform services")
        try:
            app_home = self.foundation.app_home
            if not app_home:
                raise ValueError("APP_HOME must be set before initializing platform services")
            app_home_path = Path(app_home)
            metadata_folder = str(app_home_path / "metadata")
            output_folder = str(app_home_path / "generated")

            platform_manager = PlatformServicesManager(metadata_folder, output_folder)
            self.platform_services_manager = platform_manager

            if platform_manager.initialize() and platform_manager.is_initialized():
                logger.debug("ServiceManager: Platform services initialized with metadata registry")
            # Failed initialization is logged once at its origin. init_actions
            # propagates the sanitized cause rather than a feature-flag guess.
        except Exception as e:
            logger.error(f"ServiceManager: Failed to initialize platform services: {e}")
            raise
