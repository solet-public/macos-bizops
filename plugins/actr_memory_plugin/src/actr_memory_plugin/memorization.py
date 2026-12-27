"""Manage the spaced-repetition queue."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from ananta.error_handling import FrameworkError
from ananta.services.memory_service.actr import (
    INITIAL_INTERVAL_DAYS,
    INTERVAL_MULTIPLIER,
    MAX_INTERVAL_DAYS,
    MEMORIZATION_COMPLETE_REVIEWS,
    compute_strength,
)

from .memory_store import (
    find_memories_by_tag,
    get_all_memorizations,
    get_memorization,
    get_memory,
    save_memorization,
    save_memory,
)
from .record_helpers import (
    is_review_due,
)
from .records import MemoryRecords


class Memorization:
    """Manage the spaced-repetition queue."""

    def __init__(self, state_service: Any, actr_enabled: bool, records: MemoryRecords) -> None:
        self.state_service = state_service
        self.actr_enabled = actr_enabled
        self._records = records

    def memorize(
        self,
        memory_id: str | None = None,
        content: str | None = None,
    ) -> dict[str, Any]:
        """Add a memory to the memorization queue."""
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )

        if not memory_id and not content:
            raise FrameworkError(
                message="Must provide either memory_id or content",
                error_code="memory.validation_error",
            )

        resolved_memory_id = self._resolve_memory_id(memory_id, content)

        existing_result = self._check_existing_memorization(resolved_memory_id)
        if existing_result:
            return existing_result

        return self._create_memorization(resolved_memory_id)

    def _resolve_memory_id(self, memory_id: str | None, content: str | None) -> str:
        """Resolve or create memory_id from content."""
        if content and not memory_id:
            result = self._records.remember(content, tags=["memorizing"])
            return str(result["memory_id"])

        assert memory_id is not None
        memory = get_memory(self.state_service, memory_id)
        if not memory:
            raise FrameworkError(
                message=f"Memory not found: {memory_id}",
                error_code="memory.not_found",
            )

        return memory_id

    def _check_existing_memorization(self, memory_id: str) -> dict[str, Any] | None:
        """Check if memory is already being memorized."""
        existing = get_memorization(self.state_service, memory_id)
        if existing and existing.get("status") == "active":
            return {
                "memory_id": memory_id,
                "next_review_at": existing.get("next_review_at", ""),
                "message": "Already memorizing this memory",
            }
        return None

    def _create_memorization(self, memory_id: str) -> dict[str, Any]:
        """Create a new memorization record."""
        now = datetime.now(UTC)
        next_review = now + timedelta(days=INITIAL_INTERVAL_DAYS)

        memorization: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "memory_id": memory_id,
            "started_at": now.isoformat(),
            "review_count": 0,
            "last_review_at": None,
            "next_review_at": next_review.isoformat(),
            "interval_days": INITIAL_INTERVAL_DAYS,
            "status": "active",
        }

        save_memorization(self.state_service, memorization)

        return {
            "memory_id": memory_id,
            "next_review_at": next_review.isoformat(),
            "message": f"Started memorizing. First review in {INITIAL_INTERVAL_DAYS} day(s).",
        }

    def stop_memorizing(self, memory_id: str) -> dict[str, Any]:
        """Remove a memory from memorization queue."""
        memorization = get_memorization(self.state_service, memory_id)
        if not memorization:
            raise FrameworkError(
                message=f"Not memorizing memory: {memory_id}",
                error_code="memory.not_memorizing",
            )

        memorization["status"] = "paused"
        save_memorization(self.state_service, memorization)

        return {"message": f"Stopped memorizing memory: {memory_id}"}

    def list_memorizing(self, include_completed: bool = False) -> dict[str, Any]:
        """List all memories being memorized."""
        now = datetime.now(UTC)
        records = get_all_memorizations(self.state_service)

        if not include_completed:
            records = [r for r in records if r.get("status") == "active"]

        enriched = [self._enrich_memorization_record(r, now) for r in records]
        enriched.sort(key=lambda r: r.get("next_review_at", ""))

        return {
            "total": len(enriched),
            "due_now": sum(1 for r in enriched if r.get("is_due")),
            "memorizations": enriched,
        }

    def _enrich_memorization_record(self, record: dict[str, Any], now: datetime) -> dict[str, Any]:
        """Enrich a memorization record with memory content and due status."""
        memory = get_memory(self.state_service, record["memory_id"])
        next_review_str = record.get("next_review_at", "")
        due = is_review_due(next_review_str, now)

        return {
            "memory_id": record["memory_id"],
            "content_preview": (memory["content"][:100] + "..." if memory else "[deleted]"),
            "review_count": record.get("review_count", 0),
            "interval_days": record.get("interval_days", 0),
            "next_review_at": next_review_str,
            "is_due": due,
            "status": record.get("status", ""),
        }

    def process_memorization_queue(self) -> dict[str, Any]:
        """Process all due memorization reviews."""
        now = datetime.now(UTC)
        now_iso = now.isoformat()

        records = get_all_memorizations(self.state_service, status="active")

        processed = 0
        completed = 0

        for record in records:
            next_review_str = record.get("next_review_at", "")
            if not next_review_str:
                continue

            try:
                next_review = datetime.fromisoformat(next_review_str.replace("Z", "+00:00"))
                if next_review.tzinfo is None:
                    next_review = next_review.replace(tzinfo=UTC)
            except ValueError:
                continue

            if next_review > now:
                continue  # Not due yet

            memory_id = record["memory_id"]
            memory = get_memory(self.state_service, memory_id)

            if not memory:
                record["status"] = "orphaned"
                save_memorization(self.state_service, record)
                continue

            # "Retrieve" the memory - this is the reinforcement
            memory["retrieval_times"] = memory.get("retrieval_times", []) + [now_iso]
            memory["retrieval_count"] = memory.get("retrieval_count", 0) + 1
            memory["strength"] = compute_strength(memory, now)
            save_memory(self.state_service, memory)

            # Update memorization record
            record["review_count"] = record.get("review_count", 0) + 1
            record["last_review_at"] = now_iso

            if record["review_count"] >= MEMORIZATION_COMPLETE_REVIEWS:
                record["status"] = "completed"
                completed += 1
            else:
                new_interval = min(
                    record.get("interval_days", INITIAL_INTERVAL_DAYS) * INTERVAL_MULTIPLIER,
                    MAX_INTERVAL_DAYS,
                )
                record["interval_days"] = new_interval
                record["next_review_at"] = (now + timedelta(days=new_interval)).isoformat()

            save_memorization(self.state_service, record)
            processed += 1

        return {
            "processed": processed,
            "completed": completed,
            "message": f"Processed {processed} reviews, {completed} completed memorization",
        }

    def memorize_by_tag(self, tag: str) -> dict[str, Any]:
        """Add all memories with a specific tag to memorization queue."""
        memories = find_memories_by_tag(self.state_service, tag, status="active")

        memorized = 0
        already_memorizing = 0

        for memory in memories:
            try:
                result = self.memorize(memory_id=memory["id"])
                if "Already memorizing" in result.get("message", ""):
                    already_memorizing += 1
                else:
                    memorized += 1
            except FrameworkError:
                already_memorizing += 1

        return {
            "tag": tag,
            "matching_memories": len(memories),
            "newly_memorizing": memorized,
            "already_memorizing": already_memorizing,
        }
