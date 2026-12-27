"""Blocks of the focused memories."""

from __future__ import annotations

import logging
from typing import Any

from ananta.core.prompts.context import (
    ACTIVE_PLAN_MARKER,
    MessageBlock,
    PromptContext,
    SourceReference,
)
from ananta.core.prompts.stages.api_focus import (
    compact_focused_memories,
    format_focused_parts,
)

logger = logging.getLogger(__name__)


# Content markers for planning artifacts that should be excluded from
# the prompt during WBS execution.  The WBS itself stays in focused
# memories for schema building / bound-argument lifting, but is not
# rendered into the model's context.
_WBS_EXEC_ARTIFACT_MARKERS = (
    "# Work Manifest",
    "MANIFEST ID:",
    "# Composition Design Document",
    "DESIGN ID:",
    "DOCUMENT ID:",
    "# Composition Sketch",
    "SKETCH ID:",
    "# Work Breakdown Structure",
    "WBS ID:",
    "# Resolved Intake State",
    "INTAKE ID:",
)


def filter_focus_for_wbs_execution(
    ctx: PromptContext,
) -> list[dict[str, Any]]:
    """Filter focused memories for WBS execution context.

    During WBS execution, only the active plan is needed in the
    prompt.  Planning artifacts (manifest, sketch, WBS document,
    intake state) are excluded to keep the context lean.  The full
    focused_memories list is preserved on ``ctx`` for platform-
    internal processing (schema building, bound-argument lifting).
    """
    if not ctx.is_wbs_active_plan:
        return ctx.focused_memories

    filtered: list[dict[str, Any]] = []
    dropped = 0
    for mem in ctx.focused_memories:
        content = mem.get("content", "")
        if not isinstance(content, str):
            filtered.append(mem)
            continue
        if ACTIVE_PLAN_MARKER in content:
            filtered.append(mem)
            continue
        if any(marker in content[:100] for marker in _WBS_EXEC_ARTIFACT_MARKERS):
            dropped += 1
            continue
        filtered.append(mem)
    if dropped:
        logger.info(
            "APISTAGE_FOCUS_FILTER: Excluded %d artifact(s) from focus rendering (WBS execution context)",
            dropped,
        )
    return filtered


def classify_focus_blocks(
    ctx: PromptContext,
    seq: int,
    stage_name: str,
) -> list[MessageBlock]:
    """Create separate working-state blocks for each focused memory.

    Each focused item (artifact, plan) becomes its own assistant
    message so the model sees clean document boundaries.

    During WBS execution, only the active plan is rendered.
    Planning artifacts (manifest, sketch, WBS, intake) are
    excluded — they bloat the context and the step contract
    already provides the bound arguments.
    """
    if not ctx.focused_memories:
        return []
    memories = filter_focus_for_wbs_execution(ctx)
    memories = compact_focused_memories(memories)
    parts = format_focused_parts(
        memories,
        history_memory_ids=ctx.history_memory_ids,
    )
    if not parts:
        return []
    ctx.add_decision(stage_name, f"Active focus: {len(parts)} items")
    blocks: list[MessageBlock] = []
    for i, content in enumerate(parts):
        blocks.append(
            MessageBlock(
                block_id=f"focus-{seq + i}",
                context_layer="living_context",
                reasoning_slot="working_state",
                ephemeral=True,
                history_kind="none",
                source_kind="focus_state",
                subtype="active_plan",
                source_reference=SourceReference(
                    kind="focus_buffer",
                    ref="focused_memories",
                ),
                transition_behavior="replaced",
                content=content,
                sequence=seq + i,
            )
        )
    return blocks
