"""Context Management Service - Facade for context management subsystem.

Assembles sub-services and exposes a single injected entry point.
"""

import logging
from typing import TYPE_CHECKING

from .compaction import ConversationCompactor
from .compaction_planning import CompactionPlanner
from .config import ContextManagementConfig
from .content_storage import FileContextContentStorage
from .context_event_store import ContextEventStore
from .context_registry import ContextRegistryService
from .context_sessions import ContextSessionRegistry
from .context_snapshot_store import ContextSnapshotStore
from .context_usage_tracker import ContextUsageTracker
from .stale_contexts import clear_stale_plugin_root_contexts

if TYPE_CHECKING:
    from ananta.interfaces.inference_service_interface import InferenceServiceInterface
    from ananta.interfaces.memory_service_interface import MemoryServiceInterface
    from ananta.services.state_service import StateService

logger = logging.getLogger(__name__)

# Shared storage namespace - used by all components writing context events
CONTEXT_CONTENT_STORAGE_NAMESPACE = "context_management"


class ContextManagementService:
    """Facade for context management subsystem.

    Provides access to:
    - registry: Create and resolve context IDs
    - events: Manage context event metadata
    - sessions: Per-model context tracking
    - snapshots: Manage compaction snapshots
    - usage: Track event and character counts
    - content_storage: Shared file storage for event content (INPUT/OUTPUT events)

    Content storage is owned by this service and shared with all components
    that need to write or read context event content.
    """

    def __init__(self, state_service: "StateService", app_home: str) -> None:
        """Initialize context management service with dependencies.

        Args:
            state_service: State service for database operations
            app_home: Application home directory for file storage
        """
        self._state_service = state_service
        self._app_home = app_home

        # Initialize sub-services
        self.registry = ContextRegistryService(state_service)
        self.events = ContextEventStore(state_service)
        self.sessions = ContextSessionRegistry(state_service)
        self.snapshots = ContextSnapshotStore(state_service)
        self.usage = ContextUsageTracker()

        # Shared content storage for all context event content
        # All INPUT and OUTPUT events use this single storage location
        self.content_storage = FileContextContentStorage(app_home, CONTEXT_CONTENT_STORAGE_NAMESPACE)

        self._compactor = ConversationCompactor(
            CompactionPlanner(self.snapshots, self.content_storage),
            self.events,
            self.sessions,
            self.snapshots,
            self.usage,
            self.content_storage,
        )

        # Clear stale plugin root contexts at startup
        clear_stale_plugin_root_contexts(state_service, self.registry)

    def set_inference_service(self, inference_service: "InferenceServiceInterface") -> None:
        """Set inference service for compaction operations.

        Called during startup to wire the inference plugin for summary generation
        and cache warming.

        Args:
            inference_service: The inference service implementing generate_compaction_summary
        """
        self._compactor.inference_service = inference_service
        logger.debug("InferenceService wired to ContextManagementService for compaction")

    def set_memory_service(self, memory_service: "MemoryServiceInterface") -> None:
        """Set memory service for persisting compaction summaries."""
        self._compactor.memory_service = memory_service
        logger.debug("MemoryService wired to ContextManagementService")

    def check_and_trigger_compaction(
        self,
        context_id: str,
        config: ContextManagementConfig,
    ) -> bool:
        """Check if compaction is needed and execute if so.

        Called after each event is appended. Checks if context exceeds soft char limit
        and triggers compaction if auto_compact is enabled.

        Compaction is purely char-count based.

        Uses per-context locking to prevent concurrent compactions.

        Args:
            context_id: Context stream ID
            config: Plugin configuration with thresholds

        Returns:
            True if compaction was triggered, False otherwise.

        Raises:
            FrameworkError: If hard char limit exceeded (fail-fast protection).
            FrameworkError: If compaction fails (fail-fast).
        """
        return self._compactor.check_and_trigger_compaction(context_id, config)
