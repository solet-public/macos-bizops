"""Core table definitions: jobs."""

from ananta.types.column_types import ColumnType
from ananta.types.schema_types import (
    ColumnDefinition,
    IndexDefinition,
    SchemaDefinition,
    TableSchema,
)


class JobSchemas:
    """The table definitions of jobs."""

    @staticmethod
    def get_job_schema() -> SchemaDefinition:
        """
        New unified job ledger schema with history support.
        Replaces core__asynchronous_jobs with richer metadata.
        """
        return SchemaDefinition(
            namespace="core",
            tables={
                "job": TableSchema(
                    table_name="job",
                    id_prefix="job",
                    description="Asynchronous work tracking for long-running tasks like image generation, API calls, and batch processing",
                    columns={
                        # Identity & provider
                        # Note: 'name' is provided by standard fields, defaults to ID if not set
                        "provider_type": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check="provider_type IN ('plugin', 'service_interface', 'external_api')",
                            description="Type of provider handling this job: plugin, service_interface, or external_api",
                        ),
                        "provider_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Name of provider handling this job (e.g., 'default_image_generation_plugin')",
                        ),
                        # Presentation
                        "description": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Human-readable description of what this job is doing",
                        ),
                        "notes": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Additional notes or context about this job",
                        ),
                        # Lifecycle
                        "status": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            default="queued",
                            check="status IN ('queued', 'processing', 'completed', 'cancelled', 'error')",
                            description="Current job status: queued (waiting), processing (running), completed (success), cancelled (stopped), error (failed)",
                        ),
                        "status_reason": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Explanation of current status (especially useful for error/cancelled states)",
                        ),
                        "progress_percent": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            default=0,
                            description="Job completion percentage (0-100)",
                        ),
                        "expected_completion_at": ColumnDefinition(
                            type=ColumnType.DATETIME,
                            description="Estimated timestamp when job will complete",
                        ),
                        "completed_at": ColumnDefinition(
                            type=ColumnType.DATETIME,
                            description="Timestamp when job finished (completed, cancelled, or errored)",
                        ),
                        # Context
                        "group_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Group ID for related jobs (e.g., batch image generation)",
                        ),
                        "conversation_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Conversation/session ID that initiated this job",
                        ),
                        "metadata": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON object with job-specific metadata and parameters",
                        ),
                        "flow_id_trace": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Flow ID for tracing all operations in this execution (inherited from action that created this job)",
                        ),
                        "flow_token_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="FRG token ID to resolve when job completes",
                        ),
                    },
                    indexes=[
                        IndexDefinition(
                            "idx_external_id",
                            ["provider_name", "external_id"],
                            unique=True,
                            where="external_id IS NOT NULL",
                        ),
                        IndexDefinition("idx_status", ["status"]),
                        IndexDefinition("idx_provider", ["provider_name"]),
                        IndexDefinition("idx_group_id", ["group_id"]),
                        IndexDefinition("idx_conversation_id", ["conversation_id"]),
                        IndexDefinition("idx_completed_at", ["completed_at"]),
                        IndexDefinition("idx_flow_id_trace", ["flow_id_trace"]),
                        IndexDefinition("idx_flow_token_id", ["flow_token_id"]),
                    ],
                    with_history=True,  # Enable automatic history snapshots
                )
            },
        )

    @staticmethod
    def get_job_payload_schema() -> SchemaDefinition:
        """
        Companion table for large payloads, kept separate from ledger.
        Allows multiple payload records per job (requests, results, errors).
        """
        return SchemaDefinition(
            namespace="core",
            tables={
                "job_payload": TableSchema(
                    table_name="job_payload",
                    id_prefix="jpl",
                    columns={
                        "job_id": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "payload_type": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check="payload_type IN ('request', 'result', 'error')",
                        ),
                        "payload_data": ColumnDefinition(type=ColumnType.TEXT),
                        "sequence": ColumnDefinition(type=ColumnType.INTEGER),
                    },
                    indexes=[
                        IndexDefinition("idx_job_id", ["job_id"]),
                        IndexDefinition("idx_job_type", ["job_id", "payload_type"]),
                        IndexDefinition("idx_sequence", ["job_id", "sequence"]),
                    ],
                    with_history=False,  # Payload changes tracked via main job history
                )
            },
        )

    @staticmethod
    def get_asynchronous_jobs_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "asynchronous_jobs": TableSchema(
                    table_name="asynchronous_jobs",
                    id_prefix="ajb",
                    columns={
                        "external_id": ColumnDefinition(type=ColumnType.TEXT, unique=True),
                        "plugin_name": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "action_name": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "status": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            default="pending",
                            check="status IN ('pending', 'processing', 'completed', 'failed', 'cancelled')",
                        ),
                        "priority": ColumnDefinition(type=ColumnType.INTEGER, default=100),
                        "request_data": ColumnDefinition(type=ColumnType.TEXT),
                        "result_data": ColumnDefinition(type=ColumnType.TEXT),
                        "error_message": ColumnDefinition(type=ColumnType.TEXT),
                    },
                    indexes=[
                        IndexDefinition("idx_status", ["status"]),
                        IndexDefinition("idx_plugin_action", ["plugin_name", "action_name"]),
                        IndexDefinition("idx_external_id", ["external_id"]),
                    ],
                )
            },
        )
