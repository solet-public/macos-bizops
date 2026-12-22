"""Flow Service Public API.

AI-discoverable flow management operations with @service_interface_process decorators.
All methods in this interface are indexed for process discovery.
"""

from abc import ABC, abstractmethod
from typing import Any

from ananta.core.actions.action_metadata import (
    MergeErrorProcessorCustomizations,
    MergeResultProcessorCustomizations,
    ParameterMetadata,
    ParameterType,
    ReturnValueSchema,
)
from ananta.core.domain.enums import ProcessorPolicyCategory
from ananta.core.services.call_context import CallContext
from ananta.core.services.service_interface_decorator import service_interface_process
from ananta.core.state.async_job_manager import registered_job_return_schema

# What a completed archive_closed_action_history job returns (the helper's keys, dry run and confirmed run alike).
ARCHIVE_RETURN_SCHEMA = ReturnValueSchema(
    type=ParameterType.OBJECT,
    description=(
        "One batch of the action-history archive: confirmed, month, floor, scanned_count, candidate_flows, already_archived, "
        "other_month, archived, event_rows, result_rows, token_rows (the rows of the flows handed to the writer, or in a dry run "
        "the rows that would be), receipts_written, bytes_written (confirmed) and estimated_bytes (an ESTIMATE from measured "
        "gzip bytes per row, 2,605 per event, 3,581 per result, 68 per token), sets, refused (flow id to reason, first 100) and "
        "refused_count, excluded, advisories, started_at, elapsed_seconds, complete and next_after. Pass next_after back as after "
        "until complete is true."
    ),
    properties={
        "confirmed": ParameterMetadata(type=ParameterType.BOOLEAN, description="False for a dry run that wrote nothing."),
        "month": ParameterMetadata(type=ParameterType.STRING, description="The close month (YYYY-MM) this batch covers; null when no flow qualified."),
        "floor": ParameterMetadata(type=ParameterType.BOOLEAN, description="True when the evidence-floor flows were the candidates."),
        **{
            name: ParameterMetadata(type=ParameterType.INTEGER)
            for name in (
                "scanned_count",
                "candidate_flows",
                "already_archived",
                "other_month",
                "archived",
                "event_rows",
                "result_rows",
                "token_rows",
                "receipts_written",
                "bytes_written",
                "estimated_bytes",
                "refused_count",
            )
        },
        "sets": ParameterMetadata(type=ParameterType.LIST, description="Names of the month sets written (2026-07, 2026-07.part2, ...)."),
        "refused": ParameterMetadata(type=ParameterType.OBJECT, description="Flow id to the writer's refusal reason, at most 100 entries; refused_count is exact."),
        "excluded": ParameterMetadata(type=ParameterType.LIST, description="Flows left out because they cannot be read whole: [{flow_id, reason}]."),
        "advisories": ParameterMetadata(type=ParameterType.LIST, description="Notes that do not stop the call."),
        "started_at": ParameterMetadata(type=ParameterType.STRING, description="ISO 8601 UTC time this batch started."),
        "elapsed_seconds": ParameterMetadata(type=ParameterType.FLOAT, description="Seconds this batch ran; it may exceed budget_seconds by one flow."),
        "complete": ParameterMetadata(type=ParameterType.BOOLEAN, description="True when the scan reached its end; false when the budget stopped the batch."),
        "next_after": ParameterMetadata(type=ParameterType.LIST, description="[created_at, flow_id] of the last flow handled, to pass back as after; null when complete."),
    },
)


PRUNE_RETURN_SCHEMA = ReturnValueSchema(
    type=ParameterType.OBJECT,
    description="An archive-gated prune preview or apply. Continue with next_after until complete.",
    properties={
        "confirmed": ParameterMetadata(type=ParameterType.BOOLEAN, description="True only for an explicitly confirmed apply."),
        "month": ParameterMetadata(type=ParameterType.STRING, description="Receipt archive month filter, or null."),
        **{name: ParameterMetadata(type=ParameterType.INTEGER) for name in ("scanned_count", "candidate_flows", "pruned_flows", "event_rows", "result_rows", "token_rows", "refused_count")},
        "refused": ParameterMetadata(type=ParameterType.OBJECT, description="Flow id to refusal reason, up to 100 entries."),
        "advisories": ParameterMetadata(type=ParameterType.LIST, description="Preview entries with flow id, archive id and live counts, plus the running Joseki run count when available."),
        "started_at": ParameterMetadata(type=ParameterType.STRING, description="UTC start timestamp."),
        "elapsed_seconds": ParameterMetadata(type=ParameterType.FLOAT),
        "complete": ParameterMetadata(type=ParameterType.BOOLEAN, description="True when the selector reached the end."),
        "next_after": ParameterMetadata(type=ParameterType.LIST, description="Resume pair [created_at, flow_id], or null at end."),
    },
)


