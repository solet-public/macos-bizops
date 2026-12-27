"""Retrieve and score ACT-R memories."""

from datetime import UTC, datetime
from typing import Any

from ananta.error_handling import FrameworkError
from ananta.services.memory_service.actr import (
    DEFAULT_TOP_K,
    RETRIEVAL_BOOST_TOP_N,
    compute_strength,
)
from ananta.services.memory_service.actr.activation import compute_final_score
from ananta.services.memory_service.actr.constants import VECTOR_NAMESPACE

from .constants import backend_logger as logger
from .embedder import MemoryEmbedder
from .memory_store import (
    get_memory,
    get_recall_memories,
    save_memory,
)
from .record_helpers import (
    build_recall_filters,
)
from .vector_segments import (
    memory_id_of,
)


def _validate_vector_match(match: dict[str, Any]) -> tuple[str, float]:
    """Extract and validate the memory id and similarity from a vector match.

    A hit on any segment of a memory (``<memory id>:<k>``) maps back to that memory.
    """
    external_id = match.get("external_id")
    if not external_id:
        raise FrameworkError(
            message=f"Vector match missing 'external_id': {match.keys()}",
            error_code="memory.vector_error",
        )
    distance = match.get("distance")
    if distance is None:
        raise FrameworkError(
            message=f"Vector match missing 'distance': {match.keys()}",
            error_code="memory.vector_error",
        )
    return memory_id_of(str(external_id)), 1.0 - float(distance)


def _memory_passes_tag_filter(
    memory: dict[str, Any],
    required_tags: list[str] | None,
    exclude_tag_set: frozenset[str],
) -> bool:
    """Return True if the memory satisfies inclusion/exclusion tag constraints."""
    memory_tags: list[str] = memory.get("tags", [])
    if required_tags and not all(t in memory_tags for t in required_tags):
        return False
    if exclude_tag_set and exclude_tag_set.intersection(memory_tags):
        return False
    return True


def _compute_scores(
    memory: dict[str, Any],
    similarity: float,
    now: datetime,
    score_by_similarity: bool,
) -> tuple[float, float]:
    """Compute strength and final score for a recalled memory."""
    if score_by_similarity:
        return 0.0, similarity
    strength = compute_strength(memory, now)
    return strength, compute_final_score(similarity, strength)


def _build_recall_result(
    memory: dict[str, Any],
    strength: float,
    similarity: float,
    final_score: float,
) -> dict[str, Any]:
    """Build a recall result dict from a memory record."""
    return {
        "id": memory["id"],
        "content": memory["content"],
        "memory_type": memory.get("memory_type", "episodic"),
        "strength": strength,
        "similarity": similarity,
        "final_score": final_score,
        "created_at": memory.get("created_at", ""),
        "retrieval_count": memory.get("retrieval_count", 0),
        "tags": memory.get("tags", []),
    }


