"""Conversation history from the snapshot and the context events."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from ananta.core.prompts.context import PromptContext
from ananta.core.prompts.stages.context_timestamps import append_event_timestamp
from ananta.services.context_management.types import (
    CONTEXT_EVENT_TO_MESSAGE_ROLE,
    TIMESTAMPED_EVENT_TYPES,
    ContextEventType,
    MessageRole,
)

if TYPE_CHECKING:
    from ananta.services.context_management.content_storage import (
        FileContextContentStorage,
    )
    from ananta.services.context_management.service import ContextManagementService

logger = logging.getLogger(__name__)


_POST_COMPLETION_HISTORY_THRESHOLD = 20


def trim_post_completion_history(ctx: PromptContext) -> None:
    """Trim oversized history after plan completion.

    When the plan has completed (no focused plan) and the
    conversation history is large, apply the same foundation-only
    trim used for WBS execution.  This prevents process_results
    and other post-completion steps from overflowing the context.
    """
    if ctx.has_focused_plan:
        return
    if len(ctx.conversation_history) <= _POST_COMPLETION_HISTORY_THRESHOLD:
        return
    from ananta.core.prompts.stages.context_wbs import _extract_foundation_messages

    original_count = len(ctx.conversation_history)
    ctx.conversation_history = _extract_foundation_messages(
        ctx.conversation_history,
    )
    logger.info(
        "POST_COMPLETION_TRIM: %d -> %d messages (plan completed, no focused plan)",
        original_count,
        len(ctx.conversation_history),
    )


def build_conversation_history(
    ctx: PromptContext,
    context_service: ContextManagementService,
    content_storage: FileContextContentStorage,
    stage_name: str,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Build conversation history from snapshot and events.

    Returns:
        Tuple of (conversation_history, events)
    """
    assert ctx.context_id is not None

    conversation_history: list[dict[str, str]] = []
    snapshot = context_service.snapshots.get_latest_snapshot(ctx.context_id)

    if snapshot:
        _load_snapshot_summary(ctx, snapshot, conversation_history, content_storage, stage_name)
        end_event_id = str(snapshot.get("end_event_id", ""))
        events = context_service.events.list_events_after_snapshot(ctx.context_id, end_event_id)
    else:
        events = context_service.events.list_all_events(ctx.context_id)

    _load_events_into_history(ctx, events, conversation_history, content_storage)
    return conversation_history, events


def _load_snapshot_summary(
    ctx: PromptContext,
    snapshot: dict[str, Any],
    conversation_history: list[dict[str, str]],
    content_storage: FileContextContentStorage,
    stage_name: str,
) -> None:
    """Load snapshot summary into conversation history."""
    summary_path = str(snapshot.get("summary_path", ""))
    # FAIL-FAST: Empty summary_path indicates data corruption (DB schema requires NOT NULL)
    if not summary_path:
        raise ValueError(f"Snapshot has empty summary_path - data corruption detected. snapshot_id={snapshot.get('id')}, context_id={ctx.context_id}")

    try:
        summary_content = content_storage.read_text(summary_path)
        conversation_history.append({"role": MessageRole.SYSTEM.value, "content": f"[Previous context summary]\n{summary_content}"})
        ctx.add_decision(
            stage_name,
            f"Loaded snapshot {snapshot.get('id')} ({snapshot.get('summary_char_count', 0)} chars)",
        )
    except FileNotFoundError as e:
        raise ValueError(f"Snapshot file not found: {summary_path}. Data corruption detected - snapshot record exists but file missing. context_id={ctx.context_id}, snapshot_id={snapshot.get('id')}") from e


def _load_events_into_history(
    ctx: PromptContext,
    events: list[dict[str, Any]],
    conversation_history: list[dict[str, str]],
    content_storage: FileContextContentStorage,
) -> None:
    """Load event content into conversation history.

    SYSTEM events are skipped because system messages (prompt + identity)
    should be built fresh on each request from current config and memories,
    not loaded from stale stored events.
    """
    for event in events:
        _process_single_event(ctx, event, conversation_history, content_storage)


def _should_skip_event(event: dict[str, Any]) -> bool:
    """Return True for events that should not appear in conversation history."""
    event_type_str = str(event.get("event_type", ""))
    # SYSTEM events — rebuilt fresh each request from identity memories
    if event_type_str == ContextEventType.SYSTEM.value:
        return True
    # inference_reasoning — step_summary is internal bookkeeping,
    # kept in storage for audit (event_persistence.py:667)
    meta = event.get("metadata") or {}
    if meta.get("source") == "inference_reasoning":
        return True
    return False


def _process_single_event(
    ctx: PromptContext,
    event: dict[str, Any],
    conversation_history: list[dict[str, str]],
    content_storage: FileContextContentStorage,
) -> None:
    if _should_skip_event(event):
        return

    event_meta = event.get("metadata") or {}
    content_path = str(event.get("content_path", ""))
    # FAIL-FAST: Missing content_path indicates data corruption
    if not content_path:
        raise ValueError(f"Event missing required content_path. context_id={ctx.context_id}, event_id={event.get('id')}")

    event_type_str = str(event.get("event_type", ""))
    try:
        content = content_storage.read_text(content_path)
        event_type = ContextEventType(event_type_str)
    except ValueError as e:
        raise ValueError(f"Unknown event type '{event_type_str}' in context event. context_id={ctx.context_id}, event_id={event.get('id')}") from e
    except FileNotFoundError as e:
        raise ValueError(f"Event content file not found: {content_path}. Data corruption detected - event record exists but file missing. context_id={ctx.context_id}, event_id={event.get('id')}") from e

    role = CONTEXT_EVENT_TO_MESSAGE_ROLE.get(event_type)
    if role is None:
        raise ValueError(f"No role mapping for event type '{event_type_str}'. context_id={ctx.context_id}, event_id={event.get('id')}")
    if event_type in TIMESTAMPED_EVENT_TYPES:
        content = append_event_timestamp(content, event_type, event)
    conversation_history.append({"role": role.value, "content": content})
    # Track source_memory_id for ID-based focus dedup
    source_mem_id = event_meta.get("source_memory_id", "")
    if source_mem_id:
        ctx.history_memory_ids.add(source_mem_id)
