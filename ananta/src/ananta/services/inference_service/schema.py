"""Retained schema for the former inference vertex queue.

The runtime no longer uses this table. A later release can drop it.
"""

from __future__ import annotations

from ananta.types.column_types import ColumnType
from ananta.types.schema_types import (
    ColumnDefinition,
    IndexDefinition,
    SchemaDefinition,
    TableSchema,
)

# InferenceService is a core service → its durable table lives in ``core``.
INFERENCE_DEFERRED_VERTEX_NAMESPACE = "core"
TABLE_INFERENCE_DEFERRED_VERTEX = "inference_deferred_vertex"
ID_PREFIX_DEFERRED_VERTEX = "dfv"

COL_ROLE = "role"
COL_AGENT_INSTANCE_ID = "agent_instance_id"
COL_METHOD = "method"
COL_FLOW_ID = "flow_id"
COL_STATE = "state"
COL_FORWARDED_AT = "forwarded_at"
COL_ATTEMPTS = "attempts"

METHOD_PROCESS_ERROR = "process_error"
METHOD_PROCESS_RESULTS = "process_results"

STATE_DEFERRED = "deferred"
STATE_FORWARDED = "forwarded"
STATE_FAILED = "failed"


def get_inference_deferred_vertex_schema() -> SchemaDefinition:
    """Declarative schema for ``core__inference_deferred_vertex`` (state-interface).

    Registered via ``CoreSchemaDefinitions.get_all_core_schemas`` (deferred
    import, matching the session-ledger pattern) so it is created at startup.
    """
    return SchemaDefinition(
        namespace=INFERENCE_DEFERRED_VERTEX_NAMESPACE,
        tables={
            TABLE_INFERENCE_DEFERRED_VERTEX: TableSchema(
                table_name=TABLE_INFERENCE_DEFERRED_VERTEX,
                id_prefix=ID_PREFIX_DEFERRED_VERTEX,
                description="Retained storage for former deferred and forwarded inference vertices.",
                columns={
                    COL_ROLE: ColumnDefinition(
                        type=ColumnType.TEXT,
                        description=("The former role binding for the flow or NULL for a roleless instance-bound deferral."),
                    ),
                    COL_AGENT_INSTANCE_ID: ColumnDefinition(
                        type=ColumnType.TEXT,
                        description=("The absent holder's agent_instance_id (roleless deferrals + observability); NULL when unknown."),
                    ),
                    COL_METHOD: ColumnDefinition(
                        type=ColumnType.TEXT,
                        not_null=True,
                        check=(f"{COL_METHOD} IN ('{METHOD_PROCESS_ERROR}', '{METHOD_PROCESS_RESULTS}')"),
                        description="The vertex method deferred.",
                    ),
                    COL_FLOW_ID: ColumnDefinition(
                        type=ColumnType.TEXT,
                        not_null=True,
                        description=("Idempotency + re-drive key. UNIQUE: a flow defers once (re-defer = idempotent upsert); the sub-slice-2 / SUB-05 re-drive RESUBMITs from this."),
                    ),
                    COL_STATE: ColumnDefinition(
                        type=ColumnType.TEXT,
                        not_null=True,
                        default=STATE_DEFERRED,
                        check=(f"{COL_STATE} IN ('{STATE_DEFERRED}', '{STATE_FORWARDED}', '{STATE_FAILED}')"),
                        description=("Lifecycle state: 'deferred' (awaiting a live holder — vacancy-fill drain re-drives), 'forwarded' (forwarded to a live holder — serve-timeout sweep re-drives if it never self-executes), or 'failed' (re-drive attempts cap hit — durable stall record, GC-swept when aged)."),
                    ),
                    COL_FORWARDED_AT: ColumnDefinition(
                        type=ColumnType.DATETIME,
                        description=("ISO-8601 forward timestamp for a 'forwarded' row — the serve-timeout sweep re-queues rows forwarded before the cutoff. NULL for 'deferred' rows."),
                    ),
                    COL_ATTEMPTS: ColumnDefinition(
                        type=ColumnType.INTEGER,
                        not_null=True,
                        default=0,
                        description=("Monotone re-drive counter (never reset across forwarded<->deferred flips); incremented at sweep-fire. At the cap the row terminal-fails (durable stall record + loud log)."),
                    ),
                },
                indexes=[
                    IndexDefinition(
                        name="idx_inference_deferred_vertex_flow_id",
                        columns=[COL_FLOW_ID],
                        unique=True,
                    ),
                    IndexDefinition(
                        name="idx_inference_deferred_vertex_role",
                        columns=[COL_ROLE],
                    ),
                ],
            ),
        },
    )
