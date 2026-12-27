"""The engine client's local start path: one launch identity, one claim, one exact session start.

start_lane_effect applies a grant through the lane workspace journal, reserves the claim Q of one
launch identity, starts the session through messaging's ensure_session and reads the accepted
first turn through read_accepted_user_turn. The launch identity is the grant and the seven launch
fields, so a different label, asker, first message, model, runtime or effort is a different launch
with its own claim. The claim is keyed by grant_id and the seven launch fields. A grant starts at most one session: while another claim is live, an identity whose
claim is absent or still reserved is refused with claim_conflict and makes no messaging call; a back-off
can leave two claims reserved, and a recorded open, retained or reconciled identity still goes to
messaging for its stored decision. A replay of the same identity returns the stored decision and never
launches twice. The reply carries logical identifiers only: the local workspace
path goes only into ensure_session's workspace argument, and the first message's text is never
returned. There is no wire handler here; the keyed start wire is the next release's work and calls
this process unchanged.

The per-grant lock is in-process: one lock per grant_id serializes the presentations of this
process. The map holds an entry only while a call holds or waits for that grant's lock, and a call
whose own thread holds the lock is refused with start_reentered. Two processes that share
one journal store are not serialized by it. The receipt is read again after each reserve, so of two
such processes racing for one grant, the later claim, or both when their reserves interleave, is refused
with claim_conflict and left reserved. A reserved claim blocks the grant for every other identity until
someone reports it by hand. The hand report is made in this order: first read messaging's stored decision
for that identity; if messaging started a session, report the claim open (or retained), never reconciled;
if messaging holds no session for that identity (no decision, a refusal or a conflict), call
settle_lane_grant first, which answers settling with claim_unreconciled and keeps the workspace, and only
then report the claim reconciled. Before that fence a claim reported open, retained or reconciled with no
messaging decision starts a session in the same workspace (outside custody when it was reported reconciled); after it every presentation is
refused grant_settled. No reconciler exists in this release.

No exception text reaches a reply. Every value a reply carries is either a fixed string, a value
the journal's receipt validated, or a value that matches its shape below; anything else becomes
effect_unknown, turn_unknown or start_unexpected with a fixed code. A log line names its place and
the fault's class, and the line of an unexpected failure also the file name and line that raised it;
no log line holds a fault's text or traceback.

A BaseException that is no Exception is not answered as a reply: it passes with whatever text it has,
the claim stays as it was and the grant's lock is freed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import traceback
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from . import lane_workspace
from .messaging_calls import MessagingProcesses

logger = logging.getLogger(__name__)

LAUNCH_FIELDS: Final = ("asker", "label", "invocation_digest", "first_message", "agent_runtime", "model", "effort")
_FIELDS: Final[frozenset[str]] = frozenset((*lane_workspace._GRANT_FIELDS, *LAUNCH_FIELDS))
_CONTEXT_SESSION: Final = "engine-client-lane-start"
_LIVE: Final = frozenset(("reserved", "open", "retained"))
_TOKEN: Final = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_CODE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_EMPTY: Final[dict[str, Any]] = {
    "request_id": None,
    "grant_id": None,
    "transmission_id": None,
    "claim_id": None,
    "workspace_id": None,
    "commit": None,
    "agent_instance_id": None,
    "turn": None,
    "already_started": False,
}


class _Entry:
    """One grant's lock, the number of calls that hold or wait for it, and the thread that holds it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls = 0
        self.holder: int | None = None


_grant_locks: dict[str, _Entry] = {}
_grant_locks_guard = threading.Lock()


class _StartError(Exception):
    """The end of the start path: the reply's state and its portable code."""

    def __init__(self, state: str, code: str) -> None:
        super().__init__(code)
        self.state = state
        self.code = code


