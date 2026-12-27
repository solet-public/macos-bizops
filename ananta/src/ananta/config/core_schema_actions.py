"""Core table definitions: actions."""

from ananta.types.column_types import ColumnType
from ananta.types.schema_types import (
    ColumnDefinition,
    IndexDefinition,
    SchemaDefinition,
    TableSchema,
)


class ActionSchemas:
    """The table definitions of actions."""

    @staticmethod
    def get_action_events_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "action_events": TableSchema(
                    table_name="action_events",
                    id_prefix="ae",
                    description="Execution history and status tracking for all actions submitted to the platform",
                    columns={
                        "core__sessions_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Foreign key to sessions table - session that created this action",
                        ),
                        "core__flows_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Foreign key to flows table - workflow that contains this action",
                        ),
                        "core__action_events_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Foreign key to parent action_event - creates action hierarchy for nested workflows",
                        ),
                        "context_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Platform context ID for context event correlation (ctx-...). Required for OUTPUT event storage in platform mode.",
                        ),
                        "sequence": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Execution order within the flow (1, 2, 3...)",
                        ),
                        "depth": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            default=0,
                            description="Nesting depth for hierarchical workflows (0=top-level, 1=nested, etc.)",
                        ),
                        "name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Unique action name (e.g., 'take_action_abc123xyz')",
                        ),
                        "process_key": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Process key from registry defining what this action executes",
                        ),
                        "parameters": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON object containing runtime parameters for action execution",
                        ),
                        "notes": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Human-readable description of what this action is doing",
                        ),
                        "result_processor": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="JSON template defining follow-up actions to execute after this action completes",
                        ),
                        "result_processor_target": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Optional override: route result processor to this VERTEX process key instead of the default",
                        ),
                        "error_processor": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="JSON template defining follow-up actions to execute if this action fails",
                        ),
                        "result_processor_kind": ColumnDefinition(
                            type=ColumnType.TEXT,
                            check=("result_processor_kind IS NULL OR result_processor_kind IN ('inference', 'deterministic_continuation', 'bridge_delivery')"),
                            description=(
                                "Result-processor kind ('inference' / "
                                "'deterministic_continuation' / "
                                "'bridge_delivery').  NULL for EDGE_SINK "
                                "actions, direct user-input VERTEX actions, "
                                "and non-plan actions that don't dispatch.  "
                                "Required non-null on plan-derived EDGE "
                                "actions with process keys.  "
                                "'bridge_delivery' is platform-set on direct "
                                "MCP process_call invocations only."
                            ),
                        ),
                        "error_processor_kind": ColumnDefinition(
                            type=ColumnType.TEXT,
                            check=("error_processor_kind IS NULL OR error_processor_kind IN ('inference', 'bridge_delivery')"),
                            description=(
                                "Error-processor kind ('inference' / "
                                "'bridge_delivery').  Controls how an "
                                "execution failure or result-contract "
                                "violation is routed.  'inference' is the "
                                "default for plan-derived actions and the "
                                "historical default for direct invocations.  "
                                "'bridge_delivery' is platform-set on direct "
                                "MCP process_call invocations only and emits "
                                "a structured failure payload to the "
                                "originating bridge."
                            ),
                        ),
                        "status": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            default="queued",
                            check="status IN ('queued', 'processing', 'completed', 'failed')",
                            description="Current execution status: queued (waiting), processing (running), completed (success), failed (error)",
                        ),
                        "error_message": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Error details if action status is 'failed'",
                        ),
                        # Workflow compiler metadata (Phase 1)
                        "compiled_version": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Workflow compiler version used to validate this action (if compiled)",
                        ),
                        "validation_timestamp": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="ISO timestamp when action was validated by workflow compiler",
                        ),
                        # Processor policy metadata (Phase 1 - 2025-11-07)
                        "processor_depth": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            default=0,
                            description="Nesting level in processor chain (0=root action, 1=first processor, 2=nested processor)",
                        ),
                        "processor_origin": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Origin of result_processor: registry_default, llm_authored, runtime_generated, explicit_plan",
                        ),
                        "action_category": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Action category for processor policy: edge, vertex, edge_sink",
                        ),
                        "flow_id_trace": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Flow ID for tracing all operations in this execution (denormalized from core__flows_id for query performance)",
                        ),
                        "flow_token_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="FRG token ID tracking this action's completion",
                        ),
                        "job_result_ref": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Async job ID for post_message attachment routing — set by inference plugin, resolved by AQP",
                        ),
                        # Version-targeted dispatch (self-deployment plugin, addendum §K — 2026-05-30).
                        "excluded_versions": ColumnDefinition(
                            type=ColumnType.JSON,
                            description=(
                                "Optional JSON list of SOLET_VERSION values whose action "
                                "queue pollers must NOT claim this row. Used by the self-deployment "
                                "plugin to ensure the v(N)-side deploy_self enqueues complete_deploy "
                                "exclusively for v(N+1)'s poller; the v(N) container's poller filters "
                                "itself out via this column. An entry 'instance:<id>' pins the row to one "
                                "instance's poller (ananta.core.actions.instance_pin): only that instance "
                                "claims it, and the writer's own SOLET_VERSION entry beside it shields "
                                "pollers that predate pins. Every starting action is pinned. NULL on all "
                                "other actions (backward compatible)."
                            ),
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_core__sessions_id", ["core__sessions_id"]),
                        IndexDefinition("idx_core__flows_id", ["core__flows_id"]),
                        IndexDefinition("idx_core__action_events_id", ["core__action_events_id"]),
                        IndexDefinition("idx_context_id", ["context_id"]),
                        IndexDefinition("idx_sequence", ["core__flows_id", "sequence"]),
                        IndexDefinition("idx_name", ["core__flows_id", "name"]),
                        IndexDefinition("idx_status", ["status"]),
                        IndexDefinition("idx_flow_id_trace", ["flow_id_trace"]),
                        IndexDefinition("idx_flow_token_id", ["flow_token_id"]),
                    ],
                )
            },
        )

    @staticmethod
    def get_action_results_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "action_results": TableSchema(
                    table_name="action_results",
                    id_prefix="ar",
                    columns={
                        "core__action_events_id": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "result_data": ColumnDefinition(type=ColumnType.TEXT),
                        "result_source": ColumnDefinition(type=ColumnType.TEXT),
                    },
                    indexes=[
                        IndexDefinition("idx_action_events_id", ["core__action_events_id"]),
                        IndexDefinition("idx_result_source", ["result_source"]),
                    ],
                )
            },
        )

    @staticmethod
    def get_result_processing_violations_schema() -> SchemaDefinition:
        """Structured record of result-contract violations.

        Per handoff Section 11 — Contract-Violation Provenance Rules.
        A row here records a successful tool execution whose result
        violated the Joseki/WBS contract.  The originating action's
        status stays ``completed`` and its result row is preserved;
        recovery is owned by the process-level error handler action
        submitted in parallel.
        """
        return SchemaDefinition(
            namespace="core",
            tables={
                "result_processing_violations": TableSchema(
                    table_name="result_processing_violations",
                    id_prefix="rpv",
                    description=("Structured record of result-processing contract violations raised by the validation gate; one row per violation."),
                    columns={
                        "core__action_events_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description=("Foreign key to the completed action whose result violated the contract"),
                        ),
                        "core__flows_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Foreign key to the originating flow",
                        ),
                        "core__sessions_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Foreign key to the originating session",
                        ),
                        "context_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Platform context ID for OUTPUT correlation",
                        ),
                        "process_key": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Process key of the completed action",
                        ),
                        "result_processor_kind": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check=("result_processor_kind IN ('inference', 'deterministic_continuation', 'bridge_delivery')"),
                            description=("Step-level kind that produced the violation"),
                        ),
                        "invariant": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description=("Identifier of the failed invariant (see ResultContractViolationDetails.invariant)"),
                        ),
                        "message": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description=("Human-readable invariant message; mirrors FrameworkError.message on the violation"),
                        ),
                        "expected_json": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description=("Serialized expected payload from the violation details"),
                        ),
                        "observed_json": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description=("Serialized observed payload from the violation details"),
                        ),
                        # ``id`` and ``created_at`` are platform-managed
                        # standard fields; they are added automatically and
                        # must not be redeclared here.
                    },
                    indexes=[
                        IndexDefinition(
                            "idx_rpv_action_events_id",
                            ["core__action_events_id"],
                        ),
                        IndexDefinition(
                            "idx_rpv_flows_id",
                            ["core__flows_id"],
                        ),
                        IndexDefinition(
                            "idx_rpv_invariant",
                            ["invariant"],
                        ),
                    ],
                ),
            },
        )

    @staticmethod
    def get_event_bus_events_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "event_bus_events": TableSchema(
                    table_name="event_bus_events",
                    id_prefix="evt",
                    columns={
                        "event_id": ColumnDefinition(type=ColumnType.TEXT, unique=True, not_null=True),
                        "event_type": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "source_plugin": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "target_plugin": ColumnDefinition(type=ColumnType.TEXT),
                        "correlation_id": ColumnDefinition(type=ColumnType.TEXT),
                        "priority": ColumnDefinition(type=ColumnType.INTEGER, default=5),
                        "action_data": ColumnDefinition(type=ColumnType.TEXT),
                        "response_data": ColumnDefinition(type=ColumnType.TEXT),
                        "error_info": ColumnDefinition(type=ColumnType.TEXT),
                        "metadata": ColumnDefinition(type=ColumnType.TEXT),
                        "last_read_at": ColumnDefinition(type=ColumnType.DATETIME),
                    },
                    indexes=[
                        IndexDefinition("idx_event_id", ["event_id"]),
                        IndexDefinition("idx_event_type", ["event_type"]),
                        IndexDefinition("idx_source_plugin", ["source_plugin"]),
                        IndexDefinition("idx_correlation_id", ["correlation_id"]),
                        IndexDefinition("idx_created_at", ["created_at"]),
                        IndexDefinition("idx_last_read_at", ["last_read_at"]),
                    ],
                )
            },
        )
