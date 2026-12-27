"""``ensure_session``: admit one exact managed-session start per asker and label.

The exact-start half of contract ``solet.session_supply.v1``. One durable claim per
(asker, label) decides start or refusal before any host effect. Every later call,
whether concurrent, after a lost reply, after a solet restart or after the session
ended, answers that same decision and allocates nothing. A changed
``invocation_digest`` or ``request_digest`` answers ``conflicting``. A busy launch
slot, an exhausted limit recheck or an unreadable own start token answers
``pending`` and writes nothing. ``spawn_session`` is untouched.

Order of one new decision: read the claim; mint a supplier operation id (it enters
the activity record); reserve the solet launch slot; under the slot and the start
claim, re-read and run admission; write the refused claim, or the started claim and
its spawning row in one transaction; release the slot, or bind a launch job and hand
the launch to the executor. The launch records its start on the claim immediately
before the host driver is called. Every exit that recorded no start fences the claim
and ends the row FAILED (:func:`_end_unstarted`), so an acknowledged launch that
never ran always settles. A launch that raised after its start was recorded is
uncertain: it keeps the host reference the same host recorded for the instance
(:func:`reconcile_lost_host_ref`), and the key never launches again.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, cast

from .choreography_verbs import validate_flow_session_context
from .schema import LIFECYCLE_SPAWNING
from .session_end import end_session_record
from .session_end_reason import FAILED
from .session_launch_adapters import _completion_context  # pyright: ignore[reportPrivateUsage]  # noqa: PLC2701 -- the launch family's one durable job context
from .session_launch_jobs import ReservedLaunch, SessionLaunchJobs, begin_supply_operation
from .session_launch_store import (
    LaunchBusyError,
    _own_start_token,  # pyright: ignore[reportPrivateUsage]  # noqa: PLC2701 -- the token the reservation row records
)
from .session_lifecycle_store import managed_session_record, read_managed_session
from .session_lifecycle_verbs import (
    SpawnSessionRequest,
    StartAdmission,
    StartRefusal,
    VerbError,
    admit_start,
    launch_admitted,
    managed_session_spec,
    reconcile_lost_host_ref,
)
from .session_supply_store import (
    DECISION_REFUSED,
    SUPPLY_CONTRACT,
    ClaimIntegrityError,
    LaunchOwner,
    SupplyIdentity,
    abandon_unstarted,
    bind_launch_job,
    canonical_json,
    committed_block,
    insert_refused_claim,
    insert_started_claim_and_session,
    mark_launch_started,
    read_claim,
    refused_fact,
    sha256_digest,
)
from .tmux_launch_fault import fault_site, fault_text

if TYPE_CHECKING:
    from ananta.core.state.async_job_manager import AsyncJobManager
    from ananta.interfaces.state_management_interface import StateManagementInterface
    from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)

REQUEST_SPEC: Final = "solet.session_supply.request.v1"
_TEXT_FIELDS: Final = ("agent_runtime", "model", "effort", "workspace", "kind", "host", "visibility", "local_name", "permission_mode", "transport")
_INVOCATION_DIGEST: Final = re.compile(r"[\x21-\x7e]{1,128}")
_UNPERSISTED: Final = frozenset({"provider_env", "first_message"})


class SupplyFailure(Exception):  # noqa: N818 -- the reply kind is a failure envelope, not an error class
    """A failure envelope: its code, message and the reply data it carries."""

    def __init__(self, code: str, message: str, data: dict[str, object]) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data


def fault_message(exc: BaseException) -> str:
    """The reply text for an unexpected fault: its class and number, never its own text.

    An exception's text can hold a local path or a turn's text, so neither a reply nor a log
    line repeats it.
    """
    return f"{fault_text(exc)}; the fault's text is not recorded."


def _optional_text(value: object) -> bool:
    return value is None or isinstance(value, str)


def _optional_flag(value: object) -> bool:
    return value is None or isinstance(value, bool)


def _key_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _invocation(value: object) -> bool:
    return isinstance(value, str) and _INVOCATION_DIGEST.fullmatch(value) is not None


def _tools(value: object) -> bool:
    return value is None or (isinstance(value, list) and all(isinstance(item, str) for item in cast(list[object], value)))


def _seconds(value: object) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and value >= 0)


def _overlay(value: object) -> bool:
    return value is None or (isinstance(value, dict) and all(isinstance(key, str) and isinstance(item, str) for key, item in cast(dict[object, object], value).items()))


_SHAPES: Final[tuple[tuple[str, Callable[[object], bool], str], ...]] = (
    *((name, _optional_text, "text") for name in (*_TEXT_FIELDS, "first_message")),
    ("allow_askuserquestion", _optional_flag, "a boolean"),
    ("degraded_hooks_acknowledged", _optional_flag, "a boolean"),
    ("asker", _key_text, "nonblank text"),
    ("label", _key_text, "nonblank text"),
    ("invocation_digest", _invocation, "1 to 128 printable ASCII characters with no spaces"),
    ("allowed_tools", _tools, "a list of text"),
    ("report_by_seconds", _seconds, "a nonnegative integer"),
    ("provider_env", _overlay, "an object of text values"),
)


@dataclass(frozen=True, slots=True)
class SupplyRequest:
    """A well-shaped request: its spawn fields as given and its exact identity."""

    spawn_fields: dict[str, Any]
    asker: str
    label: str
    invocation_digest: str
    request_digest: str

    def requested(self) -> dict[str, object]:
        return {"asker": self.asker, "label": self.label, "invocation_digest": self.invocation_digest, "request_digest": self.request_digest}


@dataclass(frozen=True, slots=True)
class SupplyPort:
    """What one ensure call needs from its plugin."""

    state: StateManagementInterface
    manager: AsyncJobManager
    jobs: SessionLaunchJobs
    supplier: dict[str, str | None]
    spawn_request: Callable[[dict[str, Any]], SpawnSessionRequest]


@dataclass(frozen=True, slots=True)
class _Started:
    claim: Mapping[str, Any]
    admission: StartAdmission
    row: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class _Replies:
    supplier: dict[str, str | None]
    observed_at: str

    def base(self, kind: str, requested: dict[str, object]) -> dict[str, object]:
        return {"contract": SUPPLY_CONTRACT, "kind": kind, "supplier": dict(self.supplier), "observed_at": self.observed_at, "requested": requested}

    def pending(self, req: SupplyRequest, reason: str, detail: Mapping[str, object]) -> dict[str, object]:
        return {**self.base("pending", req.requested()), "reason": reason, "detail": dict(detail)}

    def from_claim(self, claim: Mapping[str, Any], req: SupplyRequest, *, already_started: bool) -> dict[str, object]:
        """Answer from a stored claim: a conflict when either digest differs, else its decision.

        A refusal stored before this change is replayed as it was stored.
        """
        committed = committed_block(claim)
        for field in ("invocation_digest", "request_digest"):
            observed = getattr(req, field)
            if claim[field] != observed:
                return {**self.base("conflicting", req.requested()), "committed": committed, "field": field, "committed_value": claim[field], "observed_value": observed}
        if claim["decision"] == DECISION_REFUSED:
            never_started = {"claim_id": claim["id"], "session_allocated": False}
            return {**self.base("refused", req.requested()), "committed": committed, "fact": refused_fact(claim), "never_started": never_started}
        return {**self.base("acknowledged", req.requested()), "committed": committed, "already_started": already_started}


def request_digest(fields: Mapping[str, Any]) -> str:
    """``sha256:`` over the canonical normalized request (``solet.session_supply.request.v1``).

    Text fields as given, absent equal to empty; asker stripped, label verbatim; the first
    message by its sha256; allowed_tools null when omitted, else sorted and unique; flags
    absent as false; report_by_seconds absent as 0; provider_env by its sorted key names
    only. Server context and provider_env values never enter it.
    """

    def text(name: str) -> str:
        value = fields.get(name)
        return value if isinstance(value, str) else ""

    tools = fields.get("allowed_tools")
    normalized = {
        "spec": REQUEST_SPEC,
        **{name: text(name) for name in _TEXT_FIELDS},
        "asker": text("asker").strip(),
        "label": text("label"),
        "first_message_sha256": hashlib.sha256(text("first_message").encode("utf-8")).hexdigest(),
        "allowed_tools": None if tools is None else sorted(set(cast(list[str], tools))),
        "allow_askuserquestion": fields.get("allow_askuserquestion") is True,
        "degraded_hooks_acknowledged": fields.get("degraded_hooks_acknowledged") is True,
        "report_by_seconds": fields.get("report_by_seconds") or 0,
        "provider_env_keys": sorted(cast(dict[str, str], fields.get("provider_env") or {})),
    }
    return sha256_digest(canonical_json(normalized))


def parse_supply_request(raw: Mapping[str, Any]) -> SupplyRequest:
    """The request's exact identity; ValueError names every malformed field."""
    problems = [f"{name} must be {shape}" for name, valid, shape in _SHAPES if not valid(raw.get(name))]
    if problems:
        raise ValueError("; ".join(problems))
    fields = {name: value for name, value in raw.items() if name != "invocation_digest"}
    return SupplyRequest(fields, str(raw["asker"]).strip(), str(raw["label"]), str(raw["invocation_digest"]), request_digest(fields))