def start_lane_effect(params: object, address: Mapping[str, object], messaging: MessagingProcesses, *, registered_grant: bool = False) -> dict[str, Any]:
    """Start one launch identity's session and answer the typed reply in the envelope's data.

    A refusal before any journal write has no effect. A refusal after the journal's apply reconciles the
    identity's claim only when messaging answered refused, conflicting or session_supply_request_invalid;
    a refusal before the reserve writes no claim. A claim_conflict refused after the reserve leaves that
    claim reserved, and it blocks the grant until it is reported by hand (no reconciler exists in this
    release). A journal fault after the reserve leaves the claim as it was (reserved on a first presentation). A pending or unknown start
    leaves the claim as it was (reserved on a first presentation); a first-turn read that is pending,
    unavailable, unknown or conflicting leaves it open, or as it was when it was retained or reconciled. A later
    presentation of the same fields settles what happened, unless another claim of the grant is live; then the hand order in the module docstring does. Parameters that are not a mapping are
    refused as unexpected_fields. Any fault this path did not expect answers effect_unknown with
    start_unexpected.
    """
    raw = params
    if isinstance(params, Mapping) and "parameters" in params:
        raw = params["parameters"] if len(params) == 1 else None
    if not isinstance(raw, Mapping):
        return _envelope({"state": "refused", "code": "unexpected_fields", **_EMPTY})
    run = _Run(raw, address, messaging, registered_grant=registered_grant)
    try:
        state, code = run.start()
    except _StartError as stop:
        state, code = stop.state, stop.code
    except Exception as exc:
        raised = traceback.extract_tb(exc.__traceback__)[-1]
        logger.error("engine client lane start: unexpected failure: %s at %s:%s", type(exc).__name__, Path(raised.filename).name, raised.lineno)
        state, code = "effect_unknown", "start_unexpected"
    return _envelope(run.reply(state, code))


def messaging_unavailable() -> dict[str, Any]:
    """The typed refusal of a start whose messaging plugin is not loaded: answered before any journal or messaging call."""
    return _envelope({"state": "refused", "code": "messaging_unavailable", **_EMPTY})


