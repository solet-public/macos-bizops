import asyncio
import logging
from typing import TYPE_CHECKING

from ananta.core.orchestration.event_handler_manager import EventHandlerManager
from ananta.core.orchestration.initialization_manager import InitializationManager
from ananta.core.orchestration.runtime_manager import RuntimeManager
from ananta.core.process_end import ProcessEnd
from ananta.core.starting_actions import StartingActions

if TYPE_CHECKING:
    from ananta.core.actions.action_factory import ActionFactory
    from ananta.core.actions.action_queue_poller import ActionQueuePoller
    from ananta.core.config.config_manager import ConfigManager
    from ananta.core.events.event_queue import EventQueue
    from ananta.core.events.processor import EventHandlerRegistry, EventProcessor
    from ananta.core.orchestration.action_coordinator import ActionCoordinator
    from ananta.core.orchestration.managers.action_event_recorder import ActionEventRecorder
    from ananta.core.orchestration.managers.flow_manager import FlowManager
    from ananta.core.orchestration.managers.session_manager import SessionManager
    from ananta.core.orchestration.service_bindings import ServiceBindings
    from ananta.core.orchestration.service_manager import ServiceManager
    from ananta.core.plugins.plugin_manager import PluginManager
    from ananta.core.state.async_job_manager import AsyncJobManager
    from ananta.core.state.state_manager import StateManager
    from ananta.platform.new_template_engine import NewTemplateEngine
    from ananta.services.blob_storage_service import BlobStorageService
    from ananta.services.state_service import StateService

logger = logging.getLogger(__name__)


