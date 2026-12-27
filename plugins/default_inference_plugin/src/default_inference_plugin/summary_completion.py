"""The text completion behind a compaction summary."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from ananta.core.domain.error_codes import ErrorCode
from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.error_handling import PluginError
from ananta.interfaces import InferenceRequest
from ananta.services.context_management.compaction_types import CompactionRequest

if TYPE_CHECKING:
    from .providers.lm_studio_provider import LMStudioProvider


class SummaryCompletion:
    """Writes the summary of a conversation with the configured model."""

    def __init__(
        self,
        name: str,
        *,
        get_provider: Callable[[], LMStudioProvider | None],
        get_system_text: Callable[[], str | None],
        get_logger: Callable[[], logging.Logger],
        require_ready: Callable[[], None],
    ) -> None:
        self._name = name
        self._get_provider = get_provider
        self._get_system_text = get_system_text
        self._get_logger = get_logger
        self._require_ready = require_ready

    def generate_compaction_summary(self, request: CompactionRequest) -> str:
        """Generate summary from messages. Required if supports_compaction=True.

        Args:
            request: The compaction request with messages and config.

        Returns:
            Generated summary text.

        Raises:
            PluginError: If summary generation fails.
        """
        # Build prompt for summary generation
        messages_text = "\n".join(f"[{msg.get('role', 'unknown')}]: {msg.get('content', '')}" for msg in request.messages_to_summarize)

        existing_summary_text = ""
        if request.existing_summary:
            existing_summary_text = f"\nExisting summary to incorporate:\n{request.existing_summary}\n"

        prompt = f"""Generate a concise summary of the following conversation.
{existing_summary_text}
Conversation:
{messages_text}

The summary should:
- Capture key points and decisions
- Be {request.summary_budget_chars} characters or less
- Focus on information needed for future context

Summary:"""

        return self.generate_text_completion(
            prompt=prompt,
            max_tokens=request.max_tokens,
            temperature=request.temperature,
        )

    def generate_text_completion(
        self,
        prompt: str,
        *,
        max_tokens: int,
        temperature: float,
    ) -> str:
        """Generate text completion.

        Does not store INPUT/OUTPUT events (hidden from context).

        Args:
            prompt: The prompt text to complete.
            max_tokens: Maximum tokens to generate.
            temperature: Sampling temperature.

        Returns:
            The generated completion text.

        Raises:
            PluginError: If completion fails.
        """
        self._require_ready()

        provider = self._get_provider()
        if not provider:
            raise PluginError(
                message="Cannot generate completion: provider not initialized",
                error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
                plugin_name=self._name,
            )

        raw_messages = self._build_text_completion_messages(prompt)

        # Route through assembly contract for consistent serialization
        from ananta.core.prompts.profiles import TEXT_COMPLETION_PROFILE
        from ananta.services.inference_service.assembly import (
            assemble_prompt as _assemble,
        )
        from ananta.services.inference_service.assembly_types import PromptAssemblyRequest

        assembly_request = PromptAssemblyRequest(
            profile_name="text_completion",
            flow_id="",
            action_name="text_completion",
            session_id="",
            pre_built_messages=tuple(raw_messages),
        )
        assembly_result = _assemble(
            assembly_request,
            TEXT_COMPLETION_PROFILE,
            None,
        )

        req = InferenceRequest(
            prompt=list(assembly_result.messages),
            max_tokens=max_tokens,
            temperature=temperature,
            use_structured_output=False,
            hide_from_context=True,
        )
        result = provider.generate_completion(req)

        return self._extract_completion_text(result)

    def _build_text_completion_messages(
        self,
        prompt: str,
    ) -> list[dict[str, str]]:
        """Build messages list for text completion.

        Structure: [system, prompt]

        Args:
            prompt: The prompt text to complete.

        Returns:
            List of message dicts with role and content keys.
        """
        messages: list[dict[str, str]] = []

        # Add system prompt with built-in processes injected at request time
        system_prompt = self._get_system_prompt_with_builtins()
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        # Add the prompt as the final user message
        messages.append({"role": "user", "content": prompt})
        self._get_logger().info(f"TEXT_COMPLETION: Total messages: {len(messages)}")

        return messages

    def _get_system_prompt_with_builtins(self) -> str | None:
        """Get the baseline system prompt with stale injected sections stripped.

        Returns the cached system prompt with any previously-persisted process
        catalog or plan execution blocks removed. The fresh catalog is injected
        at request time by ``CatalogStage``.

        Returns:
            Clean baseline system prompt, or None if no cached prompt.
        """
        content = self._get_system_text()
        if not content:
            return None

        content = self._strip_section(content, self._BUILTIN_PROCESSES_HEADER)
        content = self._strip_section(content, self._CORE_PROCESSES_HEADER)
        content = self._strip_section(content, self._IO_PROCESSES_HEADER)
        content = self._strip_section(content, self._PLAN_EXECUTION_HEADER)
        content = self._strip_section(content, "## Plugin Process Availability")
        return content

    # Sentinel headers for dedupe detection / section stripping
    _BUILTIN_PROCESSES_HEADER = "## Built-in Processes"
    _CORE_PROCESSES_HEADER = "## Core Processes"
    _IO_PROCESSES_HEADER = "## IO Processes"
    _PLAN_EXECUTION_HEADER = "## Plan Execution"

    @staticmethod
    def _strip_section(content: str, header: str) -> str:
        """Remove a ``## Header`` section from content if present.

        Sections are delimited by the next ``\\n## `` marker or end-of-string.
        Trailing whitespace from the removal is cleaned up.
        """
        if header not in content:
            return content
        start = content.index(header)
        end = content.find("\n## ", start + len(header))
        if end == -1:
            end = len(content)
        result = content[:start].rstrip() + content[end:]
        return result.strip()

    def _extract_completion_text(self, result: ActionResult) -> str:
        """Extract completion text from inference result.

        Args:
            result: The inference result from the provider.

        Returns:
            The extracted completion text.

        Raises:
            PluginError: If completion failed or response format is invalid.
        """
        if result.get("action_status") != ActionStatus.COMPLETED.value:
            error_detail = result.get("error")
            error_msg = error_detail.get("message", "Unknown error") if error_detail else "Unknown error"
            raise PluginError(
                message=f"Completion failed: {error_msg}",
                error_code=ErrorCode.PLUGIN_EXECUTION_ERROR,
                plugin_name=self._name,
            )

        # Extract text content from response
        # LM Studio returns data.result.completion (plain text)
        data = result.get("data") or {}
        raw_result = data.get("result", {})
        if not isinstance(raw_result, dict):
            raise PluginError(
                message=f"Invalid response format: {type(raw_result)}",
                error_code=ErrorCode.PLUGIN_EXECUTION_ERROR,
                plugin_name=self._name,
            )

        # LM Studio format: data.result.completion
        completion = raw_result.get("completion", "")
        if not completion:
            raise PluginError(
                message="No completion text in response",
                error_code=ErrorCode.PLUGIN_EXECUTION_ERROR,
                plugin_name=self._name,
            )
        return str(completion)
