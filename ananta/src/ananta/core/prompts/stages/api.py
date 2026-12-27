"""APIStage - Builds final LLM API payload.

Assembles the message array and API payload from accumulated context.
Note: temperature and max_tokens are NOT set here - they come from
the inference plugin config (default_inference_plugin.json).
"""

from __future__ import annotations

import logging

from ananta.core.prompts.api_stage.serialization import resolve_role
from ananta.core.prompts.context import MessageBlock, PromptContext
from ananta.core.prompts.stages.api_blocks import classify_blocks
from ananta.core.prompts.stages.api_delegated import build_messages_delegated_mode
from ananta.core.prompts.stages.api_frontier import identify_dialogue_frontier
from ananta.core.prompts.stages.api_instruction import JSON_FORMAT_INSTRUCTION

logger = logging.getLogger(__name__)


def _inject_json_format_instruction_into_blocks(blocks: list[MessageBlock]) -> None:
    """Append JSON format instruction to the last user-role block.

    Scans from the end to find the last user-role block and appends
    the format instruction to its content.  The instruction survives
    the assembly re-serialization because it lives in the block, not
    in the serialized messages list.
    """
    for block in reversed(blocks):
        if resolve_role(block) == "user":
            block.content = block.content + JSON_FORMAT_INSTRUCTION
            logger.info(
                "JSON_FORMAT: Injected into block %s (%d chars)",
                block.block_id,
                len(block.content),
            )
            return
    logger.warning("JSON_FORMAT: No user-role block found for format injection")


class APIStage:
    """Builds final API payload from accumulated context.

    Assembles:
    - System message from formatted prompt
    - Memory context (identity + relevant memories)
    - Conversation history
    - User message
    - Response format with JSON schema (if output_schema present)

    Note: Does NOT set temperature/max_tokens - those come from inference plugin config.
    """

    name = "api"

    def __init__(self) -> None:
        """Initialize API stage.

        No parameters - inference settings come from plugin config.
        """

    def execute(self, ctx: PromptContext) -> PromptContext:
        """Build final messages and API payload.

        Both modes use cache-friendly ordering:
        - Static prefix: system prompt, identity memories, conversation history
        - Dynamic suffix: user prompt with appendix (relevant memories + environment)

        Platform mode appendix: relevant memories + environment
        Delegated mode appendix: relevant memories + environment

        Args:
            ctx: PromptContext with all prior stages completed

        Returns:
            Same context with messages and api_payload set
        """
        if ctx.context_id:
            messages = self._build_messages_platform_mode(ctx)
        else:
            messages = build_messages_delegated_mode(ctx, self.name)

        ctx.messages = messages

        # Build API payload - only messages and response format
        # temperature/max_tokens come from inference plugin config
        ctx.api_payload = {
            "messages": messages,
        }

        # Unconstrained decoding: do NOT inject response_format.
        # The format instruction is injected into the last user-role
        # MessageBlock by _inject_json_format_instruction_into_blocks
        # (called in _build_messages_platform_mode).  The model produces
        # valid JSON guided by the prompt text; grammar enforcement is
        # skipped to avoid LM Studio grammar explosion on long strings.
        if ctx.output_schema:
            ctx.add_decision(self.name, "Unconstrained mode (no response_format)")

        ctx.add_decision(self.name, f"Total messages: {len(messages)}")

        return ctx

    def _build_messages_platform_mode(self, ctx: PromptContext) -> list[dict[str, str]]:
        """Build messages using block-based assembly (Section 7).

        Pipeline: classify → frontier → order → serialize.
        Ordering rule:
          1. ossified_context.static_frame
          2. ossified_context.settled_history  (chronological)
          3. living_context.working_evidence   (if present)
          4. living_context.working_state
          5. living_context.dialogue_frontier OR synthetic_driver (current-step driver)  (last)
        """
        blocks = classify_blocks(ctx, self.name)
        blocks = identify_dialogue_frontier(blocks, ctx, self.name)
        has_schema = ctx.output_schema is not None
        logger.info(
            "PLATFORM_MODE: %d blocks, output_schema=%s",
            len(blocks),
            has_schema,
        )
        if has_schema:
            _inject_json_format_instruction_into_blocks(blocks)
        ordered = sorted(blocks, key=lambda b: b.sort_key)
        ctx.message_blocks = ordered
        ctx.add_decision(self.name, f"Block assembly: {len(ordered)} blocks")
        return [{"role": resolve_role(b), "content": b.content} for b in ordered]
