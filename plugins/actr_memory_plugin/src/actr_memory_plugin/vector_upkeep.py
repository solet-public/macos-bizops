"""Reconcile, populate, and rebuild memory vectors."""

from collections.abc import Mapping
from datetime import UTC, datetime
from itertools import batched
from typing import Any, Final, cast

from ananta.core.domain.enums import ActionStatus
from ananta.error_handling import FrameworkError
from ananta.services.memory_service.actr.constants import VECTOR_NAMESPACE
from ananta.services.memory_service.actr.vector_schema import MEMORY_VECTOR_NAMESPACE
from ananta.services.memory_service.schema import NAMESPACE

from .constants import backend_logger as logger
from .embedder import MemoryEmbedder, embedder_text
from .memory_store import (
    get_all_memories,
    memory_vector_metadata,
    store_memory_vectors,
)
from .record_helpers import (
    normalize_tags,
)
from .vector_segments import (
    delete_memory_vectors,
    segment_external_id,
    uncovered_memory_ids,
)

# Max orphaned memories reindexed per reconcile pass (was the raw query's
# `LIMIT 1000`). The reconcile is idempotent: reindexed memories gain an active
# vector and drop out of the next pass, so the backlog drains over repeated runs.
_REINDEX_BATCH_LIMIT: Final[int] = 1000

# The key, in the plugin's own key-value namespace, of the sorted memory ids that
# ``populate_memory_vectors`` has stored, or is about to store, in ``MEMORY_VECTOR_NAMESPACE``.
# The vector service cannot list a namespace, so this record is how a memory that is gone
# is found and its vectors removed.
_POPULATION_RECORD_KEY: Final[str] = "memory_vector_population_ids_v1"

# How many memories one ``populate_memory_vectors`` call embeds, and separately removes, by default
# and at most. The verb runs as one job holding the memory owner's FIFO queue, so a call does a bounded
# amount of work and returns; the caller loops until ``complete``. 100 memories is about one minute of
# embedding at the measured 1.7 to 2.7 memories a second.
_POPULATE_DEFAULT_MEMORIES: Final[int] = 100
_POPULATE_MAX_MEMORIES: Final[int] = 500


def _check_populate_limit(max_memories: object) -> None:
    """Refuse a ``populate_memory_vectors`` limit that is not an int from 1 to ``_POPULATE_MAX_MEMORIES``.

    A bool is refused although it is an int, and nothing is clamped: the caller passes a valid limit.
    """
    if isinstance(max_memories, bool) or not isinstance(max_memories, int) or not 1 <= max_memories <= _POPULATE_MAX_MEMORIES:
        raise FrameworkError(
            message=f"max_memories must be an int from 1 to {_POPULATE_MAX_MEMORIES}, got {max_memories!r}",
            error_code="memory.populate_limit_invalid",
        )


def _reindex_row(memory_id: str, memory: Mapping[str, Any]) -> dict[str, Any]:
    """The row ``_reindex_memory_batch`` embeds for one memory: its id, content and normalized tags."""
    return {"id": memory_id, "content": str(memory.get("content", "")), "tags": normalize_tags(memory.get("tags"))}


def _completed_key_value(result: dict[str, Any], op: str) -> dict[str, Any]:
    """The ``data`` of a completed key-value call; anything else fails loudly, so the record is never guessed."""
    if result.get("action_status") != ActionStatus.COMPLETED.value:
        raise FrameworkError(
            message=f"Failed to {op} the memory vector population record: {result.get('error')}",
            error_code="memory.population_record_failed",
        )
    data = result.get("data")
    return cast(dict[str, Any], data) if isinstance(data, dict) else {}


