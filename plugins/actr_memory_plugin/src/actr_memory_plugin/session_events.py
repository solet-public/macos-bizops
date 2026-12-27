"""Read and write conversation events."""

import json
import uuid
from datetime import UTC, datetime
from typing import Any, cast

from ananta.core.domain.enums import ActionStatus
from ananta.error_handling import FrameworkError

from .record_helpers import (
    format_memory_record,
)
from .session_query import (
    build_memory_query,
    convert_memory_record,
    query_event_summary,
    query_namespace_breakdown,
)


class SessionEvents:
    """Read and write conversation events."""

    def __init__(self, state_service: Any) -> None:
        self.state_service = state_service
        self.namespace = "core"

    def store_interaction(
        self,
        session_id: str,
        source_namespace: str,
        event_type: str,
        content: str,
        metadata: dict[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        """Store an interaction event in memory.

        Args:
            session_id: Session identifier
            source_namespace: Plugin namespace that sent this event
            event_type: Type of event ('user_input', 'assistant_response', 'system_message')
            content: Event content (message text)
            metadata: Optional metadata dict (will be JSON-serialized)
            timestamp: Optional ISO8601 timestamp (auto-generated if None)

        Returns:
            ActionResult dict with status and event_id
        """
        if not session_id:
            raise FrameworkError(
                message="session_id is required",
                error_code="memory.validation_error",
            )

        if event_type not in ("user_input", "assistant_response", "system_message"):
            raise FrameworkError(
                message=f"Invalid event_type: {event_type}",
                error_code="memory.validation_error",
            )

        # Generate event ID and timestamp
        event_id = str(uuid.uuid4())
        if timestamp is None:
            timestamp = datetime.now(UTC).isoformat()

        # Serialize metadata if provided
        metadata_json = json.dumps(metadata) if metadata else None

        # Store in database
        result = self.state_service.write_state(
            namespace=self.namespace,
            data={
                "table": "memory_events",
                "records": [
                    {
                        "id": event_id,
                        "session_id": session_id,
                        "source_namespace": source_namespace,
                        "event_type": event_type,
                        "content": content,
                        "metadata": metadata_json,
                        "timestamp": timestamp,
                    }
                ],
            },
        )

        if result is None:
            raise FrameworkError(
                message="State service returned None - table may not exist or write failed",
                error_code="memory.storage_error",
            )

        if result.get("action_status") == ActionStatus.COMPLETED.value:
            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {"event_id": event_id},
            }
        else:
            error_msg = result.get("error", "Unknown error storing memory event")
            raise FrameworkError(
                message=f"Failed to store memory event: {error_msg}",
                error_code="memory.storage_error",
            )

    def get_recent_memory(
        self,
        session_id: str | None = None,
        max_events: int = 20,
        max_age_hours: int | None = None,
        namespace_filter: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve recent memory formatted for LLM context.

        Memories are stored with session context but retrieved globally.
        Session boundaries are interface channels, not memory boundaries.

        Args:
            session_id: Optional session filter (usually not needed - memories are global)
            max_events: Maximum number of events to retrieve (SQL LIMIT)
            max_age_hours: Optional time window in hours (SQL WHERE)
            namespace_filter: Optional plugin namespace filter (SQL WHERE)

        Returns:
            Dict with formatted history string and event count.
        """
        records = self.get_recent_memory_structured(
            session_id=session_id,
            max_events=max_events,
            max_age_hours=max_age_hours,
            namespace_filter=namespace_filter,
        )

        if not records:
            return {"history": "", "event_count": 0}

        formatted_lines = [format_memory_record(record) for record in records]
        return {"history": "\n".join(formatted_lines), "event_count": len(records)}

    def get_recent_memory_structured(
        self,
        session_id: str | None = None,
        max_events: int = 20,
        max_age_hours: int | None = None,
        namespace_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve recent memory as structured data.

        Memories are global - session_id is optional filter, not required.
        """
        query_data = build_memory_query(session_id, max_events, max_age_hours, namespace_filter)
        result = self.state_service.query_ordered(namespace="core", data=query_data)

        if result.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to retrieve memory: {result.get('error')}",
                error_code="memory.query_failed",
            )

        raw_records = cast(list[dict[str, Any]], result.get("data", {}).get("records", []))
        # Reverse for chronological display (query_ordered returns timestamp DESC).
        return list(reversed([convert_memory_record(r) for r in raw_records]))

    def clear_session_memory(
        self,
        session_id: str,
        namespace_filter: str | None = None,
    ) -> dict[str, Any]:
        """Clear memory for a session.

        Args:
            session_id: Session identifier
            namespace_filter: Optional - only clear events from specific namespace

        Returns:
            ActionResult dict with status and count of deleted events
        """
        if not session_id:
            raise FrameworkError(
                message="session_id is required",
                error_code="memory.validation_error",
            )

        # Hard delete (clear_session_memory is a wipe; the raw DELETE was a hard
        # delete, so soft_delete=False preserves semantics — a soft delete would
        # leave the events as is_deleted=1 rather than removing them).
        filters: dict[str, object] = {"session_id": session_id}
        if namespace_filter:
            filters["source_namespace"] = namespace_filter

        result = self.state_service.delete_records(
            namespace="core",
            query={"table": "memory_events", "filters": filters, "soft_delete": False},
        )

        if result.get("action_status") == ActionStatus.COMPLETED.value:
            inner = cast(dict[str, Any], result.get("data", {})).get("result", {})
            deleted = inner.get("deleted", 0) if isinstance(inner, dict) else 0
            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {"deleted_count": deleted},
            }
        else:
            raise FrameworkError(
                message=result.get("error", "Unknown error clearing memory"),
                error_code="memory.storage_error",
            )

    def get_session_event_stats(
        self,
        session_id: str,
    ) -> dict[str, Any]:
        """Get conversation event statistics for a session (NOT long-term memories).

        Raises FrameworkError on database errors. Returns empty stats for sessions
        with no events (this is not an error condition).
        """
        if not session_id:
            raise FrameworkError(
                message="session_id is required",
                error_code="memory.validation_error",
            )

        summary = query_event_summary(self.state_service, session_id)
        by_namespace = query_namespace_breakdown(self.state_service, session_id)
        return {**summary, "by_namespace": by_namespace}
