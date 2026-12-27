"""Create, maintain, and list long-term ACT-R memory records."""

from datetime import UTC, datetime
from typing import Any

from ananta.core.domain.enums import ActionStatus
from ananta.error_handling import FrameworkError
from ananta.services.memory_service.actr import (
    compute_strength,
)
from ananta.services.memory_service.actr.constants import EMBEDDING_MAX_CHARS
from ananta.services.memory_service.schema import NAMESPACE

from .constants import backend_logger as logger
from .embedder import MemoryEmbedder
from .memory_store import (
    delete_memory_records,
    find_memories_by_tag,
    get_all_memories,
    get_memory,
    save_memory,
    store_memory_vector,
    update_memory_strength,
)
from .record_helpers import (
    create_memory_record,
    normalize_tags,
    parse_memory_json_fields,
)
from .vector_segments import (
    delete_memory_vectors,
)


def _memories_to_list(
    state_service: Any,
    *,
    memory_type: str | None,
    status: str,
    tag: str | None,
) -> list[dict[str, Any]]:
    """The rows ``list_memories`` ranks: a tag reads only its matching rows.

    With a tag, the ``memory_type`` equality filter applies to the tagged
    rows, as the SQL filter does on the untagged read.
    """
    if not tag:
        return get_all_memories(state_service, memory_type=memory_type, status=status)
    tagged = find_memories_by_tag(state_service, tag, status=status)
    return [memory for memory in tagged if not memory_type or memory.get("memory_type") == memory_type]


