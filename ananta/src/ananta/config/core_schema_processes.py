"""Core table definitions: processes."""

from ananta.types.column_types import ColumnType
from ananta.types.schema_types import (
    ColumnDefinition,
    IndexDefinition,
    SchemaDefinition,
    TableSchema,
)


class ProcessSchemas:
    """The table definitions of processes."""

    @staticmethod
    def get_schema_registry_schema() -> SchemaDefinition:
        """Schema registry table for storing all table/column definitions.

        This table is the authoritative source for schema information,
        eliminating the need for PRAGMA queries and enabling cross-database compatibility.
        """
        return SchemaDefinition(
            namespace="core",
            tables={
                "schema_registry": TableSchema(
                    table_name="schema_registry",
                    id_prefix="sr",
                    description="Registry of all table schemas and column definitions in the system",
                    columns={
                        "table_namespace": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Namespace of the table (e.g., 'core', 'plugin__my_plugin')",
                        ),
                        "table_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Name of the table without namespace prefix",
                        ),
                        "full_table_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Fully qualified table name (namespace__table)",
                        ),
                        "column_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Name of the column",
                        ),
                        "column_type": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="SQL column type (TEXT, INTEGER, REAL, BLOB, DATETIME, BOOLEAN)",
                        ),
                        "column_position": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Ordinal position of column in table (0-indexed)",
                        ),
                        "is_primary_key": ColumnDefinition(
                            type=ColumnType.BOOLEAN,
                            default=0,
                            description="Whether this column is part of the primary key",
                        ),
                        "is_not_null": ColumnDefinition(
                            type=ColumnType.BOOLEAN,
                            default=0,
                            description="Whether this column has NOT NULL constraint",
                        ),
                        "is_unique": ColumnDefinition(
                            type=ColumnType.BOOLEAN,
                            default=0,
                            description="Whether this column has UNIQUE constraint",
                        ),
                        "default_value": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Default value for the column (as string)",
                        ),
                        "check_constraint": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="CHECK constraint expression if any",
                        ),
                        "is_standard_field": ColumnDefinition(
                            type=ColumnType.BOOLEAN,
                            default=0,
                            description="Whether this is a standard framework field (id, external_id, etc.)",
                        ),
                        "column_description": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Human-readable description of what this column stores",
                        ),
                        "schema_version": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            default=1,
                            description="Schema version number for migration tracking",
                        ),
                        "data_sensitivity": ColumnDefinition(
                            type=ColumnType.REAL,
                            default=1.0,
                            description="Data sensitivity rating (0.0=public, 1.0=restricted) — schema metadata",
                            data_sensitivity=0.0,  # This metadata field itself is public
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_full_table_name", ["full_table_name"]),
                        IndexDefinition("idx_table_column", ["full_table_name", "column_name"], unique=True),
                        IndexDefinition("idx_namespace_table", ["table_namespace", "table_name"]),
                    ],
                ),
            },
        )

    @staticmethod
    def get_process_registry_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "process_registry": TableSchema(
                    table_name="process_registry",
                    id_prefix="proc",
                    description="Registry of all available processes (actions, services, plugins) exposed by the platform",
                    columns={
                        "provider_type": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check="provider_type IN ('plugin', 'service_interface')",
                            description="Type of provider: 'plugin' for plugin functions, 'service_interface' for core services",
                        ),
                        "provider": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Name of the provider (e.g., 'claude_code_plugin', 'state_service')",
                        ),
                        "function_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Function name exposed by the provider (e.g., 'process_results', 'read_state')",
                        ),
                        "process_key": ColumnDefinition(
                            type=ColumnType.TEXT,
                            unique=True,
                            not_null=True,
                            description="Unique identifier for the process in format: provider_type::provider::function_name",
                        ),
                        "description": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Human-readable description of what this process does",
                        ),
                        # OLD COLUMNS (deprecated, kept for backward compatibility)
                        "parameter_schema": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="DEPRECATED: Legacy parameter schema (use input_contract instead)",
                        ),
                        "process_template": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="DEPRECATED: Legacy process template (use action_blueprint instead)",
                        ),
                        # NEW COLUMNS (Codex's design)
                        "input_contract": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON schema defining expected input parameters and their types",
                        ),
                        "action_blueprint": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="Template defining how to construct actions from this process",
                        ),
                        # Context-specific documentation columns
                        "planning_docs": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON documentation for action planning context: parameters, usage guidance, context handling, typical workflows",
                        ),
                        "error_handling_docs": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON documentation for error handling context: error cases, recovery patterns, diagnostics",
                        ),
                        "response_handling_docs": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON documentation for response handling context: success schemas, chaining guidance, result formatting",
                        ),
                        # Chaining guidance - controls LLM behavior after calling this action
                        "chaining_guidance": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="[]",
                            description="JSON array of guidance strings telling the LLM what to do after calling this action",
                        ),
                        # Invocation schema - JSON Schema defining how to invoke this process in a plan step
                        "invocation_schema": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON Schema defining the exact structure for invoking this process in a plan step, including required arguments",
                        ),
                        # Action definition template - VERTEX processes provide this for edges to use
                        # When an EDGE completes, its customizations are merged into the VERTEX's
                        # action_definition_template to create the result/error processor action
                        "action_definition_template": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="Template for invoking this process. VERTEX inference processes provide this; EDGE processes reference it via customizations.",
                        ),
                        # Customizations for result/error processing (EDGE processes only)
                        # These get merged into the inference VERTEX's action_definition_template at runtime
                        "result_processor_customizations": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON customizations merged into inference process's action_definition_template for result processing. Optional since the 2026-07-15 relax. Contains action_label, result_type, result_description, presentation_guidance, table_name.",
                        ),
                        "error_processor_customizations": ColumnDefinition(
                            type=ColumnType.TEXT,
                            default="{}",
                            description="JSON customizations merged into inference process's action_definition_template for error processing. Optional since the 2026-07-15 relax (presence required for deterministic_continuation verbs, §16). Contains action_context, error_interpretation, recovery_guidance, retryable flag.",
                        ),
                        # Existing flags
                        "is_inference_capable": ColumnDefinition(
                            type=ColumnType.BOOLEAN,
                            default=0,
                            description="Whether this process can perform LLM inference (1=yes, 0=no)",
                        ),
                        "is_enabled": ColumnDefinition(
                            type=ColumnType.BOOLEAN,
                            default=1,
                            description="Whether this process is currently enabled (1=yes, 0=no)",
                        ),
                        "work_count_impact": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="REQUIRED. Impact on flow's work_count when this process completes. +1 for edges (creates work), 0 for inference/status/post_message (neutral).",
                        ),
                        # Two-description architecture (Phase 2 refactor)
                        "embedding_description": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Keyword-dense description for semantic search (200-400 chars). Required for discoverable processes.",
                        ),
                        "is_discoverable": ColumnDefinition(
                            type=ColumnType.BOOLEAN,
                            default=1,
                            description="Whether this process appears in discovery results. Default True for plugins, False for service interfaces.",
                        ),
                        "display_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Human-readable display name for the process.",
                        ),
                        "is_long_running": ColumnDefinition(
                            type=ColumnType.BOOLEAN,
                            default=0,
                            description="LLM hint: process takes extended time. User should be notified before invocation.",
                        ),
                        "processor_policy_category": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="State machine category for processor policy enforcement (edge, vertex, edge_sink).",
                        ),
                        "include_in_system_prompt": ColumnDefinition(
                            type=ColumnType.BOOLEAN,
                            default=0,
                            description="Whether this process should be included in every system prompt. True for core service interfaces (blob storage, IO, memory, address book, discovery).",
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_provider_type", ["provider_type"]),
                        IndexDefinition("idx_provider", ["provider"]),
                        IndexDefinition("idx_function", ["function_name"]),
                        IndexDefinition("idx_enabled", ["is_enabled"]),
                        IndexDefinition("idx_process_key", ["process_key"]),
                        IndexDefinition("idx_discoverable", ["is_discoverable"]),
                        IndexDefinition("idx_include_in_system_prompt", ["include_in_system_prompt"]),
                    ],
                ),
                "action_definitions": TableSchema(
                    table_name="action_definitions",
                    id_prefix="ad",
                    columns={
                        "action_name": ColumnDefinition(type=ColumnType.TEXT, unique=True, not_null=True),
                        "process_external_id": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "description": ColumnDefinition(type=ColumnType.TEXT),
                        "default_parameters": ColumnDefinition(type=ColumnType.TEXT, default="{}"),
                        "is_enabled": ColumnDefinition(type=ColumnType.BOOLEAN, default=1),
                    },
                    indexes=[
                        IndexDefinition("idx_action_name", ["action_name"]),
                        IndexDefinition("idx_process_re", ["process_external_id"]),
                        IndexDefinition("idx_enabled", ["is_enabled"]),
                    ],
                ),
                "action_metrics": TableSchema(
                    table_name="action_metrics",
                    id_prefix="am",
                    columns={
                        "action_name": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "provider_type": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "provider": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "metric_type": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check="metric_type IN ('execution_count', 'success_rate', 'avg_duration', 'error_count')",
                        ),
                        "metric_value": ColumnDefinition(type=ColumnType.REAL, not_null=True),
                        "period_start": ColumnDefinition(type=ColumnType.DATETIME, not_null=True),
                        "period_end": ColumnDefinition(type=ColumnType.DATETIME, not_null=True),
                    },
                    indexes=[
                        IndexDefinition("idx_action_type", ["action_name", "metric_type"]),
                        IndexDefinition("idx_period", ["period_start", "period_end"]),
                        IndexDefinition("idx_provider_metric", ["provider", "metric_type"]),
                    ],
                ),
            },
        )

    @staticmethod
    def get_process_chains_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "process_chains": TableSchema(
                    table_name="process_chains",
                    id_prefix="pc",
                    columns={
                        "from_process_key": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "to_process_key": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "compatibility_score": ColumnDefinition(type=ColumnType.REAL, default=0.0),
                        "transformation_required": ColumnDefinition(type=ColumnType.INTEGER, default=0),
                        "transformation_function": ColumnDefinition(type=ColumnType.TEXT),
                        "common_usage_count": ColumnDefinition(type=ColumnType.INTEGER, default=0),
                        "last_used_at": ColumnDefinition(type=ColumnType.DATETIME),
                    },
                    indexes=[
                        IndexDefinition("idx_from_key", ["from_process_key"]),
                        IndexDefinition("idx_to_key", ["to_process_key"]),
                        IndexDefinition("idx_compatibility", ["compatibility_score"]),
                        IndexDefinition("idx_usage", ["common_usage_count"]),
                        IndexDefinition("idx_unique_chain", ["from_process_key", "to_process_key"], unique=True),
                    ],
                )
            },
        )

    @staticmethod
    def get_workflow_patterns_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "workflow_patterns": TableSchema(
                    table_name="workflow_patterns",
                    id_prefix="wp",
                    columns={
                        "name": ColumnDefinition(type=ColumnType.TEXT, unique=True, not_null=True),
                        "description": ColumnDefinition(type=ColumnType.TEXT),
                        "category": ColumnDefinition(type=ColumnType.TEXT, not_null=True),
                        "steps": ColumnDefinition(type=ColumnType.TEXT, default="[]"),
                        "use_cases": ColumnDefinition(type=ColumnType.TEXT, default="[]"),
                        "success_indicators": ColumnDefinition(type=ColumnType.TEXT, default="[]"),
                        "failure_patterns": ColumnDefinition(type=ColumnType.TEXT, default="[]"),
                    },
                    indexes=[
                        IndexDefinition("idx_category", ["category"]),
                        IndexDefinition("idx_name", ["name"]),
                    ],
                )
            },
        )
