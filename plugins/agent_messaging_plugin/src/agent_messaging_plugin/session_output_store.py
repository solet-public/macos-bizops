"""Immutable per-session output facts for contract ``solet.session_supply.v1``.

One ``session_output_fact`` row per managed session holds the one result a
consumer settles on: ``output``, written by the worker itself through
``submit_session_output``, or ``no_output``, written by ``read_session_supply``
only after the ledger durably ended the session with no output stored. The unique
``agent_instance_id`` makes the first committed fact the only one: every writer
inserts with do-nothing on that key and then answers from the stored row, so two
writers that race (a late submit and a reader pinning no_output, or two readers
holding different end evidence) both return the same stored bytes.

Lifecycle (rul_2bff72b8). Create: :func:`insert_output_fact`. Read:
:func:`read_output_fact`. There is no correct, clear or retire, and no reopen: a
consumer settles its action on the fact it read, so a rewritten fact would make
two consumers disagree about one finished session. A different result needs a new
session. The CHECK constraints keep the kind closed and the version at 1.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE
from ananta.llm.agent_messaging.state_results import require_completed, require_records
from ananta.types.column_types import ColumnType
from ananta.types.schema_types import ColumnDefinition, SchemaDefinition, TableSchema

from .session_supply_store import sha256_digest

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ananta.interfaces.state_management_interface import StateManagementInterface

TABLE_SESSION_OUTPUT_FACT: Final = "session_output_fact"
SESSION_OUTPUT_FACT_ID_PREFIX: Final = "sof"
KIND_OUTPUT: Final = "output"
KIND_NO_OUTPUT: Final = "no_output"
FACT_VERSION: Final = 1

_NS: Final = AGENT_ROLE_BINDING_NAMESPACE


class FactIntegrityError(RuntimeError):
    """The unique key failed (two facts for one session) or an inserted fact did not read back."""


@dataclass(frozen=True, slots=True)
class FactCandidate:
    """One writer's proposed fact; it is stored only if no fact exists for the session."""

    agent_instance_id: str
    kind: str
    payload_canonical: str
    evidence_canonical: str
    recorded_by: str
    directed_by: str | None


def insert_output_fact(state: StateManagementInterface, candidate: FactCandidate) -> bool:
    """Store the candidate unless the session already has a fact; True when this call inserted it.

    A False return means another writer's fact holds the session: the caller reads the
    stored row and answers from it, never from its own candidate.
    """
    record = {
        "id": f"{SESSION_OUTPUT_FACT_ID_PREFIX}_{uuid.uuid4().hex}",
        "namespace": _NS,
        "agent_instance_id": candidate.agent_instance_id,
        "kind": candidate.kind,
        "fact_version": FACT_VERSION,
        "payload_canonical": candidate.payload_canonical,
        "digest": sha256_digest(candidate.payload_canonical),
        "evidence": candidate.evidence_canonical,
        "recorded_by": candidate.recorded_by,
        "directed_by": candidate.directed_by,
    }
    data = require_completed(
        state.upsert_state(
            _NS,
            {"table": TABLE_SESSION_OUTPUT_FACT, "record": record, "conflict_columns": ["agent_instance_id"], "on_conflict": "do_nothing"},
        ),
        "insert session_output_fact",
    )
    result = data.get("result")
    inserted = result.get("inserted") if isinstance(result, dict) else None
    if not isinstance(inserted, bool):
        raise FactIntegrityError(f"session output fact insert returned no inserted boolean: {data!r}")
    return inserted


def read_output_fact(state: StateManagementInterface, agent_instance_id: str) -> dict[str, Any] | None:
    """The stored fact of exactly this session, or None when none is stored."""
    query: dict[str, object] = {"table": TABLE_SESSION_OUTPUT_FACT, "filters": {"agent_instance_id": agent_instance_id}, "limit": 2}
    rows = require_records(state.read_state(_NS, query))
    if len(rows) > 1:
        raise FactIntegrityError(f"{len(rows)} session output facts match agent_instance_id {agent_instance_id!r}")
    return dict(rows[0]) if rows else None


def fact_block(row: Mapping[str, Any]) -> dict[str, object]:
    """The stored fact as every reply carries it: the row's own text, never re-encoded."""
    return {
        "kind": row["kind"],
        "fact_id": row["id"],
        "fact_version": int(row["fact_version"]),
        "payload_canonical": row["payload_canonical"],
        "digest": row["digest"],
        "session_ref": row["agent_instance_id"],
        "evidence": row["evidence"],
        "recorded_by": row["recorded_by"],
        "directed_by": row.get("directed_by"),
    }


def _text(description: str, *, not_null: bool = False, unique: bool = False) -> ColumnDefinition:
    return ColumnDefinition(type=ColumnType.TEXT, not_null=not_null, unique=unique, description=description)


def get_session_output_schema_definition() -> SchemaDefinition:
    """The fact table, installed by the normal schema lifecycle."""
    return SchemaDefinition(
        namespace=_NS,
        version="1.0.0",
        description="Exact managed-session results (solet.session_supply.v1): one immutable output or no_output fact per session.",
        tables={
            TABLE_SESSION_OUTPUT_FACT: TableSchema(
                table_name=TABLE_SESSION_OUTPUT_FACT,
                id_prefix=SESSION_OUTPUT_FACT_ID_PREFIX,
                description="One fact per managed session, written once and never changed: the worker's output, or no_output after the ledger ended the session.",
                columns={
                    "agent_instance_id": _text("The session the fact settles; unique, so the first committed fact is the only one.", not_null=True, unique=True),
                    "kind": _text("output (the worker's own submission) or no_output (the session ended with none).", not_null=True),
                    "fact_version": ColumnDefinition(type=ColumnType.INTEGER, not_null=True, description="Always 1."),
                    "payload_canonical": _text("Canonical JSON: the output, or for no_output the end evidence.", not_null=True),
                    "digest": _text("sha256 over payload_canonical.", not_null=True),
                    "evidence": _text("Canonical JSON of how the fact was established.", not_null=True),
                    "recorded_by": _text("Server-derived instance id of the call that wrote the fact; empty when the call carried none.", not_null=True),
                    "directed_by": _text("Server-built principal of the call that wrote the fact."),
                },
                check_constraints=[f"kind IN ('{KIND_OUTPUT}', '{KIND_NO_OUTPUT}')", f"fact_version = {FACT_VERSION}"],
            ),
        },
    )


__all__ = [
    "FACT_VERSION",
    "KIND_NO_OUTPUT",
    "KIND_OUTPUT",
    "SESSION_OUTPUT_FACT_ID_PREFIX",
    "TABLE_SESSION_OUTPUT_FACT",
    "FactCandidate",
    "FactIntegrityError",
    "fact_block",
    "get_session_output_schema_definition",
    "insert_output_fact",
    "read_output_fact",
]
