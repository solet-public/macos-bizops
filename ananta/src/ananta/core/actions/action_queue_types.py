"""Shared action queue types and collaborator contracts."""

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass
class QueuedAction:
    """Represents a core__action_events record ready for processing"""

    id: str
    process_key: str
    parameters: str  # JSON string from core__action_events table
    notes: str
    created_at: str
    session_id: str | None = None
    flow_id: str | None = None
    context_id: str | None = None  # Platform context ID for OUTPUT event correlation
    result_processor: str | None = None  # JSON string for result processor template
    result_processor_target: str | None = None  # Override target VERTEX process key
    template_namespace: str | None = None  # Namespace for template variable resolution
    compiled_version: str | None = None  # Compiler version (e.g., "1.0") if action was compiled
    validation_timestamp: str | None = None  # ISO timestamp of compilation validation
    flow_token_id: str | None = None  # FRG token ID for completion tracking
    job_result_ref: str | None = None  # Async job ID for post_message attachment routing


class ActionProcessorProtocol(Protocol):
    def process_action(self, process_key: str, parameters: dict[str, object]) -> dict[str, object]: ...
    def execute_action(self, action: QueuedAction) -> dict[str, object]: ...


class ActionFactoryProtocol(Protocol):
    def create_action(self, action_data: dict[str, object]) -> dict[str, object]: ...
    def submit_result_with_template(self, results_data: dict[str, object], template_data: dict[str, object]) -> str: ...
    def submit_action_definition(self, action_def: dict[str, object], context: dict[str, object] | None = None) -> str: ...
    def get_process_customizations(self, process_key: str) -> dict[str, object] | None: ...


class EventBusProtocol(Protocol):
    def publish(self, event: object) -> bool: ...


class MemoryServiceProtocol(Protocol):
    """Protocol for MemoryService used to record tool uses."""

    def remember(
        self,
        content: str,
        tags: list[str] | None = None,
        source_file: str | None = None,
        session_id: str | None = None,
        embed: bool = True,
    ) -> dict[str, object]:
        """Store a memory."""
        ...

    def get_focused(self, *, session_id: str) -> dict[str, Any]:
        """Return the acting session's focus envelope: {"memories": [...], "count": N}."""
        ...


class IOInterfaceRegistryProtocol(Protocol):
    """Protocol for IOInterfaceRegistry used for IO plugin detection."""

    def get_namespaces(self) -> list[str]:
        """Get all registered IO interface plugin namespaces."""
        ...

    def is_registered(self, namespace: str) -> bool:
        """Check if namespace is a registered IO interface plugin."""
        ...


class IOInterfaceServiceProtocol(Protocol):
    """Protocol for IOInterfaceService used for artifact delivery helpers."""

    registry: IOInterfaceRegistryProtocol

    def attachments_from_job(self, job_result_ref: str | None) -> list[dict[str, object]]:
        """Prepare and normalize attachments from a job reference."""
        ...