class _Run:
    """One call of the start path: what the journal and messaging answered, and the reply they make."""

    def __init__(self, raw: Mapping[str, Any], address: Mapping[str, object], messaging: MessagingProcesses, *, registered_grant: bool) -> None:
        self.raw = raw
        self.address = address
        self.messaging = messaging
        self.registered_grant = registered_grant
        self.ids: dict[str, Any] = {}
        self.claim_id: str | None = None
        self.workspace_id: str | None = None
        self.commit: str | None = None
        self.workspace_path = ""
        self.agent_instance_id: str | None = None
        self.turn: dict[str, Any] | None = None
        self.already_started = False

    def start(self) -> tuple[str, str | None]:
        self._check_fields()
        with _grant_lock(str(self.raw["grant_id"])):
            self._apply()
            self._claim()
            return self._launch()

    def reply(self, state: str, code: str | None) -> dict[str, Any]:
        """The reply's request_id, grant_id, transmission_id, workspace_id and commit come from the journal's receipt; claim_id is computed from the launch fields once apply_lane_grant has answered a receipt; agent_instance_id and turn come from messaging. Before the receipt each of them is None."""
        return {
            "state": state,
            "code": code,
            "request_id": self.ids.get("request_id"),
            "grant_id": self.ids.get("grant_id"),
            "transmission_id": self.ids.get("transmission_id"),
            "claim_id": self.claim_id,
            "workspace_id": self.workspace_id,
            "commit": self.commit,
            "agent_instance_id": self.agent_instance_id,
            "turn": self.turn,
            "already_started": self.already_started,
        }

    def _check_fields(self) -> None:
        """The field set, the field types, an asker and a label that are nonblank with no blank at either end, and the digest of the first message's bytes."""
        if frozenset(self.raw) != _FIELDS:
            raise _StartError("refused", "unexpected_fields")
        if not all(isinstance(self.raw[name], str) for name in _FIELDS):
            raise _StartError("refused", "invalid_field")
        if any(not self.raw[name] or self.raw[name] != self.raw[name].strip() for name in ("asker", "label")):
            raise _StartError("refused", "invalid_field")
        try:
            digest = hashlib.sha256(self.raw["first_message"].encode("utf-8")).hexdigest()
        except UnicodeEncodeError as exc:
            raise _StartError("refused", "invalid_field") from exc
        if self.raw["invocation_digest"] != digest:
            raise _StartError("refused", "invocation_digest_mismatch")

    def _apply(self) -> None:
        grant = {name: self.raw[name] for name in lane_workspace._GRANT_FIELDS}
        envelope = lane_workspace.lane_process("apply_lane_grant", grant, self.address)
        if envelope["action_status"] != "completed":
            raise _StartError("refused", _error_code(envelope))
        receipt = envelope["data"]["receipt"]
        self._adopt(receipt)
        self.claim_id = _claim_id(self.raw)
        if receipt["state"] in ("settled", "settling"):
            raise _StartError("refused", "grant_settled")
        if receipt["state"] != "applied":
            raise _StartError("refused", _portable_code(receipt["reason"] or receipt["state"]))
        self.workspace_path = str(envelope["data"]["workspace_path"])

    def _claim(self) -> None:
        """Reserve this identity's claim, or find it recorded and let messaging answer its stored decision.

        While another claim of the grant is live, an identity whose claim is absent or still reserved is
        refused with no reserve and no messaging call. A claim recorded as open or retained goes on to
        messaging, which answers its stored decision. A claim recorded as reconciled goes on too; that is
        safe only when messaging reconciled it, because then messaging holds the decision. A claim a hand
        report reconciled, with no messaging decision, starts a session before the grant's settle fence (see
        the module docstring for the order). After the reserve the receipt is read again: a live claim that
        another session took in between refuses this identity, and its claim stays reserved; a back-off can
        leave two claims reserved, and both are refused when their reserves interleave.
        """
        claim = _claim_id(self.raw)
        states = self._claim_states()
        if _held_by_other(states, claim) and states.get(claim) in (None, "reserved"):
            raise _StartError("refused", "claim_conflict")
        if claim in states:
            return
        grant_id = str(self.raw["grant_id"])
        envelope = lane_workspace.lane_process("reserve_lane_effect", {"grant_id": grant_id, "claim_id": claim}, self.address)
        if envelope["action_status"] != "completed":
            raise _StartError("refused", _error_code(envelope))
        self._adopt(envelope["data"]["receipt"])
        if _held_by_other(self._claim_states(), claim):
            raise _StartError("refused", "claim_conflict")

    def _launch(self) -> tuple[str, str | None]:
        """Present the start and read its first turn. Any journal failure after this point is an unknown effect."""
        try:
            return self._decide()
        except _StartError as stop:
            return "effect_unknown", stop.code

    def _decide(self) -> tuple[str, str | None]:
        kind, code = self._ensure()
        if kind == "acknowledged":
            self._report_if_reserved("open")
            return self._turn()
        if kind in ("refused", "conflicting", "invalid"):
            self._report_if_reserved("reconciled")
            return "refused", code
        if kind == "pending":
            return "pending", code
        return "effect_unknown", code

    def _ensure(self) -> tuple[str, str | None]:
        """Present the exact start to messaging. A reply of no listed kind, or outside its contract's shape, is unknown."""
        try:
            context = _context()
            if self.registered_grant:
                context["supplier_workspace"] = Path(self.workspace_path).resolve()
            envelope = self.messaging.ensure_session(self._launch_params(), context)
        except Exception as exc:
            logger.error("engine client lane start: ensure_session raised: %s", type(exc).__name__)
            return "unknown", "launch_unknown"
        try:
            return self._decided(envelope)
        except (KeyError, TypeError, ValueError) as exc:
            logger.error("engine client lane start: ensure_session replied outside its contract: %s", type(exc).__name__)
            return "unknown", "launch_unknown"

    def _decided(self, envelope: Mapping[str, Any]) -> tuple[str, str | None]:
        if envelope["action_status"] != "completed":
            code = _error_code(envelope)
            return ("invalid", code) if code == "session_supply_request_invalid" else ("unknown", "launch_unknown")
        return self._kind(envelope["data"])

    def _kind(self, data: Mapping[str, Any]) -> tuple[str, str | None]:
        kind = data["kind"]
        if kind == "acknowledged":
            session = _token(data["committed"]["session_ref"])
            if session in Path(self.workspace_path).parts:
                raise ValueError("a session reference is a part of the workspace path")
            already = data["already_started"]
            if not isinstance(already, bool):
                raise ValueError("already_started is not a boolean")
            self.agent_instance_id = session
            self.already_started = already
            return "acknowledged", None
        if kind == "refused":
            return "refused", _refusal_code(data["fact"]["payload_canonical"])
        if kind == "conflicting":
            return "conflicting", "conflicting"
        if kind == "pending":
            return "pending", _portable_code(data["reason"])
        return "unknown", "launch_unknown"

    def _turn(self) -> tuple[str, str | None]:
        """Read the first accepted turn of the started instance; it reports its own evidence, never the text."""
        params = {"asker": self.raw["asker"], "label": self.raw["label"], "invocation_digest": self.raw["invocation_digest"], "agent_instance_id": self.agent_instance_id}
        try:
            envelope = self.messaging.read_accepted_user_turn(params, _context())
        except Exception as exc:
            logger.error("engine client lane start: read_accepted_user_turn raised: %s", type(exc).__name__)
            return "pending", "turn_read_failed"
        try:
            if envelope["action_status"] != "completed":
                return ("refused", "conflicting") if _error_code(envelope) == "conflicting" else ("pending", "turn_read_failed")
            return self._turn_state(envelope["data"])
        except (KeyError, TypeError, ValueError) as exc:
            logger.error("engine client lane start: read_accepted_user_turn replied outside its contract: %s", type(exc).__name__)
            return "effect_unknown", "turn_unknown"

    def _turn_state(self, data: Mapping[str, Any]) -> tuple[str, str | None]:
        state = data["state"]
        if state == "accepted":
            self.turn = {
                "turn_id": _token(data["turn_id"]),
                "sequence": _integer(data["sequence"]),
                "byte_count": _integer(data["byte_count"]),
                "sha256": _sha256(data["sha256"]),
            }
            return "accepted", None
        if state == "pending":
            return "pending", "turn_pending"
        if state == "unavailable":
            return "unavailable", "turn_unavailable"
        raise ValueError("turn state is not a listed kind")

    def _launch_params(self) -> dict[str, Any]:
        return {
            "agent_runtime": self.raw["agent_runtime"],
            "model": self.raw["model"],
            "effort": self.raw["effort"],
            "workspace": self.workspace_path,
            "first_message": self.raw["first_message"],
            "asker": self.raw["asker"],
            "label": self.raw["label"],
            "invocation_digest": self.raw["invocation_digest"],
        }

    def _claim_states(self) -> dict[str, str]:
        """Every claim of the grant in the journal's receipt, as claim id to state."""
        return {str(claim["claim_id"]): str(claim["state"]) for claim in self._read_receipt()["claims"]}

    def _report_if_reserved(self, state: str) -> None:
        """Move this identity's claim to state when the receipt shows it reserved; a launched session holds the workspace."""
        claim = _claim_id(self.raw)
        if self._claim_states().get(claim) != "reserved":
            return
        grant_id = str(self.raw["grant_id"])
        envelope = lane_workspace.lane_process("report_lane_effect", {"grant_id": grant_id, "claim_id": claim, "state": state}, self.address)
        if envelope["action_status"] != "completed":
            raise _StartError("effect_unknown", _error_code(envelope))

    def _read_receipt(self) -> dict[str, Any]:
        envelope = lane_workspace.lane_process("read_lane_receipt", {"grant_id": self.raw["grant_id"]}, self.address)
        if envelope["action_status"] != "completed":
            raise _StartError("refused", _error_code(envelope))
        return dict(envelope["data"]["receipt"])

    def _adopt(self, receipt: Mapping[str, Any]) -> None:
        """Take every identifier from the journal's receipt, which validated them, and never from the caller's raw fields."""
        self.ids = {name: receipt[name] for name in ("request_id", "grant_id", "transmission_id")}
        self.workspace_id = receipt["workspace_id"]
        self.commit = receipt["commit"]


