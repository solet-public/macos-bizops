"""Authored joseki and plan templates: cards, lifecycles and runs."""

from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import Any

from ananta.error_handling import FrameworkError

from .authored_lifecycle import AuthoredJosekiLifecycle
from .authored_registration import AuthoredJosekiRegistrar
from .authored_validation import (
    parse_joseki_key,
)
from .authored_validation import (
    validate_authored_joseki as validate_authored_joseki_card,
)
from .constants import ErrorCode
from .joseki_run_gateway import JosekiRunGateway
from .joseki_run_store import JosekiRunStore
from .plan_template_lifecycle import PlanTemplateLifecycle
from .platform_access import PlatformAccess
from .platform_adapters import (
    PluginJosekiCardReader,
    PluginJosekiCardWriter,
    PluginPlanTemplateCardReader,
    PluginPlanTemplateCardWriter,
    PluginProcessSchemaLookup,
    PluginStateStore,
)
from .schema import NAMESPACE


class _RunWbsRegistrarAdapter:
    """Adapts the author-by-value WBS registration to the run gateway's seam.

    Run WBSes are single-work-item joseki fragments: phase metadata is
    constant by construction (phase 1, 'joseki-run').
    """

    def __init__(self, register_authored_work_breakdown_structure: Callable[..., dict[str, Any]]) -> None:
        self._register_authored_work_breakdown_structure = register_authored_work_breakdown_structure

    def register(
        self,
        *,
        content: str,
        wbs_id: str,
        manifest_id: str,
        session_id: str,
    ) -> dict[str, Any]:
        return self._register_authored_work_breakdown_structure(
            content=content,
            wbs_id=wbs_id,
            manifest_id=manifest_id,
            phase_number=1,
            phase_name="joseki-run",
            session_id=session_id,
        )


class _PluginPlanBufferAdapter:
    """The session-scoped plan-focus surface over the memory service (JOS-02).

    ``get_focused``/``unfocus`` are memory-service verbs (the same focus
    provider ``PlanStore`` consumes); install reuses the plugin's own
    ``upsert_plan`` so the ACTIVE_PLAN framing is produced by the
    production path, never re-implemented. ``release_session_focus``
    clears the session's WHOLE buffer (R1 — run sessions are ephemeral,
    every pin in one is run-scoped by construction).
    """

    def __init__(self, platform: PlatformAccess, upsert_plan: Callable[..., dict[str, Any]]) -> None:
        self._platform = platform
        self._upsert_plan = upsert_plan

    def _focused_plan_item(self, session_id: str) -> dict[str, Any] | None:
        from ananta.core.prompts.context import ACTIVE_PLAN_MARKER

        memory = self._platform.session_memory(session_id)
        for item in memory.get_focused()["memories"]:
            content = item.get("content", "")
            if isinstance(content, str) and ACTIVE_PLAN_MARKER in content:
                return item
        return None

    def has_focused_plan(self, *, session_id: str) -> bool:
        return self._focused_plan_item(session_id) is not None

    def upsert_plan(self, content: str, *, session_id: str) -> dict[str, Any]:
        return self._upsert_plan(content, session_id=session_id)

    def release_session_focus(self, *, session_id: str) -> None:
        memory_service = self._platform.get_memory_service()
        memory_service.unfocus_all_for_session(session_id=session_id)


