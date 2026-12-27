"""Work Breakdown Structures: validated, registered, generated and executed."""

from __future__ import annotations

from typing import Any

from ananta.error_handling import FrameworkError

from .artifact_helpers import validate_no_unresolved_placeholders
from .authored_validation import validate_authored_wbs
from .constants import ErrorCode
from .focused_documents import FocusedDocuments, PluginFocusManager
from .pipeline_specs import PipelineSpecs
from .platform_access import PlatformAccess
from .platform_adapters import (
    PluginKnowledgeWriter,
    PluginProcessSchemaLookup,
    PluginStateStore,
)
from .pull_execution_service import PullExecutionService
from .schema import NAMESPACE
from .wbs_authoring import WbsAuthoringService


def _derive_wbs_id(manifest_id: str, phase_number: int) -> str:
    """Derive a canonical WBS ID from manifest ID and phase number.

    Strip the ``wmf-`` prefix, prepend ``wbs-``, append ``-phase{N}``.
    Example: ``wmf-neuro-ambient-001`` → ``wbs-neuro-ambient-001-phase1``.
    """
    suffix = manifest_id.removeprefix("wmf-")
    return f"wbs-{suffix}-phase{phase_number}"


class WorkBreakdowns:
    """The lifecycle of a work breakdown and its steps."""

    def __init__(self, *, platform: PlatformAccess, focused: FocusedDocuments, specs: PipelineSpecs, state_service: Any) -> None:
        self._platform = platform
        self._focused = focused
        self._specs = specs
        self._state_service = state_service
        self.logger = platform.logger

    def _pull_execution_service(self, session_id: str) -> PullExecutionService:
        """Pull-mode execution service over the durable substrates.

        Constructed per call (stateless; adapters resolve services at
        use-time), mirroring the joseki registrar pattern. The focus
        manager is session-bound (JOS-02).
        """
        return PullExecutionService(
            state_service=PluginStateStore(self._state_service, NAMESPACE),
            work_product_state_service=self._state_service,
            knowledge_store=PluginKnowledgeWriter(self._platform),
            focus_manager=PluginFocusManager(self._focused, self._platform.session_memory(session_id)),
            namespace=NAMESPACE,
        )

    def _wbs_authoring_service(self, session_id: str) -> WbsAuthoringService:
        """Per-call, session-bound WBS authoring service (JOS-02)."""
        return WbsAuthoringService(
            knowledge_writer=PluginKnowledgeWriter(self._platform),
            state_store=PluginStateStore(self._state_service, NAMESPACE),
            focus_manager=PluginFocusManager(self._focused, self._platform.session_memory(session_id)),
            namespace=NAMESPACE,
            process_schema_lookup=PluginProcessSchemaLookup(self._platform),
        )

    def get_wbs_record(self, wbs_id: str) -> dict[str, Any]:
        """Look up a WBS tracking record by ID."""
        result = self._state_service.read_state(
            namespace=NAMESPACE,
            query={
                "table": "thinking_wbs",
                "filters": {"id": wbs_id, "is_deleted": 0},
            },
        )
        data = result.get("data")
        records: list[dict[str, Any]] = data.get("records", []) if isinstance(data, dict) else []
        if not records:
            raise FrameworkError(
                message=f"Work Breakdown Structure not found: {wbs_id}",
                error_code=ErrorCode.WBS_NOT_FOUND,
            )
        return records[0]

    def validate_authored_work_breakdown_structure(
        self,
        content: str,
        wbs_id: str,
        phase_number: int,
        manifest_id: str | None = None,  # reserved for cross-checks per the Phase 3 spec
    ) -> dict[str, Any]:
        """Validate an agent-authored-by-value WBS document (dry run).

        Non-mutating: nothing is stored, no thinking model is invoked. The
        report collects every finding per the Q4 error/warning tiers (see
        ``authored_validation``).
        """
        report = validate_authored_wbs(
            content,
            wbs_id,
            phase_number,
            PluginProcessSchemaLookup(self._platform),
        )
        return {
            "valid": report.valid,
            "errors": list(report.errors),
            "warnings": list(report.warnings),
            "wbs_id": wbs_id,
        }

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
        """Register an agent-authored-by-value WBS document.

        Validates first (same collector as the validate verb, DRY) and
        hard-fails BEFORE any storage side effect when the report carries
        errors. Storage reuses the thinking-model authoring path with
        ``provenance='authored_by_value'``.
        """
        report = validate_authored_wbs(
            content,
            wbs_id,
            phase_number,
            PluginProcessSchemaLookup(self._platform),
        )
        if not report.valid:
            bullet_list = "\n".join(f"  - {e}" for e in report.errors)
            raise FrameworkError(
                message=(f"Authored WBS {wbs_id!r} failed validation ({len(report.errors)} error(s)) — nothing was stored:\n{bullet_list}"),
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        return self._wbs_authoring_service(session_id).store_authored_wbs(
            wbs_id=wbs_id,
            manifest_id=manifest_id,
            phase_number=phase_number,
            phase_name=phase_name,
            content=content,
        )

    def start_wbs_execution(
        self,
        wbs_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Start or resume a pull-mode WBS execution session (idempotent)."""
        return self._pull_execution_service(session_id).start_wbs_execution(wbs_id)

    def get_next_wbs_step(
        self,
        wbs_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Return the pull-mode envelope for the next unexecuted step."""
        return self._pull_execution_service(session_id).get_next_wbs_step(wbs_id)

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
        """Validate a pull-mode observation; record + advance only when valid."""
        return self._pull_execution_service(session_id).record_wbs_step_observation(
            wbs_id=wbs_id,
            step_number=step_number,
            process_key=process_key,
            result=result,
            state_summary=state_summary,
            output_artifacts=output_artifacts,
        )

    def advance_wbs_execution(
        self,
        wbs_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Q15 advance evaluation (auto_safe / agent_review / complete)."""
        return self._pull_execution_service(session_id).advance_wbs_execution(wbs_id)

    def patch_work_breakdown_structure(
        self,
        wbs_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Revise an existing Work Breakdown Structure document.

        Replaces the full content of the WBS document in the
        ``thinking_plans`` knowledge base, updates the tracking record,
        and stores the content in focused memory so it appears in the
        model context.
        """
        if not wbs_id:
            raise FrameworkError(
                message="wbs_id is required",
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        if not content:
            raise FrameworkError(
                message="content is required",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        # Reject WBS content that still contains unresolved template tokens.
        validate_no_unresolved_placeholders(content, wbs_id)

        # Look up the WBS record to get the KB path
        record = self.get_wbs_record(wbs_id)
        kb_path: str = str(record.get("knowledge_base_path", ""))
        if not kb_path:
            kb_path = f"wbs/{wbs_id}.md"

        # Write content to knowledge base
        self._platform.write_to_thinking_plans_kb(kb_path, content)

        # Store in the acting session's focused memory for context injection
        self._focused.upsert_focused_document(
            content,
            doc_tag=f"work_breakdown_structure:{wbs_id}",
            label="work_breakdown_structure",
            memory_service=self._platform.session_memory(session_id),
        )

        self.logger.info("Work Breakdown Structure %s updated at %s", wbs_id, kb_path)
        return {
            "wbs_id": wbs_id,
            "status": "updated",
        }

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
        """Deterministically generate a per-section pipeline WBS."""
        canonical_wbs_id = _derive_wbs_id(manifest_id, phase_number)
        if wbs_id != canonical_wbs_id:
            self.logger.warning(
                "WBS ID override: model passed %r, derived %r from %s phase %d",
                wbs_id,
                canonical_wbs_id,
                manifest_id,
                phase_number,
            )
        try:
            spec_dict = self._specs.resolve_pipeline_spec_argument(
                pipeline_spec_id,
                pipeline_spec,
            )
        except FrameworkError:
            if pipeline_spec_id is None:
                raise
            spec_dict = self._specs.load_pipeline_spec_by_manifest(manifest_id)
            self.logger.warning(
                "generate_section_stem_wbs: pipeline_spec_id %r not found; resolved by manifest_id %r instead",
                pipeline_spec_id,
                manifest_id,
            )
        schema = self._specs.load_pipeline_schema(style_family)
        return self._wbs_authoring_service(session_id).generate_section_stem_wbs(
            wbs_id=canonical_wbs_id,
            manifest_id=manifest_id,
            phase_number=phase_number,
            phase_name=phase_name,
            style_family=style_family,
            artifact_prefix=artifact_prefix,
            pipeline_spec=spec_dict,
            schema=schema,
        )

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
        """Record step-level execution state in a WBS (session-scoped focus)."""
        from ananta.core.plans.wbs_lifecycle import record_step_state

        return record_step_state(
            wbs_id,
            step_number,
            status,
            state_summary,
            output_artifacts,
            state_service=PluginStateStore(self._state_service, NAMESPACE),
            knowledge_store=PluginKnowledgeWriter(self._platform),
            focus_manager=PluginFocusManager(self._focused, self._platform.session_memory(session_id)),
            namespace=NAMESPACE,
        )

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
        """Record phase-level outcome in a Work Manifest (session-scoped focus)."""
        from ananta.core.plans.wbs_lifecycle import record_phase_state

        return record_phase_state(
            manifest_id,
            phase_number,
            status,
            outcome_summary,
            approved_artifacts,
            next_phase_instruction,
            knowledge_store=PluginKnowledgeWriter(self._platform),
            focus_manager=PluginFocusManager(self._focused, self._platform.session_memory(session_id)),
        )
