"""All sources of a prompt as message blocks."""

from __future__ import annotations

from ananta.core.prompts.context import (
    HistoryKind,
    MessageBlock,
    PromptContext,
    SourceReference,
)
from ananta.core.prompts.stages.api_files import (
    extract_file_from_observation,
    extract_generated_files_from_history,
    format_generated_files_summary,
)
from ananta.core.prompts.stages.api_focus_blocks import classify_focus_blocks
from ananta.core.prompts.stages.api_memory_text import format_identity
from ananta.core.prompts.stages.api_observation import (
    build_live_input_trailer,
    get_observation_rendering,
)
from ananta.core.prompts.stages.api_observation_blocks import classify_observation_blocks


def classify_blocks(ctx: PromptContext, stage_name: str) -> list[MessageBlock]:
    """Classify all sources into MessageBlock objects.

    Creates blocks from: system prompt, identity, conversation history,
    generated files, tool observation, focused memories, current user
    input, and user instruction.
    """
    blocks: list[MessageBlock] = []
    seq = 0

    # Static frame: system prompt + identity
    static_blocks = _classify_static_frame_blocks(ctx, seq, stage_name)
    blocks.extend(static_blocks)
    seq += len(static_blocks)

    # Settled history: conversation history entries
    history_blocks = _classify_history_blocks(ctx, stage_name)
    blocks.extend(history_blocks)
    if history_blocks:
        seq = len(history_blocks)

    # Working evidence: generated files summary
    gen_block = _classify_generated_files_block(ctx, seq)
    if gen_block:
        blocks.append(gen_block)
        seq += 1

    # Observation + instruction blocks (depend on message_rendering)
    rendering = get_observation_rendering(ctx)
    obs_blocks = classify_observation_blocks(ctx, rendering, seq, stage_name)
    blocks.extend(obs_blocks)
    seq += len(obs_blocks)

    # Working evidence: discovered process schema (from CatalogStage)
    disc_block = _classify_discovered_schema_block(ctx, seq)
    if disc_block:
        blocks.append(disc_block)
        seq += 1

    # Working state: focused memories (artifacts + plan as separate messages)
    focus_blocks = classify_focus_blocks(ctx, seq, stage_name)
    blocks.extend(focus_blocks)
    seq += len(focus_blocks)

    # Working evidence/driver: step guidance messages (from GuidanceStage)
    # Placed AFTER focused memories so the guidance article appears
    # immediately before the user driver — matching the canonical
    # message order.
    guidance_blocks = _classify_step_guidance_blocks(ctx, seq)
    blocks.extend(guidance_blocks)
    seq += len(guidance_blocks)

    # Dialogue frontier: current user input
    input_block = _classify_user_input_block(ctx, seq, stage_name)
    if input_block:
        blocks.append(input_block)

    return blocks


def _classify_static_frame_blocks(
    ctx: PromptContext,
    seq: int,
    stage_name: str,
) -> list[MessageBlock]:
    """Create static frame blocks for system prompt and identity."""
    blocks: list[MessageBlock] = []
    if ctx.system_prompt:
        blocks.append(
            MessageBlock(
                block_id=f"sys-{seq}",
                context_layer="ossified_context",
                reasoning_slot="static_frame",
                ephemeral=False,
                history_kind="none",
                source_kind="system_template",
                subtype="process_catalog",
                source_reference=SourceReference(kind="template", ref="system_prompt"),
                transition_behavior="stable",
                content=ctx.system_prompt,
                sequence=seq,
            )
        )
        ctx.add_decision(stage_name, f"System message: {len(ctx.system_prompt)} chars")
        seq += 1
    if ctx.identity_memories:
        content = format_identity(ctx.identity_memories)
        blocks.append(
            MessageBlock(
                block_id=f"sys-{seq}",
                context_layer="ossified_context",
                reasoning_slot="static_frame",
                ephemeral=False,
                history_kind="none",
                source_kind="system_template",
                subtype="identity",
                source_reference=SourceReference(kind="template", ref="identity_memories"),
                transition_behavior="stable",
                content=content,
                sequence=seq,
            )
        )
        ctx.add_decision(stage_name, f"Identity context: {len(ctx.identity_memories)} items")
    return blocks


def _classify_history_blocks(ctx: PromptContext, stage_name: str) -> list[MessageBlock]:
    """Create settled history blocks from conversation history."""
    blocks: list[MessageBlock] = []
    for i, msg in enumerate(ctx.conversation_history):
        raw_role = msg.get("role", "assistant")
        hk: HistoryKind
        if raw_role == "user":
            hk = "input_event"
        elif raw_role == "assistant":
            hk = "output_event"
        else:
            hk = "none"
        blocks.append(
            MessageBlock(
                block_id=f"hist-{i}",
                context_layer="ossified_context",
                reasoning_slot="settled_history",
                ephemeral=False,
                history_kind=hk,
                source_kind="persisted_event",
                subtype="conversation",
                source_reference=SourceReference(kind="event_sequence", ref=str(i)),
                transition_behavior="stable",
                content=msg.get("content", ""),
                sequence=i,
                prompt_role=raw_role,
            )
        )
    if blocks:
        ctx.add_decision(stage_name, f"Conversation history: {len(blocks)} messages")
    return blocks