class MemoryRecords:
    """Create, maintain, and list long-term ACT-R memory records."""

    def __init__(self, state_service: Any, vector_service: Any | None, embedding_service: Any | None, actr_enabled: bool, embedder: MemoryEmbedder) -> None:
        self.state_service = state_service
        self.vector_service = vector_service
        self.embedding_service = embedding_service
        self.actr_enabled = actr_enabled
        self._embedder = embedder

    def remember(
        self,
        content: str,
        tags: list[str] | None = None,
        source_file: str | None = None,
        session_id: str | None = None,
        embed: bool = True,
    ) -> dict[str, Any]:
        """Store a new episodic memory.

        Args:
            content: Memory content text.
            tags: Optional tags for filtering.
            source_file: Optional source file reference.
            session_id: Optional session ID.
            embed: Whether to generate a vector embedding for this memory.
                Set to ``False`` for focus-only working-context mirrors
                that are delivered through the focus mechanism rather than
                semantic recall search.
        """
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )
        # After check, services are guaranteed available
        assert self.embedding_service is not None
        assert self.vector_service is not None

        if not content or not content.strip():
            raise FrameworkError(
                message="Content is required",
                error_code="memory.validation_error",
            )

        normalized_tags = normalize_tags(tags)
        now = datetime.now(UTC)
        now_iso = now.isoformat()

        if embed and len(content) <= EMBEDDING_MAX_CHARS:
            # Fail-fast: generate embedding BEFORE creating any records so a
            # failed embedding never leaves behind a persisted memory with no vector.
            embedding = self._embedder.generate_embedding(content, tags=normalized_tags)
            memory = create_memory_record(content, normalized_tags, source_file, session_id, now_iso)
            memory_id = save_memory(self.state_service, memory)
            store_memory_vector(self.vector_service, memory_id, embedding, now_iso, normalized_tags)
        elif embed:
            # Content exceeds EMBEDDING_MAX_CHARS — store without vector
            # rather than sending a truncated blob to the embedding model; the
            # orphan reconcile (_reindex_memory_batch) later embeds it whole, in
            # budgeted segments.
            logger.warning(
                "EMBEDDING_SKIPPED: content length %d exceeds EMBEDDING_MAX_CHARS %d — storing memory without vector",
                len(content),
                EMBEDDING_MAX_CHARS,
            )
            memory = create_memory_record(content, normalized_tags, source_file, session_id, now_iso)
            memory_id = save_memory(self.state_service, memory)
        else:
            # Focus-only mirror: store the memory record without a vector.
            memory = create_memory_record(content, normalized_tags, source_file, session_id, now_iso)
            memory_id = save_memory(self.state_service, memory)

        return {
            "memory_id": memory_id,
            "message": f"Remembered: {content[:50]}{'...' if len(content) > 50 else ''}",
        }

    def forget(self, memory_id: str) -> dict[str, Any]:
        """Archive a memory (soft delete)."""
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )
        # After check, services are guaranteed available
        assert self.vector_service is not None

        memory = get_memory(self.state_service, memory_id)
        if not memory:
            raise FrameworkError(
                message=f"Memory not found: {memory_id}",
                error_code="memory.not_found",
            )

        memory["status"] = "archived"
        save_memory(self.state_service, memory)

        # Delete the embeddings (memory_id is the external_id of the first segment's
        # vector, ``<memory_id>:<k>`` of the rest). The memory
        # row is already archived above and PERSISTS (archive != hard-delete), so
        # the ordering is memory-first by design — but fail-loud, do NOT swallow:
        # a swallowed vector-delete leaves an archived-but-still-searchable memory
        # (a silent fast-fail violation). (delete_by_external_ids returns COMPLETED
        # for an already-absent external_id, so the old "vector may not exist"
        # case is not an error.)
        delete_result = delete_memory_vectors(self.vector_service, [memory_id])
        if delete_result.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to delete embedding for archived {memory_id}: {delete_result.get('error')}",
                error_code="memory.embedding_delete_failed",
            )

        return {"message": f"Archived memory: {memory_id}"}

    def delete_memory(self, memory_id: str) -> dict[str, Any]:
        """Hard delete a memory from the database.

        Unlike forget() which archives, this permanently removes the memory.
        Use for cleanup of transient memories like identity seeds that are
        recreated on startup.

        Args:
            memory_id: ID of the memory to delete

        Returns:
            Dict with message on success, or error on failure
        """
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )
        assert self.vector_service is not None

        memory = get_memory(self.state_service, memory_id)
        if not memory:
            raise FrameworkError(
                message=f"Memory not found: {memory_id}",
                error_code="memory.not_found",
            )

        # Cascade VECTOR-FIRST (Architect RECIPROCAL ruling, GAP-5): delete the
        # embedding BEFORE the memory record. The two are not cross-service
        # atomic, so a crash between them must leave at most an orphan-MEMORY
        # (memory present, vector gone) — reconcilable SQL-free via
        # reindex_orphaned_vectors — NEVER an orphan-VECTOR. Fail-loud, do NOT
        # swallow: a swallowed vector-delete failure silently reintroduces the
        # orphan-vector this ordering exists to design out. (delete_by_external_ids
        # returns COMPLETED for an already-absent external_id, so the old
        # "vector may not exist" case is not an error.) Every segment goes with it.
        delete_result = delete_memory_vectors(self.vector_service, [memory_id])
        if delete_result.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to delete embedding for {memory_id}: {delete_result.get('error')}",
                error_code="memory.embedding_delete_failed",
            )

        # Hard-delete from database (soft_delete=False — actr deletes are hard;
        # the docstring's "permanently removes" was previously not honored
        # because delete_records defaults to soft).
        self.state_service.delete_records(
            namespace=NAMESPACE,
            query={"table": "memory", "filters": {"id": memory_id}, "soft_delete": False},
        )

        return {"message": f"Deleted memory: {memory_id}"}

    def delete_memories_by_tag(self, tag: str) -> dict[str, Any]:
        """Delete all memories with the given tag and their embeddings. Fails fast."""
        if not self.actr_enabled:
            raise FrameworkError(
                message="Cannot delete memories: ACT-R memory not enabled",
                error_code="memory.actr_not_enabled",
            )
        assert self.vector_service is not None

        # 1. Find all memory IDs with this tag
        memories = find_memories_by_tag(self.state_service, tag, status=None)
        if not memories:
            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {"deleted_count": 0, "message": f"No memories with tag '{tag}'"},
            }

        memory_ids = [m["id"] for m in memories]

        # 2. Delete embeddings using VectorService API (every segment of each memory)
        delete_result = delete_memory_vectors(self.vector_service, memory_ids)

        if delete_result.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to delete embeddings: {delete_result.get('error')}",
                error_code="memory.embedding_delete_failed",
            )

        # 3. Delete memory records
        deleted_count = delete_memory_records(self.state_service, memory_ids)

        logger.debug(f"Deleted {deleted_count} memories with tag '{tag}'")
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {"deleted_count": deleted_count},
        }

    def delete_memories_by_ids(self, ids: list[str]) -> dict[str, Any]:
        """Hard-delete the given memories by id and their embeddings. Fails fast.

        The id-list counterpart of ``delete_memories_by_tag`` for callers that
        already hold the exact ids (the knowledge-base per-file and sweep delete
        paths resolve ids themselves, so a tag round-trip would be redundant).
        Same cascade VECTOR-FIRST ordering (Architect ruling): delete the
        embeddings BEFORE the memory records, so a crash mid-cascade leaves at
        most an orphan-MEMORY (reconcilable SQL-free via
        ``reindex_orphaned_vectors``), never an orphan-VECTOR. ``deleted_count``
        is the number of ids acted on (mirrors ``delete_memory_records``; absent
        ids are a no-op delete that the vector + record paths both tolerate).
        """
        if not self.actr_enabled:
            raise FrameworkError(
                message="Cannot delete memories: ACT-R memory not enabled",
                error_code="memory.actr_not_enabled",
            )
        assert self.vector_service is not None

        if not ids:
            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {"deleted_count": 0, "message": "No memory ids provided"},
            }

        # 1. Cascade VECTOR-FIRST: delete embeddings (every segment of each memory).
        delete_result = delete_memory_vectors(self.vector_service, ids)
        if delete_result.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to delete embeddings: {delete_result.get('error')}",
                error_code="memory.embedding_delete_failed",
            )

        # 2. Hard-delete the memory records.
        deleted_count = delete_memory_records(self.state_service, ids)

        logger.debug(f"Deleted {deleted_count} memories by id")
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {"deleted_count": deleted_count},
        }

    def upsert_memory_by_tag(
        self,
        content: str,
        tag: str,
        tags: list[str] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Replace-by-tag: store new content, then delete previous memories with this tag.

        The slot ``tag`` stays the replace key — every prior record carrying it
        is deleted. ``tags`` are provenance / umbrella tags unioned onto the
        stored record so they land on the memory too: the slot tag is always
        first and always present, duplicates are removed, and order is preserved.
        Tag matching is exact membership, so a projection-backing record must
        carry the ``agent_memory`` umbrella tag literally — that is what earns it
        the consolidation/purge protection (PURGE_PROTECTED_TAGS /
        CONSOLIDATION_EXCLUDED_TAGS).

        Uses remember-first ordering so a failed write leaves the old content
        intact (no data-loss window). Duplicate-slot reconciliation falls out of
        that ordering: because ALL prior records on the slot are snapshotted and
        deleted, a slot that had accumulated duplicates (a prior upsert whose
        old-vector delete failed leaves >1 record) collapses to the single new
        record — newest wins, stale repaired and reported. The
        store-new-then-delete-old window is accepted; there is no CAS.
        """
        # 1. Snapshot existing memory IDs with this tag (before writing)
        existing = find_memories_by_tag(self.state_service, tag, status=None)
        existing_ids = [m["id"] for m in existing]

        # 2. Store new content first — if this fails, old content is preserved.
        #    Union the slot tag with the provenance tags (slot first, deduped).
        extra_tags: list[str] = tags if tags is not None else []
        record_tags: list[str] = list(dict.fromkeys([tag, *extra_tags]))
        remember_result = self.remember(content=content, tags=record_tags, session_id=session_id)
        new_memory_id = remember_result.get("memory_id", "")

        # 3. Delete every previously-existing record on this slot (not the new one).
        deleted_count = 0
        if existing_ids:
            assert self.vector_service is not None
            delete_result = delete_memory_vectors(self.vector_service, existing_ids)
            if delete_result.get("action_status") == ActionStatus.COMPLETED.value:
                deleted_count = delete_memory_records(self.state_service, existing_ids)
            else:
                logger.warning(f"Failed to delete embeddings for old memories with tag '{tag}': {delete_result.get('error')}")

        # A healthy slot holds 0 or 1 prior record; deleting >1 means we just
        # repaired stale duplicates left by an earlier failed old-vector delete.
        duplicates_reconciled = deleted_count - 1 if deleted_count > 1 else 0
        if duplicates_reconciled:
            logger.warning(f"Reconciled {duplicates_reconciled} duplicate record(s) on slot '{tag}' during upsert (newest wins, stale deleted)")

        logger.debug(f"Upserted memory for tag '{tag}': deleted {deleted_count}, new memory_id={new_memory_id}")
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "deleted_count": deleted_count,
                "duplicates_reconciled": duplicates_reconciled,
                "memory_id": new_memory_id,
                "tag": tag,
                "message": f"Upserted memory for tag '{tag}' (deleted {deleted_count} existing)",
            },
        }

    def get_memories_by_tag(self, tag: str, include_archived: bool = False) -> dict[str, Any]:
        """Get all memories with a specific tag.

        Direct tag-based lookup without semantic search. Useful for verification
        and retrieval of tagged memory sets (like identity memories).

        Args:
            tag: Tag to match
            include_archived: Whether to include archived memories

        Returns:
            Dict with memories list and count, or error on failure
        """
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )

        status = None if include_archived else "active"
        memories = find_memories_by_tag(self.state_service, tag, status=status)

        # Parse JSON fields for each memory
        for memory in memories:
            parse_memory_json_fields(memory)

        return {"memories": memories, "count": len(memories)}

    def reinforce(self, memory_id: str) -> dict[str, Any]:
        """Reinforce a memory by adding a retrieval timestamp.

        This explicitly strengthens the memory's ACT-R activation, making it
        more likely to surface in future recalls. Use this when surfacing
        memories in context to ensure useful memories stay strong.

        Args:
            memory_id: ID of the memory to reinforce

        Returns:
            Dict with memory_id, new_strength, and retrieval_count
        """
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )

        memory = get_memory(self.state_service, memory_id)
        if not memory:
            raise FrameworkError(
                message=f"Memory not found: {memory_id}",
                error_code="memory.not_found",
            )

        if memory.get("status") == "archived":
            raise FrameworkError(
                message=f"Cannot reinforce archived memory: {memory_id}",
                error_code="memory.archived",
            )

        now = datetime.now(UTC)
        now_iso = now.isoformat()

        # Add retrieval timestamp (this is the reinforcement mechanism)
        memory["retrieval_times"] = memory.get("retrieval_times", []) + [now_iso]
        memory["retrieval_count"] = memory.get("retrieval_count", 0) + 1
        memory["strength"] = compute_strength(memory, now)

        save_memory(self.state_service, memory)

        return {
            "memory_id": memory_id,
            "new_strength": memory["strength"],
            "retrieval_count": memory["retrieval_count"],
        }

    def recompute_strengths(self) -> dict[str, Any]:
        """Recalculate activation strength for all active memories."""
        now = datetime.now(UTC)

        all_memories = get_all_memories(self.state_service, status="active")
        updated = 0

        for memory in all_memories:
            new_strength = compute_strength(memory, now)
            old_strength = memory.get("strength", 0)

            if abs(old_strength - new_strength) > 0.01:
                # The snapshot may predate a bounded reinforcement or focus
                # action. Persist only this derived field, never the old row.
                updated += update_memory_strength(self.state_service, memory["id"], new_strength)

        return {
            "total_memories": len(all_memories),
            "updated": updated,
        }

    def list_memories(
        self,
        memory_type: str | None = None,
        status: str = "active",
        tag: str | None = None,
        sort_by: str = "strength",
        limit: int = 20,
    ) -> dict[str, Any]:
        """List memories with filters."""
        now = datetime.now(UTC)

        all_memories = _memories_to_list(self.state_service, memory_type=memory_type, status=status, tag=tag)

        # Compute current strength
        for memory in all_memories:
            memory["_current_strength"] = compute_strength(memory, now)

        # Sort
        if sort_by == "strength":
            all_memories.sort(key=lambda m: m["_current_strength"], reverse=True)
        elif sort_by == "created_at":
            all_memories.sort(key=lambda m: m.get("created_at", ""), reverse=True)
        elif sort_by == "retrieval_count":
            all_memories.sort(key=lambda m: m.get("retrieval_count", 0), reverse=True)

        # Limit
        memories = all_memories[:limit]

        return {
            "memories": [
                {
                    "id": m["id"],
                    "content": m["content"][:200] + ("..." if len(m["content"]) > 200 else ""),
                    "memory_type": m.get("memory_type", "episodic"),
                    "strength": m["_current_strength"],
                    "retrieval_count": m.get("retrieval_count", 0),
                    "created_at": m.get("created_at", ""),
                    "tags": m.get("tags", []),
                }
                for m in memories
            ],
            "total": len(all_memories),
            "showing": len(memories),
        }

    def store_compaction_summary(
        self,
        context_id: str,
        summary: str,
        compacted_event_count: int,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Store a compaction summary as a long-term memory.

        Called by ContextManagementService when compacting conversation history.

        Args:
            context_id: ID of the context being compacted
            summary: The generated summary text
            compacted_event_count: Number of events that were compacted
            session_id: Optional session ID for the summary memory

        Returns:
            Result from remember() with the new memory_id
        """
        if not self.actr_enabled:
            raise FrameworkError(
                message="Cannot store compaction summary: ACT-R memory not enabled",
                error_code="memory.actr_not_enabled",
            )

        tags = ["compaction_summary", f"context:{context_id}"]
        if compacted_event_count:
            tags.append(f"events:{compacted_event_count}")

        return self.remember(content=summary, tags=tags, session_id=session_id)