def _echo(raw: Mapping[str, Any]) -> dict[str, object]:
    def given(name: str) -> object:
        value = raw.get(name)
        return value if isinstance(value, str) else None

    return {"asker": given("asker"), "label": given("label"), "invocation_digest": given("invocation_digest"), "request_digest": None}


def ensure_session(port: SupplyPort, raw: Mapping[str, Any], call_state: Mapping[str, Any]) -> dict[str, object]:
    """Answer the stored decision for (asker, label), deciding it first when none is stored.

    Raises :class:`SupplyFailure` for a malformed request (``session_supply_request_invalid``,
    nothing written) and for a decision or launch hand-off that failed.
    """
    replies = _Replies(port.supplier, datetime.now(UTC).isoformat())
    try:
        req = parse_supply_request(raw)
    except ValueError as exc:
        raise SupplyFailure("session_supply_request_invalid", str(exc), replies.base("failure", _echo(raw))) from exc
    try:
        spawn_req = port.spawn_request(req.spawn_fields)
        claim = read_claim(port.state, req.asker, req.label)
        if claim is not None:
            return replies.from_claim(claim, req, already_started=True)
        identity = SupplyIdentity(req.asker, req.label, req.invocation_digest, req.request_digest, spawn_req.spawned_by_instance_id, spawn_req.directed_by)
        context = _job_context(call_state)
        operation_id = begin_supply_operation()
        return port.jobs.submit_decided(
            manager=port.manager,
            state=cast("StateServiceProtocol", port.state),
            operation_id=operation_id,
            action_name="ensure_session",
            context=context,
            decide=lambda: _decide(port, req, spawn_req, identity, operation_id, replies),
        )
    except LaunchBusyError as exc:
        owner = {name: exc.owner.get(name) for name in ("operation_id", "job_id", "owner_pid")}
        return replies.pending(req, "launch_busy", {"owner": owner})
    except Exception as exc:
        logger.error("ensure_session %r/%r failed: %s at %s", req.asker, req.label, fault_text(exc), fault_site(exc))
        if isinstance(exc, VerbError):
            raise SupplyFailure(exc.code, exc.message, replies.base("failure", req.requested())) from exc
        raise SupplyFailure("session_supply_failed", fault_message(exc), replies.base("failure", req.requested())) from exc


