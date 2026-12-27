"""Default Thinking Plugin — structured planning over platform inference.

Manages per-task contexts, stores task metadata, and routes internal
reasoning through the platform inference service (DEP-01 Phase-2b: the
plugin owns no model path). Implements the ThinkingProvider contract.
"""

from __future__ import annotations

import datetime
import json
import logging
from pathlib import Path
from typing import Any

from ananta.core.config.config_provider import ConfigProvider
from ananta.core.domain.enums import ActionStatus, ErrorSeverity
from ananta.core.domain.types import ActionResult, ErrorDetail
from ananta.core.plugins.plugin_base import ServicePlugin
from ananta.core.state.registered_job_operations import serial_thinking_provider
from ananta.error_handling import FrameworkError
from ananta.interfaces.thinking_provider_interface import ThinkingProvider
from ananta.logging_setup import configure_plugin_logging
from ananta.types.schema_types import SchemaDefinition

from .constants import PLUGIN_NAME, SHIPPED_SYSTEM_PROMPT_RELATIVE_PATH, ErrorCode
from .joseki_run_gateway import JosekiRunGateway
from .plan_cursors import PlanCursors
from .schema import get_thinking_schema
from .thinking_parts import ThinkingParts, build_thinking_parts

logger = logging.getLogger(__name__)


def _lifecycle_completed() -> ActionResult:
    """Build the completed ActionResult every lifecycle hook returns."""
    return {
        "action_status": ActionStatus.COMPLETED.value,
        "data": {},
        "actions": [],
        "error": None,
        "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
    }


def _lifecycle_refusal(plugin_name: str) -> ActionResult:
    """Build the error ActionResult for a stop refused while this plugin is the active interface."""
    stamp = datetime.datetime.now(datetime.UTC).isoformat()
    error: ErrorDetail = {
        "type": "ThinkingLifecycleError",
        "code": "default_thinking.stop_refused_active_interface",
        "message": "Cannot stop services while this plugin is the active interface provider",
        "details": {"plugin_name": plugin_name},
        "severity": ErrorSeverity.ERROR.value,
        "timestamp": stamp,
    }
    return {
        "action_status": ActionStatus.ERROR.value,
        "data": {},
        "actions": [],
        "error": error,
        "timestamp": stamp,
    }


def _resolve_shipped_system_prompt_path() -> Path:
    """This plugin's own shipped default system prompt (package-relative).

    ``Path(__file__).resolve().parents[2]`` is the plugin root
    (``plugins/default_thinking_plugin/``) -- ``parents[0]`` is this
    module's own package dir, ``parents[1]`` is ``src/``. Ships in every
    seed that includes this plugin, unlike ``profile/config/``, which
    genesis excludes by design.
    """
    return Path(__file__).resolve().parents[2] / SHIPPED_SYSTEM_PROMPT_RELATIVE_PATH