class VectorUpkeep:
    """Reconcile, populate, and rebuild memory vectors."""

    def __init__(self, state_service: Any, vector_service: Any | None, actr_enabled: bool, embedder: MemoryEmbedder) -> None:
        self.state_service = state_service
        self.vector_service = vector_service
        self.actr_enabled = actr_enabled
        self._embedder = embedder

    def cleanup_orphaned_vectors(self, dry_run: bool = False, confirm: bool = False) -> dict[str, Any]:
        """One-shot operator-gated REBUILD of the shared memory-vector namespace.

        The ``memory_vectors`` namespace uses the ``memory_vectors__embeddings`` table.

        Cascade-vector-first (the delete paths) now makes orphan-VECTORS
        unreachable-by-construction, so this handles only the PRE-EXISTING
        orphans accumulated before that fix. Vectors are REGENERABLE, so the
        repair is a namespace REBUILD: clear EVERY vector in ``VECTOR_NAMESPACE``,
        then reindex every live memory through the SQL-free reindex path.
        ``VECTOR_NAMESPACE`` is shared by actr memories AND knowledge-base chunks
        (kb chunks are memories written via ``remember``), so one rebuild covers
        both. No vector enumeration, no foreign SQL.

        ``dry_run=True`` reports the would-clear / would-reindex counts WITHOUT
        mutating. The destructive run REQUIRES ``confirm=True`` (mirrors
        ``purge_memories``): it WIPES every vector before regenerating, so an
        un-confirmed call is rejected.
        """
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )
        assert self.vector_service is not None

        if dry_run:
            # Same {cleared, reindexed} shape as the real run — here they are the
            # would-be counts (current vectors that would be wiped; live memories
            # that would be regenerated), nothing is mutated.
            return {
                "dry_run": True,
                "cleared": self._current_vector_count(),
                "reindexed": len(self._live_memory_ids()),
            }

        if not confirm:
            raise FrameworkError(
                message=("cleanup_orphaned_vectors rebuilds the whole vector namespace (clears then regenerates every vector) — pass confirm=True to proceed"),
                error_code="memory.rebuild_not_confirmed",
            )

        clear_result = self.vector_service.delete_all_in_namespace(VECTOR_NAMESPACE)
        if clear_result.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to clear vector namespace: {clear_result.get('error')}",
                error_code="memory.vector_clear_failed",
            )
        cleared_inner = cast(dict[str, Any], clear_result.get("data", {})).get("result", {})
        cleared = int(cleared_inner.get("deleted_count", 0)) if isinstance(cleared_inner, dict) else 0

        reindexed = self._rebuild_all_vectors()
        return {"dry_run": False, "cleared": cleared, "reindexed": reindexed}

    def _active_memories_by_id(self) -> dict[str, dict[str, Any]]:
        """Every active memory that is not soft-deleted, by id: actr memories and kb chunks alike."""
        memories = get_all_memories(self.state_service, status="active")
        return {str(memory["id"]): memory for memory in memories if memory.get("is_deleted") in (None, 0)}

    def _live_memory_ids(self) -> list[str]:
        """Ids of every active, non-soft-deleted memory. actr memories AND kb
        chunks share the ``memory`` table and ``get_all_memories`` is not
        actr-scoped, so this enumerates BOTH — the rebuild must regenerate every
        one (else clear-all would wipe kb chunk vectors with no restore)."""
        return [str(memory["id"]) for memory in get_all_memories(self.state_service, status="active") if memory.get("is_deleted") in (None, 0) and memory.get("id")]

    def _current_vector_count(self, namespace: str = VECTOR_NAMESPACE) -> int:
        """Current active-vector count in ``namespace`` (0 when empty — the
        provider's stats raise on an empty namespace, surfaced as a non-completed
        envelope, which here means nothing to clear)."""
        assert self.vector_service is not None
        stats = self.vector_service.get_namespace_stats(namespace)
        if stats.get("action_status") != ActionStatus.COMPLETED.value:
            return 0
        inner = cast(dict[str, Any], stats.get("data", {})).get("result", {})
        return int(inner.get("vector_count", 0)) if isinstance(inner, dict) else 0

    def _rebuild_all_vectors(self) -> int:
        """Reindex EVERY live memory after a namespace clear, via the SQL-free
        reindex path. Loops the capped reconcile (``_REINDEX_BATCH_LIMIT`` per
        pass) until drained; each pass reindexes a non-empty orphan batch in full
        (or fails loud), so it makes guaranteed forward progress and terminates in
        ceil(N / cap) passes."""
        total = 0
        while True:
            rows = self._find_orphaned_memories()
            if not rows:
                return total
            batch = self._reindex_memory_batch(rows)
            total += batch["reindex_count"]
            if batch["failed_records"]:
                # Failed records remain orphaned: retrying here would never drain.
                raise FrameworkError(
                    message="Vector rebuild incomplete: some memory records could not be indexed",
                    error_code="memory.rebuild_incomplete",
                    details=batch,
                )

    def populate_memory_vectors(self, dry_run: bool = True, max_memories: int = _POPULATE_DEFAULT_MEMORIES) -> dict[str, Any]:
        """Move the memory vector namespace toward a vector for every active memory, and none for a memory that is gone.

        Each active memory that ``MEMORY_VECTOR_NAMESPACE`` does not cover is embedded again from its
        text, whole or in budgeted segments, through the reconcile's own reindex; every segment of a
        populated memory that is no longer active is deleted. The method reads and writes through
        ``MEMORY_VECTOR_NAMESPACE``, which has the same value as ``VECTOR_NAMESPACE``: ``memory_vectors``.

        BOUNDED PER CALL: a call embeds at most ``max_memories`` uncovered memories and removes at most
        ``max_memories`` gone ones, then returns, so the memory owner's queue serves other work between
        calls. The bound counts memories, not embedder calls: a long memory embedded in several segments
        counts once. Both lists are worked in memory-id order. The caller loops until ``complete`` is True. ``max_memories`` must be an int from 1 to
        ``_POPULATE_MAX_MEMORIES``; anything else raises ``memory.populate_limit_invalid`` before any read
        or write, dry run included. Idempotent.

        The vector service cannot list a namespace, so the populated ids are recorded in the plugin's
        key-value store and ``removed`` is the recorded ids with no active memory. RECORD BEFORE STORE:
        each batch's ids join the record before the batch is embedded and stored, so every stored id is
        recorded. A crash can leave recorded ids with no vector; removing one is a no-op, and the next
        run embeds the rest.

        ``dry_run`` (the default) reports ``uncovered`` and the would-be ``removed`` and writes nothing,
        not even the record. A memory that cannot be embedded is reported in ``failed`` without stopping
        the others and is tried again first by the next call; after the pass the run raises
        ``memory.populate_incomplete`` with the report in ``details``. Returns ``{dry_run,
        active_memories, uncovered, embedded, removed, failed, target_count, max_memories, remaining,
        complete}``: ``uncovered`` is the total before the call, ``removed`` what this call removed (or,
        under a dry run, would remove), ``remaining`` the uncovered and gone memories this call left for
        a later one, ``complete`` True only for a real call that leaves nothing remaining and nothing
        failed, and ``target_count`` the namespace's live vector count, segments included.
        """
        _check_populate_limit(max_memories)
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )
        by_id = self._active_memories_by_id()
        # Sorted by memory id, like ``gone``: the memory read has no order, and a fixed order makes each
        # call's slice the first ids still uncovered, so a failed memory is retried first and ``remaining`` falls.
        uncovered = sorted(self._memory_ids_without_vector(by_id, namespace=MEMORY_VECTOR_NAMESPACE))
        recorded = self._population_record()
        gone = sorted(recorded.difference(by_id))
        to_remove, to_embed = gone[:max_memories], uncovered[:max_memories]
        remaining = len(gone) - len(to_remove) + len(uncovered) - len(to_embed)
        embedded = 0
        failed: list[dict[str, Any]] = []
        if not dry_run:
            recorded = self._remove_populated_vectors(to_remove, recorded)
            embedded, failed = self._populate_in_batches(to_embed, by_id, recorded)
        report: dict[str, Any] = {
            "dry_run": dry_run,
            "active_memories": len(by_id),
            "uncovered": len(uncovered),
            "embedded": embedded,
            "removed": len(to_remove),
            "failed": failed,
            "target_count": self._current_vector_count(MEMORY_VECTOR_NAMESPACE),
            "max_memories": max_memories,
            "remaining": remaining,
            "complete": not dry_run and remaining == 0 and not failed,
        }
        if failed:
            raise FrameworkError(
                message=f"Memory vector population incomplete: {len(failed)} memories could not be embedded",
                error_code="memory.populate_incomplete",
                details=report,
            )
        return report

    def _populate_in_batches(self, uncovered: list[str], by_id: Mapping[str, Mapping[str, Any]], recorded: set[str]) -> tuple[int, list[dict[str, Any]]]:
        """Embed and store ``uncovered`` in batches of ``_REINDEX_BATCH_LIMIT``, recording each batch's ids before storing it."""
        embedded = 0
        failed: list[dict[str, Any]] = []
        for batch in batched(uncovered, _REINDEX_BATCH_LIMIT, strict=False):
            recorded = recorded.union(batch)
            self._write_population_record(recorded)
            result = self._reindex_memory_batch([_reindex_row(memory_id, by_id[memory_id]) for memory_id in batch], namespace=MEMORY_VECTOR_NAMESPACE)
            embedded += result["reindex_count"]
            failed.extend(result["failed_records"])
        return embedded, failed

    def _remove_populated_vectors(self, gone: list[str], recorded: set[str]) -> set[str]:
        """Delete every segment of the ``gone`` memories in the memory vector namespace, then drop them from the record."""
        if not gone:
            return recorded
        deleted = delete_memory_vectors(self.vector_service, gone, namespace=MEMORY_VECTOR_NAMESPACE)
        if deleted.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to remove the vectors of {len(gone)} memories that are gone: {deleted.get('error')}",
                error_code="memory.populate_remove_failed",
            )
        remaining = recorded.difference(gone)
        self._write_population_record(remaining)
        return remaining

    def _population_record(self) -> set[str]:
        """The memory ids recorded as populated in the memory vector namespace; none before the first run."""
        data = _completed_key_value(self.state_service.key_values.get_key_value(NAMESPACE, _POPULATION_RECORD_KEY), "read")
        value: object = data.get("value") if data.get("found") else []
        if not isinstance(value, list):
            raise FrameworkError(
                message=f"The memory vector population record is not a list of memory ids: {type(value).__name__}",
                error_code="memory.population_record_invalid",
            )
        return {str(memory_id) for memory_id in cast(list[object], value)}

    def _write_population_record(self, memory_ids: set[str]) -> None:
        """Replace the record with ``memory_ids``, sorted."""
        _completed_key_value(self.state_service.key_values.set_key_value(NAMESPACE, _POPULATION_RECORD_KEY, sorted(memory_ids)), "write")

    def reindex_orphaned_vectors(self) -> dict[str, Any]:
        """Reconcile orphaned records, returning every per-record failure loudly."""
        if not self.actr_enabled:
            raise FrameworkError(
                message="Cannot reindex: ACT-R memory not enabled",
                error_code="memory.actr_not_enabled",
            )

        rows = self._find_orphaned_memories()
        if not rows:
            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {"reindex_count": 0, "message": "No orphaned memories"},
            }

        batch = self._reindex_memory_batch(rows)
        return {"action_status": ActionStatus.COMPLETED.value, "data": batch}

    def _find_orphaned_memories(self) -> list[dict[str, Any]]:
        """Find active memories with no ACTIVE vector (orphaned → reindex).

        SQL-lockdown migration (D1/GAP-5, sub-slice A): the raw
        ``memory ⋈ pgvector__embeddings`` LEFT-JOIN anti-join is replaced by the
        owning-service path — a single-namespace read of active memories (own
        ns, via ``get_all_memories``) + a Python ``is_deleted`` filter (the
        GAP-9 ``is_deleted IS NULL OR = 0`` OR-predicate the flat grammar can't
        express; no NULL→0 backfill needed) → ``find_missing_external_ids`` (the
        landed memory→vector verb on the owning ``vector_service``) returns the
        subset lacking a vector. No foreign ``pgvector__embeddings`` SQL.

        BEHAVIOR-EQUIVALENCE: ``find_missing_external_ids`` filters the vector
        side to ``is_deleted = 0`` (active vectors only), whereas the old
        anti-join matched a vector regardless of its ``is_deleted``. The only
        divergent state — an ACTIVE memory whose ONLY vector is soft-deleted —
        is UNREACHABLE: every vector soft-delete is paired with archiving the
        memory (``forget`` → status != 'active', so not a candidate) or removing
        it (``delete_memory`` / ``delete_memories_by_tag`` /
        ``upsert_memory_by_tag`` / ``purge_memories`` delete the memory record
        too). A memory with NO vector row at all — the real reindex target — is
        reported missing by BOTH paths. The Python ``is_deleted`` filter is
        itself a no-op today (actr memory deletes are HARD, so no
        ``is_deleted=1`` memory exists) but faithfully preserves the original
        WHERE.

        SEGMENTS: a memory over the provider's embedding budget holds one vector
        per segment (``vector_segments``), and is orphaned until ALL of them have
        an active vector; a memory that fits needs only the one under its own id.

        Capped at ``_REINDEX_BATCH_LIMIT`` (the reconcile drains over idempotent
        re-runs: reindexed memories gain an active vector and drop out).
        """
        by_id = self._active_memories_by_id()
        if not by_id:
            return []

        missing_ids = self._memory_ids_without_vector(by_id)
        orphaned = [_reindex_row(memory_id, by_id[memory_id]) for memory_id in missing_ids]
        # SCALE NOTE: unlike the old DB-side LIMIT, this materializes all active
        # memories + the full missing set in Python before truncating. Fine for a
        # periodic idempotent reconcile bounded by the active-memory count; if
        # that ever grows very large, push the cap into a paginated primitive
        # rather than scanning all in Python.
        return orphaned[:_REINDEX_BATCH_LIMIT]

    def _memory_ids_without_vector(self, by_id: Mapping[str, Mapping[str, Any]], *, namespace: str = VECTOR_NAMESPACE) -> list[str]:
        """The ids in ``by_id`` (memory id -> record) whose vectors in ``namespace`` do not cover them.

        A memory is covered only when every segment of it has an ACTIVE vector, via
        the owning ``vector_service`` (D1: foreign reads route through the owning
        interface, not raw ``pgvector__embeddings`` SQL). A memory that fits has the
        one vector under its own id; the provider's counter runs only for memories
        already segmented (``vector_segments.uncovered_memory_ids``). Fails fast on
        a missing service or a non-completed envelope.
        """
        return uncovered_memory_ids(
            self.vector_service,
            list(by_id),
            lambda memory_id: embedder_text(str(by_id[memory_id].get("content", "")), normalize_tags(by_id[memory_id].get("tags"))),
            self._embedder.embedding_budget,
            namespace=namespace,
        )

    def _reindex_memory_batch(self, rows: list[dict[str, Any]], *, namespace: str = VECTOR_NAMESPACE) -> dict[str, Any]:
        """Index each record independently into ``namespace``, reporting refusals without truncation.

        A memory over the provider's budget is embedded in budgeted segments and
        every segment is stored; no part of it is dropped or shortened.
        """
        now_iso = datetime.now(UTC).isoformat()
        reindexed = 0
        failed: list[dict[str, Any]] = []
        for row in rows:
            memory_id = row.get("id")
            content = row.get("content")
            try:
                if not memory_id or not content:
                    raise FrameworkError(
                        message="Invalid memory record: missing id or content",
                        error_code="memory.invalid_record",
                    )
                embeddings = self._embedder.embed_segments(content, tags=row.get("tags"))
                self._replace_memory_vectors(memory_id, embeddings, now_iso, namespace=namespace)
            except Exception as exc:
                failed.append({"memory_id": memory_id, "error": str(exc)})
                logger.exception("Memory reindex failed: memory_id=%s error=%s", memory_id, exc)
            else:
                reindexed += 1
        return {"reindex_count": reindexed, "failed_records": failed}

    def _replace_memory_vectors(self, memory_id: str, embeddings: list[list[float]], now_iso: str, *, namespace: str = VECTOR_NAMESPACE) -> None:
        """Make ``embeddings`` the memory's whole set of vectors in ``namespace``: clear what it already has, then store them.

        The store keeps one vector per external id, so a memory reindexed while some of its
        vectors survive (a partial earlier write, a lost segment) must not collide with them.
        Clearing comes first, so a crash between the two leaves an orphan memory the next
        reconcile redoes, never an orphan vector.
        """
        also = [segment_external_id(memory_id, index) for index in range(1, len(embeddings))]
        cleared = delete_memory_vectors(self.vector_service, [memory_id], also=also, namespace=namespace)
        if cleared.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to clear the old vectors of {memory_id}: {cleared.get('error')}",
                error_code="memory.embedding_delete_failed",
            )
        store_memory_vectors(self.vector_service, memory_id, embeddings, memory_vector_metadata(now_iso), namespace=namespace)
