"""Core table definitions: conversations."""

from ananta.types.column_types import ColumnType
from ananta.types.schema_types import (
    ColumnDefinition,
    IndexDefinition,
    SchemaDefinition,
    TableSchema,
)


class ConversationSchemas:
    """The table definitions of conversations."""

    @staticmethod
    def get_sessions_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "sessions": TableSchema(
                    table_name="sessions",
                    id_prefix="sess",
                    description="Namespace-bound conversation sessions with 90-minute timeout. Used for message routing.",
                    columns={
                        # NOTE: namespace is a standard field - uses platform default (TEXT NOT NULL)
                        "context_type": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="DEPRECATED: Use namespace instead. Kept for backward compatibility.",
                        ),
                        "metadata": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON object containing session-specific metadata",
                        ),
                        "status": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="active",
                            check="status IN ('active', 'expired')",
                            description="Session status: active (valid) or expired (timed out after 90 min inactivity)",
                        ),
                        "expires_at": ColumnDefinition(
                            type=ColumnType.DATETIME,
                            description="Timestamp when session will expire (90 min from last_activity)",
                        ),
                        "started_at": ColumnDefinition(
                            type=ColumnType.DATETIME,
                            default="(NOW() AT TIME ZONE 'UTC')",
                            description="Timestamp when session was created",
                        ),
                        "last_activity": ColumnDefinition(
                            type=ColumnType.DATETIME,
                            default="(NOW() AT TIME ZONE 'UTC')",
                            description="Timestamp of most recent interaction; updated on every request to extend session",
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_namespace", ["namespace"]),
                        IndexDefinition("idx_status", ["status"]),
                        IndexDefinition("idx_expires_at", ["expires_at"]),
                        IndexDefinition("idx_last_activity", ["last_activity"]),
                        IndexDefinition("idx_namespace_status", ["namespace", "status"]),
                    ],
                )
            },
        )

    @staticmethod
    def get_flows_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "flows": TableSchema(
                    table_name="flows",
                    id_prefix="flow",
                    columns={
                        "core__sessions_id": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "trigger_type": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "trigger_source": ColumnDefinition(type=ColumnType.TEXT),
                        "trigger_data": ColumnDefinition(type=ColumnType.TEXT, default="{}"),
                        "priority": ColumnDefinition(type=ColumnType.INTEGER, default=5),
                        "status": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="active",
                            check="status IN ('active', 'completed', 'failed', 'cancelled')",
                        ),
                        "work_count": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            default=0,
                            description="Running count of pending work. Incremented when actions queued, adjusted by process work_count_impact on completion. Flow completes when 0.",
                        ),
                        "duration_ms": ColumnDefinition(type=ColumnType.INTEGER),
                        "error_message": ColumnDefinition(type=ColumnType.TEXT),
                        "started_at": ColumnDefinition(type=ColumnType.DATETIME, default="(NOW() AT TIME ZONE 'UTC')"),
                        "completed_at": ColumnDefinition(type=ColumnType.DATETIME),
                    },
                    indexes=[
                        IndexDefinition("idx_core__sessions_id", ["core__sessions_id"]),
                        IndexDefinition("idx_trigger_type", ["trigger_type"]),
                        IndexDefinition("idx_status", ["status"]),
                        IndexDefinition("idx_priority", ["priority"]),
                    ],
                )
            },
        )

    @staticmethod
    def get_flow_tokens_schema() -> SchemaDefinition:
        """
        Flow Runtime Graph tokens for tracking outstanding work.

        Every piece of work (vertex inference, process invocation) gets an explicit token.
        Flow completes when token_count reaches zero.
        """
        return SchemaDefinition(
            namespace="core",
            tables={
                "flow_tokens": TableSchema(
                    table_name="flow_tokens",
                    id_prefix="ft",
                    description="FRG tokens tracking outstanding work units in a flow",
                    columns={
                        "core__flows_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Foreign key to flows table",
                        ),
                        "flow_id_trace": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Denormalized flow ID for fast queries",
                        ),
                        "owner_type": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check="owner_type IN ('vertex', 'process', 'job')",
                            description="Type of work this token tracks",
                        ),
                        "owner_ref": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="ID of the owning entity (action_id, job_id, vertex_id)",
                        ),
                        "state": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            default="pending",
                            check="state IN ('pending', 'dispatched', 'waiting_job', 'completed', 'failed', 'cancelled', 'aborted')",
                            description="Current token state",
                        ),
                        "parent_token_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Parent token ID for hierarchy tracking (debugging)",
                        ),
                        "process_key": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Process key being executed (for process tokens)",
                        ),
                        "metadata": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON payload with additional context",
                        ),
                        "result_summary": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="Compact completion info (success/error details)",
                        ),
                        "completed_at": ColumnDefinition(
                            type=ColumnType.DATETIME,
                            description="When token reached terminal state",
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_flow_id", ["core__flows_id"]),
                        IndexDefinition("idx_flow_id_trace", ["flow_id_trace"]),
                        IndexDefinition("idx_state", ["state"]),
                        IndexDefinition("idx_owner", ["owner_type", "owner_ref"]),
                        IndexDefinition("idx_parent_token", ["parent_token_id"]),
                        IndexDefinition("idx_pending_by_flow", ["flow_id_trace", "state"]),
                    ],
                    with_history=False,
                )
            },
        )

    @staticmethod
    def get_key_value_store_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "key_value_store": TableSchema(
                    table_name="key_value_store",
                    id_prefix="kv",
                    columns={
                        "scope": ColumnDefinition(type=ColumnType.TEXT, not_null=True, default="GLOBAL"),
                        "key": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "value": ColumnDefinition(type=ColumnType.TEXT),
                        "ttl": ColumnDefinition(type=ColumnType.INTEGER),
                        "expires_at": ColumnDefinition(type=ColumnType.DATETIME),
                    },
                    indexes=[
                        IndexDefinition("idx_namespace_scope_key", ["namespace", "scope", "key"], unique=True),
                        IndexDefinition("idx_namespace", ["namespace"]),
                        IndexDefinition("idx_expires", ["expires_at"]),
                    ],
                )
            },
        )

    @staticmethod
    def get_orchestrator_state_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "orchestrator_state": TableSchema(
                    table_name="orchestrator_state",
                    id_prefix="orch",
                    columns={
                        "version": ColumnDefinition(type=ColumnType.INTEGER),
                        "actions": ColumnDefinition(type=ColumnType.TEXT),
                        "last_error": ColumnDefinition(type=ColumnType.TEXT),
                        "process_registry": ColumnDefinition(type=ColumnType.TEXT),
                    },
                    indexes=[
                        IndexDefinition("idx_version", ["version"]),
                    ],
                )
            },
        )

    @staticmethod
    def get_plan_step_schema() -> SchemaDefinition:
        """Structured storage for execution plan steps.

        Replaces free-form text round-tripping with queryable rows.
        Each step belongs to a plan (pln- prefix) and owns zero or
        more sub-steps in ``core__plan_sub_step``.
        """
        return SchemaDefinition(
            namespace="core",
            tables={
                "plan_step": TableSchema(
                    table_name="plan_step",
                    id_prefix="pst",
                    description="Individual step within an execution plan",
                    columns={
                        "plan_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Parent plan ID (pln- prefix)",
                        ),
                        "step_number": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Ordinal position within the plan",
                        ),
                        "marker": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            default=" ",
                            check="marker IN ('X', '>', ' ', '-')",
                            description="Step status: X=completed, >=current, ' '=pending, -=skip",
                        ),
                        "description": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Step title / description text",
                        ),
                        "guidance_article": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Knowledge base guidance article filename",
                        ),
                        "guidance_section_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Section within the guidance article",
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_plan_step_plan_id", ["plan_id"]),
                        IndexDefinition(
                            "idx_plan_step_plan_number",
                            ["plan_id", "step_number"],
                            unique=True,
                        ),
                    ],
                ),
                "plan_sub_step": TableSchema(
                    table_name="plan_sub_step",
                    id_prefix="pss",
                    description="Sub-step within a plan step",
                    columns={
                        "plan_step_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Parent plan step ID (pst- prefix)",
                        ),
                        "sort_order": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Ordinal position within the step",
                        ),
                        "label": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Sub-step label (a, b, c, ...)",
                        ),
                        "description": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Sub-step description text",
                        ),
                        "process_key": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Process key referenced by this sub-step",
                        ),
                        "guidance_article": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Knowledge base guidance article filename",
                        ),
                        "guidance_section_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Section within the guidance article",
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_plan_sub_step_plan_step_id", ["plan_step_id"]),
                        IndexDefinition(
                            "idx_plan_sub_step_step_order",
                            ["plan_step_id", "sort_order"],
                            unique=True,
                        ),
                    ],
                ),
            },
        )
