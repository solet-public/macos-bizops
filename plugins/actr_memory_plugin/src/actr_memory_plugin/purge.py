"""Purge ACT-R memories and reseed identity records."""

import json
import os
from pathlib import Path
from typing import Any, cast

from ananta.core.domain.enums import ActionStatus
from ananta.error_handling import FrameworkError
from ananta.services.memory_service.schema import NAMESPACE
from ananta.services.state_service.bounded_read import (
    iter_table_rows,
)

from .constants import AGENT_MEMORY_TAG, KNOWLEDGE_OFFICIAL_TAG
from .constants import backend_logger as logger
from .memory_store import (
    delete_memory_records,
    get_all_memories,
    get_all_memorizations,
)
from .record_helpers import (
    parse_json_field,
)
from .records import MemoryRecords
from .vector_segments import (
    delete_memory_vectors,
)

# Bound on the PURGE walk (``_get_all_memory_ids``), which pages the whole
# ``memory`` table to collect every id for embedding cleanup.
#
# This is NOT a claim that the table is small — it plainly is not, and that is
# why the walk is paginated rather than ceiling-checked like the focus read
# above. It is a claim about the MECHANISM: a purge that collects ids in Python
# and deletes them one at a time is sized for a corpus, not for a warehouse.
#
# Measured 22,238 rows on 2026-08-15, and growing fast — it gained ~7,600 rows in
# fifteen minutes of that day's sweep, because it accumulates a row per
# knowledge-base chunk ingested. Half a million is roughly 20x the measured size
# and ~5,000 pages; past it the honest repair is a set-based delete evaluated in
# the database, not a larger number here. Purge is an explicit, confirmed,
# destructive operator action, so failing loud and making them re-decide is the
# right behaviour at that size.
_PURGE_WALK_CEILING = 500_000
_PURGE_WALK_CEILING_REASON = "one row per stored memory, including every knowledge-base chunk (measured 22,238 on 2026-08-15); a purge that collects ids in Python and deletes them individually is sized for a corpus, not a warehouse."

# Tag used for identity memories (must match prompt_context_builder.IDENTITY_TAG)
IDENTITY_TAG = "identity"

# Memories with these tags survive a purge (`_delete_all_memory_records` /
# `_get_all_memory_ids` when exclude_protected=True). knowledge:official chunks
# are reinstalled by the knowledge plugin and must persist; agent_memory records
# are the canonical projection-backing store and purging them would be a
# catastrophic forget. Distinct from CONSOLIDATION_EXCLUDED_TAGS: identity /
# tool_use / conversation are consolidation-exempt but still purgeable (identity
# is reseeded after a purge).
PURGE_PROTECTED_TAGS: frozenset[str] = frozenset({KNOWLEDGE_OFFICIAL_TAG, AGENT_MEMORY_TAG})


