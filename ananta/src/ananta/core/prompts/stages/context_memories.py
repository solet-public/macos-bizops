"""Focused, relevant and identity memories of a prompt."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from ananta.core.prompts.context import ACTIVE_PLAN_MARKER, PromptContext

if TYPE_CHECKING:
    from ananta.core.services.prompt_context_builder import PromptContextBuilder


# Keys for extracting flow_input from resolved_action_params (no magic strings)
PROMPT_KEY = "prompt"
PROMPT_USER_KEY = "user"
FLOW_INPUT_KEY = "flow_input"
ORIGINAL_INPUT_KEY = "original_input"


def load_focused_memories(
    ctx: PromptContext,
    memory_service: object | None,
    stage_name: str,
) -> None:
    """Load focused memories from the focus buffer.

    Focused memories get highest priority in context rendering.
    Gracefully handles missing memory service (focus buffer is optional).
    Respects profile_include_focused_memories flag.
    """
    if not ctx.profile_include_focused_memories:
        ctx.add_decision(stage_name, "Focused memories: skipped (profile flag)")
        return
    if not memory_service:
        return

    get_focused = getattr(memory_service, "get_focused", None)
    if not callable(get_focused):
        return

    # Focus is session-scoped (JOS-02): assemble THIS session's pins.
    # A session-less assembly has no focus by definition (V-5 ruling).
    if not ctx.session_id:
        ctx.add_decision(stage_name, "Focused memories: skipped (no session)")
        return

    envelope = get_focused(session_id=ctx.session_id)
    if not isinstance(envelope, dict):
        raise TypeError(f'memory_service.get_focused() must return the {{"memories": [...], "count": N}} envelope, got {type(envelope).__name__}')

    focused = envelope.get("memories")
    if isinstance(focused, list) and focused:
        ctx.focused_memories = focused
        ctx.has_focused_plan = any(isinstance(m.get("content"), str) and ACTIVE_PLAN_MARKER in m["content"] for m in focused)
        ctx.add_decision(stage_name, f"Focused memories: {len(focused)} items")


def _require_original_input(ctx: PromptContext) -> str:
    """Extract original user input for memory recall.

    Source of truth: flow_input.original_input from resolved_action_params.
    This is the user's actual request, not the action result wrapper.

    Args:
        ctx: PromptContext with resolved_action_params

    Returns:
        Original user input string

    Raises:
        ValueError: If flow_input or original_input is missing/malformed
    """
    prompt = ctx.resolved_action_params.get(PROMPT_KEY, {})
    user = prompt.get(PROMPT_USER_KEY, {}) if isinstance(prompt, dict) else {}
    flow_input_raw = user.get(FLOW_INPUT_KEY) if isinstance(user, dict) else None

    if not flow_input_raw:
        raise ValueError(f"{PROMPT_KEY}.{PROMPT_USER_KEY}.{FLOW_INPUT_KEY} is required for memory recall")

    # flow_input is a JSON string from template function
    if isinstance(flow_input_raw, str):
        try:
            flow_input = json.loads(flow_input_raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"{FLOW_INPUT_KEY} must be valid JSON: {e}") from e
    elif isinstance(flow_input_raw, dict):
        flow_input = flow_input_raw
    else:
        raise ValueError(f"{FLOW_INPUT_KEY} must be a JSON string or dict")

    original_input = flow_input.get(ORIGINAL_INPUT_KEY)
    if not isinstance(original_input, str):
        raise ValueError(f"{FLOW_INPUT_KEY}.{ORIGINAL_INPUT_KEY} must be a string")

    return original_input


def _get_recall_query(ctx: PromptContext) -> str:
    """Get query for memory recall.

    Extracts flow_input.original_input from resolved action params.
    This is the user's actual request, used for semantic recall.

    Contract (fail-fast, no fallback):
    - Non-empty string: Use for semantic recall
    - Empty string in original_input: System-triggered flow, skip semantic recall
    - Missing/invalid flow_input: Fail-fast (configuration error)

    Args:
        ctx: PromptContext with resolved_action_params

    Returns:
        Recall query string (empty for system-triggered flows)

    Raises:
        ValueError: If flow_input is missing or malformed (fail-fast).
    """
    return _require_original_input(ctx)


def load_delegated_memories(
    ctx: PromptContext,
    builder: PromptContextBuilder,
    memory_service: object | None,
    stage_name: str,
    *,
    skip_semantic_recall: bool = False,
) -> None:
    """Build memories for delegated mode."""
    # When semantic recall is disabled, do not require flow_input.original_input.
    # This allows artifact authoring profiles to skip recall without needing
    # to provide a flow_input shim.
    if skip_semantic_recall:
        recall_query = ""
    else:
        # Use original user input for recall, not action result wrapper
        # Fail-fast if flow_input.original_input is missing (but empty string is valid)
        recall_query = _get_recall_query(ctx)

    # Skip semantic recall in these cases:
    # 1. Empty recall query = system-triggered flow (process_error, process_results)
    # 2. skip_semantic_recall=True = intent classification mode (prevents memory pollution)
    if skip_semantic_recall:
        ctx.add_decision(stage_name, "Semantic recall skipped: profile or skip flag")
        llm_context = builder.build_context(
            session_id=ctx.session_id,
            user_input="",  # Empty query = skip semantic recall
            max_recent_events=0,  # Delegated mode: model manages its own history
        )
    elif not recall_query:
        ctx.add_decision(stage_name, "Semantic recall skipped: empty original_input (system-triggered flow)")
        # Get identity memories without semantic recall
        llm_context = builder.build_context(
            session_id=ctx.session_id,
            user_input="",  # Empty query = skip semantic recall
            max_recent_events=0,  # Delegated mode: model manages its own history
        )
    else:
        llm_context = builder.build_context(
            session_id=ctx.session_id,
            user_input=recall_query,
            max_recent_events=0,  # Delegated mode: model manages its own history
        )

    # Load focused memories (highest priority)
    load_focused_memories(ctx, memory_service, stage_name)

    # Set memories from builder results
    ctx.relevant_memories = llm_context.relevant_memories or []
    ctx.identity_memories = llm_context.identity_memories or []
    if recall_query and not skip_semantic_recall:  # Only log count if we did semantic recall
        ctx.add_decision(stage_name, f"Relevant memories: {len(ctx.relevant_memories)} memories")
    ctx.add_decision(stage_name, f"Identity memories: {len(ctx.identity_memories)} items")

    # CRITICAL: Identity must NEVER be empty - fail-fast if retrieval failed
    if not ctx.identity_memories:
        raise ValueError(f"Identity memories are empty - the system cannot function without identity. Check that memories with tag 'identity' exist. flow_id={ctx.flow_id}")


def build_memories(
    ctx: PromptContext,
    builder: PromptContextBuilder,
    memory_service: object | None,
    stage_name: str,
    *,
    skip_semantic_recall: bool = False,
) -> None:
    """Build relevant/identity memories from memory service.

    Args:
        ctx: PromptContext to populate
        skip_semantic_recall: If True, skip semantic recall (intent classification mode)
    """
    # When semantic recall is disabled, do not require flow_input.original_input.
    if skip_semantic_recall:
        recall_query = ""
    else:
        recall_query = _get_recall_query(ctx)

    # Skip semantic recall in these cases:
    # 1. skip_semantic_recall=True = intent classification mode (prevents memory pollution)
    # 2. Empty recall query = system-triggered flow (process_error, process_results)
    if skip_semantic_recall:
        ctx.add_decision(stage_name, "Semantic recall skipped: intent classification mode (skip_semantic_recall=True)")
        llm_context = builder.build_context(
            session_id=ctx.session_id,
            user_input="",
            max_recent_events=0,
        )
    elif not recall_query:
        ctx.add_decision(stage_name, "Semantic recall skipped: empty original_input (system-triggered flow)")
        llm_context = builder.build_context(
            session_id=ctx.session_id,
            user_input="",
            max_recent_events=0,
        )
    else:
        llm_context = builder.build_context(
            session_id=ctx.session_id,
            user_input=recall_query,
            max_recent_events=0,
        )
        relevant_count = len(llm_context.relevant_memories or [])
        ctx.add_decision(stage_name, f"Relevant memories: {relevant_count} memories")

    # Load focused memories (highest priority)
    load_focused_memories(ctx, memory_service, stage_name)

    ctx.relevant_memories = llm_context.relevant_memories or []
    ctx.identity_memories = llm_context.identity_memories or []
    ctx.add_decision(stage_name, f"Identity memories: {len(ctx.identity_memories)} items")

    if not ctx.identity_memories:
        raise ValueError(f"Identity memories are empty - the system cannot function without identity. Check that memories with tag 'identity' exist. flow_id={ctx.flow_id}")
