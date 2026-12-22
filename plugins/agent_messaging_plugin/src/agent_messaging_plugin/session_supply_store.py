"""Durable exact-start claims for contract ``solet.session_supply.v1``.

One ``session_supply_claim`` row per (asker, label) holds the supplier's single
decision for that key: ``started``, naming the admitted instance and the process
that owns its launch, or ``refused``, holding the canonical typed refusal. The
row is written before any host effect, and every later presentation of the key
answers from it, so a lost reply, a concurrent retry, a solet restart or the
session's end never allocates a second session.

Lifecycle (rul_2bff72b8). Create: :func:`insert_refused_claim` and
:func:`insert_started_claim_and_session`. Read: :func:`read_claim`. There is no
correct, clear or retire: the decision is immutable once written, because a
consumer settles on it and a rewritten decision would break the exact recovery
the row exists for. A different decision needs a new label. Three launch fields
are written later, once each, by a guarded update that refuses a second write by
its null guard: :func:`bind_launch_job`, :func:`mark_launch_started` and
:func:`abandon_unstarted`. The last two share one guard, so a recorded start and
an abandonment exclude each other on the row (the start fence). The CHECK
constraints keep the two decision shapes apart and the fence fields exclusive.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE
from ananta.llm.agent_messaging.state_results import require_completed, require_records, require_updated
from ananta.types.column_types import ColumnType
from ananta.types.schema_types import ColumnDefinition, IndexDefinition, SchemaDefinition, TableSchema

from .asker_change_signal import asker_change_signal
from .schema import MANAGED_SESSION_ID_PREFIX, TABLE_MANAGED_SESSION

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ananta.interfaces.state_management_interface import StateManagementInterface

SUPPLY_CONTRACT: Final = "solet.session_supply.v1"
TABLE_SESSION_SUPPLY_CLAIM: Final = "session_supply_claim"
SESSION_SUPPLY_CLAIM_ID_PREFIX: Final = "ssc"
DECISION_STARTED: Final = "started"
DECISION_REFUSED: Final = "refused"

_NS: Final = AGENT_ROLE_BINDING_NAMESPACE
_NULL: Final = {"op": "is_null"}
_LAUNCH_FIELDS: Final = (
    "launch_operation_id",
    "launch_job_id",
    "launch_owner_pid",
    "launch_owner_started",
    "launch_started_at",
    "launch_abandoned_at",
)
_STARTED_SHAPE: Final = "decision = 'started' AND agent_instance_id IS NOT NULL AND launch_operation_id IS NOT NULL AND launch_owner_pid IS NOT NULL AND launch_owner_started IS NOT NULL AND btrim(launch_owner_started) <> '' AND refusal_payload IS NULL AND refusal_digest IS NULL"
_REFUSED_SHAPE: Final = "decision = 'refused' AND refusal_payload IS NOT NULL AND refusal_digest IS NOT NULL AND agent_instance_id IS NULL AND " + " AND ".join(f"{name} IS NULL" for name in _LAUNCH_FIELDS)
_START_FENCE: Final = "launch_started_at IS NULL OR launch_abandoned_at IS NULL"


class ClaimIntegrityError(RuntimeError):
    """More than one claim matched one (asker, label): the unique key failed."""


@dataclass(frozen=True, slots=True)
class SupplyIdentity:
    """What every claim records about the request that decided it."""

    asker: str
    label: str
    invocation_digest: str
    request_digest: str
    caller_instance_id: str
    directed_by: str


@dataclass(frozen=True, slots=True)
class LaunchOwner:
    """The process that owns a started claim's launch: its operation, pid and start token."""

    operation_id: str
    pid: int
    started: str


def canonical_json(value: object) -> str:
    """The contract's canonical JSON text: sorted keys, no spaces, UTF-8 characters kept, no NaN."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_digest(text: str) -> str:
    """``sha256:`` plus the hex SHA-256 of ``text`` encoded as UTF-8."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def read_claim(state: StateManagementInterface, asker: str, label: str) -> dict[str, Any] | None:
    """The claim for exactly this asker and label, or None when none is stored."""
    rows = require_records(state.read_state(_NS, {"table": TABLE_SESSION_SUPPLY_CLAIM, "filters": {"asker": asker, "label": label}, "limit": 2}))
    if len(rows) > 1:
        raise ClaimIntegrityError(f"{len(rows)} session supply claims match asker {asker!r} and label {label!r}")
    return dict(rows[0]) if rows else None