class FlowServiceAPI(ABC):
    """Public flow service operations - AI-discoverable via process registry.

    This interface defines flow management operations that can be discovered
    and invoked by the AI orchestration system:

    1. create_flow - Create a new flow record for tracking actions
    2. get_flow_status - Retrieve flow execution status

    Each method is decorated with complete metadata for process registry.
    """

    @service_interface_process(
        name="create_flow",
        provider="flow_service",
        parameters={
            "session_id": ParameterMetadata(
                description="Session ID this flow belongs to",
                required=True,
                type=ParameterType.STRING,
            ),
            "trigger_type": ParameterMetadata(
                description=("Type of trigger that initiated this flow (e.g., user_input, scheduled_task, webhook)"),
                required=True,
                type=ParameterType.STRING,
            ),
            "trigger_data": ParameterMetadata(
                description="JSON data describing the trigger context",
                required=True,
                type=ParameterType.OBJECT,
            ),
            "priority": ParameterMetadata(
                description="Flow priority (1-10, default 5)",
                required=False,
                type=ParameterType.INTEGER,
            ),
        },
        return_value_schema=ReturnValueSchema(
            description="Created flow ID",
            type=ParameterType.OBJECT,
            properties={
                "flow_id": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Generated flow ID for action correlation",
                    required=True,
                ),
            },
            usage_patterns=[
                "Create flow before submitting actions to correlate them",
                "Track workflow execution by flow_id",
            ],
        ),
        is_enabled=True,
        error_processor_customizations=MergeErrorProcessorCustomizations(),
    )
    @abstractmethod
    def create_flow(self, session_id: str, trigger_type: str, trigger_data: dict[str, object], priority: int = 5) -> dict[str, Any]:
        """Create a new flow record.

        Service interface receives individual kwargs (action_processor pattern).
        Creates a flow record in core__flows table.
        """
        ...

    @service_interface_process(
        name="get_flow_status",
        provider="flow_service",
        parameters={
            "flow_id": ParameterMetadata(description="Flow ID to query", required=True, type=ParameterType.STRING),
        },
        return_value_schema=ReturnValueSchema(
            description="Flow status information",
            type=ParameterType.OBJECT,
            properties={
                "flow": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Flow record from core__flows table",
                    required=False,
                ),
            },
            usage_patterns=[
                "Check if flow completed successfully",
                "Retrieve flow trigger data for debugging",
                "Monitor flow execution progress",
            ],
        ),
        is_enabled=True,
        error_processor_customizations=MergeErrorProcessorCustomizations(),
    )
    @abstractmethod
    def get_flow_status(self, flow_id: str) -> dict[str, Any]:
        """Retrieve flow status by ID.

        Service interface receives individual kwargs (action_processor pattern).
        Queries core__flows table for flow details.
        """
        ...

    @service_interface_process(
        name="get_flow_input",
        provider="flow_service",
        parameters={
            "flow_id": ParameterMetadata(
                description="Flow ID to extract input from",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        return_value_schema=ReturnValueSchema(
            description="Original user input and flow context",
            type=ParameterType.OBJECT,
            properties={
                "original_input": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The original user input that triggered the flow",
                    required=True,
                ),
                "flow_id": ParameterMetadata(type=ParameterType.STRING, description="The flow ID queried", required=False),
            },
            usage_patterns=[
                "Include original query in result notifications",
                "Provide context for downstream actions in a flow",
            ],
        ),
        is_enabled=True,
        error_processor_customizations=MergeErrorProcessorCustomizations(),
    )
    @abstractmethod
    def get_flow_input(self, flow_id: str) -> dict[str, Any]:
        """Extract original user input from flow's trigger_data.

        Service interface receives individual kwargs (action_processor pattern).
        Handles both console and JSON-RPC trigger_data formats.
        """
        ...

    @service_interface_process(
        name="get_flow_input_for_presentation",
        provider="flow_service",
        parameters={
            "flow_id": ParameterMetadata(
                description="Flow ID to extract input from",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        return_value_schema=ReturnValueSchema(
            description="Original user input and flow context (no attachments)",
            type=ParameterType.OBJECT,
            properties={
                "original_input": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The original user input that triggered the flow",
                    required=True,
                ),
                "flow_id": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The flow ID queried",
                    required=False,
                ),
            },
            usage_patterns=[
                "Include original query in result notifications",
                "Provide context for result/error presentation without input attachments",
            ],
        ),
        is_enabled=True,
        error_processor_customizations=MergeErrorProcessorCustomizations(),
    )
    @abstractmethod
    def get_flow_input_for_presentation(self, flow_id: str) -> dict[str, Any]:
        """Extract original user input for presentation prompts (no attachments).

        Used by process_results and process_error to get flow context without
        including input attachments that could be confused with output attachment refs.
        """
        ...

    @service_interface_process(
        is_async=True,
        name="archive_closed_action_history",
        is_discoverable=False,  # operator maintenance verb, not model-discoverable
        provider="flow_service",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "month": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="Close month YYYY-MM (UTC) to archive, entirely older than 30 days. Omit it to take the close month of the first flow without a receipt.",
            ),
            "floor": ParameterMetadata(
                type=ParameterType.BOOLEAN,
                required=False,
                description="False (default) archives the closed flows older than 30 days above the evidence floor; True archives the closed flows created at or before 2026-07-01 instead.",
            ),
            "confirm": ParameterMetadata(
                type=ParameterType.BOOLEAN,
                required=False,
                description="False (default) previews counts and writes nothing; True writes the archive files under profile/data/history/action-history. Nothing is ever deleted.",
            ),
            "budget_seconds": ParameterMetadata(
                type=ParameterType.FLOAT,
                required=False,
                description="Seconds one batch may run, from 1 to 60 (default 20). The call stops after the flow that uses up the budget.",
            ),
            "after": ParameterMetadata(
                type=ParameterType.LIST,
                required=False,
                description="Where this batch starts: the next_after pair [created_at, flow_id] an earlier call returned. Omit it to start at the oldest flow.",
            ),
        },
        return_value_schema=registered_job_return_schema(ARCHIVE_RETURN_SCHEMA),
        result_processor_customizations=MergeResultProcessorCustomizations(
            action_label="Archive Closed Action History",
            result_type="action_history_archive",
            result_description="Queued job receipt; inspect the job for the archive counts.",
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
        requires_call_context=True,
    )
    @abstractmethod
    def archive_closed_action_history(
        self,
        month: str | None = None,
        floor: bool = False,
        confirm: bool = False,
        budget_seconds: float = 20.0,
        after: list[str] | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Dry-run-default, write-only (nothing is deleted) archive of closed action history, one bounded batch per call."""
        ...

    @service_interface_process(
        is_async=True,
        name="prune_archived_action_history",
        is_discoverable=False,
        provider="flow_service",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "month": ParameterMetadata(type=ParameterType.STRING, required=False, description="Restrict to archive ids starting with this YYYY-MM."),
            "confirm": ParameterMetadata(type=ParameterType.BOOLEAN, required=False, description="False previews one page. True permanently removes verified live rows."),
            "budget_seconds": ParameterMetadata(type=ParameterType.FLOAT, required=False, description="Budget from 1 to 60 seconds, default 20. An apply checks it between batches."),
            "after": ParameterMetadata(type=ParameterType.LIST, required=False, description="Resume from the previous next_after pair."),
        },
        return_value_schema=registered_job_return_schema(PRUNE_RETURN_SCHEMA),
        result_processor_customizations=MergeResultProcessorCustomizations(
            action_label="Prune Archived Action History",
            result_type="action_history_prune",
            result_description="Queued job receipt; retrieve that job for the preview or prune counts.",
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
        requires_call_context=True,
    )
    @abstractmethod
    def prune_archived_action_history(
        self,
        month: str | None = None,
        confirm: bool = False,
        budget_seconds: float = 20.0,
        after: list[str] | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, object]:
        """Operator-only preview and prune of verified archived action history."""
        ...
