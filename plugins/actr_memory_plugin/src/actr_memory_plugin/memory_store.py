"""Memory store operations for ACT-R memory plugin."""

import logging
from collections.abc import Sequence
from itertools import batched
from typing import Any

from ananta.core.domain.enums import ActionStatus
from ananta.error_handling import FrameworkError
from ananta.services.memory_service.actr.constants import VECTOR_NAMESPACE
from ananta.services.memory_service.schema import NAMESPACE

from .record_helpers import (
    extract_generated_id,
    parse_memory_json_fields,
    serialize_memory_for_storage,
)
from .vector_segments import segment_external_id

logger = logging.getLogger(__name__)


def _read_records(result: dict[str, Any], *, op: str) -> list[dict[str, Any]]:
    """Records from a COMPLETED read, or a loud failure — never a silent [].

    2026-08-15: a green-color boot died because ``get_all_memories`` reduced a
    ``read_state`` refusal (``query.unbounded_read_over_cap``) to an empty
    list via a bare ``.get("data", {}).get("records", [])`` — identity
    verification then reported "no memories found" where the truth was "the
    read was refused". The write half of this file already raises on a
    non-completed result; the read half must hold the same line, because an
    error rendered as an empty result is indistinguishable from data loss.
    """
    if result.get("action_status") != ActionStatus.COMPLETED.value:
        error_msg = result.get("error", "Unknown error reading state")
        raise FrameworkError(
            message=f"Failed to {op}: {error_msg}",
            error_code="memory.read_error",
        )
    rows = result.get("data", {}).get("records", [])
    return [row for row in rows if isinstance(row, dict)]


def get_memory(state_service: Any, memory_id: str) -> dict[str, Any] | None:
    """Get a memory by ID from state service.

    Returns None when the memory does not exist. Memory deletes are HARD
    (actr hard-delete slice, 2026-06-21), so a deleted memory's row is
    physically gone — no ``is_deleted=0`` filter is needed, and orphan-vector
    cleanup keys off this returning None for an absent row.
    """
    result = state_service.read_state(
        namespace=NAMESPACE,
        query={"table": "memory", "filters": {"id": memory_id}},
    )
    rows = _read_records(result, op="read memory by id")
    if not rows:
        return None

    memory = rows[0]
    parse_memory_json_fields(memory)
    return memory