def _job_context(call_state: Mapping[str, Any]) -> dict[str, object]:
    context = dict(call_state)
    session_id, flow_id = validate_flow_session_context(context)
    return _completion_context(context, session_id, flow_id)


def _decide(
    port: SupplyPort,
    req: SupplyRequest,
    spawn_req: SpawnSessionRequest,
    identity: SupplyIdentity,
    operation_id: str,
    replies: _Replies,
) -> tuple[dict[str, object], ReservedLaunch | None]:
    """Decide under the reservation: the stored winner, a refusal, a pending answer or a start."""
    try:
        decided = admit_start(
            port.state,
            spawn_req,
            under_claim=lambda: read_claim(port.state, req.asker, req.label),
            commit=lambda admission: _commit(port.state, spawn_req, identity, operation_id, admission),
        )
    except StartRefusal as exc:
        if exc.code == "retry_exhausted":
            return replies.pending(req, exc.code, exc.data), None
        return _refuse(port.state, req, identity, replies, {"code": exc.code, "message": exc.message, "data": exc.data}), None
    except VerbError as exc:
        return _refuse(port.state, req, identity, replies, {"code": exc.code, "message": exc.message, "data": {}}), None
    if isinstance(decided, _Started):
        return replies.from_claim(decided.claim, req, already_started=False), _reserved_launch(port.state, req, spawn_req, decided)
    if decided is None:
        return replies.pending(req, "launch_owner_unproven", {"owner_pid": os.getpid(), "pass_condition": "this process's start token is readable"}), None
    return replies.from_claim(decided, req, already_started=True), None