class EventOrchestrator:
    action_factory: "ActionFactory | None" = None  # Action factory for template processing
    service_manager: "ServiceManager"  # Initialized by startup sequence
    action_coordinator: "ActionCoordinator"  # Initialized by startup sequence
    service_bindings: "ServiceBindings"  # Initialized by startup sequence

    # Set by the start sequence
    APP_HOME: str
    starting_prompt: str
    plugin_manager: "PluginManager"
    state_service: "StateService"
    state_manager: "StateManager[dict[str, object]]"
    async_job_manager: "AsyncJobManager"
    blob_storage_service: "BlobStorageService"
    unified_metadata_registry: object | None
    session_manager: "SessionManager"
    flow_manager: "FlowManager"
    action_recorder: "ActionEventRecorder"
    template_engine: "NewTemplateEngine | None"
    action_queue_poller: "ActionQueuePoller | None"
    event_processor: "EventProcessor"
    event_queue: "EventQueue"
    event_handler_registry: "EventHandlerRegistry"
    event_bus: object
    _session_timeout_hours: int

    def __init__(
        self,
        starting_prompt: str,
        plugin_config: dict[str, dict[str, object]] | None = None,
    ) -> None:
        # Delegate complex initialization to InitializationManager
        initialization_manager = InitializationManager()
        init_result = initialization_manager.initialize_orchestrator(
            orchestrator=self,
            starting_prompt=starting_prompt,
            plugin_config=plugin_config,
        )

        # Set all basic attributes from initialization result
        self.config: ConfigManager = init_result.config  # type: ignore[assignment]
        self.current_session_id: str | None = init_result.current_session_id
        self.current_flow_id: str | None = init_result.current_flow_id
        self.event: asyncio.Event = init_result.event
        self.shutdown_event: asyncio.Event = init_result.shutdown_event
        self.ready_event: asyncio.Event = init_result.ready_event

        # L3 blue-green Slice D: color-active flag consulted by platform-level
        # workers (ActionQueuePoller and anything else that ticks against
        # the orchestrator). True at startup so single-color (legacy /
        # no-router) deployments behave identically; the deployment plugin
        # flips this on the inactive color during a swap.
        self.is_active_color: bool = True

        # Own-rows-only claim restriction (iss_faf5802c): while True the poller
        # claims only rows pinned to this instance. False by default, so an
        # instance with no router behaves as before; the self-deployment plugin
        # sets it at readiness and clears it once the router names this
        # instance active, so a booting candidate cannot take the live
        # instance's work.
        self.claims_own_rows_only: bool = False

        # What SIGTERM does, and the exit code it leaves
        self._process_end = ProcessEnd(self)

        # ServiceManager and ActionCoordinator now initialized in STARTUP_SEQUENCE
        # Verify they were initialized properly
        assert hasattr(self, "service_manager"), "ServiceManager must be initialized by startup sequence"
        assert hasattr(self, "action_coordinator"), "ActionCoordinator must be initialized by startup sequence"
        assert hasattr(self, "action_factory"), "action_factory must be set by startup sequence"

        self._validate_service_manager_attributes()
        # Delegate attributes for backward compatibility
        self._delegate_action_attributes()

        # Create ActionProcessor for legacy action processing
        # Note: The ActionProcessor in action_coordinator is different - it's the ActionProcessor
        # from ananta.core.actions.action_processor. This is the orchestration ActionProcessor.
        from ananta.core.orchestration.action_processor import (
            ActionProcessor as OrchActionProcessor,
        )

        assert self.action_factory is not None, "ActionFactory must be initialized before ActionProcessor"
        self.action_processor = OrchActionProcessor(
            state_manager=self.state_manager,
            action_factory=self.action_factory,
            session_id=self.current_session_id,
            flow_id=self.current_flow_id,
        )

        # Register core event handlers
        self._register_core_event_handlers()

        logger.debug("EventOrchestrator: Three-phase initialization complete via InitializationManager")

    def _validate_service_manager_attributes(self) -> None:
        """Validate that all required ServiceManager attributes are initialized."""
        foundation_attrs: list[str] = [
            "config",
            "app_home",
            "plugin_manager",
            "state_service",
            "state_manager",
            "async_job_manager",
            "blob_storage_service",
        ]
        correlation_attrs: list[str] = [
            "session_manager",
            "flow_manager",
            "action_recorder",
        ]
        for part, attrs in ((self.service_manager.foundation, foundation_attrs), (self.service_manager.correlation, correlation_attrs)):
            for attr in attrs:
                assert getattr(part, attr) is not None, f"ServiceManager.{attr} must be initialized"

    def _delegate_action_attributes(self) -> None:
        """Delegate action attributes from ActionCoordinator for compatibility."""
        assert self.action_coordinator.action_factory is not None
        assert self.action_coordinator.event_processor is not None

        # Action processing components - narrowed with assertions above
        # Note: action_processor is created separately in __init__ with session/flow IDs
        # L3 Slice D: bind the poller's color-active getter to this orchestrator's
        # is_active_color flag. Done here (not in ActionCoordinator) because the
        # orchestrator owns is_active_color and ActionCoordinator doesn't have
        # an orchestrator ref.
        action_queue_poller = self.action_coordinator.action_queue_poller
        if action_queue_poller is not None:
            action_queue_poller.set_is_active_color_getter(
                lambda: self.is_active_color,
            )
            action_queue_poller.queue_reader.set_own_rows_only_getter(
                lambda: self.claims_own_rows_only,
            )
            # Deterministic-continuation plan advancement: the poller is
            # built before plugin bindings exist, so it resolves the
            # plan-lifecycle service lazily through this orchestrator (the
            # same late-binding shape as the vertex path's per-transaction
            # _get_service_optional). Without this wiring the deterministic
            # advancer was a silent no-op — every multi-hop deterministic
            # chain died on completed_key_not_declared_by_current_step at
            # hop 2 (Track-A first production run, 2026-07-05).
            action_queue_poller.set_plan_lifecycle_resolver(
                lambda: self.get_service("plan_lifecycle_service"),
            )

        # Process registry
        self._process_registry_manager = self.action_coordinator._process_registry_manager
        self._process_registry: dict[str, object] = self.action_coordinator._process_registry

    def _get_plugin_service(self, plugin_name: str) -> object | None:
        """Get a plugin instance as a service provider.

        This enables plugin-provided services to be accessed via service_interface
        routing (e.g., service_interface::vault_service::exists).

        Args:
            plugin_name: Name of the plugin to get (e.g., 'macos_vault_plugin')

        Returns:
            Plugin instance if found and loaded, None otherwise
        """
        return self.plugin_manager.get_plugin(plugin_name)

    # Services available as direct attributes on the orchestrator
    _DIRECT_ATTR_SERVICES: frozenset[str] = frozenset(
        {
            "state_service",
            "blob_storage_service",
            "discovery_service",
            "context_service",
            "io_interface_service",
            "knowledge_service",
            "thinking_service",
            "session_ledger_service",
        }
    )

    # Services that live on service_manager (created later in startup)
    _SERVICE_MANAGER_SERVICES: frozenset[str] = frozenset(
        {
            "inference_service",
            "job_service",
            "flow_service",
            "lifecycle_management_service",
            "scheduling_service",
            "context_management_service",
            "prompt_assembly_service",
            "plan_lifecycle_service",
            "wbs_lifecycle_service",
        }
    )

    def get_service(self, service_name: str) -> object | None:
        """Get service instance by name for dynamic service routing.

        See: ananta_build/2025-12-06_service_binding_architecture.md

        Three tiers, checked in order:
        1. Direct attributes on orchestrator (state, blob, discovery, IO, knowledge, thinking)
        2. service_manager attributes (job, flow, lifecycle, scheduling, context_management)
        3. memory_service wrapper with plugin fallback
        4. Plugin-backed services via service_bindings (everything else)
        """
        if service_name in self._DIRECT_ATTR_SERVICES:
            return getattr(self, service_name, None)

        if service_name in self._SERVICE_MANAGER_SERVICES:
            if not hasattr(self, "service_manager"):
                return None
            return getattr(self.service_manager, service_name, None)

        if service_name == "memory_service":
            wrapper = getattr(self, "memory_service", None)
            return wrapper if wrapper is not None else self._get_bound_plugin_service(service_name)

        return self._get_bound_plugin_service(service_name)

    def _get_bound_plugin_service(self, service_name: str) -> object | None:
        """Get plugin-backed service using service bindings.

        Args:
            service_name: Service name (e.g., 'vault_service')

        Returns:
            Plugin instance if bound, None if not bound or service_bindings not yet initialized
        """
        from ananta.core.orchestration.service_bindings import ServiceName

        # service_bindings may not be initialized yet during early startup
        # Return None - callers handle this gracefully
        if not hasattr(self, "service_bindings"):
            return None

        try:
            svc_name = ServiceName(service_name)
        except ValueError:
            # Unknown service name - not a plugin-backed service
            return None

        plugin_name = self.service_bindings.get_plugin_name(svc_name)
        if plugin_name is None:
            return None

        return self._get_plugin_service(plugin_name)

    def _register_core_event_handlers(self) -> None:
        """Register core event handlers using EventHandlerManager for clean delegation."""
        logger.debug("EventOrchestrator: Delegating event handler registration to EventHandlerManager")

        # Delegate complex event handler registration to EventHandlerManager
        event_handler_manager = EventHandlerManager(orchestrator_ref=self)
        event_handler_manager.register_all_core_handlers()

    # === BACKWARDS COMPATIBLE INTERFACE METHODS ===

    async def process_actions(self) -> dict[str, object] | None:
        """Process actions using ActionProcessor for cleaner delegation."""
        logger.debug("EventOrchestrator: process_actions() called - delegating to ActionProcessor")

        if self.shutdown_event.is_set():
            logger.debug("EventOrchestrator: Shutdown requested, stopping event processing")
            return None

        try:
            # Load state
            state = await self.state_manager.load()
            legacy_actions_obj = state.get("actions", [])
            # Type narrow: ensure legacy_actions is a list
            if not isinstance(legacy_actions_obj, list):
                legacy_actions_obj = []
            legacy_actions: list[object] = legacy_actions_obj
            logger.debug(f"EventOrchestrator: State loaded, pending actions: {len(legacy_actions)}")

            # Update ActionProcessor with current session/flow IDs BEFORE initializing actions
            # This ensures starting actions have proper session context
            self.action_processor.update_session_flow(self.current_session_id, self.current_flow_id)

            # Check if we need to initialize actions
            if not legacy_actions:
                logger.debug(f"EventOrchestrator: No pending actions, initializing with starting prompt: {self.starting_prompt}")
                state = StartingActions().initialize(
                    state,
                    self.APP_HOME,
                    self.action_factory,
                    self._process_registry,
                    self.current_session_id,
                    self.current_flow_id,
                )
                await self.state_manager.save(state)
                logger.debug("EventOrchestrator: Starting prompt action initialized and saved")
                # Update legacy_actions after initialization
                legacy_actions_obj = state.get("actions", [])
                if not isinstance(legacy_actions_obj, list):
                    legacy_actions_obj = []
                legacy_actions = legacy_actions_obj

            # Process legacy actions using ActionProcessor
            processed_count = await self.action_processor.process_legacy_actions(state)
            logger.debug(f"EventOrchestrator: ActionProcessor processed {processed_count} actions")

            # Clear legacy actions from state
            if legacy_actions:
                state["actions"] = []
                await self.state_manager.save(state)

            # Ensure we return the state dict directly
            return dict(state)

        except Exception:
            raise

    async def run(self) -> None:
        """Execute Post-Phase-3 + Runtime operations via RuntimeManager."""
        # Install the SIGTERM handler on THIS (main-thread) loop before the
        # runtime loop blocks, so an intentional blue-green drain exits 0.
        self._process_end.install_sigterm_handler()
        # Delegate complex runtime operations to RuntimeManager
        runtime_manager = RuntimeManager(orchestrator_ref=self)
        try:
            await runtime_manager.execute_runtime_operations()
        finally:
            # On any exit from the runtime loop (SIGTERM-driven shutdown or an
            # internal stop) run a bounded graceful teardown so a drained color
            # releases cleanly and exits inside the SIGKILL grace window.
            await self._process_end.graceful_teardown()

    @property
    def sigterm_exit_code(self) -> int:
        """Process exit code reflecting the SIGTERM disposition."""
        return self._process_end.exit_code

    async def shutdown(self) -> None:
        """Gracefully shutdown the EventOrchestrator and all services"""

        try:
            if hasattr(self, "action_queue_poller") and self.action_queue_poller:
                await self.action_queue_poller.stop()
        except Exception:
            pass

        try:
            automation_gateway = getattr(self, "automation_gateway", None)
            if automation_gateway:
                await automation_gateway.stop()
        except Exception:
            pass

    def create_session(self, namespace: str, context_type: str, metadata: dict[str, object] | None = None) -> str:
        # FIX: Use SessionManager to persist to database instead of creating unused events
        session_id = self.session_manager.create_session(namespace, context_type, metadata)
        self.current_session_id = session_id

        return str(session_id)

    def create_flow(self, session_id: str, trigger_type: str, trigger_data: dict[str, object], priority: int = 5) -> str:
        # FIX: Use FlowManager to persist to database instead of creating unused events
        flow_id = self.flow_manager.create_flow(session_id, trigger_type, trigger_data, priority)
        self.current_flow_id = flow_id

        return str(flow_id)

    async def cleanup(self) -> None:
        self.shutdown_event.set()

        # Process any remaining events
        remaining_events_count = self.event_queue.size()
        if remaining_events_count > 0:
            # Quick drain of remaining events
            for _ in range(min(remaining_events_count, 10)):  # Process up to 10 remaining events
                event = await self.event_queue.dequeue(timeout=0.1)
                if event:
                    await self.event_processor.process_event(event)

    # === EVENT SYSTEM SPECIFIC METHODS ===

    # === COORDINATION HELPER METHODS (EXTRACTED FROM LEGACY ORCHESTRATOR) ===

    async def _process_actions_from_result(
        self,
        state: dict[str, object],
        result: dict[str, object],
        parent_action_id: str | None = None,
    ) -> None:
        """Delegate action processing from results to ActionProcessor."""
        await self.action_processor.process_actions_from_result(state, result, parent_action_id)

    def get_process_registry(self) -> dict[str, object]:
        """Return the current process registry data."""
        return self._process_registry

    def apply_knowledge_base_updates(
        self,
        updates: dict[str, dict[str, object]],
    ) -> dict[str, object]:
        """Apply knowledge base text updates to the process registry at runtime."""
        result = self.action_coordinator.apply_knowledge_base_updates(updates)
        self._process_registry = self.action_coordinator._process_registry
        return result

    def initialize_database_after_schema_creation(self) -> None:
        """Initialize database operations AFTER core schemas are created.

        CRITICAL: This must be called after startup_sequence step 8
        (`_initialize_schemas`, the plugin-schema lifecycle) so the
        ``core__action_events`` table exists before any database operations.

        This method fixes the race condition where database operations happened before
        the target tables existed in the database.
        """
        logger.debug("=== DATABASE INITIALIZATION ===")

        # Complete ActionCoordinator database initialization (process registry persistence)
        self.action_coordinator.complete_database_initialization()

        logger.debug("Database initialization completed successfully")
