"""Report corpus counts and audit memorized notes."""

from datetime import UTC, datetime, timedelta
from typing import Any

from ananta.services.memory_service.actr import (
    compute_strength,
)

from .corpus_counts import corpus_counts as read_corpus_counts
from .memory_store import (
    get_all_memories,
    get_all_memorizations,
    get_memory,
)
from .record_helpers import (
    content_preview,
    is_review_due,
    update_audit_counts,
)
from .records import MemoryRecords


class MemoryReports:
    """Report corpus counts and audit memorized notes."""

    def __init__(self, state_service: Any, records: MemoryRecords) -> None:
        self.state_service = state_service
        self._records = records

    def memory_stats(self) -> dict[str, Any]:
        """Get overview of ACT-R memory store."""
        now = datetime.now(UTC)

        all_memories = get_all_memories(self.state_service)

        by_type: dict[str, int] = {"episodic": 0, "semantic_l1": 0, "semantic_l2": 0}
        by_status: dict[str, int] = {"active": 0, "archived": 0}
        strength_distribution: dict[str, int] = {
            "strong": 0,
            "medium": 0,
            "weak": 0,
            "very_weak": 0,
        }

        for memory in all_memories:
            # By type
            mtype = memory.get("memory_type", "episodic")
            by_type[mtype] = by_type.get(mtype, 0) + 1

            # By status
            status = memory.get("status", "active")
            by_status[status] = by_status.get(status, 0) + 1

            # By strength
            strength = compute_strength(memory, now)
            if strength > 0:
                strength_distribution["strong"] += 1
            elif strength > -1:
                strength_distribution["medium"] += 1
            elif strength > -2:
                strength_distribution["weak"] += 1
            else:
                strength_distribution["very_weak"] += 1

        return {
            "total": len(all_memories),
            "by_type": by_type,
            "by_status": by_status,
            "strength_distribution": strength_distribution,
        }

    def corpus_counts(self) -> dict[str, Any]:
        """Return one scalar count without loading memory rows."""
        return read_corpus_counts(self.state_service)

    def audit_pinned_notes(
        self,
        include_completed: bool = False,
        strength_threshold: float | None = None,
    ) -> dict[str, Any]:
        """Audit memories in the memorization queue."""
        now = datetime.now(UTC)
        records = get_all_memorizations(self.state_service)

        if not include_completed:
            records = [r for r in records if r.get("status") == "active"]

        items, counts = self._build_audit_items(records, strength_threshold, now)
        items.sort(key=lambda x: x.get("strength", 0))

        return {
            "total_pinned": len(items),
            "active": counts["active"],
            "completed": counts["completed"],
            "weak_pins": counts["weak"],
            "items": items,
        }

    def _build_audit_items(
        self,
        records: list[dict[str, Any]],
        strength_threshold: float | None,
        now: datetime,
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Build audit items from memorization records."""
        items: list[dict[str, Any]] = []
        counts = {"active": 0, "completed": 0, "weak": 0}

        for record in records:
            item = self._build_audit_item(record, strength_threshold, now, counts)
            if item:
                items.append(item)

        return items, counts

    def _build_audit_item(
        self,
        record: dict[str, Any],
        strength_threshold: float | None,
        now: datetime,
        counts: dict[str, int],
    ) -> dict[str, Any] | None:
        """Build a single audit item from a memorization record."""
        memory = get_memory(self.state_service, record["memory_id"])
        if not memory:
            return None

        strength = memory.get("current_strength", 0.0)
        if strength_threshold is not None and strength >= strength_threshold:
            return None

        update_audit_counts(strength, record.get("status", ""), counts)

        return {
            "memory_id": record["memory_id"],
            "content_preview": content_preview(memory.get("content", ""), 150),
            "strength": round(strength, 3),
            "review_count": record.get("review_count", 0),
            "interval_days": record.get("interval_days", 0),
            "next_review_at": record.get("next_review_at", ""),
            "is_due": is_review_due(record.get("next_review_at", ""), now),
            "status": record.get("status", ""),
            "tags": memory.get("tags", []),
            "created_at": memory.get("created_at", ""),
        }

    def review_blocked_intents(
        self,
        min_age_days: int = 7,
        strength_threshold: float = -1.0,
    ) -> dict[str, Any]:
        """Review blocked intent memories for staleness.

        Args:
            min_age_days: Only show blocked intents older than this
            strength_threshold: Show intents weaker than this (candidates for retry)

        Returns:
            Review results with retry candidates and still-valid intents
        """
        now = datetime.now(UTC)
        age_cutoff = now - timedelta(days=min_age_days)

        # Query memories tagged as blocked intents
        # The tag format for blocked intents would be "blocked" or "tool_failure"
        blocked_tags = ["blocked", "tool_failure"]

        retry_candidates: list[dict[str, Any]] = []
        still_valid: list[dict[str, Any]] = []
        total_blocked = 0

        for tag in blocked_tags:
            memories = self._records.list_memories(tag=tag, limit=100)
            memory_list = memories.get("memories", [])

            for memory in memory_list:
                total_blocked += 1

                strength = memory.get("current_strength", 0.0)
                created_at_str = memory.get("created_at", "")

                # Parse created_at for age check
                is_old = False
                if created_at_str:
                    try:
                        created_at = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
                        if created_at.tzinfo is None:
                            created_at = created_at.replace(tzinfo=UTC)
                        is_old = created_at < age_cutoff
                    except ValueError:
                        pass

                item = {
                    "memory_id": memory.get("id", ""),
                    "content_preview": memory["content"][:150] + "..." if len(memory.get("content", "")) > 150 else memory.get("content", ""),
                    "strength": round(strength, 3),
                    "created_at": created_at_str,
                    "tags": memory.get("tags", []),
                    "is_old": is_old,
                    "age_days": (now - datetime.fromisoformat(created_at_str.replace("Z", "+00:00")).replace(tzinfo=UTC)).days if created_at_str else 0,
                }

                # Classify as retry candidate or still valid
                if is_old and strength < strength_threshold:
                    retry_candidates.append(item)
                else:
                    still_valid.append(item)

        # Sort retry candidates by strength (weakest first)
        retry_candidates.sort(key=lambda x: x.get("strength", 0))

        # Sort still valid by strength (strongest first)
        still_valid.sort(key=lambda x: x.get("strength", 0), reverse=True)

        return {
            "total_blocked": total_blocked,
            "stale_count": len(retry_candidates),
            "retry_candidates": retry_candidates,
            "still_valid": still_valid,
        }