class JosekiCards:
    """Joseki and plan-template verbs over their knowledge-base cards."""

    def __init__(
        self,
        *,
        platform: PlatformAccess,
        state_service: Any,
        register_authored_work_breakdown_structure: Callable[..., dict[str, Any]],
        upsert_plan: Callable[..., dict[str, Any]],
    ) -> None:
        self._platform = platform
        self._state_service = state_service
        self._register_authored_work_breakdown_structure = register_authored_work_breakdown_structure
        self._upsert_plan = upsert_plan

    @property
    def orchestrator_ref(self) -> Any:
        return self._platform.orchestrator_ref

    def validate_authored_joseki(
        self,
        content: str,
        joseki_key: str | None = None,
    ) -> dict[str, Any]:
        """Validate an agent-authored-by-value joseki KB card (dry run).

        Non-mutating: nothing is stored, no thinking model is invoked.
        Card-header rules are additive; the step body reuses the WBS
        validation machinery (see ``authored_validation``).
        """
        report = validate_authored_joseki_card(
            content,
            PluginProcessSchemaLookup(self._platform),
            joseki_key,
        )
        return {
            "valid": report.valid,
            "errors": list(report.errors),
            "warnings": list(report.warnings),
            "joseki_key": parse_joseki_key(content),
        }

    def register_authored_joseki(
        self,
        content: str,
    ) -> dict[str, Any]:
        """Register an agent-authored-by-value joseki KB card.

        Validates first (same collector as the validate verb, DRY) and
        hard-fails BEFORE any storage side effect. Storage is Q14 dual:
        the card lands in the thinking-plans knowledge base (the KB is
        the registry) plus one ``thinking_authored_joseki`` lifecycle row
        at state 'draft'.
        """
        report = validate_authored_joseki_card(
            content,
            PluginProcessSchemaLookup(self._platform),
        )
        if not report.valid:
            bullet_list = "\n".join(f"  - {e}" for e in report.errors)
            raise FrameworkError(
                message=(f"Authored joseki card failed validation ({len(report.errors)} error(s)) — nothing was stored:\n{bullet_list}"),
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        registrar = AuthoredJosekiRegistrar(
            knowledge_writer=PluginJosekiCardWriter(self._platform),
            state_store=PluginStateStore(self._state_service, NAMESPACE),
            namespace=NAMESPACE,
        )
        return registrar.register(
            joseki_key=parse_joseki_key(content),
            content=content,
        )

    def get_joseki_run_gateway(self) -> JosekiRunGateway:
        """Composed joseki-run domain surface for the core-side driver engine.

        The engine (``ananta.services.thinking_service.joseki_run_engine``)
        orchestrates runs; everything domain-shaped is composed HERE from
        already-landed plugin pieces. Constructed per call (stateless
        adapters; the registrar / lifecycle pattern).
        """
        return JosekiRunGateway(
            lifecycle=self._authored_joseki_lifecycle(),
            cards=PluginJosekiCardReader(self._platform),
            registrar=_RunWbsRegistrarAdapter(self._register_authored_work_breakdown_structure),
            run_store=JosekiRunStore(
                state_store=PluginStateStore(self._state_service, NAMESPACE),
                namespace=NAMESPACE,
            ),
            plan_buffer=_PluginPlanBufferAdapter(self._platform, self._upsert_plan),
        )

    def _joseki_run_engine(self) -> Any:
        """The run engine over this plugin's gateway + orchestrator (v3.1)."""
        from ananta.services.thinking_service.joseki_run_wiring import (
            build_joseki_run_engine,
        )

        return build_joseki_run_engine(
            gateway=self.get_joseki_run_gateway(),
            orchestrator=self.orchestrator_ref,
        )

    def run_joseki(
        self,
        joseki_key: str,
        bindings: dict[str, Any],
        label: str = "",
    ) -> dict[str, Any]:
        """Execute a registered joseki card platform-side (Track A driver)."""
        return self._joseki_run_engine().run_joseki(
            joseki_key=joseki_key,
            bindings=bindings,
            label=label,
        )

    def complete_joseki_run(self, wbs_id: str) -> dict[str, Any]:
        """Terminal run step: CAS → completed + exactly-once run evidence."""
        return self._joseki_run_engine().complete_joseki_run(wbs_id=wbs_id)

    def get_joseki_run(self, run_id: str) -> dict[str, Any]:
        """Run row projection by id (found=False when absent)."""
        return self._joseki_run_engine().get_joseki_run(run_id=run_id)

    def list_joseki_runs(
        self,
        status: str | None = None,
        joseki_key: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Bounded run listing (status/joseki_key filters)."""
        return self._joseki_run_engine().list_joseki_runs(
            status=status,
            joseki_key=joseki_key,
            limit=limit,
        )

    def reconcile_joseki_runs(self) -> dict[str, Any]:
        """Sweep every running run once (EDGE_SINK cron-sibling shape)."""
        engine = self._joseki_run_engine()
        listing = engine.list_joseki_runs(status="running", limit=100)
        results = [engine.reconcile_run(run_id=str(run["run_id"])) for run in listing.get("runs", [])]
        return {"swept": len(results), "results": results}

    def _authored_joseki_lifecycle(self) -> AuthoredJosekiLifecycle:
        """Lifecycle state machine over the authored-joseki row (Phase 6 §4.3).

        Constructed per call (stateless; adapters resolve services at
        use-time), mirroring the joseki registrar / pull-execution pattern.
        The candidate gate validates the stored card against the LIVE process
        registry via the same validator the register/validate verbs use.
        """
        return AuthoredJosekiLifecycle(
            state_store=PluginStateStore(self._state_service, NAMESPACE),
            card_reader=PluginJosekiCardReader(self._platform),
            card_writer=PluginJosekiCardWriter(self._platform),
            validate=lambda content, expected: validate_authored_joseki_card(
                content,
                PluginProcessSchemaLookup(self._platform),
                expected,
            ),
            now=lambda: datetime.datetime.now(datetime.UTC),
            namespace=NAMESPACE,
        )

    def transition_authored_joseki(
        self,
        joseki_key: str,
        target_state: str,
        superseded_by: str | None = None,
    ) -> dict[str, Any]:
        """Advance an authored joseki along its lifecycle (Phase 6 §4.3).

        Manual targets are 'candidate' (validation-gated), 'superseded'
        (requires ``superseded_by``) and 'archived' (retire). 'proven' is
        earned via ``record_authored_joseki_run``, not set here.
        """
        return self._authored_joseki_lifecycle().transition(
            joseki_key=joseki_key,
            target_state=target_state,
            superseded_by=superseded_by,
        )

    def record_authored_joseki_run(
        self,
        joseki_key: str,
        wbs_id: str | None = None,
    ) -> dict[str, Any]:
        """Record one successful run of an authored joseki (run evidence).

        Increments run evidence and advances a 'candidate' to 'proven' in the
        same predicated update (the §4.3 proven gate: ≥1 recorded run).
        """
        return self._authored_joseki_lifecycle().record_run(
            joseki_key=joseki_key,
            wbs_id=wbs_id,
        )

    def get_authored_joseki(self, joseki_key: str) -> dict[str, Any]:
        """Read an authored joseki's lifecycle row (state + run evidence)."""
        return self._authored_joseki_lifecycle().get(joseki_key=joseki_key)

    def reconcile_authored_joseki_row(self, joseki_key: str) -> dict[str, Any]:
        """Normalise an authored joseki's stored ``knowledge_base_path``.

        Row maintenance: repairs a card whose lifecycle row still carries a
        pre-migration path so it points at the canonical
        ``<joseki_key>.md`` in the authored_joseki knowledge base. Idempotent.
        """
        return self._authored_joseki_lifecycle().reconcile_row(
            joseki_key=joseki_key,
        )

    def _plan_template_lifecycle(self) -> PlanTemplateLifecycle:
        """Curation-lifecycle state machine over a plan template's card.

        Constructed per call (stateless; the card adapters resolve the
        knowledge service at use-time), mirroring the joseki lifecycle
        factory. State lives in the card's front-matter — there is NO state
        store and NO compare-and-set (the deliberate §4.5 asymmetry: a
        template does not run, so it earns no run-evidence row).
        """
        return PlanTemplateLifecycle(
            card_reader=PluginPlanTemplateCardReader(self._platform),
            card_writer=PluginPlanTemplateCardWriter(self._platform),
        )

    def transition_plan_template(
        self,
        template_key: str,
        target_state: str,
        superseded_by: str | None = None,
    ) -> dict[str, Any]:
        """Advance a plan template along its curation lifecycle (SUB-01, §4.5).

        Manual targets are 'active' (endorse a draft as the canonical skeleton
        to fork), 'superseded' (requires ``superseded_by`` naming a registered,
        non-archived replacement) and 'archived' (retire). 'draft' is the
        authoring origin, not a manual target. A transition is a validated
        front-matter edit persisted through the knowledge service.
        """
        return self._plan_template_lifecycle().transition(
            template_key=template_key,
            target_state=target_state,
            superseded_by=superseded_by,
        )

    def get_plan_template(self, template_key: str) -> dict[str, Any]:
        """Read a plan template's curation view (state + discovery axes).

        Returns the front-matter lifecycle state plus the discovery-by-intent
        axes (goal/domain/outcome) — the searchable curation surface — not the
        program skeleton. ``found`` is False when no card exists.
        """
        return self._plan_template_lifecycle().get(template_key=template_key)
