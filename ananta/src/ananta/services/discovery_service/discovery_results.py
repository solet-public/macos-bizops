"""The data the discovery service and its parts hand around: matches, results, health and errors."""

from dataclasses import dataclass, field
from datetime import UTC, datetime

from ananta.core.domain.enums import ErrorSeverity
from ananta.error_handling import FrameworkError

# Metadata keys for discovery results, used by the service and by the search
KEY_DESCRIPTION = "description"
KEY_INVOCATION_SCHEMA = "invocation_schema"


@dataclass
class ProcessMatch:
    process_key: str
    score: float
    match_type: str
    matched_fields: list[str] = field(default_factory=list)
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass
class DiscoveryResult:
    processes: list[ProcessMatch]
    query: str
    match_type: str
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, object]:
        def parse_process_key(key: str) -> dict[str, str]:
            """Parse process_key into provider_type, provider, function_name."""
            parts = key.split("::")
            if len(parts) == 3:
                return {
                    "provider_type": parts[0],
                    "provider": parts[1],
                    "function_name": parts[2],
                }
            return {"provider_type": "", "provider": "", "function_name": ""}

        # Build process list with full invocation schema for direct execution
        # - process_key: Unique identifier
        # - provider_type/provider/function_name: For constructing the action
        # - description: For understanding what the process does
        # - invocation_schema: Full JSON schema for constructing valid arguments
        processes = []
        for p in self.processes:
            process_entry: dict[str, object] = {
                "process_key": p.process_key,
                **parse_process_key(p.process_key),
                "description": p.metadata.get("description", ""),
            }
            # Include full invocation_schema for direct execution
            invocation_schema = p.metadata.get("invocation_schema", {})
            if invocation_schema:
                process_entry["invocation_schema"] = invocation_schema
            # Include is_long_running flag
            if p.metadata.get("is_long_running"):
                process_entry["is_long_running"] = True
            processes.append(process_entry)

        return {
            "success": True,
            "process_keys": [p.process_key for p in self.processes],
            "process_count": len(self.processes),
            "processes": processes,
            "query": self.query,
            "match_type": self.match_type,
            "timestamp": self.timestamp,
            "action_status": "completed",
        }


@dataclass
class ServiceHealth:
    is_healthy: bool
    index_last_built: str
    total_processes: int
    total_usage_records: int
    errors: list[str] = field(default_factory=list)


class DiscoveryServiceError(FrameworkError):
    pass


class DiscoveryServiceUnavailableError(DiscoveryServiceError):
    def __init__(self, message: str = "Discovery service unavailable"):
        super().__init__(
            message=message,
            error_code="discovery.service.unavailable",
            severity=ErrorSeverity.CRITICAL,
        )
