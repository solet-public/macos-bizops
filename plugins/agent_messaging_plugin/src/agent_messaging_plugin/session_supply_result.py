"""``submit_session_output``, ``read_session_supply`` and ``read_accepted_user_turn``.

The first two are the terminal half of ``solet.session_supply.v1``; the third reads the
evidence of the user-role turn the session's host accepted.

A worker writes its own output once, before it ends, through
:func:`submit_session_output`; the caller is its server-derived identity, never a
parameter. A consumer reads the exact snapshot of (asker, label, invocation_digest,
agent_instance_id) through :func:`read_session_supply`, which allocates no session.

Settlement waits for the ledger. A session reads ``not_terminal`` until the ledger
durably marks that exact session terminated or retired, also after its output row is
written and after host-only exit hints (a host observed gone, an end notice the exact
check did not confirm). Once it has ended, the read pins one immutable fact: the
committed output if one exists, otherwise one ``no_output`` carrying the end evidence.
Every reply is built from the one stored fact row, never from a caller's own candidate,
so a reader whose insert lost a race, and every later exact read, return the same bytes.

A submit that passed its live pre-check can still commit after the ledger end if no
reader has pinned a fact yet; the read then returns that committed output, as the
contract allows. The unique fact row and the stored-winner reply are the settlement
guarantee; a submit receipt is not a terminal fact.

:func:`read_accepted_user_turn` takes the same four key fields as ``read_session_supply``
and nothing else. It reads the host's own durable record of the instance's first accepted
user-role turn and answers its id, sequence, byte count and sha256, and
accepted_start_turns when known, never its text. It writes nothing, so every read after a
lost reply, a restart or the session's exit returns the same id, sequence, byte count and
sha256 from that one host record; accepted_start_turns can change.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, cast

from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE
from ananta.llm.agent_messaging.state_results import require_records

from .asker_change_signal import asker_change_signal
from .schema import LIFECYCLE_RETIRED, LIFECYCLE_TERMINATED, TABLE_SESSION_TRANSITION
from .session_end import end_orphan_launch
from .session_end_reason import end_reason_of
from .session_hosts import (
    AcceptedTurnRecordingHost,
    AcceptedTurnUnavailableError,
    AgentRuntimeNotSupportedError,
    HostMechanismMissingError,
    HostNotDeclaredError,
    resolve_host_driver,
    row_agent_runtime,
)
from .session_lifecycle_store import SessionNotFoundError, read_managed_session
from .session_output_store import (
    KIND_NO_OUTPUT,
    KIND_OUTPUT,
    FactCandidate,
    FactIntegrityError,
    fact_block,
    insert_output_fact,
    read_output_fact,
)
from .session_supply_start import SupplyFailure, fault_message
from .session_supply_store import (
    DECISION_REFUSED,
    SUPPLY_CONTRACT,
    ClaimIntegrityError,
    canonical_json,
    committed_block,
    read_claim,
    refused_fact,
    sha256_digest,
)
from .tmux_launch_fault import fault_site, fault_text

if TYPE_CHECKING:
    from ananta.core.state.async_job_manager import AsyncJobManager
    from ananta.interfaces.state_management_interface import StateManagementInterface

logger = logging.getLogger(__name__)

_TURN_ID: Final = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

MAX_OUTPUT_BYTES: Final = 262144
_ENDED: Final = frozenset({LIFECYCLE_TERMINATED, LIFECYCLE_RETIRED})
_KEY_FIELDS: Final = ("asker", "label", "invocation_digest", "agent_instance_id")
# One session ends a handful of times at most (revive cycles); the cap only bounds the read.
_AUDIT_READ_LIMIT: Final = 20


@dataclass(frozen=True, slots=True)
class CallIdentity:
    """The server-derived identity of one call: its instance id ("" when none) and principal."""

    caller_instance_id: str
    directed_by: str


@dataclass(frozen=True, slots=True)
class ReadPort:
    """What one read needs from its plugin."""

    state: StateManagementInterface
    manager: AsyncJobManager
    supplier: dict[str, str | None]


@dataclass(frozen=True, slots=True)
class _Reply:
    supplier: dict[str, str | None]
    observed_at: str

    def base(self, kind: str) -> dict[str, object]:
        return {"contract": SUPPLY_CONTRACT, "kind": kind, "supplier": dict(self.supplier), "observed_at": self.observed_at}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _instant(value: object) -> datetime | None:
    """A stored timestamp as an aware UTC instant: a datetime as read from the database, or ISO text."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        moment = datetime.fromisoformat(value)
    else:
        return None
    return (moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)).astimezone(UTC)


