"""Grafting the next work item of a breakdown into the active plan."""

from __future__ import annotations

import re
from typing import Any

from ananta.core.plans.projection import project_next_work_item
from ananta.core.plans.transitions import (
    complete_graft_step,
    ensure_active_marker,
    inject_wbs_headers,
    splice_execution_tail,
)
from ananta.error_handling import FrameworkError

from .constants import ErrorCode
from .focused_documents import FocusedDocuments
from .plan_cursors import PlanCursors
from .plan_store import PlanStore
from .platform_access import PlatformAccess
from .work_breakdowns import WorkBreakdowns


class PlanGrafting:
    """Splices a WBS-derived execution segment into the plan tail."""

    _WBS_ID_LINE_RE: re.Pattern[str] = re.compile(
        r"^WBS ID:\s*(\S+)",
        re.MULTILINE,
    )

    def __init__(self, *, platform: PlatformAccess, cursors: PlanCursors, focused: FocusedDocuments, breakdowns: WorkBreakdowns, plan_store: PlanStore, state_service: Any) -> None:
        self._platform = platform
        self._cursors = cursors
        self._focused = focused
        self._breakdowns = breakdowns
        self._plan_store = plan_store
        self._state_service = state_service
        self.logger = platform.logger

    def graft_work_breakdown_structure_segment(
        self,
        wbs_id: str,
        anchor_step_number: int,
        segment: str = "",
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Graft a WBS-derived execution segment into the active plan tail.

        **Deterministic projection:** reads the WBS document from the
        knowledge base and mechanically projects the next incomplete
        work item's execution steps.  The model provides only ``wbs_id``
        and ``anchor_step_number``; the ``segment`` parameter exists
        in the public schema for symmetry but is platform-injected and
        deliberately ignored — the projector reads the WBS instead.
        Operates on the ACTING session's plan (JOS-02).
        """
        del segment  # platform-injected; projection is from the WBS
        if not wbs_id:
            raise FrameworkError(
                message="wbs_id is required",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        memory_service = self._platform.session_memory(session_id)
        existing_plan = self._plan_store.find_focused_plan(memory_service)
        if not existing_plan:
            raise FrameworkError(
                message="No focused plan to graft into",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        # Read WBS content from the focused WBS document (authoritative).
        wbs_content, actual_wbs_id = self._read_wbs_content_for_graft(
            wbs_id,
            session_id,
        )
        projected_segment = project_next_work_item(wbs_content, wbs_id=actual_wbs_id)

        # Two-tier: read FULL plan from KB for splicing (focused memory
        # may contain only a compact excerpt after the two-tier change).
        from .plan_store import extract_kb_path

        kb_path = extract_kb_path(existing_plan)
        kb_content: str | None = None
        if kb_path:
            kb_content = self._plan_store.read_plan_from_kb(kb_path)
        full_content: str = kb_content if kb_content is not None else existing_plan.get("content", "")

        projected = splice_execution_tail(
            full_content,
            anchor_step_number,
            projected_segment,
        )
        projected = complete_graft_step(projected)
        projected = ensure_active_marker(projected, anchor_step_number)
        projected = inject_wbs_headers(projected, wbs_content, actual_wbs_id)

        # Log the projected plan for debugging
        self.logger.info(
            "GRAFT_PROJECTED: %d chars, steps preview: %s",
            len(projected),
            " | ".join(line.strip()[:60] for line in projected.split("\n") if line.strip().startswith("["))[:500],
        )

        self._plan_store.upsert_existing_plan(
            projected,
            existing_plan,
            memory_service,
        )

        # Prime the graft guard so the NEXT advancement call skips.
        # The graft moved [>] to a new execution step that hasn't been
        # presented to the model yet.  Without this guard, the
        # vertex-entry advance call would move past the just-grafted
        # step before the model executes it.  After the model runs the
        # grafted step successfully, the result-processing advance call
        # must be allowed through so the plan moves to the next step —
        # using skip_count = 2 here would absorb that result-processing
        # call and leave the plan stuck on the (now-completed) grafted
        # step, causing the platform to re-run the same action and fail
        # on idempotency constraints.
        self._cursors.graft_skips[session_id] = 1

        # Initialize empty work-product register for this WBS run
        self._initialize_work_product_register(actual_wbs_id)

        # Unfocus planning artifacts that were consumed during scoping.
        # The WBS step descriptions contain everything the execution model
        # needs — carrying the full manifest, sketch, and intake state
        # bloats execution prompts from ~12K to ~45K chars and causes
        # runaway token generation.
        self._focused.unfocus_planning_artifacts(memory_service)

        self.logger.info(
            "GRAFT: Spliced execution tail after step %d, wbs_id=%s, plan preserved",
            anchor_step_number,
            actual_wbs_id,
        )
        return {
            "wbs_id": actual_wbs_id,
            "status": "grafted",
        }

    def _initialize_work_product_register(self, wbs_id: str) -> None:
        """Create or advance work-product register for a WBS run."""
        from ananta.core.plans.wbs_lifecycle import initialize_work_product_register

        initialize_work_product_register(
            wbs_id,
            state_service=self._state_service,
        )

    def _read_wbs_content_for_graft(
        self,
        model_wbs_id: str,
        session_id: str,
    ) -> tuple[str, str]:
        """Read WBS content for grafting.

        The knowledge base is the authoritative source because
        ``record_step_state`` writes accumulated step-completion
        annotations there.  Focused memory upserts are lossy (the
        forget/remember/focus cycle has a race condition), so the
        KB is the reliable source for graft projection.

        Fallback order:

        1. **Knowledge base file** — has accumulated step-completion
           annotations written by ``record_step_state``.
        2. **Focused memory** — fallback when KB path lookup fails
           (e.g. WBS ID mismatch between model and platform).
        """
        from ananta.core.plans.wbs_lifecycle import read_wbs_content_for_graft

        # 1. Try knowledge base first (authoritative for step annotations)
        try:
            record = self._breakdowns.get_wbs_record(model_wbs_id)
        except FrameworkError:
            record = {}
        kb_path = str(record.get("knowledge_base_path", ""))
        if not kb_path:
            kb_path = f"wbs/{model_wbs_id}.md"

        kb_content = self._platform.read_from_thinking_plans_kb(kb_path)
        if kb_content:
            wbs_id_match = self._WBS_ID_LINE_RE.search(kb_content)
            if wbs_id_match:
                found_id = wbs_id_match.group(1)
                annotation_count = kb_content.count("<!-- Step ")
                self.logger.info(
                    "WBS %s: read from knowledge base at %s (len=%d, annotations=%d)",
                    found_id,
                    kb_path,
                    len(kb_content),
                    annotation_count,
                )
                return kb_content, found_id

        # 2. Fallback to the acting session's focused memory (WBS ID resolution)
        try:
            result = read_wbs_content_for_graft(
                model_wbs_id,
                self._platform.session_memory(session_id),
            )
            self.logger.info(
                "WBS %s: read from focused memory (len=%d, actual_id=%s)",
                model_wbs_id,
                len(result[0]),
                result[1],
            )
            return result
        except FrameworkError as focus_err:
            raise FrameworkError(
                message=f"WBS {model_wbs_id} not found in knowledge base ({kb_path}) or focused memory: {focus_err.message}",
                error_code=ErrorCode.PARAMETER_ERROR,
            ) from focus_err