def _commit(
    state: StateManagementInterface,
    spawn_req: SpawnSessionRequest,
    identity: SupplyIdentity,
    operation_id: str,
    admission: StartAdmission,
) -> _Started | dict[str, Any] | None:
    """Write the started claim and its row; None when this process cannot prove its own identity.

    A failed transaction re-reads the key: a stored claim of another decision is the winner
    the caller answers from, and a claim naming this operation means the commit landed.
    """
    pid = os.getpid()
    token = _own_start_token(pid)
    if not token:
        return None
    row = managed_session_record(managed_session_spec(spawn_req, admission))
    try:
        claim = insert_started_claim_and_session(state, identity, LaunchOwner(operation_id, pid, token), row)
    except Exception:
        stored = read_claim(state, identity.asker, identity.label)
        if stored is None:
            raise
        if stored.get("launch_operation_id") != operation_id:
            return stored
        claim = stored
    return _Started(claim, admission, row)


def _refuse(
    state: StateManagementInterface,
    req: SupplyRequest,
    identity: SupplyIdentity,
    replies: _Replies,
    refusal: Mapping[str, object],
) -> dict[str, object]:
    """Store the refusal unless another decision holds the key, then answer the stored claim."""
    insert_refused_claim(state, identity, refusal)
    stored = read_claim(state, req.asker, req.label)
    if stored is None:
        raise ClaimIntegrityError(f"no session supply claim reads back for {req.asker!r}/{req.label!r} after its insert")
    return replies.from_claim(stored, req, already_started=True)


def _job_parameters(fields: Mapping[str, Any], invocation_digest: str) -> dict[str, object]:
    """The persisted launch parameters: no provider_env, and the first message only by its sha256."""
    first = fields.get("first_message")
    kept = {name: value for name, value in fields.items() if name not in _UNPERSISTED}
    first_sha256 = hashlib.sha256((first if isinstance(first, str) else "").encode("utf-8")).hexdigest()
    return {**kept, "invocation_digest": invocation_digest, "first_message_sha256": first_sha256}


