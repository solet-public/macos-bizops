"""Per-session plan cursors and graft guards. They outlive the other parts."""

from __future__ import annotations


class PlanCursors:
    """What each session was last shown of its plan."""

    def __init__(self) -> None:
        # Plan advancement cursor guards — track, PER SESSION (JOS-02), the
        # active plan cursor the model most recently saw/worked on. When a
        # plan install, replace, or graft changes the active frontier before
        # that step has executed, one advancement cycle must be skipped so the
        # new current step is not auto-completed. Thread-safety contract (R4):
        # different sessions touch disjoint keys; same-session actions
        # serialize through the action queue.
        self.plan_cursors: dict[str, str] = {}
        self.graft_skips: dict[str, int] = {}

    def get_presented_plan_cursor(self, session_id: str) -> str:
        """The plan cursor most recently presented to *session_id*."""
        return self.plan_cursors.get(session_id, "")

    def set_presented_plan_cursor(self, session_id: str, cursor: str) -> None:
        """Record the presented plan cursor for *session_id* (PlanStore seam)."""
        if cursor:
            self.plan_cursors[session_id] = cursor
        else:
            self.plan_cursors.pop(session_id, None)
