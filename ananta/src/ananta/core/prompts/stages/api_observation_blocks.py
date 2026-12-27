"""Blocks of the tool observation and of its instruction."""

from __future__ import annotations

from typing import Any

from ananta.core.prompts.context import (
    ContextLayer,
    MessageBlock,
    PromptContext,
    SourceKind,
    SourceReference,
)
from ananta.core.prompts.stages.api_instruction import (
    build_instruction_content,
    effective_user_prompt,
)
from ananta.core.prompts.stages.api_observation import (
    build_live_observation_trailer,
    observation_process_key,
    render_observation_content,
    validate_rendering_fields,
)


def classify_observation_blocks(
    ctx: PromptContext,
    rendering: dict[str, Any],
    seq: int,
    stage_name: str,
) -> list[MessageBlock]:
    """Create blocks for the tool observation and instruction.

    Uses message_rendering to determine placement:
    - working_evidence/assistant: observation block + separate instruction block
    - synthetic_driver/user: combined observation+instruction block
    - No rendering: observation as working_evidence, instruction as synthetic_driver

    When ``renderer_key`` is present in ``rendering``, calls the prompt-layer
    renderer to format the raw observation data instead of using the
    template-rendered text in ``ctx.tool_observation``.
    """
    if not ctx.tool_observation and not ctx.user_prompt:
        return []

    if rendering:
        validate_rendering_fields(rendering)

    # Render observation content via prompt-layer renderer when available
    observation_content = render_observation_content(ctx, rendering)

    target_slot = str(rendering.get("reasoning_slot", "working_evidence"))
    target_role = str(rendering.get("prompt_role", "assistant"))

    if target_slot == "synthetic_driver" and target_role == "user":
        return _build_combined_observation_block(ctx, seq, stage_name, observation_content)
    return _build_separate_observation_blocks(
        ctx,
        rendering,
        target_slot,
        target_role,
        seq,
        stage_name,
        observation_content,
    )


def _build_combined_observation_block(
    ctx: PromptContext,
    seq: int,
    stage_name: str,
    observation_content: str | None = None,
) -> list[MessageBlock]:
    """Build a single combined observation+instruction block (synthetic_driver/user).

    Combined blocks are user-role instruction messages — they do NOT carry
    a metadata trailer.  Trailers belong on persisted communication events
    (assistant-role observations handled by _build_separate_observation_blocks).
    """
    parts: list[str] = []
    obs = observation_content if observation_content is not None else ctx.tool_observation
    if obs:
        parts.append(obs)
    effective_prompt = effective_user_prompt(ctx)
    if effective_prompt:
        parts.append(effective_prompt)
    combined = "\n\n".join(parts)
    if not combined.strip():
        return []
    ctx.add_decision(stage_name, f"Combined observation+instruction: {len(combined)} chars")
    return [
        MessageBlock(
            block_id=f"obs-{seq}",
            context_layer="living_context",
            reasoning_slot="synthetic_driver",
            ephemeral=True,
            history_kind="none",
            source_kind="response_processor_output",
            subtype="combined_findings",
            source_reference=SourceReference(
                kind="process_key",
                ref=observation_process_key(ctx),
            ),
            transition_behavior="filtered",
            content=combined,
            sequence=seq,
        )
    ]


def _build_separate_observation_blocks(
    ctx: PromptContext,
    rendering: dict[str, Any],
    target_slot: str,
    target_role: str,
    seq: int,
    stage_name: str,
    observation_content: str | None = None,
) -> list[MessageBlock]:
    """Build separate observation and instruction blocks (working_evidence/assistant)."""
    blocks: list[MessageBlock] = []
    obs = observation_content if observation_content is not None else ctx.tool_observation

    if obs:
        # Append metadata trailer matching persisted OUTPUT event format
        trailer = build_live_observation_trailer(ctx)
        if trailer:
            obs = f"{obs}\n\n{trailer}"
        obs_layer: ContextLayer = rendering.get("context_layer", "living_context")
        obs_ephemeral = bool(rendering.get("ephemeral", True))
        obs_hk = str(rendering.get("history_kind", "none"))
        obs_tb = str(rendering.get("transition_behavior", "filtered"))
        obs_source: SourceKind = "response_processor_output"
        blocks.append(
            MessageBlock(
                block_id=f"obs-{seq}",
                context_layer=obs_layer,
                reasoning_slot=target_slot,  # type: ignore[arg-type]
                ephemeral=obs_ephemeral,
                history_kind=obs_hk,  # type: ignore[arg-type]
                source_kind=obs_source,
                subtype="observation",
                source_reference=SourceReference(
                    kind="process_key",
                    ref=observation_process_key(ctx),
                ),
                transition_behavior=obs_tb,  # type: ignore[arg-type]
                content=obs,
                sequence=seq,
            )
        )
        ctx.add_decision(stage_name, f"Tool observation ({target_slot}): {len(obs)} chars")
        seq += 1

    instruction = build_instruction_content(ctx)
    if instruction:
        blocks.append(
            MessageBlock(
                block_id=f"instr-{seq}",
                context_layer="living_context",
                reasoning_slot="synthetic_driver",
                ephemeral=True,
                history_kind="none",
                source_kind="runtime_instruction",
                subtype="processor_instruction",
                source_reference=SourceReference(kind="template", ref="user_prompt"),
                transition_behavior="filtered",
                content=instruction,
                sequence=seq,
            )
        )
        ctx.add_decision(stage_name, f"Instruction: {len(instruction)} chars")

    return blocks
