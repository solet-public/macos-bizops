"""Manage the session-scoped memory focus buffer."""

from typing import Any

from ananta.core.domain.enums import ActionStatus
from ananta.error_handling import FrameworkError
from ananta.services.memory_service.schema import NAMESPACE
from ananta.services.state_service.bounded_read import (
    assert_within_ceiling,
)

from .constants import backend_logger as logger
from .memory_store import (
    get_memory,
)

# A boot invariant over rows that MUST NOT EXIST: every focus_buffer row is
# supposed to carry a session_id, and the JOS-02 migration clears the legacy ones
# that do not. The healthy count is 0 (MEASURED: actr_memory_plugin.focus_buffer
# holds 0 unscoped rows, 2026-08-15), and the error path prints every offending
# memory_id, so a ceiling here bounds an error message rather than a table.
#
# 100 deliberately matches the platform's default row bound rather than exceeding
# it: this read needs no `unbounded` opt-in and stays correct when the default
# drops to 100. A hundred legacy pins is already far more than "the migration did
# not run" needs to be obvious.
_UNSCOPED_FOCUS_CEILING = 100


class FocusBuffer:
    """Manage the session-scoped memory focus buffer."""

    # Per-session safety valve only; the real constraint is
    # FOCUS_BUDGET_FRACTION at prompt assembly (JOS-02 §4 — deliberately the
    # pre-scoping value, now applied per session).
    MAX_FOCUSED = 20

    def __init__(self, state_service: Any) -> None:
        self.state_service = state_service

    @staticmethod
    def _require_session_id(session_id: str) -> str:
        """Focus operations are session-scoped (JOS-02); no session, no scope."""
        if not session_id:
            raise FrameworkError(
                message="focus-buffer operation requires a non-empty session_id",
                error_code="memory.session_required",
            )
        return session_id

    def focus(self, memory_id: str, *, session_id: str) -> dict[str, Any]:
        """Pin a memory into the acting session's focus buffer.

        Capacity is the per-session MAX_FOCUSED safety valve; a memory can be
        pinned in at most one session (memory_id is globally unique).
        """
        self._require_session_id(session_id)
        memory = get_memory(self.state_service, memory_id)
        if not memory:
            raise FrameworkError(
                message=f"Memory not found: {memory_id}",
                error_code="memory.not_found",
            )

        if memory.get("status") == "archived":
            raise FrameworkError(
                message=f"Cannot focus archived memory: {memory_id}",
                error_code="memory.archived",
            )

        # Already focused anywhere? memory_id is globally UNIQUE — a pin in
        # another session must surface as a typed error, not a silent insert
        # failure (JOS-02 F3 discussion).
        existing = self.state_service.read_state(
            namespace=NAMESPACE,
            query={"table": "focus_buffer", "filters": {"memory_id": memory_id}},
        )
        existing_rows = existing.get("data", {}).get("records", [])
        if existing_rows:
            holder = existing_rows[0].get("session_id", "")
            raise FrameworkError(
                message=(f"Memory already focused: {memory_id} (held by session {holder!r})"),
                error_code="memory.already_focused",
            )

        # Per-session capacity
        session_focused = self.state_service.read_state(
            namespace=NAMESPACE,
            query={
                "table": "focus_buffer",
                "filters": {"session_id": session_id},
            },
        )
        focused_rows = session_focused.get("data", {}).get("records", [])
        if len(focused_rows) >= self.MAX_FOCUSED:
            raise FrameworkError(
                message=(f"Focus buffer full for session {session_id!r} ({self.MAX_FOCUSED} max). Unfocus a memory first."),
                error_code="memory.focus_buffer_full",
            )

        result = self.state_service.write_state(
            namespace=NAMESPACE,
            data={
                "table": "focus_buffer",
                "record": {"memory_id": memory_id, "session_id": session_id},
            },
        )
        if result.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to focus memory: {result.get('error', 'unknown')}",
                error_code="memory.storage_error",
            )

        return {
            "memory_id": memory_id,
            "session_id": session_id,
            "focused_count": len(focused_rows) + 1,
        }

    def unfocus(self, memory_id: str, *, session_id: str) -> dict[str, Any]:
        """Remove a memory from the acting session's focus buffer.

        The delete is predicated on the session — a session can only unpin
        its own pins (JOS-02 §4).
        """
        self._require_session_id(session_id)
        existing = self.state_service.read_state(
            namespace=NAMESPACE,
            query={
                "table": "focus_buffer",
                "filters": {"memory_id": memory_id, "session_id": session_id},
            },
        )
        existing_rows = existing.get("data", {}).get("records", [])
        if not existing_rows:
            raise FrameworkError(
                message=(f"Memory not in focus buffer for session {session_id!r}: {memory_id}"),
                error_code="memory.not_focused",
            )

        record_id = existing_rows[0].get("id")
        self.state_service.delete_records(
            namespace=NAMESPACE,
            query={"table": "focus_buffer", "filters": {"id": record_id}, "soft_delete": False},
        )

        return {
            "memory_id": memory_id,
            "session_id": session_id,
            "message": f"Unfocused memory: {memory_id}",
        }

    def unfocus_all_for_session(self, *, session_id: str) -> dict[str, Any]:
        """Release EVERY pin held by one session (JOS-02 R1 terminal release).

        Whole-buffer release for ephemeral run sessions — plan, WBS document,
        artifact pins alike. Idempotent: an empty buffer is a benign no-op.
        """
        self._require_session_id(session_id)
        existing = self.state_service.read_state(
            namespace=NAMESPACE,
            query={
                "table": "focus_buffer",
                "filters": {"session_id": session_id},
            },
        )
        rows = existing.get("data", {}).get("records", [])
        released: list[str] = []
        for row in rows:
            record_id = row.get("id")
            if record_id:
                self.state_service.delete_records(
                    namespace=NAMESPACE,
                    query={
                        "table": "focus_buffer",
                        "filters": {"id": record_id},
                        "soft_delete": False,
                    },
                )
                released.append(str(row.get("memory_id", "")))
        return {
            "session_id": session_id,
            "released_memory_ids": released,
            "count": len(released),
        }

    def assert_no_unscoped_focus_rows(self) -> None:
        """JOS-02 F3 boot invariant: NULL-session focus rows are a hard error.

        A legacy (pre-JOS-02) pin is invisible to every session-filtered read
        yet permanently blocks re-pinning its memory anywhere (memory_id is
        globally unique and the already-focused check is by memory_id alone).
        Raising at readiness with the migration pointer is the ONLY loud
        surface such a row can have.
        """
        # This previously read every row in focus_buffer and re-tested
        # `session_id` in Python. The predicates it needs already exist in the
        # filter grammar, so the read is now SELECTIVE rather than merely
        # bounded: in the healthy case it matches zero rows, and the cost stops
        # scaling with how many memories are pinned.
        #
        # TWO reads, deliberately. The Python test being replaced was `not
        # r.get("session_id")`, which is true for NULL *and* for the empty
        # string — and the JOS-02 migration this invariant guards uses that same
        # falsy test to decide what to delete. SQL `IS NULL` does not match '',
        # and the flat filter grammar has no OR, so expressing only the NULL half
        # would have quietly narrowed a boot invariant to a subset of what its
        # own migration cleans. A row with session_id='' would then pass
        # readiness while still being unre-pinnable — the exact hazard this
        # invariant exists to catch.
        rows: list[dict[str, Any]] = []
        for predicate in ({"op": "is_null"}, ""):
            result = self.state_service.read_state(
                namespace=NAMESPACE,
                query={
                    "table": "focus_buffer",
                    "filters": {"session_id": predicate},
                    "limit": _UNSCOPED_FOCUS_CEILING,
                },
            )
            matched = result.get("data", {}).get("records", [])
            rows.extend(
                assert_within_ceiling(
                    matched,
                    table="focus_buffer",
                    ceiling=_UNSCOPED_FOCUS_CEILING,
                    reason=("these are pre-JOS-02 legacy pins with no session_id; the migration clears them and nothing creates new ones, so the expected count is zero and any large number means the migration never ran."),
                )
            )
        unscoped = [str(r.get("memory_id", "?")) for r in rows]
        if unscoped:
            raise FrameworkError(
                message=(f"focus_buffer holds {len(unscoped)} pre-JOS-02 row(s) with no session_id (memory_ids: {unscoped}). Run plugins/actr_memory_plugin/migrations/2026_07_07_jos02_clear_unscoped_focus_pins.py before boot."),
                error_code="memory.unscoped_focus_rows",
            )

    def get_focused(self, *, session_id: str) -> list[dict[str, Any]]:
        """Return the acting session's focused memories with full content."""
        self._require_session_id(session_id)
        result = self.state_service.read_state(
            namespace=NAMESPACE,
            query={
                "table": "focus_buffer",
                "filters": {"session_id": session_id},
            },
        )
        focused_rows = result.get("data", {}).get("records", [])
        if not focused_rows:
            return []

        memories: list[dict[str, Any]] = []
        for row in focused_rows:
            mem_id = row.get("memory_id", "")
            memory = get_memory(self.state_service, mem_id)
            if memory:
                # Ensure memory_id field is present (canonical key for focus buffer consumers)
                memory["memory_id"] = str(memory.get("id", mem_id))
                memories.append(memory)
            else:
                # Orphaned focus entry — memory was deleted. Hard delete to free slot.
                record_id = row.get("id")
                if record_id:
                    self.state_service.delete_records(
                        namespace=NAMESPACE,
                        query={"table": "focus_buffer", "filters": {"id": record_id}, "soft_delete": False},
                    )
                logger.debug(f"Cleaned orphaned focus buffer entry for memory: {mem_id}")

        return memories