class MemoryRecall:
    """Retrieve and score ACT-R memories."""

    def __init__(self, state_service: Any, vector_service: Any | None, embedding_service: Any | None, actr_enabled: bool, embedder: MemoryEmbedder) -> None:
        self.state_service = state_service
        self.vector_service = vector_service
        self.embedding_service = embedding_service
        self.actr_enabled = actr_enabled
        self._embedder = embedder

    def recall(
        self,
        query: str,
        top_k: int = DEFAULT_TOP_K,
        memory_type: str = "all",
        include_archived: bool = False,
        tags: list[str] | None = None,
        exclude_ids: list[str] | None = None,
        score_by_similarity: bool = False,
        exclude_tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Search memories with strength-weighted ranking."""
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )
        assert self.embedding_service is not None
        assert self.vector_service is not None

        if not query or not query.strip():
            raise FrameworkError(
                message="Query is required",
                error_code="memory.validation_error",
            )

        return self._execute_recall(
            query,
            top_k,
            memory_type,
            include_archived,
            tags,
            exclude_ids,
            score_by_similarity,
            exclude_tags,
        )

    def _execute_recall(
        self,
        query: str,
        top_k: int,
        memory_type: str,
        include_archived: bool,
        tags: list[str] | None,
        exclude_ids: list[str] | None,
        score_by_similarity: bool = False,
        exclude_tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Execute the recall search after validation."""
        now = datetime.now(UTC)
        exclude_set: set[str] = set(exclude_ids) if exclude_ids else set()
        exclude_tag_set: frozenset[str] = frozenset(exclude_tags) if exclude_tags else frozenset()

        query_embedding = self._embedder.generate_embedding(query)

        matches = self._get_recall_matches(query_embedding, top_k, memory_type, include_archived, tags, exclude_ids, exclude_tags)

        results = self._process_recall_matches(
            matches,
            exclude_set,
            tags,
            now,
            score_by_similarity,
            exclude_tag_set,
        )
        results.sort(key=lambda r: r["final_score"], reverse=True)
        results = results[:top_k]

        if not score_by_similarity:
            self._record_retrieval_boost(results, now)

        return {"memories": results, "count": len(results)}

    def _get_recall_matches(
        self,
        query_embedding: list[float],
        top_k: int,
        memory_type: str,
        include_archived: bool,
        tags: list[str] | None,
        exclude_ids: list[str] | None,
        exclude_tags: list[str] | None,
    ) -> list[dict[str, Any]]:
        """Get vector matches for recall query."""
        filter_dict = build_recall_filters(memory_type, include_archived)
        has_extra_filters = bool(tags or exclude_ids or exclude_tags)
        return self._search_recall_vectors(query_embedding, top_k, filter_dict, has_extra_filters)

    def _search_recall_vectors(
        self,
        query_embedding: list[float],
        top_k: int,
        filter_dict: dict[str, Any],
        has_extra_filters: bool,
    ) -> list[dict[str, Any]]:
        """Search vectors for recall with oversampling."""
        if self.vector_service is None:
            raise FrameworkError(
                message="Vector service not available",
                error_code="memory.vector_unavailable",
            )
        # When filtering by tags/exclusions, we need more results since filtering happens post-search
        # Increase oversampling significantly to ensure we find tagged memories
        oversample_factor = 50 if has_extra_filters else 3

        search_result = self.vector_service.search_similar(
            namespace=VECTOR_NAMESPACE,
            query_vector=query_embedding,
            top_k=top_k * oversample_factor,
            filters=filter_dict if filter_dict else None,
        )

        data = search_result.get("data")
        if data is None:
            raise FrameworkError(
                message=f"Vector search returned no data: {search_result}",
                error_code="memory.vector_error",
            )

        result = data.get("result")
        if result is None:
            return []
        results: list[dict[str, Any]] = result.get("results", [])
        return results

    def _process_recall_matches(
        self,
        matches: list[dict[str, Any]],
        exclude_set: set[str],
        tags: list[str] | None,
        now: datetime,
        score_by_similarity: bool = False,
        exclude_tag_set: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """Process vector matches into scored memory results.

        Several segments of one memory can match; the memory is returned once, at its best similarity.
        """
        best_similarity: dict[str, float] = {}
        for match in matches:
            memory_id, similarity = _validate_vector_match(match)
            if memory_id in exclude_set:
                continue
            if similarity > best_similarity.get(memory_id, float("-inf")):
                best_similarity[memory_id] = similarity

        memories = get_recall_memories(self.state_service, list(best_similarity))
        results: list[dict[str, Any]] = []
        for memory_id, similarity in best_similarity.items():
            memory = memories.get(memory_id)
            if not memory:
                logger.debug(f"Orphaned vector skipped (run cleanup_orphaned_vectors): {memory_id}")
                continue

            if not _memory_passes_tag_filter(memory, tags, exclude_tag_set):
                continue

            strength, final_score = _compute_scores(memory, similarity, now, score_by_similarity)
            results.append(
                _build_recall_result(memory, strength, similarity, final_score),
            )
        return results

    def _record_retrieval_boost(self, results: list[dict[str, Any]], now: datetime) -> None:
        """Record retrieval for top results to strengthen them."""
        now_iso = now.isoformat()
        for r in results[:RETRIEVAL_BOOST_TOP_N]:
            memory = get_memory(self.state_service, r["id"])
            if memory:
                memory["retrieval_times"] = memory.get("retrieval_times", []) + [now_iso]
                memory["retrieval_count"] = memory.get("retrieval_count", 0) + 1
                memory["strength"] = compute_strength(memory, now)
                save_memory(self.state_service, memory)