def get_recall_memories(state_service: Any, memory_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Hydrate candidate IDs in bounded reads, omitting rows that disappeared."""
    memories: dict[str, dict[str, Any]] = {}
    for chunk in batched(memory_ids, 100, strict=False):
        result = state_service.read_state(
            namespace=NAMESPACE,
            query={"table": "memory", "filters": {"id": list(chunk)}, "limit": len(chunk)},
        )
        for memory in _read_records(result, op="read recall candidates"):
            parse_memory_json_fields(memory)
            memories[memory["id"]] = memory
    return memories


def save_memory(state_service: Any, memory: dict[str, Any]) -> str:
    """Save a memory to state service. Returns the memory ID."""
    record = serialize_memory_for_storage(memory)
    result = persist_memory_record(state_service, record)

    if result.get("action_status") != ActionStatus.COMPLETED.value:
        error_msg = result.get("error", "Unknown error saving memory")
        raise FrameworkError(
            message=f"Failed to save memory: {error_msg}",
            error_code="memory.storage_error",
        )

    return extract_generated_id(result, record)


def update_memory_strength(state_service: Any, memory_id: str, strength: float) -> int:
    """Update only the derived field; never resurrect a deleted/archived row."""
    result = state_service.update_state(
        NAMESPACE,
        {"table": "memory", "filters": {"id": memory_id, "status": "active"}},
        {"strength": strength},
    )
    if result.get("action_status") != ActionStatus.COMPLETED.value:
        raise FrameworkError(message=f"Failed to update memory strength: {result.get('error')}", error_code="memory.storage_error")
    return int(result["data"]["result"]["updated"])


def persist_memory_record(state_service: Any, record: dict[str, Any]) -> dict[str, Any]:
    """Persist memory record using appropriate method."""
    if "id" in record and record.get("id"):
        result: dict[str, Any] = state_service.upsert_state(
            namespace=NAMESPACE,
            data={"table": "memory", "record": record, "conflict_columns": ["id"]},
        )
        return result
    write_result: dict[str, Any] = state_service.write_state(
        namespace=NAMESPACE,
        data={"table": "memory", "record": record},
    )
    return write_result


def get_memorization(state_service: Any, memory_id: str) -> dict[str, Any] | None:
    """Get a memorization record by memory ID."""
    result = state_service.read_state(
        namespace=NAMESPACE,
        query={
            "table": "memorization",
            "filters": {"actr_memory_plugin__memory_id": memory_id},
        },
    )
    rows = _read_records(result, op="read memorization by memory id")
    if not rows:
        return None

    return rows[0]


def save_memorization(state_service: Any, record: dict[str, Any]) -> str:
    """Save a memorization record. Returns the record ID.

    Memorization records always have an ID (generated by caller), so uses
    upsert_state for insert-or-update semantics.
    """
    save_record = dict(record)
    if "memory_id" in save_record:
        save_record["actr_memory_plugin__memory_id"] = save_record.pop("memory_id")

    result = state_service.upsert_state(
        namespace=NAMESPACE,
        data={"table": "memorization", "record": save_record, "conflict_columns": ["id"]},
    )

    if result.get("action_status") != ActionStatus.COMPLETED.value:
        error_msg = result.get("error", "Unknown error saving memorization")
        raise FrameworkError(
            message=f"Failed to save memorization: {error_msg}",
            error_code="memory.storage_error",
        )

    data = result.get("data", {})
    if isinstance(data, dict):
        result_data = data.get("result", {})
        if isinstance(result_data, dict):
            generated_id = result_data.get("generated_id")
            if isinstance(generated_id, str):
                return generated_id

    record_id = record.get("id", "")
    return str(record_id) if record_id else ""


def get_all_memories(
    state_service: Any,
    memory_type: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Get all memories matching filters.

    A tag lookup is :func:`find_memories_by_tag`, which reads only the
    matching rows.
    """
    filters: dict[str, Any] = {}
    if memory_type:
        filters["memory_type"] = memory_type
    if status:
        filters["status"] = status

    # A DELIBERATE whole-table read for the untagged callers. ``unbounded=True``
    # is the consented opt-in to the read_state row cap (D1, 2026-08-15) — the
    # memory table routinely exceeds the cap because knowledge-base articles
    # are memories, and the capped default turned every read into a refusal
    # on a live store.
    result = state_service.read_state(
        namespace=NAMESPACE,
        query={"table": "memory", "filters": filters, "unbounded": True} if filters else {"table": "memory", "unbounded": True},
    )

    rows = _read_records(result, op="read all memories")
    for row in rows:
        parse_memory_json_fields(row)
    return rows


def find_memories_by_tag(state_service: Any, tag: str, *, status: str | None) -> list[dict[str, Any]]:
    """Find the memories whose ``tags`` JSON array holds ``tag``.

    One filtered statement, so the answer is one snapshot and only matching
    rows are read: ``(tags)::jsonb @> '["<tag>"]'`` through the
    ``json_array_contains`` filter op, served by ``idx_memory_tags_jsonb``
    when it exists and a scan otherwise, with the same rows either way.
    ``status=None`` includes archived memories; ``"active"`` reads only
    active ones. The read stays consented-unbounded because the result is
    every match. ``tag=""`` is refused (``memory.tag_required``) rather than
    read as "every memory". A value ``jsonb`` cannot hold (U+0000 or a
    surrogate code point) is refused by the filter compiler with
    ``ValueError`` before any statement; the state plugin returns that as an
    error result, so it raises here as ``FrameworkError`` (``memory.read_error``)
    carrying the ``ValueError`` text.
    """
    if not tag:
        raise FrameworkError(
            message="find_memories_by_tag requires a non-empty tag",
            error_code="memory.tag_required",
        )
    if status:
        result = state_service.read_state(
            namespace=NAMESPACE,
            query={
                "table": "memory",
                "filters": {"tags": {"op": "json_array_contains", "value": tag}, "status": status},
                "unbounded": True,
            },
        )
    else:
        result = state_service.read_state(
            namespace=NAMESPACE,
            query={
                "table": "memory",
                "filters": {"tags": {"op": "json_array_contains", "value": tag}},
                "unbounded": True,
            },
        )
    rows = _read_records(result, op=f"find memories by tag {tag!r}")
    for row in rows:
        parse_memory_json_fields(row)
    return rows


def delete_memory_records(state_service: Any, memory_ids: list[str]) -> int:
    """Hard-delete memory records by ID. Returns count deleted.

    Memory deletes are HARD (actr hard-delete slice, 2026-06-21): the row is
    physically removed, not flagged ``is_deleted=1``. soft-delete was dropped
    for the actr memory tables because the main read paths (get_all_memories,
    build_recall_filters) never filtered ``is_deleted``, so soft-deletes never
    actually hid anything.
    """
    deleted = 0
    for memory_id in memory_ids:
        state_service.delete_records(
            namespace=NAMESPACE,
            query={"table": "memory", "filters": {"id": memory_id}, "soft_delete": False},
        )
        deleted += 1
    return deleted


def get_all_memorizations(
    state_service: Any,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Get all memorization records matching filters."""
    filters: dict[str, Any] = {}
    if status:
        filters["status"] = status

    # Same whole-table shape as ``get_all_memories`` — the status filter is a
    # coarse equality, and callers expect the complete set. Opt in to the row
    # cap explicitly rather than inheriting a refusal the day this table
    # crosses it.
    result = state_service.read_state(
        namespace=NAMESPACE,
        query={"table": "memorization", "filters": filters, "unbounded": True} if filters else {"table": "memorization", "unbounded": True},
    )

    rows = _read_records(result, op="read all memorizations")

    records: list[dict[str, Any]] = []
    for row in rows:
        if "actr_memory_plugin__memory_id" in row:
            row["memory_id"] = row.pop("actr_memory_plugin__memory_id")

        records.append(row)

    return records


def memory_vector_metadata(now_iso: str, tags: list[str] | None = None) -> dict[str, Any]:
    """The metadata an episodic memory's vector carries (the recall filters read ``memory_type`` and ``status``)."""
    metadata: dict[str, Any] = {
        "memory_type": "episodic",
        "status": "active",
        "created_at": now_iso,
    }
    if tags:
        metadata["tags"] = tags
    return metadata


def store_memory_vector(
    vector_service: Any,
    memory_id: str,
    embedding: list[float],
    now_iso: str,
    tags: list[str] | None = None,
) -> None:
    """Store memory vector. Raises FrameworkError on failure."""
    store_memory_vectors(vector_service, memory_id, [embedding], memory_vector_metadata(now_iso, tags))


def store_memory_vectors(
    vector_service: Any,
    memory_id: str,
    embeddings: Sequence[list[float]],
    metadata: dict[str, Any],
    *,
    namespace: str = VECTOR_NAMESPACE,
) -> None:
    """Store one vector per segment of a memory in ``namespace``, segment ``k`` under ``segment_external_id(memory_id, k)``.

    The memory's own id (segment 0) goes last in the batch: it is what marks the memory complete, so a
    write that stops part-way leaves the memory uncovered for the reconcile to redo. A memory that fits
    has one embedding and so exactly one vector under its own id. Raises FrameworkError on failure.
    """
    if vector_service is None:
        raise FrameworkError(
            message="Vector service not available",
            error_code="memory.vector_unavailable",
        )
    if not embeddings:
        raise FrameworkError(
            message=f"No embeddings to store for memory {memory_id}",
            error_code="memory.embedding_empty",
        )

    records = [
        {
            "external_id": segment_external_id(memory_id, index),
            "vector": embedding,
            "dimension": len(embedding),
            "metadata": dict(metadata),
        }
        for index, embedding in enumerate(embeddings)
    ]
    records.append(records.pop(0))
    result = vector_service.store_vectors(namespace, records)
    if isinstance(result, dict) and result.get("action_status") == ActionStatus.ERROR.value:
        error = result.get("error", {})
        error_msg = error.get("message", str(error)) if isinstance(error, dict) else str(error)
        raise FrameworkError(
            message=f"Vector service error: {error_msg}",
            error_code="memory.vector_error",
        )
