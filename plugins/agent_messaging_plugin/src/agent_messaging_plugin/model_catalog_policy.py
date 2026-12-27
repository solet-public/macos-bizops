"""Declarations of the model catalog configuration tables.

The verbs and lifecycle code that wrote these tables are removed. The tables
stay declared, with any rows they hold, until one later step drops every
emptied table together.
"""

from __future__ import annotations

from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE as NS
from ananta.types.schema_types import (
    ColumnDefinition,
    ColumnType,
    IndexDefinition,
    SchemaDefinition,
    TableSchema,
)

TABLE_MODEL_CATALOG_POLICY = "model_catalog_policy"
TABLE_MODEL_CATALOG_POLICY_HISTORY = "model_catalog_policy_history"
TABLE_MODEL_CATALOG_SOURCE = "model_catalog_source"
TABLE_MODEL_CATALOG_SOURCE_HISTORY = "model_catalog_source_history"


def _column(kind: ColumnType, description: str, *, required: bool = False) -> ColumnDefinition:
    return ColumnDefinition(type=kind, not_null=required, description=description)


def _revision_columns() -> dict[str, ColumnDefinition]:
    return {
        "stable_id": _column(
            ColumnType.TEXT,
            "Stable policy or source-registration identity across revisions.",
            required=True,
        ),
        "revision_id": _column(
            ColumnType.TEXT,
            "Immutable snapshot identity, shared with its current projection.",
            required=True,
        ),
        "revision": _column(ColumnType.INTEGER, "Monotonic revision of this stable identity.", required=True),
        "expected_revision": _column(ColumnType.INTEGER, "Writer's expected prior revision; null on initial creation."),
        "predecessor_revision_id": _column(ColumnType.TEXT, "Prior immutable revision; null on initial creation."),
        "actor": _column(ColumnType.TEXT, "Authorized configuration actor identity.", required=True),
        "reason": _column(ColumnType.TEXT, "Reason for the recorded transition.", required=True),
        "action": _column(ColumnType.TEXT, "set | correct | clear | retire | reopen.", required=True),
        "recorded_at": _column(ColumnType.TEXT, "ISO-8601 transition time with UTC offset.", required=True),
        "lifecycle_state": _column(
            ColumnType.TEXT,
            "active | retired; history retains terminal and reversal snapshots.",
            required=True,
        ),
    }


def _policy_columns() -> dict[str, ColumnDefinition]:
    return {
        **_revision_columns(),
        "dispatch_score_margin": _column(ColumnType.REAL, "Optional additive score margin; null means absent."),
        "cost_tie_tolerance": _column(ColumnType.REAL, "Optional tie tolerance in the compared cost objective."),
        "confidence_level": _column(ColumnType.REAL, "Explicit joint confidence level; never seeded by this module."),
        "interval_method": _column(ColumnType.TEXT, "Explicit interval/resampling method identifier."),
        "interval_method_revision": _column(ColumnType.TEXT, "Revision of the interval method."),
        "bootstrap_resamples": _column(ColumnType.INTEGER, "Explicit bootstrap resample count, not a sample threshold."),
        "outcome_window_hours": _column(ColumnType.REAL, "Optional outcome cohort window in hours."),
        "staleness_window_hours": _column(ColumnType.REAL, "Optional accepted-reading freshness window in hours."),
        "refresh_interval_seconds": _column(ColumnType.REAL, "Optional coordinator refresh cadence in seconds."),
        "refresh_dedupe_seconds": _column(ColumnType.REAL, "Optional shared refresh deduplication window in seconds."),
    }


def _source_columns() -> dict[str, ColumnDefinition]:
    return {
        **_revision_columns(),
        "provider_id": _column(
            ColumnType.TEXT,
            "Provider identity; not an execution-runtime declaration.",
            required=True,
        ),
        "source_id": _column(ColumnType.TEXT, "Provider, benchmark or harness source identity.", required=True),
        "implementation_id": _column(ColumnType.TEXT, "Installed adapter implementation identity.", required=True),
        "implementation_version": _column(ColumnType.TEXT, "Adapter implementation version.", required=True),
        "endpoint": _column(ColumnType.TEXT, "Optional source endpoint, without embedded credentials."),
        "credential_ref": _column(ColumnType.TEXT, "Optional credential-service reference; never a secret value."),
        "metric_units": _column(
            ColumnType.JSON,
            "Metric-to-native-unit semantics; distinct price/score units stay distinct.",
            required=True,
        ),
        "priority": _column(ColumnType.INTEGER, "Optional explicit source priority."),
        "aliases": _column(
            ColumnType.JSON,
            "Provider/harness join aliases; no selector-specific branches.",
            required=True,
        ),
        "enabled": _column(
            ColumnType.BOOLEAN,
            "Explicit registration enablement, independent of catalog cell enablement.",
            required=True,
        ),
    }