@serial_thinking_provider
class DefaultThinkingPlugin(ServicePlugin, ThinkingProvider):
    """Structured reasoning plugin using local LLM.

    Manages per-task contexts, invokes LMStudio backend, stores task metadata.
    Each task gets its own context stream for conversation history.
    """

    def __init__(self) -> None:
        super().__init__()
        self.name = PLUGIN_NAME
        self.logger: logging.Logger = logging.getLogger(self.name)

        # LMStudio connection (initialized in prepare_for_readiness)
        self._system_prompt: str = ""
        self._identity_text: str = ""

        # Services (acquired in prepare_for_readiness or lazily)
        self._state_service: Any = None
        self.config_provider: ConfigProvider | None = None

        self._cursors = PlanCursors()
        self._parts: ThinkingParts | None = None

    # ─────────────────────────────────────────────────────────────────────────
    # PLUGIN METADATA
    # ─────────────────────────────────────────────────────────────────────────

    def get_default_config(self) -> dict[str, Any]:
        """Return default configuration.

        The plugin owns NO model path (DEP-01 Phase-2b): internal
        reasoning routes through the platform inference service, whose
        provider binding is the autonomic lane's concern. Only the
        system-prompt OVERRIDE location remains configurable here -- if
        no file exists at this profile-relative path, the plugin falls
        back to its own shipped default (see
        ``_resolve_shipped_system_prompt_path``), so an operator never
        needs to set this just to get a working prompt.
        """
        return {
            "system_prompt_path": "config/prompts/thinking_system_prompt.md",
        }

    def get_config_schema(self) -> dict[str, object]:
        """Return JSON Schema for plugin configuration."""
        defaults = self.get_default_config()
        return {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "title": "Default Thinking Plugin Configuration",
            "type": "object",
            "required": [],
            "properties": {
                "system_prompt_path": {
                    "type": "string",
                    "title": "System Prompt Path",
                    "description": ("Profile-relative path to an OPERATOR OVERRIDE of the reasoning system prompt. Optional -- when no file exists here, the plugin uses its own shipped default prompt instead of running empty."),
                    "default": defaults["system_prompt_path"],
                },
            },
        }

    @property
    def service_interfaces(self) -> tuple[type, ...]:
        """Service interfaces provided by this plugin."""
        return (ThinkingProvider,)

    @property
    def supported_interface_versions(self) -> dict[type, str]:
        return {ThinkingProvider: "1.0.0"}

    def get_schema_definitions(self) -> list[SchemaDefinition]:
        """Return schema definitions for the thinking_task table."""
        return [get_thinking_schema()]

    # ─────────────────────────────────────────────────────────────────────────
    # LIFECYCLE
    # ─────────────────────────────────────────────────────────────────────────

    def get_readiness_error(self) -> str | None:
        return self.readiness_error

    def prepare_for_readiness(self) -> None:
        """Initialize plugin. Fail-fast if dependencies unavailable."""
        if not self.orchestrator_ref:
            raise RuntimeError(f"{self.name}: orchestrator_ref not injected")

        app_home = getattr(self.orchestrator_ref, "APP_HOME", None)
        if not app_home:
            raise RuntimeError(f"{self.name}: APP_HOME not configured")

        # Initialize configuration and logging
        defaults = self.get_default_config()
        config_manager = getattr(self.orchestrator_ref, "config_manager", None)
        if config_manager:
            self.config_provider = config_manager.get_plugin_config_provider(self.name, defaults)
        if not self.config_provider:
            self.config_provider = ConfigProvider(self.name, defaults)

        self.logger = configure_plugin_logging(app_home, self.name, self.config_provider)
        self.logger.debug(f"Initializing {self.name}")

        # Get required state_service
        self._state_service = self.orchestrator_ref.get_service("state_service")
        if not self._state_service:
            raise RuntimeError(f"{self.name}: state_service not available")

        self._system_prompt = self._load_system_prompt(app_home, self.config_provider)

        # Load identity text for plan prompts
        identity_path = Path(app_home) / "config" / "identity.json"
        if identity_path.exists():
            identity_data = json.loads(identity_path.read_text(encoding="utf-8"))
            identity_items = identity_data.get("identity", [])
            if isinstance(identity_items, list):
                self._identity_text = " ".join(str(item) for item in identity_items)
            self.logger.debug(f"Loaded identity: {len(self._identity_text)} chars")

        self._parts = build_thinking_parts(
            get_orchestrator=lambda: self.orchestrator_ref,
            logger=self.logger,
            state_service=self._state_service,
            system_prompt=self._system_prompt,
            identity_text=self._identity_text,
            cursors=self._cursors,
            register_authored_work_breakdown_structure=self.register_authored_work_breakdown_structure,
            upsert_plan=self.upsert_plan,
        )

        # Acquire context_management_service (optional at startup — may be initialized later)
        self._parts.tasks.acquire_context_services()

        self.set_ready()

    def _load_system_prompt(self, app_home: str, config_provider: ConfigProvider) -> str:
        """Resolve and load the reasoning system prompt.

        The operator override (profile-relative, set via
        ``system_prompt_path``) wins when present -- that is the intended
        per-solet customization path. Otherwise fall back to this
        plugin's own shipped default, which ships in every seed (unlike
        ``profile/config/``, which genesis excludes) so a fresh solet
        never silently runs with an empty planning prompt.
        """
        prompt_path_str = str(config_provider.get("system_prompt_path"))
        override_path = Path(app_home) / prompt_path_str
        shipped_path = _resolve_shipped_system_prompt_path()
        if override_path.exists():
            prompt = override_path.read_text(encoding="utf-8").rstrip("\n")
            self.logger.debug(f"Loaded operator-override system prompt: {len(prompt)} chars")
            return prompt
        if shipped_path.exists():
            prompt = shipped_path.read_text(encoding="utf-8").rstrip("\n")
            self.logger.debug(f"Loaded shipped default system prompt: {len(prompt)} chars")
            return prompt
        self.logger.warning(f"System prompt not found at either {override_path} or the shipped default {shipped_path}, using empty")
        return ""

    async def start_services(self) -> ActionResult:
        """Start services. Thinking plugin is stateless — just mark as started."""
        if self._services_started:
            return _lifecycle_completed()
        self._services_started = True
        self.logger.debug(f"{self.name}: services started")
        return _lifecycle_completed()

    async def stop_services(self) -> ActionResult:
        """Stop services. Thinking plugin holds no connections."""
        if not self._services_started:
            return _lifecycle_completed()
        if self.is_active_interface_provider():
            return _lifecycle_refusal(self.name)
        self._services_started = False
        self.logger.debug(f"{self.name}: services stopped")
        return _lifecycle_completed()

    def _ready_parts(self) -> ThinkingParts:
        if self._parts is None:
            raise FrameworkError(
                message=f"{self.name} is not ready: prepare_for_readiness has not run",
                error_code=ErrorCode.BACKEND_NOT_AVAILABLE,
            )
        return self._parts

    # ─────────────────────────────────────────────────────────────────────────
    # THINKING SERVICE INTERFACE IMPLEMENTATION
    # ─────────────────────────────────────────────────────────────────────────

    def create_task(
        self,
        title: str,
        prompt: str,
        task_type: str = "plan",
        messages: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        return self._ready_parts().tasks.create_task(title, prompt, task_type, messages)

    def continue_task(self, task_id: str, prompt: str) -> dict[str, Any]:
        return self._ready_parts().tasks.continue_task(task_id, prompt)

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self._ready_parts().tasks.get_task(task_id)

    def list_tasks(
        self,
        task_type: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        return self._ready_parts().tasks.list_tasks(task_type, status)

    def archive_task(self, task_id: str) -> dict[str, Any]:
        return self._ready_parts().tasks.archive_task(task_id)

    def advance_current_plan_step(
        self,
        *,
        session_id: str,
    ) -> dict[str, Any] | None:
        return self._ready_parts().progress.advance_current_plan_step(session_id=session_id)

    def upsert_plan(self, content: str, *, session_id: str) -> dict[str, Any]:
        return self._ready_parts().progress.upsert_plan(content, session_id=session_id)

    def create_extended_plan(
        self,
        goal: str,
        topic: str | None = None,
        context: str | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().writing.create_extended_plan(goal, topic, context, session_id=session_id)

    def update_plan(
        self,
        task_id: str,
        status_update: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().writing.update_plan(task_id, status_update, session_id=session_id)

    def list_plans(
        self,
        status: str | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().progress.list_plans(status, session_id=session_id)

    def create_resolved_intake_state(
        self,
        intake_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().storage.create_resolved_intake_state(intake_id, content, session_id=session_id)

    def create_work_manifest(
        self,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().storage.create_work_manifest(content, session_id=session_id)

    def patch_work_manifest(
        self,
        manifest_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().storage.patch_work_manifest(manifest_id, content, session_id=session_id)

    def create_authored_artifact(
        self,
        artifact_type: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().specs.create_authored_artifact(artifact_type, content, session_id=session_id)

    def create_movement_design(
        self,
        manifest_id: str,
        movement_type: str,
        packet_content: str,
        ledger_content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().storage.create_movement_design(manifest_id, movement_type, packet_content, ledger_content, session_id=session_id)

    def validate_authored_work_breakdown_structure(
        self,
        content: str,
        wbs_id: str,
        phase_number: int,
        manifest_id: str | None = None,  # reserved for cross-checks per the Phase 3 spec
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.validate_authored_work_breakdown_structure(content, wbs_id, phase_number, manifest_id)

    def register_authored_work_breakdown_structure(
        self,
        content: str,
        wbs_id: str,
        manifest_id: str,
        phase_number: int,
        phase_name: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.register_authored_work_breakdown_structure(content, wbs_id, manifest_id, phase_number, phase_name, session_id=session_id)

    def validate_authored_joseki(
        self,
        content: str,
        joseki_key: str | None = None,
    ) -> dict[str, Any]:
        return self._ready_parts().joseki.validate_authored_joseki(content, joseki_key)

    def register_authored_joseki(
        self,
        content: str,
    ) -> dict[str, Any]:
        return self._ready_parts().joseki.register_authored_joseki(content)

    def get_joseki_run_gateway(self) -> JosekiRunGateway:
        return self._ready_parts().joseki.get_joseki_run_gateway()

    def run_joseki(
        self,
        joseki_key: str,
        bindings: dict[str, Any],
        label: str = "",
    ) -> dict[str, Any]:
        return self._ready_parts().joseki.run_joseki(joseki_key, bindings, label)

    def complete_joseki_run(self, wbs_id: str) -> dict[str, Any]:
        return self._ready_parts().joseki.complete_joseki_run(wbs_id)

    def get_joseki_run(self, run_id: str) -> dict[str, Any]:
        return self._ready_parts().joseki.get_joseki_run(run_id)

    def list_joseki_runs(
        self,
        status: str | None = None,
        joseki_key: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._ready_parts().joseki.list_joseki_runs(status, joseki_key, limit)

    def reconcile_joseki_runs(self) -> dict[str, Any]:
        return self._ready_parts().joseki.reconcile_joseki_runs()

    def transition_authored_joseki(
        self,
        joseki_key: str,
        target_state: str,
        superseded_by: str | None = None,
    ) -> dict[str, Any]:
        return self._ready_parts().joseki.transition_authored_joseki(joseki_key, target_state, superseded_by)

    def record_authored_joseki_run(
        self,
        joseki_key: str,
        wbs_id: str | None = None,
    ) -> dict[str, Any]:
        return self._ready_parts().joseki.record_authored_joseki_run(joseki_key, wbs_id)

    def get_authored_joseki(self, joseki_key: str) -> dict[str, Any]:
        return self._ready_parts().joseki.get_authored_joseki(joseki_key)

    def reconcile_authored_joseki_row(self, joseki_key: str) -> dict[str, Any]:
        return self._ready_parts().joseki.reconcile_authored_joseki_row(joseki_key)

    def transition_plan_template(
        self,
        template_key: str,
        target_state: str,
        superseded_by: str | None = None,
    ) -> dict[str, Any]:
        return self._ready_parts().joseki.transition_plan_template(template_key, target_state, superseded_by)

    def get_plan_template(self, template_key: str) -> dict[str, Any]:
        return self._ready_parts().joseki.get_plan_template(template_key)

    def start_wbs_execution(
        self,
        wbs_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.start_wbs_execution(wbs_id, session_id=session_id)

    def get_next_wbs_step(
        self,
        wbs_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.get_next_wbs_step(wbs_id, session_id=session_id)

    def record_wbs_step_observation(
        self,
        wbs_id: str,
        step_number: int,
        process_key: str,
        result: dict[str, Any],
        state_summary: str | None = None,
        output_artifacts: list[str] | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.record_wbs_step_observation(wbs_id, step_number, process_key, result, state_summary, output_artifacts, session_id=session_id)

    def advance_wbs_execution(
        self,
        wbs_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.advance_wbs_execution(wbs_id, session_id=session_id)

    def patch_work_breakdown_structure(
        self,
        wbs_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.patch_work_breakdown_structure(wbs_id, content, session_id=session_id)

    def generate_section_stem_wbs(
        self,
        wbs_id: str,
        manifest_id: str,
        phase_number: int,
        phase_name: str,
        style_family: str,
        artifact_prefix: str,
        pipeline_spec_id: str | None = None,
        pipeline_spec: dict[str, Any] | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.generate_section_stem_wbs(wbs_id, manifest_id, phase_number, phase_name, style_family, artifact_prefix, pipeline_spec_id, pipeline_spec, session_id=session_id)

    def record_work_breakdown_structure_step_state(
        self,
        wbs_id: str,
        step_number: int,
        status: str,
        state_summary: str | None = None,
        output_artifacts: list[str] | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.record_work_breakdown_structure_step_state(wbs_id, step_number, status, state_summary, output_artifacts, session_id=session_id)

    def record_work_manifest_phase_state(
        self,
        manifest_id: str,
        phase_number: int,
        status: str,
        outcome_summary: str,
        approved_artifacts: list[str] | None = None,
        next_phase_instruction: str | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().breakdowns.record_work_manifest_phase_state(manifest_id, phase_number, status, outcome_summary, approved_artifacts, next_phase_instruction, session_id=session_id)

    def graft_work_breakdown_structure_segment(
        self,
        wbs_id: str,
        anchor_step_number: int,
        segment: str = "",
        *,
        session_id: str,
    ) -> dict[str, Any]:
        return self._ready_parts().grafting.graft_work_breakdown_structure_segment(wbs_id, anchor_step_number, segment, session_id=session_id)
