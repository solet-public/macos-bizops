from __future__ import annotations

import logging
from typing import Any

from ananta.constants import (
    CONTEXT_KEY_PROCESS_KEY,
)
from ananta.core.actions.process_arguments import validate_process_arguments
from ananta.core.domain.error_codes import ErrorCode
from ananta.error_handling import FrameworkError

logger = logging.getLogger(__name__)

# Type alias for JSON-like config/template data that is dynamically typed at runtime
JsonDict = dict[str, Any]


class ProcessDefinitions:
    def __init__(self, process_registry: dict[str, object]) -> None:
        self.process_registry = process_registry

    def resolve_process_key(self, action_def: dict[str, object]) -> str:
        if "process_key" in action_def:
            process_key = action_def["process_key"]
            if not isinstance(process_key, str):
                raise FrameworkError(
                    message="process_key must be a string",
                    error_code=ErrorCode.ACTION_INVALID_DEFINITION,
                    details={"action_def": action_def},
                )
            corrected = self._try_correct_process_key(process_key, action_def)
            if corrected:
                action_def["process_key"] = corrected
                return corrected
            return process_key

        if "process" in action_def:
            p = action_def["process"]
            if not isinstance(p, dict):
                raise FrameworkError(
                    message="process must be a dictionary",
                    error_code=ErrorCode.ACTION_INVALID_DEFINITION,
                    details={"action_def": action_def},
                )

            provider_type_obj = p.get("provider_type", "plugin")
            provider_type = provider_type_obj if isinstance(provider_type_obj, str) else "plugin"

            provider_obj = p.get("provider")
            if not isinstance(provider_obj, str):
                raise FrameworkError(
                    message="process.provider must be a string",
                    error_code=ErrorCode.ACTION_INVALID_DEFINITION,
                    details={"action_def": action_def},
                )

            function_obj = p.get("function_name")
            if not isinstance(function_obj, str):
                raise FrameworkError(
                    message="process.function_name must be a string",
                    error_code=ErrorCode.ACTION_INVALID_DEFINITION,
                    details={"action_def": action_def},
                )

            process_key = f"{provider_type}::{provider_obj}::{function_obj}"

            corrected = self._try_correct_process_key(process_key, action_def)
            return corrected or process_key

        raise FrameworkError(
            message="Action definition missing process_key or process block",
            error_code=ErrorCode.ACTION_INVALID_DEFINITION,
            details={"action_def": action_def},
        )

    _PROVIDER_TYPES = ("plugin", "service_interface")

    def _try_correct_process_key(
        self,
        process_key: str,
        action_def: dict[str, object],
    ) -> str | None:
        """Try to correct a malformed process_key using registry lookup.

        Handles two model hallucination patterns:
        1. Wrong provider_type (3-part): ``service_interface::audio_processing_plugin::ffmpeg_aformat``
           → ``plugin::audio_processing_plugin::ffmpeg_aformat``
        2. Prepended extra segment (4-part): ``service_interface::plugin::audio_processing_plugin::ffmpeg_aformat``
           → ``plugin::audio_processing_plugin::ffmpeg_aformat``

        Corrects the action_def's process dict in-place when a match is found.
        """
        processes = self.process_registry.get("processes", {})
        if not isinstance(processes, dict) or process_key in processes:
            return None

        parts = process_key.split("::")
        candidates = self._build_correction_candidates(parts)

        for candidate in candidates:
            if candidate in processes:
                logger.warning(
                    "Auto-corrected process_key: '%s' -> '%s'",
                    process_key,
                    candidate,
                )
                self._update_process_dict(action_def, candidate)
                return candidate

        return None

    def _build_correction_candidates(self, parts: list[str]) -> list[str]:
        """Generate candidate process_keys from malformed key parts."""
        candidates: list[str] = []
        if len(parts) == 4:
            candidates.append(f"{parts[1]}::{parts[2]}::{parts[3]}")
        if len(parts) == 3:
            for alt_type in self._PROVIDER_TYPES:
                if alt_type != parts[0]:
                    candidates.append(f"{alt_type}::{parts[1]}::{parts[2]}")
        return candidates

    @staticmethod
    def _update_process_dict(action_def: dict[str, object], corrected_key: str) -> None:
        """Update action_def's process dict with corrected key components."""
        process_dict = action_def.get("process")
        if isinstance(process_dict, dict):
            corrected_parts = corrected_key.split("::")
            process_dict["provider_type"] = corrected_parts[0]
            process_dict["provider"] = corrected_parts[1]
            process_dict["function_name"] = corrected_parts[2]

    def validate_process_exists(self, process_key: str) -> None:
        processes_obj = self.process_registry.get("processes", {})
        if not isinstance(processes_obj, dict):
            raise FrameworkError(
                message="Process registry 'processes' must be a dictionary",
                error_code=ErrorCode.ACTION_PROCESS_NOT_FOUND,
                details={CONTEXT_KEY_PROCESS_KEY: process_key},
            )

        if process_key not in processes_obj:
            available_processes = list(processes_obj.keys())[:5]
            raise FrameworkError(
                message=f"Process '{process_key}' not found in registry",
                error_code=ErrorCode.ACTION_PROCESS_NOT_FOUND,
                details={
                    CONTEXT_KEY_PROCESS_KEY: process_key,
                    "available_processes": available_processes,
                    "total_processes": len(processes_obj),
                },
            )

    def get_process_def(self, process_key: str) -> dict[str, object]:
        """Get process definition from registry. Fail fast if not found.

        Args:
            process_key: The process key to look up

        Returns:
            The process definition dict

        Raises:
            FrameworkError: If process registry is malformed or process not found
        """
        processes_obj = self.process_registry.get("processes", {})
        if not isinstance(processes_obj, dict):
            raise FrameworkError(
                message="Process registry 'processes' must be a dictionary",
                error_code=ErrorCode.ACTION_PROCESS_NOT_FOUND,
                details={CONTEXT_KEY_PROCESS_KEY: process_key},
            )

        process_def = processes_obj.get(process_key)
        if not isinstance(process_def, dict):
            raise FrameworkError(
                message=f"Process '{process_key}' not found or malformed in registry",
                error_code=ErrorCode.ACTION_PROCESS_NOT_FOUND,
                details={CONTEXT_KEY_PROCESS_KEY: process_key},
            )

        return process_def

    def validate_required_arguments(self, process_key: str, arguments: dict[str, object]) -> None:
        """Validate that all required arguments are provided. Fail fast.

        Uses only `parameters` from process definition - single source of truth.
        No fallback to invocation_schema.

        Note: Parameters that are injected at execution time (session_id, flow_id, state)
        should have required=False in registry metadata, not be excluded here.

        Args:
            process_key: The process key for error reporting
            arguments: The arguments provided in action definition

        Raises:
            FrameworkError: If parameters is missing/malformed or required args missing
        """
        process_def = self.get_process_def(process_key)

        parameters = process_def.get("parameters")
        if not isinstance(parameters, dict):
            raise FrameworkError(
                message="Process registry missing parameters",
                error_code="action.registry_malformed",
                details={CONTEXT_KEY_PROCESS_KEY: process_key},
            )

        validate_process_arguments(process_key, parameters, arguments)

    def get_action_definition_template(self, process_key: str) -> JsonDict | None:
        """Get action_definition_template for a process from registry.

        This is used to provide base templates that result_processor_template
        can inherit from and override.

        Args:
            process_key: The process key to look up

        Returns:
            The action_definition_template dict if found, None otherwise
        """
        processes_obj = self.process_registry.get("processes", {})
        if not isinstance(processes_obj, dict):
            return None

        process_data = processes_obj.get(process_key)
        if not isinstance(process_data, dict):
            return None

        template = process_data.get("action_definition_template")
        if isinstance(template, dict):
            return dict(template)
        return None

    def get_process_customizations(self, process_key: str) -> JsonDict | None:
        """Get result_processor_customizations for a process from registry."""
        processes_obj = self.process_registry.get("processes", {})
        if not isinstance(processes_obj, dict):
            return None

        process_data = processes_obj.get(process_key)
        if not isinstance(process_data, dict):
            return None

        customizations = process_data.get("result_processor_customizations")
        if isinstance(customizations, dict) and customizations:
            return customizations
        return None

    def get_inference_base_template(self) -> tuple[str, JsonDict | None]:
        """Get the inference process base template for result processing."""
        inference_process_key = "service_interface::inference_service::process_results"
        processes_obj = self.process_registry.get("processes", {})

        if not isinstance(processes_obj, dict):
            return inference_process_key, None

        inference_data = processes_obj.get(inference_process_key)
        if not isinstance(inference_data, dict):
            logger.error(f"ACTION_FACTORY: Inference process not found: {inference_process_key}")
            return inference_process_key, None

        base_template = inference_data.get("action_definition_template")
        if isinstance(base_template, dict):
            return inference_process_key, base_template
        logger.error(f"ACTION_FACTORY: No action_definition_template for {inference_process_key}")
        return inference_process_key, None

    def get_process_error_base_template(self) -> tuple[str, JsonDict | None]:
        """Get the inference ``process_error`` base template.

        Mirrors :meth:`get_inference_base_template` but for the error
        path; per handoff Section 16 the base is
        ``service_interface::inference_service::process_error``.
        """
        process_error_key = "service_interface::inference_service::process_error"
        processes_obj = self.process_registry.get("processes", {})
        if not isinstance(processes_obj, dict):
            return process_error_key, None
        process_data = processes_obj.get(process_error_key)
        if not isinstance(process_data, dict):
            logger.error(
                "ACTION_FACTORY: Inference process not found: %s",
                process_error_key,
            )
            return process_error_key, None
        base_template = process_data.get("action_definition_template")
        if isinstance(base_template, dict):
            return process_error_key, base_template
        logger.error(
            "ACTION_FACTORY: No action_definition_template for %s",
            process_error_key,
        )
        return process_error_key, None

    def update_process_registry(self, process_registry: dict[str, object]) -> None:
        self.process_registry = process_registry

    def get_error_processor_customizations(
        self,
        process_key: str,
    ) -> JsonDict | None:
        """Get ``error_processor_customizations`` for a process from registry."""
        processes_obj = self.process_registry.get("processes", {})
        if not isinstance(processes_obj, dict):
            return None
        process_data = processes_obj.get(process_key)
        if not isinstance(process_data, dict):
            return None
        customizations = process_data.get("error_processor_customizations")
        if isinstance(customizations, dict) and customizations:
            return customizations
        return None