def _iso(value: object) -> str | None:
    """A stored timestamp as reply text: ISO text kept as stored, a datetime as UTC ISO text."""
    if isinstance(value, str):
        return value or None
    moment = _instant(value)
    return None if moment is None else moment.isoformat()


def _stored_fact(state: StateManagementInterface, agent_instance_id: str) -> dict[str, Any]:
    stored = read_output_fact(state, agent_instance_id)
    if stored is None:
        raise FactIntegrityError(f"no session output fact reads back for {agent_instance_id!r} after its insert")
    return stored


# --- submit_session_output -------------------------------------------------


def submit_session_output(state: StateManagementInterface, supplier: dict[str, str | None], output: object, call: CallIdentity) -> dict[str, object]:
    """Store the calling session's own output once; answer from the stored fact.

    Raises :class:`SupplyFailure` with ``session_output_caller_unknown`` (no server-derived
    caller), ``session_not_found``, ``session_ended`` (the ledger already ended it; nothing
    written), ``session_output_invalid`` (not a JSON object), ``session_output_too_large``,
    ``session_output_conflict`` (another fact is stored; nothing written) or
    ``session_supply_failed``.
    """
    reply = _Reply(supplier, _now())
    caller = call.caller_instance_id

    def failure(code: str, message: str, **extra: object) -> SupplyFailure:
        return SupplyFailure(code, message, {**reply.base("failure"), "session_ref": caller or None, **extra})

    if not caller:
        raise failure("session_output_caller_unknown", "The call carried no server-derived session identity; submit through the session's own bridge identity.")
    try:
        return _submit(state, reply, output, call, failure)
    except SupplyFailure:
        raise
    except Exception as exc:
        logger.error("submit_session_output for %r failed: %s at %s", caller, fault_text(exc), fault_site(exc))
        raise failure("session_supply_failed", fault_message(exc)) from exc


def _canonical_output(output: object, failure: Callable[..., SupplyFailure]) -> str:
    if not isinstance(output, dict):
        raise failure("session_output_invalid", "output must be a JSON object.")
    try:
        text = canonical_json(output)
    except (TypeError, ValueError) as exc:
        raise failure("session_output_invalid", f"output is not canonical JSON: {fault_text(exc)}") from exc
    size = len(text.encode("utf-8"))
    if size > MAX_OUTPUT_BYTES:
        raise failure("session_output_too_large", f"output is {size} canonical bytes; the limit is {MAX_OUTPUT_BYTES}.", canonical_bytes=size, limit=MAX_OUTPUT_BYTES)
    return text


def _submit(state: StateManagementInterface, reply: _Reply, output: object, call: CallIdentity, failure: Callable[..., SupplyFailure]) -> dict[str, object]:
    caller = call.caller_instance_id
    try:
        row = read_managed_session(state, caller)
    except SessionNotFoundError as exc:
        raise failure("session_not_found", f"No managed session {caller!r}.") from exc
    lifecycle = str(row["lifecycle_state"])
    if lifecycle in _ENDED:
        raise failure("session_ended", f"Session {caller} is {lifecycle}; output is accepted only before the session ends.")
    payload = _canonical_output(output, failure)
    evidence = canonical_json({"caller_instance_id": caller, "lifecycle_state_at_submit": lifecycle})
    inserted = insert_output_fact(state, FactCandidate(caller, KIND_OUTPUT, payload, evidence, caller, call.directed_by or None))
    if inserted:
        asker_change_signal.mark_changed(row.get("asker"))
    stored = _stored_fact(state, caller)
    if stored["kind"] != KIND_OUTPUT or stored["digest"] != sha256_digest(payload):
        committed = {"kind": stored["kind"], "fact_id": stored["id"], "digest": stored["digest"]}
        raise failure("session_output_conflict", f"Session {caller} already holds a different {stored['kind']} fact; nothing was written.", committed=committed)
    return {
        **reply.base("output_recorded"),
        "session_ref": caller,
        "fact_id": stored["id"],
        "fact_version": int(stored["fact_version"]),
        "digest": stored["digest"],
        "replayed": not inserted,
    }