class MemoryPurge:
    """Purge ACT-R memories and reseed identity records."""

    def __init__(self, state_service: Any, vector_service: Any | None, actr_enabled: bool, records: MemoryRecords) -> None:
        self.state_service = state_service
        self.vector_service = vector_service
        self.actr_enabled = actr_enabled
        self._records = records

    def purge_memories(self, confirm: bool = False) -> dict[str, Any]:
        """Purge all memories (long-term and short-term) and their embeddings.

        Protected entries (PURGE_PROTECTED_TAGS) are preserved: knowledge:official
        chunks (reinstalled by the knowledge plugin) and agent_memory projection
        records (the canonical store a frontier agent's local memory dir is
        derived from). Both must persist across purges.
        """
        if not confirm:
            raise FrameworkError(
                message="Purge requires confirm=True",
                error_code="memory.purge_not_confirmed",
            )

        if not self.actr_enabled:
            raise FrameworkError(
                message="Cannot purge memories: ACT-R memory not enabled",
                error_code="memory.actr_not_enabled",
            )
        assert self.vector_service is not None

        # 1. Get memory IDs (excluding purge-protected entries)
        all_memory_ids = self._get_all_memory_ids(exclude_protected=True)

        # 2. Delete embeddings for non-knowledge memories (every segment of each)
        if all_memory_ids:
            delete_result = delete_memory_vectors(self.vector_service, all_memory_ids)

            if delete_result.get("action_status") != ActionStatus.COMPLETED.value:
                raise FrameworkError(
                    message=f"Failed to delete embeddings: {delete_result.get('error')}",
                    error_code="memory.embedding_delete_failed",
                )

        # 3. Delete memory records (preserving purge-protected entries)
        deleted_count = self._delete_all_memory_records(exclude_protected=True)

        # 4. Reseed identity memories - system cannot function without identity
        #    (The former short-term-event bulk-wipe was removed per the D8 operator
        #    decision, 2026-06-21: purge no longer clears the core interaction log —
        #    that was an actr→core cross-namespace wipe we no longer need.)
        identity_reseeded = self._reseed_identity_memories()

        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "purged_count": deleted_count,
                "identity_reseeded": identity_reseeded,
            },
        }

    def _delete_all_memory_records(self, exclude_protected: bool = False) -> int:
        """Delete all memory records. Returns count deleted.

        Args:
            exclude_protected: If True, preserve records carrying a
                PURGE_PROTECTED_TAGS tag — knowledge:official KB chunks (installed
                by the knowledge plugin) and agent_memory projection records (the
                canonical store a frontier agent's local memory dir is derived
                from). Both must survive a purge.
        """
        all_memories = get_all_memories(self.state_service)

        if exclude_protected:
            memory_ids = [m["id"] for m in all_memories if m.get("id") and PURGE_PROTECTED_TAGS.isdisjoint(m.get("tags") or [])]
        else:
            memory_ids = [m["id"] for m in all_memories if m.get("id")]

        # Also hard-delete memorizations (soft_delete=False — actr deletes are hard).
        memorizations = get_all_memorizations(self.state_service)
        for record in memorizations:
            record_id = record.get("id")
            if record_id:
                self.state_service.delete_records(
                    namespace=NAMESPACE,
                    query={"table": "memorization", "filters": {"id": record_id}, "soft_delete": False},
                )

        # Delete all memories
        return delete_memory_records(self.state_service, memory_ids)

    def _reseed_identity_memories(self) -> int:
        """Reseed identity memories from config after purge. Fails fast.

        Reads identity strings from APP_HOME/config/identity.json and stores them
        as memories with the 'identity' tag. This ensures the system can function
        immediately after a purge.

        Returns:
            Number of identity memories seeded

        Raises:
            FrameworkError: If identity.json is missing, empty, or invalid
        """
        app_home = os.environ.get("APP_HOME")
        if not app_home:
            raise FrameworkError(
                message="APP_HOME environment variable not set - cannot locate identity.json",
                error_code="memory.config_missing",
            )

        identity_path = Path(app_home) / "config" / "identity.json"
        if not identity_path.exists():
            raise FrameworkError(
                message=f"Identity config not found: {identity_path}",
                error_code="memory.config_missing",
            )

        with open(identity_path) as f:
            config = json.load(f)

        # Extract identity list from config dict (matches startup_sequence format)
        identity_items = config.get("identity", []) if isinstance(config, dict) else []

        if not identity_items:
            raise FrameworkError(
                message=f"identity.json 'identity' array is empty or missing: {identity_path}",
                error_code="memory.config_invalid",
            )

        if not isinstance(identity_items, list):
            raise FrameworkError(
                message=f"identity.json 'identity' must be a list, got: {type(identity_items).__name__}",
                error_code="memory.config_invalid",
            )

        seeded_count = 0
        for i, item in enumerate(identity_items):
            if not isinstance(item, str) or not item.strip():
                raise FrameworkError(
                    message=f"identity.json item[{i}] must be a non-empty string",
                    error_code="memory.config_invalid",
                )

            result = self._records.remember(content=item, tags=[IDENTITY_TAG])
            if "error" in result:
                raise FrameworkError(
                    message=f"Failed to seed identity item[{i}]: {result['error']}",
                    error_code="memory.storage_error",
                )
            seeded_count += 1

        logger.debug(f"Reseeded {seeded_count} identity memories after purge")
        return seeded_count

    def _get_all_memory_ids(self, exclude_protected: bool = False) -> list[str]:
        """Get all live memory IDs for embedding cleanup. Fails fast.

        ``query_state`` (→ ``read_state`` → ``select``) applies NO ``is_deleted``
        filter — the ``is_deleted=0`` default is ``query_ordered``-only — so the
        original ``is_deleted IS NULL OR is_deleted = 0`` WHERE is preserved in
        Python (an OR-predicate the flat filter grammar can't express), matching
        ``_live_memory_ids`` / ``_find_orphaned_memories``. No-op today (actr
        memory hard-deletes) but faithful. The PURGE_PROTECTED_TAGS membership
        test is likewise a JSON-array test the grammar can't express, applied in
        Python (the canonical single-namespace restructure), mirroring the recall
        path's tag-exclusion. It must stay symmetric with
        ``_delete_all_memory_records``: purge deletes a record's vector here and
        its row there, so a tag protected in one path but not the other would
        leave an orphaned vector or record.

        Args:
            exclude_protected: If True, skip records carrying a
                PURGE_PROTECTED_TAGS tag (knowledge:official / agent_memory).
        """
        # PAGINATED, not read whole (2026-08-15 read-cap repair). This is a
        # BOOT-PATH read: _handle_clean_restart -> purge_memories -> here, and
        # that startup step raises StartupError on a non-COMPLETED result, so a
        # refusal aborts the boot rather than logging a warning. `memory` was
        # measured at 22,238 rows against a 100-row default bound, so the
        # unpaginated read this replaced could not have completed.
        #
        # It has not fired only because the step returns early unless
        # ANANTA_CLEAN_RESTART=true — and an env gate is a delay, not a bound.
        # The boot that sets it is a rebuilt database or a clean-restart
        # recovery: precisely the boot someone reaches for when a deploy has
        # already gone wrong, and the worst possible moment to discover this.
        #
        # include_deleted=True is REQUIRED, not a convenience. query_ordered's
        # default applies SQL `is_deleted = 0`, which does not match NULL, while
        # the Python test below deliberately keeps `is_deleted IS NULL OR = 0`
        # (an OR the flat filter grammar cannot express — see the docstring).
        # Letting the default filter here would silently narrow the purge to a
        # subset and strand vectors whose records get deleted by
        # _delete_all_memory_records, breaking the symmetry the docstring
        # requires between the two halves of a purge.
        rows = iter_table_rows(
            self.state_service,
            namespace=NAMESPACE,
            table="memory",
            filters={},
            ceiling=_PURGE_WALK_CEILING,
            reason=_PURGE_WALK_CEILING_REASON,
            include_deleted=True,
        )
        ids: list[str] = []
        for raw in rows:
            # iter_table_rows yields dict[str, object] — deliberately narrower
            # than the dict[str, Any] the previous `cast` produced, so pyright
            # now sees `row.get(...)` as `object` rather than silently `Any`.
            # Cast once at the boundary rather than at each use: the surrounding
            # method is Any-typed by the state layer's own shape, and casting per
            # call site would spread the same assertion over three lines.
            row = cast(dict[str, Any], raw)
            if row.get("is_deleted") not in (None, 0):
                continue
            if exclude_protected:
                parse_json_field(row, "tags", row.get("id"))
                if not PURGE_PROTECTED_TAGS.isdisjoint(row.get("tags") or []):
                    continue
            ids.append(str(row.get("id")))
        return ids