def _reserved_launch(state: StateManagementInterface, req: SupplyRequest, spawn_req: SpawnSessionRequest, started: _Started) -> ReservedLaunch:
    claim_id = str(started.claim["id"])
    instance = started.admission.agent_instance_id

    def not_run() -> None:
        _end_unstarted(state, req, claim_id, instance, spawn_req.directed_by)

    def bind(job_id: str) -> None:
        if not bind_launch_job(state, claim_id, job_id):
            raise RuntimeError(f"session supply claim {claim_id} already has a launch job")

    def operation() -> dict[str, object]:
        return _launch(state, spawn_req, started, not_run)

    return ReservedLaunch(parameters=_job_parameters(req.spawn_fields, req.invocation_digest), operation=operation, bind=bind, not_run=not_run)


def _clean_up(not_run: Callable[[], None], claim_id: str) -> None:
    try:
        not_run()
    except Exception as exc:
        # The claim stays unfenced; the bound job's terminal outcome or self-idle proof settles it later.
        logger.error("Session supply claim %s: not-run cleanup failed: %s at %s", claim_id, fault_text(exc), fault_site(exc))


def _launch(state: StateManagementInterface, spawn_req: SpawnSessionRequest, started: _Started, not_run: Callable[[], None]) -> dict[str, object]:
    """The launch job's operation: record the start, then launch the host; never the host first."""
    claim_id = str(started.claim["id"])
    try:
        marked = mark_launch_started(state, claim_id)
    except Exception:
        _clean_up(not_run, claim_id)
        raise
    if not marked:
        _clean_up(not_run, claim_id)
        return {"action_status": "failed", "success": False, "data": {}, "actions": [], "error": {"code": "launch_abandoned", "message": "The claim was fenced before its launch recorded a start; no host was created."}, "timestamp": datetime.now(UTC).isoformat()}
    try:
        return {"action_status": "completed", "data": launch_admitted(state, spawn_req, started.admission, started.row), "actions": [], "error": None, "timestamp": datetime.now(UTC).isoformat()}
    except VerbError as exc:
        return {"action_status": "failed", "success": False, "data": {}, "actions": [], "error": {"code": exc.code, "message": exc.message}, "timestamp": datetime.now(UTC).isoformat()}
    except Exception:
        _keep_uncertain_host(state, started)
        raise


def _keep_uncertain_host(state: StateManagementInterface, started: _Started) -> None:
    """An uncertain launch: keep the host the same host recorded; the claim never launches again.

    The original fault stays the job's outcome. A reconcile that itself fails is logged and
    leaves the row as it was, still unsettled, for terminate_session or retire_session.
    """
    try:
        host_ref = reconcile_lost_host_ref(state, started.admission)
    except Exception as exc:
        logger.error("Session supply claim %s: host reference reconcile failed: %s at %s", started.claim["id"], fault_text(exc), fault_site(exc))
        return
    if host_ref:
        logger.warning("Session supply claim %s: launch raised; kept host reference %s from the same host", started.claim["id"], host_ref)


def _end_unstarted(state: StateManagementInterface, req: SupplyRequest, claim_id: str, instance: str, directed_by: str) -> None:
    """Not-run cleanup: fence the claim, then end its row FAILED if host launch never began.

    The fence is read before the row. A claim whose start was recorded is left alone: its
    launch may have created a host. A claim abandoned earlier is ended now.
    """
    if not abandon_unstarted(state, claim_id):
        claim = read_claim(state, req.asker, req.label)
        if claim is None:
            raise ClaimIntegrityError(f"session supply claim {claim_id} no longer reads back")
        if claim.get("launch_abandoned_at") is None:
            return
    row = read_managed_session(state, instance)
    if row.get("lifecycle_state") == LIFECYCLE_SPAWNING and not row.get("host_ref"):
        end_session_record(state, row, why="host launch never began", observation=None, directed_by=directed_by, reason_kind=FAILED)


__all__ = [
    "REQUEST_SPEC",
    "SupplyFailure",
    "SupplyPort",
    "SupplyRequest",
    "ensure_session",
    "fault_message",
    "parse_supply_request",
    "request_digest",
]
