"""The messages a plan is generated from."""

from __future__ import annotations

import re
from typing import Any

from ananta.error_handling import FrameworkError

from .platform_access import PlatformAccess
from .platform_adapters import extract_arg_properties


class PlanPrompt:
    """Builds and serializes the plan generation messages."""

    def __init__(self, *, platform: PlatformAccess, system_prompt: str, identity_text: str) -> None:
        self._platform = platform
        self.logger = platform.logger
        self._system_prompt = system_prompt
        self._identity_text = identity_text

    @property
    def orchestrator_ref(self) -> Any:
        return self._platform.orchestrator_ref

    def assemble_plan_prompt(
        self,
        goal: str,
        topic: str | None = None,
        context: str | None = None,
    ) -> list[dict[str, str]]:
        """Build plan messages via the prompt assembly contract."""
        raw_messages = self._build_plan_messages(goal, topic=topic, context=context)
        return self._apply_thinking_serialization(raw_messages, "plan_generation")

    def _apply_thinking_serialization(
        self,
        raw_messages: list[dict[str, str]],
        action_name: str,
    ) -> list[dict[str, str]]:
        """Route pre-built messages through the assembly contract.

        Applies THINKING_PROFILE serialization (role merge, system
        consolidation) for consistency.  Resolves the prompt assembly
        service via ``ServiceName.PROMPT_ASSEMBLY_SERVICE`` — no
        concrete plugin lookup.
        """
        from ananta.core.orchestration.service_bindings import ServiceName
        from ananta.interfaces.prompt_assembly_interface import (
            PromptAssemblyServiceInterface,
        )
        from ananta.services.inference_service.assembly_types import (
            PromptAssemblyRequest,
        )

        if not self.orchestrator_ref:
            raise FrameworkError("Thinking plugin requires orchestrator for prompt assembly")

        service = self.orchestrator_ref.get_service(
            ServiceName.PROMPT_ASSEMBLY_SERVICE,
        )
        if service is None:
            raise FrameworkError("PromptAssemblyService not available — ServiceManager may not be initialized")

        assembly_service: PromptAssemblyServiceInterface = service  # type: ignore[assignment]
        request = PromptAssemblyRequest(
            profile_name="thinking",
            flow_id="",
            action_name=action_name,
            session_id="",
            pre_built_messages=tuple(raw_messages),
        )
        result = assembly_service.assemble_prompt(request)
        return list(result.messages)

    def _build_plan_messages(
        self,
        goal: str,
        topic: str | None = None,
        context: str | None = None,
    ) -> list[dict[str, str]]:
        """Build messages for plan generation.

        Structure:
        - system(rules), system(identity), assistant(kb_context),
          [assistant(prior_observation)], user(goal)

        The knowledge base context provides reference plans, process contracts,
        and workflow patterns as grounding material for the thinking model.

        Args:
            goal: The user's full goal text.
            topic: Domain topic for knowledge base search.
            context: Prior observation from the vertex that preceded create_extended_plan
                (e.g., knowledge base search results). Injected as assistant
                message so the planner sees what the model learned before deciding
                to plan.
        """
        messages: list[dict[str, str]] = []

        # 1. System prompt (rules)
        if self._system_prompt:
            messages.append({"role": "system", "content": self._system_prompt})

        # 2. Identity
        if self._identity_text:
            messages.append({"role": "system", "content": self._identity_text})

        # 3. Knowledge base context (assistant role to avoid cache-breaking rehoisting)
        kb_context = self._build_knowledge_base_context(goal, topic=topic)
        if kb_context:
            messages.append({"role": "assistant", "content": kb_context})

        # 4. Prior observation context from the calling vertex
        if context:
            messages.append({"role": "assistant", "content": context})

        # 5. User goal (just the goal, no registry dump or rules)
        messages.append({"role": "user", "content": goal})

        return messages

    def _build_knowledge_base_context(self, goal: str, topic: str | None = None) -> str:
        """Fetch planning reference articles from knowledge base for the thinking model.

        Searches for planning patterns, reference plans, and process contracts.
        Formats results as article sections with provenance headers, followed by
        a PROCESS CONTRACTS section extracted from the articles.

        Args:
            goal: The user's full goal (fallback search query).
            topic: Domain topic (preferred search query).

        Returns empty string if knowledge service unavailable or no results.
        """
        results = self._search_planning_references(topic or goal)
        if not results:
            return ""

        intro = "The following reference material was retrieved from the knowledge base."
        article_blocks: list[str] = []
        all_article_content: list[str] = []

        for i, article in enumerate(results, 1):
            formatted = PlanPrompt._format_article_block(article, i)
            if formatted is None:
                continue
            block, clipped = formatted
            article_blocks.append(block)
            all_article_content.append(clipped)

        if not article_blocks:
            return ""

        # Join: intro \n\n first_article --- second_article --- PROCESS CONTRACTS
        body_sections = list(article_blocks)

        # Append PROCESS CONTRACTS section extracted from knowledge base articles
        contracts = self._extract_process_contracts(all_article_content)
        if contracts:
            body_sections.append(contracts)

        return intro + "\n\n" + "\n\n---\n\n".join(body_sections)

    def _search_planning_references(self, query: str) -> list[Any] | None:
        """Search knowledge base for planning references. Returns results list or None."""
        knowledge_service = self._platform.get_knowledge_service()
        if not knowledge_service:
            return None

        try:
            result = knowledge_service.search(
                query=query,
                top_k=5,
                tags=["knowledge:tag:planning_reference"],
                min_score=0.60,
            )
        except Exception as e:  # noqa: BLE001
            self.logger.warning(f"KB planning reference retrieval failed: {e}")
            return None

        if not isinstance(result, dict):
            return None

        results = result.get("results", [])
        if not isinstance(results, list) or not results:
            return None
        return results

    def _extract_process_contracts(self, article_contents: list[str]) -> str:
        """Extract process keys from KB articles and build a PROCESS CONTRACTS section.

        Scans article content for fully-qualified process keys
        (provider_type::provider::function_name), looks up each in the discovery
        service to get parameter names, and formats a compact reference.

        Returns empty string if no process keys found or discovery unavailable.
        """
        # Extract all process keys from article content
        combined = "\n".join(article_contents)
        process_key_pattern = re.compile(r"(?:plugin|service_interface)::\w+::\w+")
        found_keys: list[str] = list(dict.fromkeys(process_key_pattern.findall(combined)))

        if not found_keys:
            return ""

        try:
            discovery_service = self._platform.get_discovery_service()
        except FrameworkError:
            return ""

        lines: list[str] = ["PROCESS CONTRACTS:"]

        for process_key in found_keys:
            process_data = discovery_service.get_process_by_key(process_key)
            if not process_data:
                continue

            extracted = extract_arg_properties(process_data)
            if extracted is None:
                continue
            arg_props, required_names = extracted

            # Exclude platform-internal fields from contracts
            _EXCLUDED_PARAMS = {"state", "session_id", "job_result_ref"}
            params: list[str] = []
            for name, prop in arg_props.items():
                if name in _EXCLUDED_PARAMS:
                    continue
                params.append(PlanPrompt._format_param_line(name, prop, required_names))

            if params:
                lines.append(f"\n{process_key}:")
                lines.extend(params)

        return "\n".join(lines) if len(lines) > 1 else ""

    @staticmethod
    def _format_article_block(article: object, index: int) -> tuple[str, str] | None:
        if not isinstance(article, dict):
            return None
        content = article.get("content")
        if not isinstance(content, str) or not content.strip():
            return None

        source = str(article.get("file_path", "unknown"))
        knowledge_base_name = str(article.get("knowledge_base", "unknown"))
        score = article.get("score")
        raw_tags = article.get("article_tags", [])
        role = article.get("article_role", "reference")

        score_str = f", score: {score:.2f}" if isinstance(score, float) else ""
        # Strip knowledge:tag: prefix for compact display
        display_tags = [t.removeprefix("knowledge:tag:") for t in raw_tags] if isinstance(raw_tags, list) else []
        tags_str = f", tags: {', '.join(display_tags)}" if display_tags else ""

        header = f"ARTICLE {index} (role: {role}, source: {knowledge_base_name}/{source}{score_str}{tags_str}):"
        clipped = content.strip()[:8000]
        return f"{header}\n\n{clipped}", clipped

    @staticmethod
    def _format_param_line(name: str, prop: object, required_names: set[str]) -> str:
        if not isinstance(prop, dict):
            return name
        param_type = prop.get("type", "string")
        req = " REQUIRED" if name in required_names else ""
        desc = prop.get("description", "")
        brief = f" — {desc}" if desc else ""
        return f"  {name} ({param_type}{req}){brief}"