# --- read_session_supply ---------------------------------------------------


def _requested(raw: Mapping[str, Any]) -> dict[str, object]:
    def given(name: str) -> str | None:
        value = raw.get(name)
        return value if isinstance(value, str) else None

    asker = given("asker")
    return {"asker": None if asker is None else asker.strip(), "label": given("label"), "invocation_digest": given("invocation_digest"), "session_ref": given("agent_instance_id")}


def read_session_supply(port: ReadPort, raw: Mapping[str, Any], call: CallIdentity) -> dict[str, object]:
    """The exact snapshot of (asker, label, invocation_digest, agent_instance_id).

    Kinds, in order: not_claimed; conflicting (invocation_digest, session_ref or
    session_row_missing); refused; not_terminal; terminal. Raises :class:`SupplyFailure`
    with ``session_supply_request_invalid`` (a blank or missing key field, nothing read)
    or ``session_supply_failed``.
    """
    reply = _Reply(port.supplier, _now())
    requested = _requested(raw)
    blank = [name for name in _KEY_FIELDS if not (isinstance(raw.get(name), str) and str(raw.get(name)).strip())]
    if blank:
        raise SupplyFailure("session_supply_request_invalid", f"{', '.join(blank)} must be nonblank text", {**reply.base("failure"), "requested": requested})
    try:
        return _read(port, reply, requested, call)
    except Exception as exc:
        logger.error("read_session_supply %r/%r failed: %s at %s", requested["asker"], requested["label"], fault_text(exc), fault_site(exc))
        raise SupplyFailure("session_supply_failed", fault_message(exc), {**reply.base("failure"), "requested": requested}) from exc


def _read(port: ReadPort, reply: _Reply, requested: dict[str, object], call: CallIdentity) -> dict[str, object]:
    claim = read_claim(port.state, str(requested["asker"]), str(requested["label"]))
    if claim is None:
        return {**reply.base("not_claimed"), "requested": requested}
    committed = committed_block(claim)

    def answer(kind: str, **extra: object) -> dict[str, object]:
        return {**reply.base(kind), "requested": requested, "committed": committed, **extra}

    settled_by_claim = _claim_answer(claim, requested)
    if settled_by_claim is not None:
        return answer(settled_by_claim[0], **settled_by_claim[1])
    session_ref = str(claim["agent_instance_id"])
    try:
        row = read_managed_session(port.state, session_ref)
    except SessionNotFoundError:
        return answer("conflicting", field="session_row_missing", committed_value=session_ref, observed_value=None)
    if row["lifecycle_state"] not in _ENDED:
        row = end_orphan_launch(port.state, port.manager, claim, row, directed_by=call.directed_by or "read_session_supply")
    if row["lifecycle_state"] not in _ENDED:
        return answer("not_terminal", **_live_snapshot(port.state, claim, row))
    return answer("terminal", fact=fact_block(_pinned_fact(port.state, row, call)))


def _claim_answer(claim: Mapping[str, Any], requested: Mapping[str, object]) -> tuple[str, dict[str, object]] | None:
    """The answer the stored claim gives before any session is read, in order; None when it names this session."""
    if claim["invocation_digest"] != requested["invocation_digest"]:
        return "conflicting", {"field": "invocation_digest", "committed_value": claim["invocation_digest"], "observed_value": requested["invocation_digest"]}
    if claim["decision"] == DECISION_REFUSED:
        return "refused", {"fact": refused_fact(claim), "never_started": {"claim_id": claim["id"], "session_allocated": False}}
    if claim["agent_instance_id"] != requested["session_ref"]:
        return "conflicting", {"field": "session_ref", "committed_value": claim["agent_instance_id"], "observed_value": requested["session_ref"]}
    return None