def _claim_record(identity: SupplyIdentity, decision: str, fields: Mapping[str, object]) -> dict[str, object]:
    return {
        "id": f"{SESSION_SUPPLY_CLAIM_ID_PREFIX}_{uuid.uuid4().hex}",
        "namespace": _NS,
        "asker": identity.asker,
        "label": identity.label,
        "invocation_digest": identity.invocation_digest,
        "request_digest": identity.request_digest,
        "decision": decision,
        "contract": SUPPLY_CONTRACT,
        "caller_instance_id": identity.caller_instance_id,
        "directed_by": identity.directed_by,
        **fields,
    }


def insert_refused_claim(state: StateManagementInterface, identity: SupplyIdentity, refusal: Mapping[str, object]) -> bool:
    """Store the refusal for this key unless a claim already holds it; True when this call inserted it.

    ``refusal`` is the typed refusal's ``{code, message, data}``. A False return means another
    decision won the key: the caller reads the stored claim and answers from it.
    """
    payload = canonical_json(dict(refusal))
    record = _claim_record(identity, DECISION_REFUSED, {"refusal_payload": payload, "refusal_digest": sha256_digest(payload)})
    data = require_completed(
        state.upsert_state(
            _NS,
            {"table": TABLE_SESSION_SUPPLY_CLAIM, "record": record, "conflict_columns": ["asker", "label"], "on_conflict": "do_nothing"},
        ),
        "insert session_supply_claim",
    )
    result = data.get("result")
    inserted = result.get("inserted") if isinstance(result, dict) else None
    if not isinstance(inserted, bool):
        raise RuntimeError(f"session supply claim insert returned no inserted boolean: {data!r}")
    return inserted


def insert_started_claim_and_session(
    state: StateManagementInterface,
    identity: SupplyIdentity,
    owner: LaunchOwner,
    session_record: Mapping[str, object],
) -> dict[str, object]:
    """Commit the started claim and its ``spawning`` managed_session row in one transaction.

    Either both rows exist afterwards or neither does, so no host effect can follow a
    decision that was not stored. A unique conflict on the key raises and rolls both back;
    the caller re-reads the claim and answers from the stored winner. Returns the claim.
    """
    claim = _claim_record(
        identity,
        DECISION_STARTED,
        {
            "agent_instance_id": session_record["agent_instance_id"],
            "launch_operation_id": owner.operation_id,
            "launch_owner_pid": owner.pid,
            "launch_owner_started": owner.started,
        },
    )
    session = {"id": f"{MANAGED_SESSION_ID_PREFIX}_{uuid.uuid4().hex}", "namespace": _NS, **session_record}
    with state.transactional() as txn:
        txn.write_state(_NS, {"table": TABLE_SESSION_SUPPLY_CLAIM, "record": claim})
        txn.write_state(_NS, {"table": TABLE_MANAGED_SESSION, "record": session})
    asker_change_signal.mark_changed(session.get("asker"))
    return claim


def _set_once(state: StateManagementInterface, claim_id: str, guards: Mapping[str, object], updates: Mapping[str, object]) -> bool:
    filters = {"id": claim_id, "decision": DECISION_STARTED, **guards}
    query: dict[str, object] = {"table": TABLE_SESSION_SUPPLY_CLAIM, "filters": filters}
    return require_updated(state.update_state(_NS, query, dict(updates))) == 1


def bind_launch_job(state: StateManagementInterface, claim_id: str, job_id: str) -> bool:
    """Record the launch job of a started claim once; False when a job is already bound."""
    return _set_once(state, claim_id, {"launch_job_id": _NULL}, {"launch_job_id": job_id})


def mark_launch_started(state: StateManagementInterface, claim_id: str) -> bool:
    """Record that host launch begins now; False when the claim was already started or abandoned.

    Committed immediately before the host driver is called. A False return means the
    launch must not call the driver: an abandonment won the fence.
    """
    return _set_once(state, claim_id, {"launch_started_at": _NULL, "launch_abandoned_at": _NULL}, {"launch_started_at": _now()})


def abandon_unstarted(state: StateManagementInterface, claim_id: str) -> bool:
    """Fence a claim whose launch never recorded a start; False when it was already started or abandoned.

    The guard is the atomic re-read of ``launch_started_at``: after a True return no host can be
    created for this claim, so its spawning row may be ended.
    """
    return _set_once(state, claim_id, {"launch_started_at": _NULL, "launch_abandoned_at": _NULL}, {"launch_abandoned_at": _now()})


