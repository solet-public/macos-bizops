"""The documents held in the acting session's focus buffer."""

from __future__ import annotations

import logging
from typing import Any

from ananta.core.plans.session_scoped_memory import SessionScopedMemory
from ananta.error_handling import FrameworkError

from .plan_store import PlanStore


class FocusedDocuments:
    """Focuses, replaces and removes documents in a session's memory."""

    def __init__(self, *, plan_store: PlanStore, logger: logging.Logger) -> None:
        self._plan_store = plan_store
        self.logger = logger

    def is_memory_focused(self, memory_id: str, memory_service: Any) -> bool:
        """Check if a memory is in the focus buffer."""
        focused: list[dict[str, Any]] = memory_service.get_focused()["memories"]
        return any(m.get("memory_id") == memory_id for m in focused)

    def _focus_artifact(self, memory_id: str, memory_service: Any) -> bool:
        """Focus a non-plan artifact without evicting the active plan.

        Artifact creation turns need the durable artifact and the active plan
        in focus at the same time so the next result-processor VERTEX can
        inject both the artifact content and the ``ACTIVE_PLAN`` window.

        If the focus buffer is full, evict older non-plan focused memories
        before retrying. Plans are preserved.
        """
        if not memory_id:
            return False

        if self._try_focus(memory_id, memory_service):
            return True

        # Focus buffer full: free non-plan slots only.
        return self._evict_and_focus_artifact(memory_id, memory_service)

    def _evict_and_focus_artifact(
        self,
        memory_id: str,
        memory_service: Any,
    ) -> bool:
        """Evict non-plan focused items to make room for an artifact."""
        focused_items: list[dict[str, Any]] = memory_service.get_focused()["memories"]
        evictable_ids = [str(item.get("memory_id", "")) for item in focused_items if "plan" not in item.get("tags", []) and str(item.get("memory_id", "")) != memory_id]
        for old_id in evictable_ids:
            if old_id:
                self._plan_store.safe_unfocus(old_id, memory_service)
            if self._try_focus(memory_id, memory_service):
                return True
        raise RuntimeError(f"Focus buffer full: cannot focus artifact {memory_id} after evicting {len(evictable_ids)} non-plan item(s). {len(focused_items)} item(s) remain focused.")

    def _try_focus(self, memory_id: str, memory_service: Any) -> bool:
        """Attempt to focus a memory, returning False on failure."""
        try:
            memory_service.focus(memory_id)
            return True
        except FrameworkError:
            return False

    def upsert_focused_document(
        self,
        content: str,
        doc_tag: str,
        label: str,
        memory_service: Any,
    ) -> str:
        """Store or replace a focused document in the acting session's memory.

        Ensures that at most one focused memory item exists for a given
        ``doc_tag`` (e.g. ``work_manifest:wmf-ns06-001``).  Replaces the
        old item if one exists.

        Args:
            content: Full document content.
            doc_tag: Unique tag identifying this document (used for lookup).
            label: Category label (e.g. ``work_manifest``, ``work_breakdown_structure``).
            memory_service: The session-bound focus view (JOS-02).

        Returns:
            The memory_id of the focused artifact (empty string if focus failed).
        """

        # Find and remove ALL existing items with this doc_tag.
        # Multiple duplicates can accumulate if prior unfocus/forget
        # calls failed silently — remove every match, not just the first.
        focused_items: list[dict[str, Any]] = memory_service.get_focused()["memories"]
        evicted = 0
        for item in focused_items:
            tags: list[str] = item.get("tags", [])
            if doc_tag in tags:
                old_id: str = item.get("memory_id", "")
                if old_id:
                    self._plan_store.safe_unfocus(old_id, memory_service)
                    try:
                        memory_service.forget(old_id)
                    except Exception:
                        self.logger.warning(
                            "Failed to forget %s document %s",
                            label,
                            old_id,
                        )
                    evicted += 1
        if evicted:
            self.logger.info(
                "Evicted %d prior %s document(s) (tag=%s)",
                evicted,
                label,
                doc_tag,
            )

        # Store new content as focused memory (embed=False: focus-only mirror,
        # the searchable version lives in the KB artifact path)
        result: dict[str, Any] = memory_service.remember(
            content=content,
            tags=[label, doc_tag],
            embed=False,
        )
        memory_id: str = result.get("memory_id", "")
        if memory_id:
            self._focus_artifact(memory_id, memory_service)
            self.logger.debug(
                "Focused %s document as %s (tag=%s)",
                label,
                memory_id,
                doc_tag,
            )
        return memory_id

    def defocus_documents_by_label(
        self,
        label: str,
        memory_service: Any,
    ) -> None:
        """Defocus and forget the session's focused documents matching a label.

        Used to ensure only one document of a given category (e.g.
        ``work_breakdown_structure``) is focused at a time. Operates on the
        session-bound view (JOS-02).
        """
        for item in memory_service.get_focused()["memories"]:
            tags: list[str] = item.get("tags", [])
            if label in tags:
                old_id: str = item.get("memory_id", "")
                if old_id:
                    self._plan_store.safe_unfocus(old_id, memory_service)
                    memory_service.forget(old_id)
                    self.logger.info(
                        "Defocused prior %s: %s",
                        label,
                        old_id,
                    )

    # Tag prefixes for planning artifacts that should be unfocused at
    # the scoping→execution transition.  These are consumed during
    # scoping — the WBS step descriptions carry everything execution needs.
    # Artifacts to unfocus at graft (scoping→execution transition).
    _PLANNING_ARTIFACT_TAG_PREFIXES = (
        "resolved_intake_state:",
        "work_manifest:",
        "pipeline_spec:",
        "authored_artifact:",
    )

    def unfocus_planning_artifacts(self, memory_service: Any) -> None:
        """Unfocus scoping artifacts at the execution transition."""
        from ananta.core.plans.wbs_lifecycle import unfocus_planning_artifacts

        unfocus_planning_artifacts(
            memory_service,
            artifact_tag_prefixes=self._PLANNING_ARTIFACT_TAG_PREFIXES,
        )


class PluginFocusManager:
    """Adapts the focused-document helpers to FocusManager.

    Session-bound at construction (JOS-02): every operation acts on the
    binding session's focus buffer, never a global one.
    """

    def __init__(self, documents: FocusedDocuments, memory: SessionScopedMemory) -> None:
        self._documents = documents
        self._memory = memory

    def upsert(self, content: str, *, doc_tag: str, label: str) -> str:
        return self._documents.upsert_focused_document(
            content,
            doc_tag=doc_tag,
            label=label,
            memory_service=self._memory,
        )

    def defocus_by_label(self, label: str) -> None:
        self._documents.defocus_documents_by_label(
            label,
            self._memory,
        )

    def get_focused(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self._memory.get_focused()["memories"]
        return result
