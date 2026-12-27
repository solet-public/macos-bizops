"""Advancing, writing and listing plans."""

from __future__ import annotations

from typing import Any

from ananta.core.plans import (
    advance_plan_markers,
    normalize_content,
    parse,
    render_plan_steps,
)
from ananta.error_handling import FrameworkError

from .constants import TASK_TYPE_PLAN, VALID_STATUSES, ErrorCode
from .focused_documents import FocusedDocuments
from .plan_cursors import PlanCursors
from .plan_store import PlanStore
from .platform_access import PlatformAccess
from .schema import NAMESPACE


class PlanProgress:
    """The platform-owned plan markers and the plan listing."""

    def __init__(self, *, platform: PlatformAccess, cursors: PlanCursors, focused: FocusedDocuments, plan_store: PlanStore, state_service: Any) -> None:
        self._platform = platform
        self._cursors = cursors
        self._focused = focused
        self._plan_store = plan_store
        self._state_service = state_service
        self.logger = platform.logger

    def _load_full_plan_content(
        self,
        existing_plan: dict[str, Any],
        plan_id: str,
        extract_kb_path: Any,
    ) -> str:
        """Load the full plan text from KB (Tier 1) with focused-memory fallback."""
        kb_path = extract_kb_path(existing_plan)
        if kb_path:
            kb_content = self._plan_store.read_plan_from_kb(kb_path)
            if kb_content is not None:
                return kb_content
            self.logger.error(
                "PLAN_ADVANCE: KB read failed (kb_path=%s, plan_id=%s). Falling back to focused memory content.",
                kb_path,
                plan_id,
            )
        else:
            self.logger.error(
                "PLAN_ADVANCE: Two-tier invariant broken — focused plan has no kb_path tag (plan_id=%s). Advancing from compact focused window may lose step details.",
                plan_id,
            )
        return str(existing_plan.get("content", ""))

    def advance_current_plan_step(
        self,
        *,
        session_id: str,
    ) -> dict[str, Any] | None:
        """Platform-owned plan marker advancement (two-tier).

        Called by the inference plugin at the start of continuation VERTEXes.
        Marks the current ``[>]`` step as ``[X]`` and activates the next
        executable step as ``[>]``.  This is pure bookkeeping — the model
        never calls this directly.

        **Two-tier storage**: reads the FULL plan from the knowledge base
        (Tier 1) for advancement, then writes the advanced full plan back
        to knowledge base and a compact excerpt to focused memory (Tier 2).
        This prevents large plans from bloating the model context.

        A per-session cursor guard (``plan_cursors``, JOS-02) ensures that a
        newly presented active step skips one advancement cycle. This covers
        freshly created/replaced plans and same-plan grafts that shift the
        active frontier to a new step.
        """
        from .plan_store import extract_kb_path, extract_plan_id, plan_cursor

        memory_service = self._platform.session_memory(session_id)
        existing_plan = self._plan_store.find_focused_plan(memory_service)
        if not existing_plan:
            return None

        plan_id = extract_plan_id(existing_plan)
        full_content = self._load_full_plan_content(existing_plan, plan_id, extract_kb_path)

        parsed_existing = parse(full_content)
        current_cursor = plan_cursor(plan_id, parsed_existing)

        # Graft guard: after a graft, skip the next N advancement calls
        # to prevent the first execution step from being auto-completed
        # before the model has a chance to execute it. Update the cursor
        # tracker so the post-graft cursor change is recorded as
        # acknowledged here — otherwise the cursor-mismatch guard below
        # would fire a redundant second skip on the next call after the
        # model has already acted on the new cursor.
        if self._cursors.graft_skips.get(session_id, 0) > 0:
            self._cursors.graft_skips[session_id] -= 1
            self._cursors.set_presented_plan_cursor(session_id, current_cursor)
            self.logger.info(
                "PLAN_ADVANCE: Skipped — graft guard active (%d remaining)",
                self._cursors.graft_skips[session_id],
            )
            return None

        if current_cursor != self._cursors.get_presented_plan_cursor(session_id):
            self._cursors.set_presented_plan_cursor(session_id, current_cursor)
            self.logger.info(
                "PLAN_ADVANCE: Skipped — new active cursor %s",
                current_cursor or "<none>",
            )
            return None

        advanced_content = advance_plan_markers(full_content)
        if not advanced_content:
            if parsed_existing.is_complete:
                self.logger.info(
                    "PLAN_ADVANCE: Plan %s is complete — all steps done, defocusing",
                    plan_id,
                )
                self._focused.defocus_documents_by_label("active_plan", memory_service)
                return None
            self.logger.info(
                "PLAN_ADVANCE: No advancement possible (plan_id=%s, content_len=%d, current_step=%s)",
                plan_id,
                len(full_content),
                next(
                    (line.strip()[:50] for line in full_content.split("\n") if line.strip().startswith("[>]")),
                    "no [>] found",
                ),
            )
            return None

        advanced_parsed = parse(advanced_content)
        self._cursors.set_presented_plan_cursor(
            session_id,
            plan_cursor(plan_id, advanced_parsed),
        )
        raw_plan_text = render_plan_steps(advanced_parsed)

        self.logger.info(
            "PLAN_ADVANCE: Advancing plan %s",
            plan_id,
        )
        return self._plan_store.upsert_existing_plan(
            raw_plan_text,
            existing_plan,
            memory_service,
        )

    def upsert_plan(self, content: str, *, session_id: str) -> dict[str, Any]:
        """Write or replace the acting session's plan content directly.

        No inference — just storage. Replaces ␤ (U+2424) with real newlines
        before storage. Creates a new plan if none exists, or updates the
        existing active plan's memory content in place. Focus is
        session-scoped (JOS-02) — the plan installs into the acting
        session's buffer only.

        The platform derives the current step from the existing focused plan.
        The model does not supply a step number.
        """
        if not content:
            raise FrameworkError(
                message="content is required",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        plan_text = normalize_content(content)
        memory_service = self._platform.session_memory(session_id)
        existing_plan = self._plan_store.find_focused_plan(memory_service)

        if existing_plan:
            return self._plan_store.upsert_into_existing(
                plan_text,
                existing_plan,
                memory_service,
            )

        return self._plan_store.install_first_plan(plan_text, memory_service)

    @staticmethod
    def _row_to_plan_summary(
        row: dict[str, Any],
        focused_ids: set[str],
    ) -> tuple[dict[str, Any], bool]:
        memory_id = str(row.get("memory_id") or "")
        is_focused = memory_id in focused_ids if memory_id else False
        latest_response = str(row.get("latest_response") or "")
        plan_dict: dict[str, Any] = {
            "plan_id": row.get("id", ""),
            "title": row.get("title", ""),
            "status": row.get("status", ""),
            "memory_id": memory_id or None,
            "is_focused": is_focused,
            "created_at": row.get("created_at", ""),
            "latest_response": latest_response,
        }
        return plan_dict, is_focused

    def list_plans(
        self,
        status: str | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """List plans with optional status filter.

        Focus-state marking reflects the ACTING session's buffer (JOS-02) —
        a plan focused in another session lists as unfocused here.
        """
        if status and status not in VALID_STATUSES:
            raise FrameworkError(
                message=f"Invalid status: {status}",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        # Query plans
        filters: dict[str, Any] = {"is_deleted": 0, "task_type": TASK_TYPE_PLAN}
        if status:
            filters["status"] = status

        result = self._state_service.read_state(
            namespace=NAMESPACE,
            query={"table": "thinking_task", "filters": filters},
        )
        rows = result.get("data", {}).get("records", [])

        # Get the acting session's focused memories for focus-state marking
        memory_service = self._platform.session_memory(session_id)
        focused_memories: list[dict[str, Any]] = memory_service.get_focused()["memories"]
        focused_ids: set[str] = {str(m.get("memory_id", "")) for m in focused_memories}

        plans: list[dict[str, Any]] = []
        focused_count = 0
        for row in rows:
            plan_dict, is_focused = PlanProgress._row_to_plan_summary(row, focused_ids)
            plans.append(plan_dict)
            if is_focused:
                focused_count += 1

        return {
            "plans": plans,
            "count": len(plans),
            "focused_count": focused_count,
        }
