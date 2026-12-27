"""Orchestrates compaction when context exceeds soft limits."""

import logging
import threading
from typing import TYPE_CHECKING

from ananta.error_handling import FrameworkError

from .compaction_planning import CompactionPlanner
from .compaction_types import CompactionPlan, CompactionRequest, WarmingRequest
from .config import ContextManagementConfig
from .content_storage import FileContextContentStorage
from .context_event_store import ContextEventStore
from .context_sessions import ContextSessionRegistry
from .context_snapshot_store import ContextSnapshotStore
from .context_usage_tracker import ContextUsageTracker

if TYPE_CHECKING:
    from ananta.interfaces.inference_service_interface import InferenceServiceInterface
    from ananta.interfaces.memory_service_interface import MemoryServiceInterface

logger = logging.getLogger(__name__)


class ConversationCompactor:
    """Orchestrates compaction when context exceeds soft limits."""

    def __init__(
        self,
        planner: CompactionPlanner,
        events: ContextEventStore,
        sessions: ContextSessionRegistry,
        snapshots: ContextSnapshotStore,
        usage: ContextUsageTracker,
        content_storage: FileContextContentStorage,
    ) -> None:
        self.planner = planner
        self.events = events
        self.sessions = sessions
        self.snapshots = snapshots
        self.usage = usage
        self.content_storage = content_storage

        # Inference service for compaction (set via set_inference_service)
        self.inference_service: InferenceServiceInterface | None = None

        # Memory service for persisting compaction summaries (required once set)
        self.memory_service: MemoryServiceInterface | None = None

        # Per-context compaction locks to prevent concurrent compactions
        self._compaction_locks: dict[str, threading.Lock] = {}
        self._compaction_locks_guard = threading.Lock()

    def _get_compaction_lock(self, context_id: str) -> threading.Lock:
        """Get or create a lock for the given context_id."""
        with self._compaction_locks_guard:
            if context_id not in self._compaction_locks:
                self._compaction_locks[context_id] = threading.Lock()
            return self._compaction_locks[context_id]

    def check_and_trigger_compaction(
        self,
        context_id: str,
        config: ContextManagementConfig,
    ) -> bool:
        """Check if compaction is needed and execute if so."""
        # Get current usage from events
        all_events = self.events.list_all_events(context_id)
        _, char_count = self.usage.compute_usage_delta(all_events)

        # Include snapshot summary chars in total (snapshot replaces compacted events)
        latest_snapshot = self.snapshots.get_latest_snapshot(context_id)
        if latest_snapshot:
            raw_char_count = latest_snapshot.get("summary_char_count")
            # FAIL-FAST: summary_char_count is required for limit accounting
            if raw_char_count is None:
                raise FrameworkError(
                    message="Snapshot missing summary_char_count - data corruption detected",
                    error_code="context_management.snapshot_missing_char_count",
                    details={"snapshot_id": latest_snapshot.get("id"), "context_id": context_id},
                )
            # Convert to int (DB adapters may return string)
            try:
                snapshot_char_count = int(raw_char_count)
            except (ValueError, TypeError) as e:
                raise FrameworkError(
                    message=f"Invalid snapshot summary_char_count: {raw_char_count!r}",
                    error_code="context_management.invalid_char_count",
                    details={"snapshot_id": latest_snapshot.get("id"), "raw_value": raw_char_count},
                ) from e
            char_count += snapshot_char_count

        # Enforce hard char limit (fail-fast)
        self._enforce_hard_limit(context_id, char_count, config)

        if not config.auto_compact or not config.supports_compaction:
            return False

        # Check against soft char limit
        if not self.usage.should_compact(char_count, config.soft_max_char_count):
            return False

        # Acquire per-context lock (non-blocking - skip if another compaction in progress)
        lock = self._get_compaction_lock(context_id)
        if not lock.acquire(blocking=False):
            logger.debug(f"Skipping compaction for {context_id}: already in progress")
            return False

        try:
            logger.info(
                "COMPACTION_TRIGGERED",
                extra={
                    "context_id": context_id,
                    "char_count": char_count,
                    "soft_max_char_count": config.soft_max_char_count,
                },
            )

            # Build and execute compaction plan
            plan = self.planner.build_plan(context_id, all_events, config)
            self._execute_compaction(plan, config)
            return True
        finally:
            lock.release()

    def _enforce_hard_limit(
        self,
        context_id: str,
        char_count: int,
        config: ContextManagementConfig,
    ) -> None:
        """Enforce hard char limit (fail-fast protection).

        Called before any compaction check. If context exceeds hard char limit,
        raise FrameworkError to prevent unbounded context growth.

        Args:
            context_id: Context stream ID
            char_count: Current character count
            config: Plugin configuration with hard limit

        Raises:
            FrameworkError: If char_count exceeds max_char_count.
        """
        if char_count > config.max_char_count:
            raise FrameworkError(
                message=f"Context exceeded hard char limit: {char_count} > {config.max_char_count}",
                error_code="context_management.hard_limit_exceeded",
                details={
                    "context_id": context_id,
                    "char_count": char_count,
                    "max_char_count": config.max_char_count,
                },
            )

    def _execute_compaction(
        self,
        plan: CompactionPlan,
        config: ContextManagementConfig,
    ) -> None:
        """Execute a compaction plan.

        1. Generate summary via inference service
        2. Store summary content to file
        3. Create snapshot record
        4. Soft-delete old events
        5. Clean up process keys
        6. Optionally warm cache

        Args:
            plan: The compaction plan to execute
            config: Plugin configuration

        Raises:
            FrameworkError: If inference service not wired or compaction fails.
        """
        if not self.inference_service:
            raise FrameworkError(
                message="InferenceService not wired for compaction. Call set_inference_service() during startup.",
                error_code="context_management.inference_service_not_wired",
                details={"context_id": plan.context_id},
            )

        # Ensure session exists before any session updates (fixes never-created session issue)
        self.sessions.ensure_session_exists(
            context_id=plan.context_id,
            context_mode=config.context_mode.value,
        )

        # 1. Generate summary
        compaction_request = CompactionRequest(
            context_id=plan.context_id,
            messages_to_summarize=plan.messages_to_summarize,
            existing_summary=plan.existing_summary,
            summary_budget_chars=plan.summary_budget_chars,
            max_tokens=plan.summary_max_tokens,
            temperature=plan.summary_temperature,
            reason=plan.reason,
        )

        summary = self.inference_service.generate_compaction_summary(compaction_request)

        # 2. Store summary content to file
        summary_path, summary_char_count = self.content_storage.store_snapshot(plan.context_id, summary)

        # 3. Create snapshot record
        snapshot_id = self.snapshots.create_snapshot(
            context_id=plan.context_id,
            start_event_id=plan.start_event_id,
            end_event_id=plan.end_event_id,
            summary_path=summary_path,
            summary_char_count=summary_char_count,
            original_char_count=plan.compacted_char_count,
        )

        # 4. Soft-delete old events
        deleted_count = self.events.soft_delete_events_before(plan.context_id, plan.end_event_id)

        # 5. Update session cursor position
        # Cursor moves to first kept event after compaction
        # Note: Count tracking removed - limits use fresh event counts
        self.sessions.update_cursor(
            context_id=plan.context_id,
            last_event_id=plan.last_kept_event_id,
            last_event_created_at=plan.last_kept_event_created_at,
        )

        # 6. Update cache_state to COLD (compaction invalidates cache)
        from ananta.services.context_management.types import ContextCacheState

        self.sessions.update_cache_state(
            context_id=plan.context_id,
            cache_state=ContextCacheState.COLD.value,
        )

        # 7. Persist compaction summary as long-term memory (required)
        if self.memory_service is None:
            raise FrameworkError(
                message="Cannot persist compaction summary: memory_service not wired",
                error_code="context.memory_not_wired",
            )
        self.memory_service.store_compaction_summary(
            context_id=plan.context_id,
            summary=summary,
            compacted_event_count=plan.compacted_event_count,
            session_id=None,
        )

        logger.info(
            "COMPACTION_COMPLETE",
            extra={
                "context_id": plan.context_id,
                "snapshot_id": snapshot_id,
                "summary_char_count": summary_char_count,
                "deleted_event_count": deleted_count,
                "compacted_char_count": plan.compacted_char_count,
            },
        )

        # 7. Optionally warm cache
        if config.warming_enabled and plan.recent_events_for_warming:
            # Update state to WARMING before triggering
            self.sessions.update_cache_state(
                context_id=plan.context_id,
                cache_state=ContextCacheState.WARMING.value,
            )

            warming_request = WarmingRequest(
                context_id=plan.context_id,
                snapshot_id=snapshot_id,
                messages=plan.recent_events_for_warming,
                max_tokens=config.warm_max_tokens,
                temperature=config.warm_temperature,
            )
            # warm_cache returns True on success, raises PluginError on failure
            self.inference_service.warm_cache(warming_request)

            # Update state to WARM after successful warming
            self.sessions.update_cache_state(
                context_id=plan.context_id,
                cache_state=ContextCacheState.WARM.value,
            )