def _grant_lock(grant_id: str) -> _GrantLock:
    return _GrantLock(grant_id)


class _GrantLock:
    """One call's hold on the lock of one grant in this process.

    A call whose own thread holds the grant's lock is refused with start_reentered and does not wait.
    """

    def __init__(self, grant_id: str) -> None:
        self.grant_id = grant_id

    def acquire(self, blocking: bool = True) -> bool:
        entry = _enter_grant(self.grant_id)
        taken = False
        try:
            taken = entry.lock.acquire(blocking)
        finally:
            if not taken:
                _leave_grant(self.grant_id)
        if taken:
            entry.holder = threading.get_ident()
        return taken

    def release(self) -> None:
        entry = _grant_locks[self.grant_id]
        entry.holder = None
        entry.lock.release()
        _leave_grant(self.grant_id)

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


def _enter_grant(grant_id: str) -> _Entry:
    """Count this call into the grant's entry, made when it is the first; the guard is never held while a call waits."""
    with _grant_locks_guard:
        entry = _grant_locks.get(grant_id)
        if entry is None:
            entry = _grant_locks[grant_id] = _Entry()
        elif entry.holder == threading.get_ident():
            raise _StartError("refused", "start_reentered")
        entry.calls += 1
        return entry


def _leave_grant(grant_id: str) -> None:
    """Count this call out of the grant's entry and remove the entry when it was the last."""
    with _grant_locks_guard:
        entry = _grant_locks[grant_id]
        entry.calls -= 1
        if entry.calls == 0:
            del _grant_locks[grant_id]