def _table(name: str, prefix: str, columns: dict[str, ColumnDefinition], *, history: bool) -> TableSchema:
    indexes = [IndexDefinition(name=f"idx_{name}_revision_id", columns=["revision_id"], unique=True)]
    identity_columns = ["stable_id", "revision"] if history else ["stable_id"]
    indexes.append(IndexDefinition(name=f"idx_{name}_identity", columns=identity_columns, unique=True))
    return TableSchema(
        table_name=name,
        id_prefix=prefix,
        columns=columns,
        indexes=indexes,
        description="Append-only full revision snapshots; A2 supplies lifecycle writers." if history else "Current revision projection; A2 supplies lifecycle writers.",
    )


def _coordinator_table(name: str, prefix: str, fields: dict[str, tuple[ColumnType, bool]], identity: str) -> TableSchema:
    return TableSchema(
        table_name=name,
        id_prefix=prefix,
        columns={key: _column(kind, f"Coordinator {key.replace('_', ' ')}; no secret values.", required=required) for key, (kind, required) in fields.items()},
        indexes=[IndexDefinition(name=f"idx_{name}_{identity}", columns=[identity], unique=True)],
        description="Additive coordinator declaration; A6a supplies lifecycle writers.",
    )


def _coordinator_tables() -> dict[str, TableSchema]:
    text = ColumnType.TEXT
    integer = ColumnType.INTEGER
    json = ColumnType.JSON
    definitions = {
        "model_catalog_run": (
            "mctr",
            "generation_id",
            {
                "generation_id": (text, True),
                "revision": (integer, True),
                "status": (text, True),
                "owner_id": (text, False),
                "lease_token": (text, False),
                "expected_revision": (integer, False),
                "worker_run_id": (text, False),
                "adapter_revisions": (json, False),
                "trigger": (text, False),
                "idempotency_key": (text, False),
                "started_at": (text, False),
                "finished_at": (text, False),
                "due_at": (text, False),
                "result_id": (text, False),
            },
        ),
        "model_catalog_run_event": (
            "mctre",
            "event_id",
            {
                "event_id": (text, True),
                "generation_id": (text, True),
                "revision": (integer, True),
                "action": (text, True),
                "status": (text, True),
                "recorded_at": (text, False),
                "detail": (text, False),
            },
        ),
        "model_catalog_run_result": (
            "mctrr",
            "result_id",
            {
                "result_id": (text, True),
                "generation_id": (text, True),
                "status": (text, True),
                "result": (json, False),
                "finished_at": (text, False),
            },
        ),
        "model_catalog_schedule": (
            "mctsc",
            "generation_id",
            {
                "generation_id": (text, True),
                "revision": (integer, True),
                "status": (text, True),
                "schedule_id": (text, False),
                "replaced_schedule_id": (text, False),
                "successor_schedule_id": (text, False),
                "expected_revision": (integer, False),
                "due_at": (text, False),
                "recorded_at": (text, False),
            },
        ),
    }
    tables = {name: _coordinator_table(name, prefix, fields, identity) for name, (prefix, identity, fields) in definitions.items()}
    schedule = tables["model_catalog_schedule"]
    tables["model_catalog_schedule_history"] = TableSchema(
        table_name="model_catalog_schedule_history",
        id_prefix="mctshg",
        columns=dict(schedule.columns),
        indexes=[
            IndexDefinition(
                name="idx_model_catalog_schedule_history_revision",
                columns=["generation_id", "revision"],
                unique=True,
            )
        ],
        description="Append-only schedule generation snapshots; A6a supplies lifecycle writers.",
    )
    return tables


def get_model_catalog_policy_schema_definition() -> SchemaDefinition:
    """Declare policy and coordinator tables without changing other containers."""
    return SchemaDefinition(
        namespace=NS,
        version="1.0.0",
        description="Versioned catalog policy and source registrations; additive read-only A1 boundary.",
        tables={
            **_coordinator_tables(),
            TABLE_MODEL_CATALOG_POLICY: _table(TABLE_MODEL_CATALOG_POLICY, "mctp", _policy_columns(), history=False),
            TABLE_MODEL_CATALOG_POLICY_HISTORY: _table(TABLE_MODEL_CATALOG_POLICY_HISTORY, "mctph", _policy_columns(), history=True),
            TABLE_MODEL_CATALOG_SOURCE: _table(TABLE_MODEL_CATALOG_SOURCE, "mcts", _source_columns(), history=False),
            TABLE_MODEL_CATALOG_SOURCE_HISTORY: _table(TABLE_MODEL_CATALOG_SOURCE_HISTORY, "mctsh", _source_columns(), history=True),
        },
    )
