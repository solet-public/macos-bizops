"""Core table definitions: records."""

from ananta.types.column_types import ColumnType
from ananta.types.schema_types import (
    ColumnDefinition,
    IndexDefinition,
    SchemaDefinition,
    TableSchema,
)


class RecordSchemas:
    """The table definitions of records."""

    @staticmethod
    def get_logs_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "logs": TableSchema(
                    table_name="logs",
                    id_prefix="log",
                    description="System logging data capturing debug, info, warning, and error messages from all platform components",
                    columns={
                        "timestamp": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="ISO timestamp when log entry was created",
                        ),
                        "level": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Log severity level (DEBUG, INFO, WARNING, ERROR, CRITICAL)",
                        ),
                        "logger_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Name of the logger that created this entry",
                        ),
                        "plugin_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Name of plugin that generated the log (if applicable)",
                        ),
                        "message": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Log message content",
                        ),
                        "module": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Python module where log was generated",
                        ),
                        "function": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Function name where log was generated",
                        ),
                        "line_number": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            description="Line number in source code where log was generated",
                        ),
                        "thread_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Thread name that generated the log",
                        ),
                        "process_id": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            description="Process ID that generated the log",
                        ),
                        "exception_type": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Exception class name if log captured an exception",
                        ),
                        "exception_message": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Exception message if log captured an exception",
                        ),
                        "stack_trace": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Full stack trace if log captured an exception",
                        ),
                        "context_data": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Additional context data as JSON",
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_timestamp", ["timestamp"]),
                        IndexDefinition("idx_level", ["level"]),
                        IndexDefinition("idx_logger_name", ["logger_name"]),
                        IndexDefinition("idx_plugin_name", ["plugin_name"]),
                        IndexDefinition("idx_module", ["module"]),
                    ],
                )
            },
        )

    @staticmethod
    def get_usage_stats_schema() -> SchemaDefinition:
        return SchemaDefinition(
            namespace="core",
            tables={
                "usage_stats": TableSchema(
                    table_name="usage_stats",
                    id_prefix="stat",
                    columns={
                        "process_key": ColumnDefinition(type=ColumnType.TEXT, unique=True, not_null=True),
                        "total_executions": ColumnDefinition(type=ColumnType.INTEGER, default=0),
                        "last_used": ColumnDefinition(type=ColumnType.DATETIME),
                    },
                    indexes=[
                        IndexDefinition("idx_process_key", ["process_key"]),
                        IndexDefinition("idx_total_executions", ["total_executions"]),
                        IndexDefinition("idx_last_used", ["last_used"]),
                    ],
                )
            },
        )

    @staticmethod
    def get_testing_schemas() -> SchemaDefinition:
        """Test execution tracking schemas."""
        return SchemaDefinition(
            namespace="core",
            tables={
                "test_runs": TableSchema(
                    table_name="test_runs",
                    id_prefix="tr",
                    description="Test execution runs for tracking platform health",
                    columns={
                        "started_at": ColumnDefinition(
                            type=ColumnType.DATETIME,
                            not_null=True,
                            description="When test run started",
                        ),
                        "completed_at": ColumnDefinition(
                            type=ColumnType.DATETIME,
                            not_null=True,
                            description="When test run finished",
                        ),
                        "triggered_by": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check="triggered_by IN ('ai', 'user', 'scheduled', 'ci')",
                            description="Who/what triggered the test run",
                        ),
                        "category": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Plugin/service category filter (null = all tests)",
                        ),
                        "total_tests": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Total tests executed",
                        ),
                        "passed": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Number of passing tests",
                        ),
                        "failed": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Number of failing tests",
                        ),
                        "skipped": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Number of skipped tests",
                        ),
                        "execution_time_ms": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Total execution time in milliseconds",
                        ),
                        "report_format": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check="report_format IN ('summary', 'detailed')",
                            description="Report format used",
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_test_runs_started_at", ["started_at"]),
                        IndexDefinition("idx_test_runs_category", ["category"]),
                        IndexDefinition("idx_test_runs_triggered_by", ["triggered_by"]),
                    ],
                ),
                "test_results": TableSchema(
                    table_name="test_results",
                    id_prefix="tres",
                    description="Individual test results linked to test runs",
                    columns={
                        "core__test_runs_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Foreign key to test_runs table",
                        ),
                        "test_name": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Test name from JSON file stem",
                        ),
                        "category": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Plugin/service category",
                        ),
                        "process_key": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Process key being tested",
                        ),
                        "status": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check="status IN ('passed', 'failed', 'skipped')",
                            description="Test result status",
                        ),
                        "error_message": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Error message if test failed",
                        ),
                        "execution_time_ms": ColumnDefinition(
                            type=ColumnType.INTEGER,
                            not_null=True,
                            description="Test execution time in milliseconds",
                        ),
                        "core__action_events_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="Links to actual action execution",
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_test_results_run_id", ["core__test_runs_id"]),
                        IndexDefinition("idx_test_results_status", ["status"]),
                        IndexDefinition("idx_test_results_process_key", ["process_key"]),
                        IndexDefinition("idx_test_results_category", ["category"]),
                    ],
                ),
            },
        )

    @staticmethod
    def get_memory_events_schema() -> SchemaDefinition:
        """Schema for memory service interaction events.

        Stores conversation history across all I/O interfaces (console, JSON-RPC,
        Telegram, REST, WebSocket) for cross-interface memory retrieval.
        """
        return SchemaDefinition(
            namespace="core",
            tables={
                "memory_events": TableSchema(
                    table_name="memory_events",
                    id_prefix="me",
                    description="Interaction history events for cross-interface conversation memory",
                    columns={
                        "session_id": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Session identifier for grouping related interactions",
                        ),
                        "source_namespace": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Plugin namespace that sent this event",
                        ),
                        "event_type": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            check="event_type IN ('user_input', 'assistant_response', 'system_message')",
                            description="Type of interaction event",
                        ),
                        "content": ColumnDefinition(
                            type=ColumnType.TEXT,
                            not_null=True,
                            description="Message content (user input or assistant response)",
                        ),
                        "metadata": ColumnDefinition(
                            type=ColumnType.TEXT,
                            description="JSON metadata for additional event context",
                        ),
                        "timestamp": ColumnDefinition(
                            type=ColumnType.DATETIME,
                            not_null=True,
                            description="ISO8601 timestamp when event occurred",
                        ),
                    },
                    indexes=[
                        IndexDefinition("idx_session_id", ["session_id"]),
                        IndexDefinition("idx_source_namespace", ["source_namespace"]),
                        IndexDefinition("idx_event_type", ["event_type"]),
                        IndexDefinition("idx_timestamp", ["timestamp"]),
                        IndexDefinition("idx_session_timestamp", ["session_id", "timestamp"]),
                    ],
                )
            },
        )
