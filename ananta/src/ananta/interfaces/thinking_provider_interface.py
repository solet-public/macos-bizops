"""ThinkingProvider — narrow provider contract for thinking model invocation.

Every function the thinking service calls on its plugin is named here; a
replacement thinking plugin must implement all of them.

Signatures match the ``DefaultThinkingPlugin`` implementation and
the ``ThinkingServiceAPI`` process registry definitions.
"""

from __future__ import annotations

from abc import abstractmethod
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ThinkingProvider(Protocol):
    """Provider contract: the functions the thinking service calls."""

    @abstractmethod
    def is_ready(self) -> bool: ...
    @abstractmethod
    def get_readiness_error(self) -> str | None: ...

    # Task management (model invocation)
    @abstractmethod
    def create_task(
        self,
        title: str,
        prompt: str,
        task_type: str = "plan",
        messages: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def continue_task(self, task_id: str, prompt: str) -> dict[str, Any]: ...

    # Plan authoring (model invocation)
    @abstractmethod
    def create_extended_plan(
        self,
        goal: str,
        topic: str | None = None,
        context: str | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def update_plan(
        self,
        task_id: str,
        status_update: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    # Artifact authoring (authored-by-value; model paths retired per DEP-01)
    @abstractmethod
    def create_resolved_intake_state(
        self,
        intake_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def create_work_manifest(
        self,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def patch_work_manifest(
        self,
        manifest_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def create_authored_artifact(
        self,
        artifact_type: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def create_movement_design(
        self,
        manifest_id: str,
        movement_type: str,
        packet_content: str,
        ledger_content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    # WBS revision (deterministic; push-generation retired per DEP-01)
    @abstractmethod
    def patch_work_breakdown_structure(
        self,
        wbs_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    # Authored-by-value registration (deterministic validate/store — Seam A)
    @abstractmethod
    def validate_authored_work_breakdown_structure(
        self,
        content: str,
        wbs_id: str,
        phase_number: int,
        manifest_id: str | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def register_authored_work_breakdown_structure(
        self,
        content: str,
        wbs_id: str,
        manifest_id: str,
        phase_number: int,
        phase_name: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def validate_authored_joseki(
        self,
        content: str,
        joseki_key: str | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def register_authored_joseki(
        self,
        content: str,
    ) -> dict[str, Any]: ...

    # Authored-joseki lifecycle (Phase 6 §4.3)
    @abstractmethod
    def transition_authored_joseki(
        self,
        joseki_key: str,
        target_state: str,
        superseded_by: str | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def record_authored_joseki_run(
        self,
        joseki_key: str,
        wbs_id: str | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def get_authored_joseki(
        self,
        joseki_key: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def reconcile_authored_joseki_row(
        self,
        joseki_key: str,
    ) -> dict[str, Any]: ...

    # Plan-template curation lifecycle (SUB-01, POR §4.5 GOAL)
    @abstractmethod
    def transition_plan_template(
        self,
        template_key: str,
        target_state: str,
        superseded_by: str | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def get_plan_template(
        self,
        template_key: str,
    ) -> dict[str, Any]: ...

    # Pull-based step execution (deterministic pull/validate/advance — Seam C)
    @abstractmethod
    def start_wbs_execution(
        self,
        wbs_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def get_next_wbs_step(
        self,
        wbs_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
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
    ) -> dict[str, Any]: ...

    @abstractmethod
    def advance_wbs_execution(
        self,
        wbs_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    # Task reading and closing
    @abstractmethod
    def get_task(self, task_id: str) -> dict[str, Any]: ...

    @abstractmethod
    def list_tasks(
        self,
        task_type: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def archive_task(self, task_id: str) -> dict[str, Any]: ...

    # Plan markers and storage (deterministic)
    @abstractmethod
    def advance_current_plan_step(
        self,
        *,
        session_id: str,
    ) -> dict[str, Any] | None: ...

    @abstractmethod
    def upsert_plan(self, content: str, *, session_id: str) -> dict[str, Any]: ...

    @abstractmethod
    def list_plans(
        self,
        status: str | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    # Joseki runs
    @abstractmethod
    def run_joseki(
        self,
        joseki_key: str,
        bindings: dict[str, Any],
        label: str = "",
    ) -> dict[str, Any]: ...

    @abstractmethod
    def complete_joseki_run(self, wbs_id: str) -> dict[str, Any]: ...

    @abstractmethod
    def get_joseki_run(self, run_id: str) -> dict[str, Any]: ...

    @abstractmethod
    def list_joseki_runs(
        self,
        status: str | None = None,
        joseki_key: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def reconcile_joseki_runs(self) -> dict[str, Any]: ...

    # WBS generation, state and grafting
    @abstractmethod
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
    ) -> dict[str, Any]: ...

    @abstractmethod
    def record_work_breakdown_structure_step_state(
        self,
        wbs_id: str,
        step_number: int,
        status: str,
        state_summary: str | None = None,
        output_artifacts: list[str] | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]: ...

    @abstractmethod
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
    ) -> dict[str, Any]: ...

    @abstractmethod
    def graft_work_breakdown_structure_segment(
        self,
        wbs_id: str,
        anchor_step_number: int,
        segment: str = "",
        *,
        session_id: str,
    ) -> dict[str, Any]: ...


# Set outside the class body so it is NOT included in __protocol_attrs__
# (Protocol isinstance checks all names defined in the body). Accessible
# via getattr(ThinkingProvider, "INTERFACE_VERSION") for service binding
# version validation.
ThinkingProvider.INTERFACE_VERSION = "1.0.0"  # type: ignore[attr-defined]
