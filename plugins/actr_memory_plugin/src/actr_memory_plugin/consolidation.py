"""Consolidate weak episodic memories into summaries."""

from datetime import UTC, datetime, timedelta
from typing import Any

from ananta.error_handling import FrameworkError
from ananta.services.memory_service.actr import (
    EPISODIC_CONSOLIDATION_THRESHOLD,
    MIN_AGE_FOR_CONSOLIDATION_DAYS,
    MIN_CLUSTER_SIZE,
    compute_strength,
)
from ananta.services.memory_service.actr.consolidation import cluster_memories, generate_summary

from .constants import AGENT_MEMORY_TAG, KNOWLEDGE_OFFICIAL_TAG
from .memory_store import (
    get_all_memories,
    get_memory,
    save_memory,
)
from .record_helpers import (
    parse_created_at,
)
from .records import MemoryRecords

# Memories with these tags should never be consolidated into semantic summaries.
CONSOLIDATION_EXCLUDED_TAGS: set[str] = {
    "tool_use",
    "identity",
    "conversation",
    KNOWLEDGE_OFFICIAL_TAG,
    AGENT_MEMORY_TAG,
}


class Consolidation:
    """Consolidate weak episodic memories into summaries."""

    def __init__(self, state_service: Any, inference_service: Any | None, actr_enabled: bool, records: MemoryRecords) -> None:
        self.state_service = state_service
        self.inference_service = inference_service
        self.actr_enabled = actr_enabled
        self._records = records

    def consolidate(
        self,
        strength_threshold: float = EPISODIC_CONSOLIDATION_THRESHOLD,
        min_age_days: int = MIN_AGE_FOR_CONSOLIDATION_DAYS,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Summarize weak episodic memories into semantic memories."""
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )

        now = datetime.now(UTC)
        cutoff = now - timedelta(days=min_age_days)

        all_memories = get_all_memories(self.state_service, memory_type="episodic", status="active")
        candidates = self._filter_consolidation_candidates(all_memories, strength_threshold, cutoff, now)

        if len(candidates) < MIN_CLUSTER_SIZE:
            return {
                "candidates_found": len(candidates),
                "clusters_formed": 0,
                "consolidations": [],
                "dry_run": dry_run,
            }

        clusters = cluster_memories(candidates)
        consolidations = self._process_consolidation_clusters(clusters, dry_run)

        return {
            "candidates_found": len(candidates),
            "clusters_formed": len(clusters),
            "consolidations": consolidations,
            "dry_run": dry_run,
        }

    def _filter_consolidation_candidates(
        self,
        memories: list[dict[str, Any]],
        strength_threshold: float,
        cutoff: datetime,
        now: datetime,
    ) -> list[dict[str, Any]]:
        """Filter memories eligible for consolidation by strength and age."""
        candidates = []
        for memory in memories:
            tags = memory.get("tags", [])
            if any(tag in tags for tag in CONSOLIDATION_EXCLUDED_TAGS):
                continue
            content = str(memory.get("content", ""))
            if content.startswith("Tool:"):
                # Defensive: tool-use records should not be consolidated
                continue
            strength = compute_strength(memory, now)
            created = parse_created_at(memory)
            if created is None:
                continue
            if strength < strength_threshold and created < cutoff:
                candidates.append(memory)
        return candidates

    def _process_consolidation_clusters(self, clusters: list[list[dict[str, Any]]], dry_run: bool) -> list[dict[str, Any]]:
        """Process clusters for consolidation."""
        consolidations = []
        for cluster in clusters:
            if len(cluster) < MIN_CLUSTER_SIZE:
                continue
            result = self._consolidate_single_cluster(cluster, dry_run)
            if result:
                consolidations.append(result)
        return consolidations

    def _consolidate_single_cluster(self, cluster: list[dict[str, Any]], dry_run: bool) -> dict[str, Any] | None:
        """Consolidate a single cluster of memories."""
        if dry_run:
            return {
                "action": "would_consolidate",
                "source_count": len(cluster),
                "new_memory_id": None,
                "summary_preview": cluster[0]["content"][:100] + "...",
            }

        summary = self._generate_cluster_summary(cluster)
        result = self._records.remember(content=summary, tags=["consolidated", "semantic_l1"])

        new_memory_id = result["memory_id"]
        self._finalize_consolidated_memory(new_memory_id, cluster)

        return {
            "action": "consolidated",
            "source_count": len(cluster),
            "new_memory_id": new_memory_id,
            "summary_preview": summary[:100] + "...",
        }

    def _generate_cluster_summary(self, cluster: list[dict[str, Any]]) -> str:
        """Generate summary for a cluster of memories."""
        contents = [m["content"] for m in cluster]
        if self.inference_service:
            return generate_summary(contents, self.inference_service)
        return " | ".join([c[:100] for c in contents[:3]]) + "..."

    def _finalize_consolidated_memory(self, new_memory_id: str, cluster: list[dict[str, Any]]) -> None:
        """Update consolidated memory type and archive source memories."""
        new_memory = get_memory(self.state_service, new_memory_id)
        if new_memory:
            new_memory["memory_type"] = "semantic_l1"
            new_memory["source_memory_ids"] = [m["id"] for m in cluster]
            save_memory(self.state_service, new_memory)

        for memory in cluster:
            self._records.forget(memory["id"])