def _classify_generated_files_block(
    ctx: PromptContext,
    seq: int,
) -> MessageBlock | None:
    """Create a working_evidence block for generated files summary."""
    generated_files = extract_generated_files_from_history(ctx)

    observation_file = extract_file_from_observation(ctx)
    if observation_file:
        existing_ids = {f.get("blob_id") for f in generated_files}
        if observation_file.get("blob_id") not in existing_ids:
            generated_files.append(observation_file)

    if not generated_files:
        return None

    summary = format_generated_files_summary(generated_files)
    return MessageBlock(
        block_id=f"genfiles-{seq}",
        context_layer="living_context",
        reasoning_slot="working_evidence",
        ephemeral=True,
        history_kind="none",
        source_kind="prompt_asset",
        subtype="generated_files",
        source_reference=SourceReference(kind="scan", ref="generated_files"),
        transition_behavior="filtered",
        content=f"[Recent files generated by system]\n{summary}",
        sequence=seq,
    )


def _classify_discovered_schema_block(
    ctx: PromptContext,
    seq: int,
) -> MessageBlock | None:
    """Create a working_evidence block for discovered process schema.

    The schema text is computed by CatalogStage and stored on
    ctx.discovered_schema_text.  Placed after observation blocks
    so the model sees: observation → schema details → instruction.
    """
    if not ctx.discovered_schema_text:
        return None

    ctx.add_decision(
        "api",
        f"Discovered schema block: {len(ctx.discovered_schema_text)} chars",
    )

    return MessageBlock(
        block_id=f"disc-schema-{seq}",
        context_layer="living_context",
        reasoning_slot="working_evidence",
        ephemeral=True,
        history_kind="none",
        source_kind="discovered_schema",
        subtype="invocation_schema",
        source_reference=SourceReference(
            kind="discovery",
            ref="query_process_registry",
        ),
        transition_behavior="filtered",
        content=ctx.discovered_schema_text,
        sequence=seq,
    )


def _classify_step_guidance_blocks(
    ctx: PromptContext,
    seq: int,
) -> list[MessageBlock]:
    """Create blocks for step guidance messages from GuidanceStage.

    Guidance messages are computed by GuidanceStage and stored on
    ctx.step_guidance_messages.  Each becomes either a working_evidence
    block (assistant role) or a synthetic_driver block (user role).
    """
    blocks: list[MessageBlock] = []
    for i, msg in enumerate(ctx.step_guidance_messages):
        role = msg.get("role", "assistant")
        content = msg.get("content", "")
        if not content:
            continue

        if role == "user":
            blocks.append(
                MessageBlock(
                    block_id=f"step-driver-{seq + i}",
                    context_layer="living_context",
                    reasoning_slot="synthetic_driver",
                    ephemeral=True,
                    history_kind="none",
                    source_kind="runtime_instruction",
                    subtype="step_driver",
                    source_reference=SourceReference(
                        kind="guidance",
                        ref="step_instruction",
                    ),
                    transition_behavior="filtered",
                    content=content,
                    sequence=seq + i,
                )
            )
        else:
            blocks.append(
                MessageBlock(
                    block_id=f"step-guidance-{seq + i}",
                    context_layer="living_context",
                    reasoning_slot="working_evidence",
                    ephemeral=True,
                    history_kind="none",
                    source_kind="prompt_asset",
                    subtype="step_guidance",
                    source_reference=SourceReference(
                        kind="guidance",
                        ref="guidance_article",
                    ),
                    transition_behavior="filtered",
                    content=content,
                    sequence=seq + i,
                )
            )

    if blocks:
        ctx.add_decision(
            "api",
            f"Step guidance blocks: {len(blocks)} ({sum(1 for b in blocks if b.prompt_role == 'assistant')} assistant, {sum(1 for b in blocks if b.prompt_role == 'user')} user)",
        )

    return blocks


def _classify_user_input_block(
    ctx: PromptContext,
    seq: int,
    stage_name: str,
) -> MessageBlock | None:
    """Create dialogue frontier block for current user input.

    Handles deduplication: if input is already in conversation history,
    marks current turn but returns None.

    Appends a JSON metadata trailer (namespace, source, posted_at,
    session_id) when IO metadata is available in flow_input, matching
    the trailer format used on persisted INPUT events.
    """
    user_input = _extract_user_input_text(ctx)
    if not user_input:
        return None
    if _input_already_in_history(user_input, ctx):
        ctx.has_current_user_turn = True
        ctx.add_decision(stage_name, "User input already in history, marking current turn")
        return None
    ctx.has_current_user_turn = True

    # Append metadata trailer matching persisted INPUT event format
    trailer = build_live_input_trailer(ctx)
    content = f"{user_input}\n\n{trailer}" if trailer else user_input

    ctx.add_decision(stage_name, f"User input: {len(content)} chars")
    return MessageBlock(
        block_id=f"input-{seq}",
        context_layer="living_context",
        reasoning_slot="dialogue_frontier",
        ephemeral=False,
        history_kind="input_event",
        source_kind="human_input",
        subtype="user_request",
        source_reference=SourceReference(kind="flow_input", ref="original_input"),
        transition_behavior="living_to_ossified",
        content=content,
        sequence=seq + 1000,  # High sequence: after promoted blocks
    )


def _extract_user_input_text(ctx: PromptContext) -> str | None:
    """Extract current user input from resolved_action_params."""
    prompt_part = ctx.resolved_action_params.get("prompt", {})
    user_part = prompt_part.get("user", {}) if isinstance(prompt_part, dict) else {}
    flow_input = user_part.get("flow_input", {}) if isinstance(user_part, dict) else {}
    raw = flow_input.get("original_input") if isinstance(flow_input, dict) else None
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _input_already_in_history(user_input: str, ctx: PromptContext) -> bool:
    """Check if user input is already present in conversation history.

    Uses startswith because persisted INPUT events may have a JSON
    metadata trailer appended by ContextStage.
    """
    for msg in reversed(ctx.conversation_history):
        if msg.get("role") == "user" and msg.get("content", "").startswith(user_input):
            return True
    return False
