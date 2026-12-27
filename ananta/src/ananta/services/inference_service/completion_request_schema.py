"""Retained schema for served planning completion requests.

The planning resume operation reads existing rows. The table can be
dropped in a later release after that operation is removed.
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
INFERENCE_COMPLETION_REQUEST_NAMESPACE = "core"
TABLE_INFERENCE_COMPLETION_REQUEST = "inference_completion_request"
ID_PREFIX_COMPLETION_REQUEST = "icr"

COL_REQUEST_ID = "request_id"
COL_PURPOSE = "purpose"
COL_RESUME_PROCESS_KEY = "resume_process_key"
COL_CORRELATION = "correlation"
COL_MESSAGES = "messages"
COL_STATUS = "status"
COL_HOLDER_AGENT_INSTANCE_ID = "holder_agent_instance_id"
COL_FORWARDED_AT = "forwarded_at"
COL_ATTEMPTS = "attempts"
COL_RESULT_TEXT = "result_text"
COL_FAILURE_REASON = "failure_reason"

STATUS_PENDING = "pending"
STATUS_SERVED = "served"
STATUS_FAILED = "failed"


def get_inference_completion_request_schema() -> SchemaDefinition:
    """Declarative schema for ``core__inference_completion_request`` (state-interface).

    Registered via ``CoreSchemaDefinitions.get_all_core_schemas`` (deferred
    import, matching the deferred-vertex pattern) so it is created at startup.
    """
    return SchemaDefinition(
        namespace=INFERENCE_COMPLETION_REQUEST_NAMESPACE,
        tables={
            TABLE_INFERENCE_COMPLETION_REQUEST: TableSchema(
                table_name=TABLE_INFERENCE_COMPLETION_REQUEST,
                id_prefix=ID_PREFIX_COMPLETION_REQUEST,
                description="Retained completion requests read by the planning resume operation.",
                columns={
                    COL_REQUEST_ID: ColumnDefinition(
                        type=ColumnType.TEXT,
                        not_null=True,
                        description=("Idempotency + serve key (icr-…). UNIQUE: the serve CAS and the resume continuation both key on this."),
                    ),
                    COL_PURPOSE: ColumnDefinition(
                        type=ColumnType.TEXT,
                        not_null=True,
                        description=("The requesting surface's completion purpose (e.g. playbook_planning) — observability + per-purpose resume dispatch audit."),
                    ),
                    COL_RESUME_PROCESS_KEY: ColumnDefinition(
                        type=ColumnType.TEXT,
                        not_null=True,
                        description=("The consumer's resume process key (a service_interface process key). The serve verb submits this as a deterministic continuation — agent_messaging stays consumer-agnostic."),
                    ),
                    COL_CORRELATION: ColumnDefinition(
                        type=ColumnType.TEXT,
                        not_null=True,
                        description=("JSON correlation payload the consumer needs to resume (session/flow/context ids). Opaque to the queue; platform-owned, never caller-forged at resume time."),
                    ),
                    COL_MESSAGES: ColumnDefinition(
                        type=ColumnType.TEXT,
                        not_null=True,
                        description=("JSON-serialized messages payload (the request carries its own assembled prompt — no cold-context assembly on this surface). Size-capped at submit."),
                    ),
                    COL_STATUS: ColumnDefinition(
                        type=ColumnType.TEXT,
                        not_null=True,
                        check=(f"{COL_STATUS} IN ('{STATUS_PENDING}', '{STATUS_SERVED}', '{STATUS_FAILED}')"),
                        description=("pending → served/failed via predicated-CAS (update_state rows-affected)."),
                    ),
                    COL_HOLDER_AGENT_INSTANCE_ID: ColumnDefinition(
                        type=ColumnType.TEXT,
                        description=("The sys:autonomic holder the request was forwarded to; NULL/empty while unassigned. Cleared (re-queue) on holder-death and serve-timeout."),
                    ),
                    COL_FORWARDED_AT: ColumnDefinition(
                        type=ColumnType.TEXT,
                        description=("ISO-8601 forward timestamp — the serve-timeout sweep measures the serve window from this."),
                    ),
                    COL_ATTEMPTS: ColumnDefinition(
                        type=ColumnType.INTEGER,
                        not_null=True,
                        description="Number of times the request was re-queued.",
                    ),
                    COL_RESULT_TEXT: ColumnDefinition(
                        type=ColumnType.TEXT,
                        description="The served completion text (terminal).",
                    ),
                    COL_FAILURE_REASON: ColumnDefinition(
                        type=ColumnType.TEXT,
                        description=("Why the request failed terminally (attempts exhausted / operator action). NULL otherwise."),
                    ),
                },
                indexes=[
                    IndexDefinition(
                        name="idx_inference_completion_request_request_id",
                        columns=[COL_REQUEST_ID],
                        unique=True,
                    ),
                    IndexDefinition(
                        name="idx_inference_completion_request_status",
                        columns=[COL_STATUS],
                    ),
                    IndexDefinition(
                        name="idx_inference_completion_request_holder",
                        columns=[COL_HOLDER_AGENT_INSTANCE_ID],
                    ),
                ],
            ),
        },
    )
