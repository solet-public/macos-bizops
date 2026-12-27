"""ContextStage - Injects conversation and memory context.

Platform mode: Retrieves context events from the context management service.
Delegated mode: Retrieves memories from PromptContextBuilder.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ananta.core.prompts.context import PromptContext
from ananta.core.prompts.stages.context_attachments import add_attachment_summary
from ananta.core.prompts.stages.context_history import (
    build_conversation_history,
    trim_post_completion_history,
)
from ananta.core.prompts.stages.context_memories import build_memories, load_delegated_memories
from ananta.core.prompts.stages.context_wbs import (
    deduplicate_focused_history_entries,
    trim_wbs_execution_history,
)

if TYPE_CHECKING:
    from ananta.core.services.prompt_context_builder import PromptContextBuilder
    from ananta.services.context_management.config import ContextManagementConfig
    from ananta.services.context_management.content_storage import (
        FileContextContentStorage,
    )
    from ananta.services.context_management.service import ContextManagementService

# Key for skipping semantic recall (used by specialized inference that should not
# pollute the memory system with intermediate queries).
SKIP_SEMANTIC_RECALL_KEY = "skip_semantic_recall"

# Key for skipping conversation history loading.
SKIP_CONVERSATION_HISTORY_KEY = "skip_conversation_history"


class ContextStage:
    """Injects conversation and memory context.

    Platform mode (context_id set):
    - conversation_history from context events (INPUT/OUTPUT)
    - relevant_memories/identity_memories from PromptContextBuilder

    Delegated mode (no context_id):
    - relevant_memories/identity_memories from PromptContextBuilder
    - Model manages its own conversation history

    Records what was injected for observability.
    """

    name = "context"

    def __init__(
        self,
        context_builder: PromptContextBuilder | None,
        context_management_service: ContextManagementService | None = None,
        content_storage: FileContextContentStorage | None = None,
        context_config: ContextManagementConfig | None = None,
        memory_service: object | None = None,
    ) -> None:
        """Initialize with context sources.

        Args:
            context_builder: PromptContextBuilder for memory-based context
            context_management_service: Service for platform-managed context
            content_storage: File storage for reading context event content
            context_config: Configuration for context management behavior
            memory_service: Memory service for focus buffer retrieval
        """
        self._builder = context_builder
        self._context_service = context_management_service
        self._content_storage = content_storage
        self._config = context_config
        self._memory_service = memory_service

    def execute(self, ctx: PromptContext) -> PromptContext:
        """Inject conversation and memory context.

        Platform mode (context_id set):
        - Loads conversation history from context events
        - Loads relevant/identity memories from memory service
        - FAIL-FAST if context_management_service or content_storage missing

        Delegated mode (no context_id):
        - Loads relevant/identity memories from memory service
        - Model manages its own conversation history
        - APIStage will use cache-friendly ordering

        If skip_semantic_recall=True in raw_action_params, semantic recall is skipped.
        This prevents memory pollution during intent classification.
        See: knowledge_base/2026-02-05_claude_memory_system_refactor_v2.md

        Args:
            ctx: PromptContext with optional context_id

        Returns:
            Same context with memories set (and conversation_history for platform mode)
        """
        skip_semantic_recall = bool(ctx.raw_action_params.get(SKIP_SEMANTIC_RECALL_KEY, False)) or not ctx.profile_include_semantic_recall
        skip_conversation_history = bool(ctx.raw_action_params.get(SKIP_CONVERSATION_HISTORY_KEY, False)) or not ctx.profile_include_conversation_history

        # Delegated mode: no context_id means model manages its own context
        # but we still populate memories for the model to use
        if not ctx.context_id:
            return self._execute_delegated_mode(ctx, skip_semantic_recall=skip_semantic_recall)

        # Platform mode: FAIL-FAST if services missing
        if not self._context_service:
            raise ValueError("ContextStage requires context_management_service for platform mode. Ensure context_management_service is injected.")
        if not self._content_storage:
            raise ValueError("ContextStage requires content_storage for platform mode. Ensure content_storage is injected.")

        return self._execute_with_platform_context(
            ctx,
            skip_semantic_recall=skip_semantic_recall,
            skip_conversation_history=skip_conversation_history,
        )

    def _execute_delegated_mode(self, ctx: PromptContext, *, skip_semantic_recall: bool = False) -> PromptContext:
        """Build memories for delegated mode.

        Uses PromptContextBuilder to populate relevant_memories/identity_memories.
        The model manages its own conversation history, but we provide memory context.

        Args:
            ctx: PromptContext without context_id
            skip_semantic_recall: If True, skip semantic recall (intent classification mode)

        Returns:
            Same context with relevant_memories/identity_memories set from builder
        """
        # Builder is REQUIRED for memory retrieval
        if not self._builder:
            raise ValueError("ContextStage requires context_builder for memory retrieval. Ensure context_builder is injected.")

        load_delegated_memories(
            ctx,
            self._builder,
            self._memory_service,
            self.name,
            skip_semantic_recall=skip_semantic_recall,
        )
        return ctx

    def _execute_with_platform_context(
        self,
        ctx: PromptContext,
        *,
        skip_semantic_recall: bool = False,
        skip_conversation_history: bool = False,
    ) -> PromptContext:
        """Build context from platform-managed context events.

        For platform context, we populate conversation_history with properly
        role-mapped messages. Memories (relevant/identity) come from the builder.

        Precondition: execute() has validated that _context_service, _content_storage,
        and ctx.context_id are all set. No fallback behavior.

        Args:
            ctx: PromptContext with context_id set
            skip_semantic_recall: If True, skip semantic recall
            skip_conversation_history: If True, skip loading conversation events

        Returns:
            Same context with conversation_history from context events, memories from builder

        Raises:
            AssertionError: If preconditions violated (programming error).
        """
        # These are preconditions validated by execute() - assert to catch programming errors
        assert self._context_service is not None, "execute() must validate _context_service"
        assert self._content_storage is not None, "execute() must validate _content_storage"
        assert ctx.context_id, "execute() must validate ctx.context_id"

        # Build conversation history from snapshot + events
        if skip_conversation_history:
            ctx.add_decision(
                self.name,
                "Conversation history skipped: skip_conversation_history=True",
            )
            events: list[dict[str, Any]] = []
        else:
            conversation_history, events = build_conversation_history(ctx, self._context_service, self._content_storage, self.name)
            ctx.conversation_history = conversation_history

        # Set stored system events flag for APIStage
        ctx.has_stored_system_events = self._context_service.events.has_system_events(ctx.context_id)
        ctx.add_decision(
            self.name,
            f"Platform context: {len(events)} events, {len(ctx.conversation_history)} loaded, has_stored_system={ctx.has_stored_system_events}",
        )

        # Add recent attachment info
        add_attachment_summary(
            ctx,
            session_id=ctx.session_id,
            builder=self._builder,
            config=self._config,
            stage_name=self.name,
        )

        # Build memories (relevant/identity) — also loads focused memories
        if not self._builder:
            raise ValueError("ContextStage requires context_builder for memory retrieval. Ensure context_builder is injected.")
        build_memories(
            ctx,
            self._builder,
            self._memory_service,
            self.name,
            skip_semantic_recall=skip_semantic_recall,
        )

        # Deduplicate conversation history against focused memories.
        # Must run AFTER build_memories because it needs focused_memories.
        deduplicate_focused_history_entries(ctx, stage_name=self.name)

        # Trim conversation history for WBS execution steps.
        # Must run AFTER build_memories because it needs focused_memories
        # to detect the ACTIVE_WBS marker and parse the current step.
        trim_wbs_execution_history(ctx, stage_name=self.name)

        # Post-completion trim: when the plan has completed and been
        # defocused, the conversation history may still be enormous
        # from WBS execution.  Apply foundation-only trimming so
        # process_results and other post-completion steps can fit
        # in context.
        trim_post_completion_history(ctx)

        return ctx