def _pinned_fact(state: StateManagementInterface, row: Mapping[str, Any], call: CallIdentity) -> dict[str, Any]:
    """The ended session's one stored fact: its output, or no_output inserted now when none is stored.

    The reply is always the row read back, so a reader whose insert lost returns the winner.
    """
    session_ref = str(row["agent_instance_id"])
    stored = read_output_fact(state, session_ref)
    if stored is None:
        evidence = canonical_json(_end_evidence(state, row))
        insert_output_fact(state, FactCandidate(session_ref, KIND_NO_OUTPUT, evidence, evidence, call.caller_instance_id, call.directed_by or None))
        stored = _stored_fact(state, session_ref)
    return stored


def _live_snapshot(state: StateManagementInterface, claim: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, object]:
    """What a not_terminal reply shows. The launch start is read afresh, since the orphan rule may have re-read it."""
    fresh = read_claim(state, str(claim["asker"]), str(claim["label"]))
    if fresh is None or fresh.get("id") != claim["id"]:
        raise ClaimIntegrityError(f"session supply claim {claim['id']} no longer reads back")
    return {"lifecycle_state": row["lifecycle_state"], "host_ref": row.get("host_ref") or None, "launch_started_at": _iso(fresh.get("launch_started_at"))}


def _end_evidence(state: StateManagementInterface, row: Mapping[str, Any]) -> dict[str, object]:
    """What the ledger says about the end: its state, typed reason, time, principal and audit row."""
    return {
        "lifecycle_state": row["lifecycle_state"],
        "end_reason": end_reason_of(row),
        "last_transition_at": _iso(row.get("last_transition_at")),
        "directed_by": row.get("directed_by"),
        "transition_audit_id": _transition_audit_id(state, row),
    }


def _transition_audit_id(state: StateManagementInterface, row: Mapping[str, Any]) -> str | None:
    """The audit row of the transition that put the record in its current state, or None.

    The ledger commits the transition and writes its audit row afterwards, so a reader
    between the two finds none; that reader's evidence says null rather than guessing.
    """
    moment = _instant(row.get("last_transition_at"))
    if moment is None:
        return None
    query: dict[str, object] = {
        "table": TABLE_SESSION_TRANSITION,
        "filters": {"agent_instance_id": row["agent_instance_id"], "to_state": row["lifecycle_state"]},
        "order_by": [["occurred_at", "desc"], ["id", "desc"]],
        "limit": _AUDIT_READ_LIMIT,
    }
    rows = require_records(state.query_ordered(AGENT_ROLE_BINDING_NAMESPACE, query))
    matches = [str(audit["id"]) for audit in rows if _instant(audit.get("occurred_at")) == moment]
    if len(matches) > 1:
        raise FactIntegrityError(f"{len(matches)} transition audit rows match {row['agent_instance_id']!r} at {moment.isoformat()}")
    return matches[0] if matches else None


# --- read_accepted_user_turn ----------------------------------------------