def _claim_id(raw: Mapping[str, Any]) -> str:
    """The claim of one launch identity: grant_id and the seven launch fields as sorted ASCII JSON, hashed to 40 hex characters."""
    identity = {"grant_id": raw["grant_id"], **{name: raw[name] for name in LAUNCH_FIELDS}}
    return "lane-start-" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode("ascii")).hexdigest()[:40]


def _held_by_other(states: Mapping[str, str], claim: str) -> bool:
    """Whether a claim other than this identity's is live (reserved, open or retained) in the grant."""
    return any(other != claim and state in _LIVE for other, state in states.items())


def _context() -> dict[str, Any]:
    """The session and flow that messaging's launch job needs; each presentation gets its own flow."""
    return {"session_id": _CONTEXT_SESSION, "flow_id": f"lane-start-{secrets.token_hex(16)}"}


def _error_code(envelope: Mapping[str, Any]) -> str:
    return _portable_code(envelope["error"]["code"])


def _refusal_code(payload_canonical: object) -> str:
    """The code of messaging's stored refusal, read from its canonical payload {code, message, data}."""
    return _portable_code(json.loads(str(payload_canonical))["code"])


def _portable_code(value: object) -> str:
    if isinstance(value, str) and _CODE.fullmatch(value):
        return value
    raise ValueError("a code is not a portable reason code")


def _token(value: object) -> str:
    if isinstance(value, str) and _TOKEN.fullmatch(value):
        return value
    raise ValueError("a token is not a portable identifier")


def _sha256(value: object) -> str:
    if isinstance(value, str) and _SHA256.fullmatch(value):
        return value
    raise ValueError("a digest is not 64 lowercase hex characters")


def _integer(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    raise ValueError("a count is not a non-negative integer")


def _envelope(data: dict[str, Any]) -> dict[str, Any]:
    return {"action_status": "completed", "data": data, "actions": [], "error": None, "timestamp": datetime.now(UTC).isoformat()}
