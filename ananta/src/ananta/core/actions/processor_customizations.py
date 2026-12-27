from __future__ import annotations

import logging
from typing import Any

from ananta.core.actions.process_definitions import ProcessDefinitions
from ananta.core.domain.error_codes import ErrorCode
from ananta.error_handling import FrameworkError

logger = logging.getLogger(__name__)

# Type alias for JSON-like config/template data that is dynamically typed at runtime
JsonDict = dict[str, Any]


class ProcessorCustomizations:
    def __init__(self, definitions: ProcessDefinitions) -> None:
        self.definitions = definitions

    def _build_customization_user_content(self, customizations: JsonDict) -> JsonDict:
        """Build user content prompt from customizations.

        Produces the user message format validated in prompt engineering sets:
        boilerplate → output guidance → attachment guidance →
        presentation guidance → original request.

        NOTE: session_id is conveyed via the user message metadata trailer
        (e.g., {"namespace":"...","source":"...","session_id":"...","posted_at":"..."})
        so the model can read it from the persisted conversation message.
        """
        output_action_guidance = customizations.get("output_action_guidance", "")
        if output_action_guidance:
            output_instructions = [output_action_guidance]
        else:
            output_instructions = [
                "Determine the appropriate next action based on the observation and the original request.",
                "If the information requested is available, present it via post_message.",
                "If additional actions are needed to fulfill the request, take those actions.",
            ]

        instructions: list[str] = list(output_instructions)

        presentation_guidance = customizations.get("presentation_guidance", "")
        if presentation_guidance:
            instructions.append("")
            instructions.append(f"Response format: {presentation_guidance}")

        user_content: JsonDict = {
            "instructions": instructions,
            "flow_input": "<<<:service_interface::flow_service::get_flow_input_for_presentation()>>>",
        }

        # Alternate instructions for when the observation result set is empty.
        output_action_guidance_empty = customizations.get("output_action_guidance_empty", "")
        if output_action_guidance_empty:
            empty_instructions: list[str] = [str(output_action_guidance_empty)]
            if presentation_guidance:
                empty_instructions.append("")
                empty_instructions.append(f"Response format: {presentation_guidance}")
            user_content["instructions_when_observation_empty"] = empty_instructions

        return user_content

    def get_result_processor_from_customizations(self, process_key: str) -> JsonDict | None:
        """Build result processor by merging customizations with inference action_definition_template."""
        customizations = self.definitions.get_process_customizations(process_key)
        if not customizations:
            return None

        inference_process_key, base_template = self.definitions.get_inference_base_template()
        if not base_template:
            return None

        import copy

        merged: JsonDict = {
            "process_key": inference_process_key,
            "name": "process_result_processor",
        }

        base_args = base_template.get("arguments", {})
        merged["arguments"] = copy.deepcopy(base_args) if isinstance(base_args, dict) else {}

        user_content = self._build_customization_user_content(customizations)

        args = merged["arguments"]
        params = args.get("params")
        if not isinstance(params, dict):
            raise FrameworkError(
                message="process_results template must declare an object arguments.params",
                error_code=ErrorCode.ACTION_INVALID_DEFINITION,
                details={"process_key": inference_process_key},
            )
        if "prompt" not in params:
            params["prompt"] = {}
        prompt = params["prompt"]
        if isinstance(prompt, dict):
            self._enrich_result_processor_prompt(prompt, user_content, customizations, process_key)

        return merged

    def get_error_processor_from_customizations(
        self,
        process_key: str,
    ) -> JsonDict | None:
        """Build an error processor action from ``error_processor_customizations``.

        Mirrors :meth:`get_result_processor_from_customizations`: merges
        the process's error-path customizations on top of the
        ``process_error`` base template.  Returns ``None`` when the
        process declares no error customizations (callers may then
        decide whether the absence is fatal — see
        :meth:`_require_error_processor_for_deterministic`).
        """
        customizations = self.definitions.get_error_processor_customizations(process_key)
        if not customizations:
            return None

        process_error_key, base_template = self.definitions.get_process_error_base_template()
        if not base_template:
            return None

        import copy

        merged: JsonDict = {
            "process_key": process_error_key,
            "name": "process_error_processor",
        }
        base_args = base_template.get("arguments", {})
        merged["arguments"] = copy.deepcopy(base_args) if isinstance(base_args, dict) else {}

        user_content = self._build_customization_user_content(customizations)
        args = merged["arguments"]
        params = args.get("params")
        if not isinstance(params, dict):
            raise FrameworkError(
                message="process_error template must declare an object arguments.params",
                error_code=ErrorCode.ACTION_INVALID_DEFINITION,
                details={"process_key": process_error_key},
            )
        if "prompt" not in params:
            params["prompt"] = {}
        prompt = params["prompt"]
        if isinstance(prompt, dict):
            self._enrich_result_processor_prompt(
                prompt,
                user_content,
                customizations,
                process_key,
            )

        return merged

    @staticmethod
    def _enrich_result_processor_prompt(
        prompt: JsonDict,
        user_content: JsonDict,
        customizations: JsonDict,
        process_key: str,
    ) -> None:
        """Enrich a result processor prompt with user content and observation metadata.

        Replaces the prompt's user section with customization-derived content,
        preserving the base template's output_schema. Enriches the observation
        section with action_label summary and process_key.

        Args:
            prompt: The prompt dict to mutate (from merged arguments).
            user_content: User content built from customizations.
            customizations: Process customizations for observation enrichment.
            process_key: Process key to attach to the observation.
        """
        # Preserve base template's output_schema before replacing user content
        base_output_schema = prompt.get("user", {}).get("output_schema") if isinstance(prompt.get("user"), dict) else None
        prompt["user"] = user_content
        if base_output_schema and "output_schema" not in user_content:
            user_content["output_schema"] = base_output_schema

        # Enrich observation with summary and process_key for rendering
        observation = prompt.get("observation", {})
        if isinstance(observation, dict):
            action_label = customizations.get("action_label", "")
            if isinstance(action_label, str) and action_label:
                observation["summary"] = action_label
            if process_key:
                observation["process_key"] = process_key
            prompt["observation"] = observation

        # Pass message_rendering through to the prompt pipeline (Section 15)
        message_rendering = customizations.get("message_rendering")
        if isinstance(message_rendering, dict) and message_rendering:
            prompt["message_rendering"] = dict(message_rendering)
