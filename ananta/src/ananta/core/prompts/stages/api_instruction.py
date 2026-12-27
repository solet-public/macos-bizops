"""The instruction text of a prompt."""

from __future__ import annotations

import re

from ananta.core.prompts.context import PromptContext
from ananta.core.prompts.stages.api_memory_text import (
    APPENDIX_RELEVANT_CONTEXT_TITLE,
    format_memories,
)

# Lightweight JSON format instruction appended to the last user message
# when constrained decoding (response_format) is disabled.  The model
# sees the action schema from the process catalog and this instruction
# tells it to emit JSON in the standard envelope shape.
JSON_FORMAT_INSTRUCTION = (
    "\n\nRespond with a single JSON object. Do not include any text outside the JSON.\n"
    'Schema: {"step_summary": "<one sentence>", "actions": ['
    '{"process": {"provider_type": "<first part>", "provider": "<second part>", '
    '"function_name": "<third part>"}, "reason": "<one sentence>", "arguments": {...}}]}\n'
    "Split the declared process key on `::` to fill provider_type, provider, and function_name. "
    "For example, `plugin::audio_processing_plugin::generate_drone` becomes "
    'provider_type="plugin", provider="audio_processing_plugin", function_name="generate_drone".'
)


_ORIGINAL_REQUEST_RE = re.compile(r"\n+Original request:.*$", re.DOTALL)


def effective_user_prompt(ctx: PromptContext) -> str:
    """Resolve the user prompt, composing empty-observation notice with step driver.

    In plan continuation, GuidanceStage may have replaced the base
    result-processor prompt with the current step contract.  Preserve both:
    empty-observation notice first, current-step driver second.

    Non-plan empty observations keep replacement behavior to avoid pairing
    "no results" with stale normal guidance.
    """
    prompt = ctx.user_prompt or ""
    empty_prompt = ctx.user_prompt_when_observation_empty or ""

    if not ctx.observation_is_empty or not empty_prompt:
        return prompt

    if ctx.has_focused_plan and prompt:
        # Strip "Original request:" from the empty-observation notice
        # before composing.  The full request is already in settled
        # history; leaving it here causes the DOTALL stripping regex
        # in build_instruction_content to consume the step driver.
        cleaned = _ORIGINAL_REQUEST_RE.sub("", empty_prompt).rstrip()
        return f"{cleaned}\n\n{prompt}"

    return empty_prompt


def build_instruction_content(ctx: PromptContext) -> str:
    """Build instruction content from user_prompt and relevant memories.

    Excludes the instruction when:
    - The user input is already the instruction (opening turn)
    - The observation rendering is synthetic_driver (already combined)

    On the opening turn (no plan, no observation) the live user
    input appears as its own dialogue-frontier block, so the
    instruction block is suppressed entirely — returning empty
    prevents an extra USER message containing only the
    ``Original request:`` reprise.

    Relevant memories are only appended on continuation turns (when
    a focused plan or tool observation exists). On the opening turn
    the model has not yet executed recall, so pre-fetched semantic
    recall results would leak stale context from prior flows.
    """
    is_opening_turn = not ctx.has_focused_plan and not ctx.tool_observation
    if is_opening_turn:
        return ""

    parts: list[str] = []

    if ctx.attachment_summary:
        parts.append(ctx.attachment_summary)

    effective_prompt = effective_user_prompt(ctx)

    if effective_prompt:
        prompt = effective_prompt
        # Strip "Original request:" reprise for plan continuation turns.
        # The original request is already in conversation history; the
        # Codex NS06 fixtures never include it in the instruction block.
        if ctx.has_focused_plan:
            prompt = re.sub(
                r"\n+Original request:.*$",
                "",
                prompt,
                flags=re.DOTALL,
            ).rstrip()
        if prompt:
            parts.append(prompt)

    if ctx.relevant_memories:
        relevant_content = format_memories(
            ctx.relevant_memories,
            APPENDIX_RELEVANT_CONTEXT_TITLE,
        )
        parts.append(relevant_content)

    return "\n\n".join(parts)
