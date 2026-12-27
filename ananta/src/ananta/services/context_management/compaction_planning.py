"""Planning of a compaction: what is summarized, what is kept, and what warms the cache."""

from typing import Any

from ananta.error_handling import FrameworkError

from .compaction_types import CompactionPlan
from .config import ContextManagementConfig
from .content_storage import FileContextContentStorage
from .context_snapshot_store import ContextSnapshotStore
from .types import CONTEXT_EVENT_TO_MESSAGE_ROLE, ContextEventType


class CompactionPlanner:
    """Planning of a compaction: what is summarized, what is kept, and what warms the cache."""

    def __init__(self, snapshots: ContextSnapshotStore, content_storage: FileContextContentStorage) -> None:
        self.snapshots = snapshots
        self.content_storage = content_storage

    def build_plan(
        self,
        context_id: str,
        all_events: list[dict[str, Any]],
        config: ContextManagementConfig,
    ) -> CompactionPlan:
        """Build a compaction plan from current context state.

        Determines which events to summarize, which to keep based on target_char_count.
        Compaction is purely char-count based.

        Args:
            context_id: Context stream ID
            all_events: All events in the context (chronological order)
            config: Plugin configuration with targets

        Returns:
            CompactionPlan with all details for execution.

        Raises:
            FrameworkError: If insufficient events for compaction.
        """
        if len(all_events) < 2:
            raise FrameworkError(
                message="Insufficient events for compaction (need at least 2)",
                error_code="context_management.compaction_insufficient_events",
                details={
                    "context_id": context_id,
                    "event_count": len(all_events),
                },
            )

        # Reserve space for the summary before calculating the keep-budget.
        # Without this, kept events greedily consume target_char_count, leaving
        # near-zero chars for the summary (which needs min_summary_tokens * chars_per_token).
        min_summary_chars = config.min_summary_tokens * config.chars_per_token
        keep_budget = config.target_char_count - min_summary_chars

        events_to_keep, events_to_summarize = self._split_events_by_char_budget(all_events, keep_budget)

        # Must have at least one event to summarize
        if not events_to_summarize:
            raise FrameworkError(
                message="No events to summarize - all events fit within target",
                error_code="context_management.compaction_nothing_to_summarize",
                details={
                    "context_id": context_id,
                    "event_count": len(all_events),
                    "target_char_count": config.target_char_count,
                },
            )

        # Get existing summary (latest snapshot)
        latest_snapshot = self.snapshots.get_latest_snapshot(context_id)
        existing_summary: str | None = None
        if latest_snapshot:
            summary_path = latest_snapshot.get("summary_path")
            # FAIL-FAST: Empty summary_path indicates data corruption (DB schema requires NOT NULL)
            if not summary_path:
                raise FrameworkError(
                    message="Snapshot has empty summary_path - data corruption detected",
                    error_code="context_management.snapshot_missing_summary_path",
                    details={
                        "snapshot_id": latest_snapshot.get("id"),
                        "context_id": context_id,
                    },
                )
            existing_summary = self.content_storage.read_text(str(summary_path))

        # Calculate summary budget
        kept_char_count = sum(int(e.get("content_char_count", 0)) for e in events_to_keep)
        summary_budget_chars = config.target_char_count - kept_char_count

        # FAIL-FAST: Reject zero or negative budget
        # This happens when kept events already exceed target_char_count
        if summary_budget_chars <= 0:
            raise FrameworkError(
                message="Insufficient summary budget - kept events exceed target char count",
                error_code="context_management.compaction_zero_budget",
                details={
                    "context_id": context_id,
                    "kept_char_count": kept_char_count,
                    "target_char_count": config.target_char_count,
                    "summary_budget_chars": summary_budget_chars,
                },
            )

        # Convert events to messages for LLM
        messages_to_summarize = self._events_to_messages(events_to_summarize)

        # Events for cache warming (most recent of the kept events, within char budget)
        warming_events = self._select_warming_events(events_to_keep, config.precache_char_count)
        recent_events_for_warming = self._events_to_messages(warming_events)

        # Calculate char counts
        compacted_char_count = sum(int(e.get("content_char_count", 0)) for e in events_to_summarize)
        remaining_char_count = kept_char_count

        # Summary max tokens
        summary_max_tokens = summary_budget_chars // config.chars_per_token

        # FAIL-FAST: Reject insufficient token budget
        if summary_max_tokens < config.min_summary_tokens:
            raise FrameworkError(
                message=f"Summary token budget too small (min {config.min_summary_tokens} required)",
                error_code="context_management.compaction_insufficient_tokens",
                details={
                    "context_id": context_id,
                    "summary_max_tokens": summary_max_tokens,
                    "min_summary_tokens": config.min_summary_tokens,
                    "summary_budget_chars": summary_budget_chars,
                    "chars_per_token": config.chars_per_token,
                },
            )

        return CompactionPlan(
            context_id=context_id,
            reason="soft_limit_exceeded",
            start_event_id=str(events_to_summarize[0]["id"]),
            end_event_id=str(events_to_summarize[-1]["id"]),
            messages_to_summarize=messages_to_summarize,
            existing_summary=existing_summary,
            summary_budget_chars=summary_budget_chars,
            summary_max_tokens=summary_max_tokens,
            summary_temperature=config.summary_temperature,
            compacted_event_count=len(events_to_summarize),
            compacted_char_count=compacted_char_count,
            remaining_event_count=len(events_to_keep),
            remaining_char_count=remaining_char_count,
            # Use newest kept event (last in chronological order) for cursor
            last_kept_event_id=str(events_to_keep[-1]["id"]),
            last_kept_event_created_at=str(events_to_keep[-1]["created_at"]),
            recent_events_for_warming=recent_events_for_warming,
        )

    def _split_events_by_char_budget(
        self,
        all_events: list[dict[str, Any]],
        target_char_count: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Split events into keep vs summarize based on char budget.

        Keeps the most recent events that fit within target_char_count.
        All older events are marked for summarization.

        Args:
            all_events: All events in chronological order
            target_char_count: Max chars to keep in retained events

        Returns:
            Tuple of (events_to_keep, events_to_summarize)
        """
        total_chars = 0
        keep_start_index = len(all_events)

        # Iterate from most recent (end) to oldest (start)
        for i in range(len(all_events) - 1, -1, -1):
            event_chars = int(all_events[i].get("content_char_count", 0))
            if total_chars + event_chars > target_char_count:
                break
            total_chars += event_chars
            keep_start_index = i

        # At minimum keep the most recent event (even if it exceeds target)
        if keep_start_index == len(all_events):
            keep_start_index = len(all_events) - 1

        events_to_keep = all_events[keep_start_index:]
        events_to_summarize = all_events[:keep_start_index]

        return events_to_keep, events_to_summarize

    def _select_warming_events(
        self,
        events_to_keep: list[dict[str, Any]],
        max_char_count: int,
    ) -> list[dict[str, Any]]:
        """Select warming events within char count limit.

        Takes the most recent events from events_to_keep (end of list),
        limited by max_char_count (precache_char_count).

        Args:
            events_to_keep: Events that will remain after compaction (chronological order)
            max_char_count: Maximum total chars for warming (precache_char_count)

        Returns:
            Selected events for cache warming (most recent, within char limit).
        """
        total_chars = 0
        selected: list[dict[str, Any]] = []

        # Iterate from most recent (end) to oldest (start)
        for event in reversed(events_to_keep):
            event_chars = int(event.get("content_char_count", 0))
            if total_chars + event_chars > max_char_count:
                break
            selected.append(event)
            total_chars += event_chars

        # Reverse to restore chronological order
        selected.reverse()
        return selected

    def _events_to_messages(
        self,
        events: list[dict[str, Any]],
    ) -> list[dict[str, str]]:
        """Convert events to LLM messages format.

        Reads content from files and maps event types to roles.

        Args:
            events: Event metadata dicts with content_path

        Returns:
            List of {role, content} message dicts.
        """
        messages: list[dict[str, str]] = []
        for event in events:
            content_path = event.get("content_path")
            # FAIL-FAST: Missing content_path indicates data corruption
            if not content_path:
                raise FrameworkError(
                    message="Event missing required content_path",
                    error_code="context_management.missing_content_path",
                    details={"event_id": event.get("id"), "event_type": event.get("event_type")},
                )

            content = self.content_storage.read_text(str(content_path))
            event_type_str = str(event.get("event_type", ""))

            # FAIL-FAST: Map event type to role (no fallback on unknown types)
            try:
                event_type = ContextEventType(event_type_str)
            except ValueError as e:
                raise FrameworkError(
                    message=f"Unknown event type '{event_type_str}' in context event",
                    error_code="context_management.invalid_event_type",
                    details={"event_id": event.get("id"), "event_type": event_type_str},
                ) from e

            role = CONTEXT_EVENT_TO_MESSAGE_ROLE.get(event_type)
            if role is None:
                raise FrameworkError(
                    message=f"No role mapping for event type '{event_type_str}'",
                    error_code="context_management.unmapped_event_type",
                    details={"event_id": event.get("id"), "event_type": event_type_str},
                )

            messages.append({"role": role.value, "content": content})

        return messages