def read_accepted_user_turn(state: StateManagementInterface, raw: Mapping[str, Any]) -> dict[str, object]:
    """The evidence of the user-role turn the host accepted for one supply key; never its text.

    Exactly one of ``{"state": "pending"}`` (no accepted turn is recorded for the key yet,
    also when no claim is stored), ``{"state": "unavailable"}`` (the session's host cannot
    expose the original turn and its identity, its turn names another instance, its
    ``turn_id`` is no short token or its record names no instance) or ``{"state":
    "accepted", "turn_id", "sequence", "byte_count", "sha256"}``, with
    ``accepted_start_turns`` when the host can count the start turn. Raises :class:`SupplyFailure` with
    ``unexpected_fields`` (a field other than the four key fields), ``session_supply_request_invalid``
    (a blank or missing key field), ``conflicting`` (the stored claim holds another
    invocation_digest or admitted another instance; a refused claim admitted none) or
    ``session_supply_failed``. Nothing is read before the fields check, and nothing is written.
    """
    unexpected = sorted(set(raw) - set(_KEY_FIELDS))
    if unexpected:
        raise SupplyFailure("unexpected_fields", f"read_accepted_user_turn takes only {', '.join(_KEY_FIELDS)}; unexpected: {', '.join(unexpected)}", {"unexpected_fields": unexpected})
    blank = [name for name in _KEY_FIELDS if not (isinstance(raw.get(name), str) and str(raw.get(name)).strip())]
    if blank:
        raise SupplyFailure("session_supply_request_invalid", f"{', '.join(blank)} must be nonblank text", {"fields": blank})
    requested = _requested(raw)
    try:
        return _accepted_turn(state, requested)
    except SupplyFailure:
        raise
    except Exception as exc:
        logger.error("read_accepted_user_turn %r/%r failed: %s at %s", requested["asker"], requested["label"], fault_text(exc), fault_site(exc))
        raise SupplyFailure("session_supply_failed", fault_message(exc), {}) from exc


def _accepted_turn(state: StateManagementInterface, requested: Mapping[str, object]) -> dict[str, object]:
    claim = read_claim(state, str(requested["asker"]), str(requested["label"]))
    if claim is None:
        return {"state": "pending"}
    for field, key in (("invocation_digest", "invocation_digest"), ("agent_instance_id", "session_ref")):
        if claim.get(field) != requested[key]:
            raise SupplyFailure("conflicting", f"the stored claim for this asker and label holds another {field}", {"field": field})
    instance = str(claim["agent_instance_id"])
    host = _turn_host(read_managed_session(state, instance))
    if host is None:
        return {"state": "unavailable"}
    try:
        turn = host.accepted_user_turn(instance)
    except AcceptedTurnUnavailableError:
        return {"state": "unavailable"}
    if turn is None:
        return {"state": "pending"}
    if turn.agent_instance_id != instance:
        logger.warning("read_accepted_user_turn unavailable: the accepted turn names another instance (agent_instance_id=%s)", instance)
        return {"state": "unavailable"}
    turn_id = cast("object", turn.turn_id)
    if not (isinstance(turn_id, str) and _TURN_ID.fullmatch(turn_id)):
        logger.warning("read_accepted_user_turn unavailable: the turn_id is not a short token (agent_instance_id=%s)", instance)
        return {"state": "unavailable"}
    reply: dict[str, object] = {"state": "accepted", "turn_id": turn.turn_id, "sequence": turn.sequence, "byte_count": len(turn.content), "sha256": hashlib.sha256(turn.content).hexdigest()}
    return _with_start_turns(reply, host, instance)


def _with_start_turns(reply: dict[str, object], host: AcceptedTurnRecordingHost, instance: str) -> dict[str, object]:
    """The reply with the host's count of start turns; with no count, or a fault, the reply as it is."""
    try:
        count = host.accepted_start_turns(instance)
    except Exception as exc:  # noqa: BLE001 -- counting never changes the answer
        logger.warning("read_accepted_user_turn: the start turn was not counted (agent_instance_id=%s, %s)", instance, type(exc).__name__)
        return reply
    return reply if count is None else {**reply, "accepted_start_turns": count}


def _turn_host(row: Mapping[str, Any]) -> AcceptedTurnRecordingHost | None:
    """The session's host when it keeps a durable accepted-turn record; None when it cannot.

    A row with no runtime raises ``agent_runtime_missing``: it is never read as one runtime's host.
    """
    agent_runtime = row_agent_runtime(row)
    try:
        driver, _resolved = resolve_host_driver(str(row.get("host") or ""), agent_runtime)
    except (AgentRuntimeNotSupportedError, HostNotDeclaredError, HostMechanismMissingError):
        return None
    return driver if isinstance(driver, AcceptedTurnRecordingHost) else None


__all__ = [
    "MAX_OUTPUT_BYTES",
    "CallIdentity",
    "ReadPort",
    "read_accepted_user_turn",
    "read_session_supply",
    "submit_session_output",
]