def committed_block(claim: Mapping[str, Any]) -> dict[str, object]:
    """The stored decision as every claim-backed reply carries it."""
    return {
        "asker": claim["asker"],
        "label": claim["label"],
        "invocation_digest": claim["invocation_digest"],
        "request_digest": claim["request_digest"],
        "decision": claim["decision"],
        "session_ref": claim.get("agent_instance_id"),
        "start_receipt": claim["id"],
    }


def refused_fact(claim: Mapping[str, Any]) -> dict[str, object]:
    """The immutable refusal fact of a refused claim; its digest is over ``payload_canonical``."""
    return {
        "kind": DECISION_REFUSED,
        "fact_id": claim["id"],
        "fact_version": 1,
        "payload_canonical": claim["refusal_payload"],
        "digest": claim["refusal_digest"],
        "session_ref": None,
    }


def _text(description: str, *, not_null: bool = False, unique: bool = False) -> ColumnDefinition:
    return ColumnDefinition(type=ColumnType.TEXT, not_null=not_null, unique=unique, description=description)


def get_session_supply_schema_definition() -> SchemaDefinition:
    """The claim table, installed by the normal schema lifecycle."""
    return SchemaDefinition(
        namespace=_NS,
        version="1.0.0",
        description="Exact managed-session supply (solet.session_supply.v1): one immutable start-or-refusal decision per asker and label.",
        tables={
            TABLE_SESSION_SUPPLY_CLAIM: TableSchema(
                table_name=TABLE_SESSION_SUPPLY_CLAIM,
                id_prefix=SESSION_SUPPLY_CLAIM_ID_PREFIX,
                description="One decision per (asker, label), written before any host effect; launch fields are each set once.",
                columns={
                    "asker": _text("Who asked, stripped; half of the key.", not_null=True),
                    "label": _text("The caller's action label, verbatim; half of the key.", not_null=True),
                    "invocation_digest": _text("The caller's invocation token, compared byte for byte.", not_null=True),
                    "request_digest": _text("sha256 over the canonical normalized request.", not_null=True),
                    "decision": _text("started or refused.", not_null=True),
                    "contract": _text("The supply contract that wrote the row.", not_null=True),
                    "caller_instance_id": _text("Server-derived caller identity; empty when the call carried none.", not_null=True),
                    "directed_by": _text("Server-built call principal.", not_null=True),
                    "agent_instance_id": _text("The admitted session; null for a refusal.", unique=True),
                    "refusal_payload": _text("Canonical JSON of the typed refusal {code, message, data}."),
                    "refusal_digest": _text("sha256 over refusal_payload."),
                    "launch_operation_id": _text("The supplier launch operation that owns the start."),
                    "launch_job_id": _text("The launch job, bound once after creation."),
                    "launch_owner_pid": ColumnDefinition(type=ColumnType.INTEGER, description="Process id of the launch owner."),
                    "launch_owner_started": _text("Start token of the launch owner process; nonblank on a started claim."),
                    "launch_started_at": ColumnDefinition(type=ColumnType.DATETIME, description="Set once, immediately before the host driver is called."),
                    "launch_abandoned_at": ColumnDefinition(type=ColumnType.DATETIME, description="Set once when a launch that never started is fenced off."),
                },
                indexes=[IndexDefinition(name="session_supply_claim_key", columns=["asker", "label"], unique=True)],
                check_constraints=[f"({_STARTED_SHAPE}) OR ({_REFUSED_SHAPE})", _START_FENCE],
            ),
        },
    )


__all__ = [
    "DECISION_REFUSED",
    "DECISION_STARTED",
    "SESSION_SUPPLY_CLAIM_ID_PREFIX",
    "SUPPLY_CONTRACT",
    "TABLE_SESSION_SUPPLY_CLAIM",
    "ClaimIntegrityError",
    "LaunchOwner",
    "SupplyIdentity",
    "abandon_unstarted",
    "bind_launch_job",
    "canonical_json",
    "committed_block",
    "get_session_supply_schema_definition",
    "insert_refused_claim",
    "insert_started_claim_and_session",
    "mark_launch_started",
    "read_claim",
    "refused_fact",
    "sha256_digest",
]
