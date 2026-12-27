"""The REACH developer registration: one outbound websocket to the engine, ``reach.v1``.

Copied from agent_messaging_plugin's session_supply_result module. The messaging copy is
removed when REACH leaves messaging; until then both carry the same wire code.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect
from websockets.typing import Subprotocol

if TYPE_CHECKING:
    from websockets.sync.client import ClientConnection

logger = logging.getLogger(__name__)


# The REACH peer only sees this vocabulary. The native supply and catalog
# envelopes also contain local paths, operator prose and backend observations.
REACH_PROTOCOL = "reach.v1"
_POLICY_INPUTS = frozenset({"kind", "required_score", "runtime", "pin", "pin_basis", "effort_ceiling", "exclude_model_prefixes", "exclude_runtimes"})
_OWNERSHIP_FIELDS = frozenset({"claim_id", "instance_id"})
_LANE_OPS = frozenset({"start", "status", "settle"})
_FRAME_LIMIT = 65536
_POLICY_REFUSALS = frozenset({"no_rule_serves", "catalog_empty", "catalog_unaccepted", "catalog_ineligible", "catalog_unknown_effort", "pin_cell_unavailable", "parameter_invalid", "state_service_unavailable"})


class ReachWireError(ValueError):
    """A portable reason code; the rejected value stays local."""


def reach_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        raise ReachWireError("invalid_identifier")
    return value


def approved_https(value: object) -> str:
    """Validate the shared wire and journal Git-source grammar."""
    if not isinstance(value, str) or len(value) > 512 or not value.isprintable():
        raise ReachWireError("unapproved_source")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise ReachWireError("unapproved_source") from exc
    # Git splits a -c argument at its first '='.
    allowed = (parts.scheme == "https", bool(parts.hostname), parts.username is None, parts.password is None, bool(parts.path.strip("/")), not any(char in value for char in "=?#"))
    if not all(allowed):
        raise ReachWireError("unapproved_source")
    return value


def _model_name(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*(?:\.[a-zA-Z0-9_-]+)*", value):
        raise ReachWireError("invalid_cell")
    return value


def _reach_score(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise ReachWireError("invalid_score")
    return float(value)


def _validate_pin(pin: object) -> None:
    if not isinstance(pin, dict) or set(pin) != {"runtime", "model", "effort"}:
        raise ReachWireError("invalid_cell")
    reach_id(pin["runtime"])
    reach_id(pin["effort"])
    _model_name(pin["model"])


def _validate_pin_provenance(value: object, credential: str) -> None:
    if not isinstance(value, str) or not value.strip() or credential in value:
        raise ReachWireError("invalid_pin_basis")


def _validate_policy(params: dict[str, Any], credential: str) -> None:
    if set(params) - _POLICY_INPUTS:
        raise ReachWireError("unexpected_fields")
    reach_id(params.get("kind"))
    _reach_score(params.get("required_score"))
    for name in ("effort_ceiling", "runtime"):
        if name in params:
            reach_id(params[name])
    if "pin_basis" in params:
        _validate_pin_provenance(params["pin_basis"], credential)
    if "pin" in params:
        _validate_pin(params["pin"])
    for key, validate in (("exclude_runtimes", reach_id), ("exclude_model_prefixes", _model_name)):
        if key in params:
            if not isinstance(params[key], list):
                raise ReachWireError("unexpected_fields")
            for item in params[key]:
                validate(item)


def _pinned_provenance(params: dict[str, Any], data: dict[str, Any]) -> dict[str, str]:
    if data["selection_mode"] != "pinned":
        return {}
    if "pin_basis" not in params or data.get("pin_basis") != params["pin_basis"]:
        raise ReachWireError("policy_mismatch")
    return {"pin_basis": params["pin_basis"]}


def _policy_projection(params: dict[str, Any], select: Callable[[dict[str, Any]], dict[str, Any]], credential: str) -> dict[str, object]:
    _validate_policy(params, credential)
    answer = select(params)
    if answer["action_status"] != "completed":
        code = answer["error"]["code"]
        raise ReachWireError(code if code in _POLICY_REFUSALS else "policy_unavailable")
    data = answer["data"]
    cell, grant = data["selected"], data["grant"]
    mode = data["selection_mode"]
    if mode not in ("pinned", "strongest_available", "cheapest") or grant["kind"] != params["kind"] or data["required_score"] != params["required_score"]:
        raise ReachWireError("policy_mismatch")
    if cell["acceptance"] != "accepted" or cell["enabled"] is not True:
        raise ReachWireError("cell_unavailable")
    return {
        "outcome": "selected",
        "kind": params["kind"],
        "required_score": _reach_score(data["required_score"]),
        "runtime": reach_id(cell["runtime"]),
        "model": _model_name(cell["model"]),
        "effort": reach_id(cell["effort"]),
        "capability_score": _reach_score(cell["capability_score"]),
        "accepted": True,
        "enabled": True,
        "selection_mode": mode,
        "rule_id": None if grant["rule_id"] is None else reach_id(grant["rule_id"]),
        **_pinned_provenance(params, data),
    }


def reach_diagnostic(op: str, params: dict[str, Any]) -> dict[str, object]:
    if op != "ownership" or frozenset(params) != _OWNERSHIP_FIELDS:
        raise ReachWireError("unexpected_fields")
    for value in params.values():
        reach_id(value)
    return {"diagnostic": True, "state": "unbound", **params}


LaneOperation = Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]
# Settles one developer-originated call from its correlated reply, its header and its params.
ReplyProjection = Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, object]]


def _check_reach_route(frame: dict[str, Any], address: dict[str, str], correlation: dict[str, str]) -> None:
    # A refusal for a superseded generation must carry that call's address.
    # A receiver matching the current generation can then discard it safely.
    correlation.update({field: reach_id(frame.get(field)) for field in address})
    for field, code in (("supplier_id", "wrong_supplier"), ("store_id", "wrong_store"), ("generation", "stale_generation")):
        if correlation[field] != address[field]:
            raise ReachWireError(code)


def _refusal(correlation: dict[str, str], stage: str, owner: str, code: str) -> dict[str, object]:
    return {"type": "error", **correlation, "error": {"code": code, "stage": stage, "owner": owner}}


def _dispatch(
    frame: dict[str, Any],
    select: Callable[[dict[str, Any]], dict[str, Any]],
    credential: str,
    route: dict[str, str],
    operations: LaneOperation | None,
) -> dict[str, Any]:
    op, params = frame["op"], frame["params"]
    if not isinstance(params, dict):
        raise ReachWireError("unexpected_fields")
    if op == "policy":
        return _policy_projection(params, select, credential)
    if op == "ownership":
        return reach_diagnostic(op, params)
    if credential in json.dumps(frame):
        raise ReachWireError("private_wire_value")
    if operations is None:
        raise ReachWireError("registration_pending")
    return operations(op, params, route)


def reach_answer(frame: dict[str, Any], address: dict[str, str], select: Callable[[dict[str, Any]], dict[str, Any]], credential: str, *, operations: LaneOperation | None = None) -> dict[str, object]:
    """Dispatch one received call; echo only validated, typed correlation."""
    correlation: dict[str, str] = {}
    stage = "dispatch"
    try:
        correlation["request_id"] = reach_id(frame.get("request_id"))
        correlation["call_id"] = reach_id(frame.get("call_id"))
        op = frame.get("op")
        if not isinstance(op, str) or op not in {"policy", "ownership", *_LANE_OPS}:
            raise ReachWireError("unknown_operation")
        correlation["op"] = stage = op
        _check_reach_route(frame, address, correlation)
        if frame.get("type") != "call" or set(frame) != {*correlation, "type", "params"}:
            raise ReachWireError("unexpected_fields")
        route = {name: correlation[name] for name in ("request_id", *address)}
        result = _dispatch(frame, select, credential, route, operations)
        return {"type": "result", **correlation, "result": result}
    except ReachWireError as exc:
        code = str(exc)
    except Exception:
        # A native selector failure is local. Its message may name credentials,
        # a driver command or the location of its catalog.
        logger.exception("REACH local call failed during %s", stage)
        code = "policy_unavailable" if stage == "policy" else "handler_failed"
    return _refusal(correlation, stage, address["supplier_id"], code)


def _encode_answer(reply: dict[str, object], stage: object, credential: str, owner: str) -> str:
    encoded = json.dumps(reply, allow_nan=False)
    if not isinstance(stage, str) or stage not in _LANE_OPS:
        return encoded
    if credential not in encoded and len(encoded.encode("utf-8")) <= _FRAME_LIMIT:
        return encoded
    code = "private_wire_value" if credential in encoded else "frame_too_large"
    correlation = {name: value for name in ("supplier_id", "store_id", "generation", "request_id", "call_id", "op") if isinstance(value := reply.get(name), str) and credential not in value}
    encoded = json.dumps(_refusal(correlation, stage, owner, code))
    if credential in encoded:
        raise ReachWireError("private_wire_value")
    return encoded


@dataclass(frozen=True)
class ReachSettings:
    endpoint: str
    supplier_id: str
    store_id: str

    @classmethod
    def from_config(cls, raw: object) -> ReachSettings:
        if not isinstance(raw, dict) or set(raw) != {"endpoint", "supplier_id", "store_id"}:
            raise ReachWireError("invalid_registration_config")
        url = raw["endpoint"]
        if not isinstance(url, str):
            raise ReachWireError("invalid_registration_endpoint")
        parts = urlsplit(url)
        if parts.scheme != "wss" or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
            raise ReachWireError("invalid_registration_endpoint")
        return cls(url, reach_id(raw["supplier_id"]), reach_id(raw["store_id"]))


def _reach_frame(value: object) -> dict[str, Any]:
    if not isinstance(value, str):
        raise ReachWireError("invalid_frame")
    try:
        frame = json.loads(value)
    except (ValueError, RecursionError) as exc:
        raise ReachWireError("invalid_frame") from exc
    if not isinstance(frame, dict):
        raise ReachWireError("invalid_frame")
    return frame


def _ownership_projection(reply: dict[str, Any], header: dict[str, Any], params: dict[str, str]) -> dict[str, object]:
    reasons = ("different_owner", "instance_exited", "request_unknown", "ownership_unavailable")
    error = reply.get("error")
    if isinstance(error, dict) and error.get("code") in reasons:
        detail = {"code": error["code"], "stage": "ownership", "owner": reach_id(error.get("owner"))}
        if reply == {"type": "error", **header, "error": detail}:
            return {**header, "error": detail}
    result = reply.get("result")
    if isinstance(result, dict) and result.get("state") in ("pending", "bound", "denied"):
        projected = {"diagnostic": True, "state": result["state"], **params}
        if result["state"] == "denied":
            if result.get("reason") not in reasons:
                raise ReachWireError("ownership_reply_refused")
            projected["reason"] = result["reason"]
        if result.get("diagnostic") is True and reply == {"type": "result", **header, "result": projected}:
            return {**header, **projected}
    raise ReachWireError("ownership_reply_refused")


def _retry_delay(failures: int, jitter: float) -> float:
    """Seconds before the next attempt: 1, 2, 4 ... capped at 60, scaled by jitter.

    The exponent is clamped at 6 (2**6 is already past the cap), so a long outage
    cannot overflow the float range; every result is the same as without the clamp.
    """
    return min(60.0, 2.0 ** min(failures, 6)) * jitter


def _connection_reason(exc: Exception) -> str:
    if isinstance(exc, InvalidStatus) and exc.response.status_code in (401, 403):
        return "registration_refused"
    return "connection_failed"


class DeveloperRegistration:
    """One developer-opened connection. Only its reader can settle a reverse call."""

    def __init__(self) -> None:
        self._lifecycle = threading.Lock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._socket: ClientConnection | None = None
        self._address: dict[str, str] = {}
        self._state = "disabled"
        self._reason: str | None = None
        self._failures = 0
        self._pending: dict[str, tuple[dict[str, Any], ReplyProjection, Future[dict[str, object]]]] = {}
        self._lane_operations: LaneOperation | None = None

    @classmethod
    def for_lane_operations(cls, operations: LaneOperation) -> DeveloperRegistration:
        registration = cls()
        registration._lane_operations = operations
        return registration

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {"protocol": REACH_PROTOCOL, "state": self._state, "reason": self._reason, **self._address}

    def start(self, settings: ReachSettings, token: Callable[[], str | None], select: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        with self._lifecycle:
            if self._thread is not None:
                return
            self._stop.clear()
            with self._lock:
                self._state, self._reason = "connecting", None
                self._address = {"supplier_id": settings.supplier_id, "store_id": settings.store_id}
            self._thread = threading.Thread(target=self._run, args=(settings, token, select), name="reach-developer-registration", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lifecycle:
            self._stop.set()
            with self._lock:
                socket = self._socket
            if socket is not None:
                socket.close()
            if self._thread is not None:
                self._thread.join()
                self._thread = None
            with self._lock:
                self._state, self._reason = "stopped", None
                self._address = {}

    def _run(self, settings: ReachSettings, token: Callable[[], str | None], select: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        previous: str | None = None
        while not self._stop.is_set():
            try:
                self._connect(settings, token, select)
                reason = "connection_closed"
            except ReachWireError as exc:
                reason = str(exc)
                if reason != previous:
                    logger.warning("REACH developer registration unavailable: %s", reason)
            except Exception as exc:
                reason = _connection_reason(exc)
                if reason != previous:
                    logger.exception("REACH developer registration connection failed")
            if reason != "connection_closed":
                self._failures += 1
            with self._lock:
                self._state, self._reason = "disconnected", reason
                self._socket = None
                self._address.pop("generation", None)
                for _, _, future in self._pending.values():
                    future.set_exception(ReachWireError("connection_closed"))
                self._pending.clear()
            previous = reason
            self._stop.wait(_retry_delay(self._failures, secrets.SystemRandom().uniform(0.8, 1.2)))

    def _connect(self, settings: ReachSettings, token: Callable[[], str | None], select: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        credential = token()
        if not credential or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", credential):
            raise ReachWireError("registration_credential_unavailable")
        address = {"supplier_id": settings.supplier_id, "store_id": settings.store_id, "generation": uuid4().hex}
        with connect(settings.endpoint, additional_headers={"Authorization": f"Bearer {credential}"}, subprotocols=[Subprotocol(REACH_PROTOCOL)], proxy=None, open_timeout=5, close_timeout=2, max_size=_FRAME_LIMIT) as socket:
            if socket.subprotocol != REACH_PROTOCOL:
                raise ReachWireError("protocol_mismatch")
            with self._lock:
                if self._stop.is_set():
                    return
                self._socket = socket
            socket.send(json.dumps({"type": "register", **address}))
            if _reach_frame(socket.recv(timeout=5)) != {"type": "registered", **address}:
                raise ReachWireError("registration_mismatch")
            with self._lock:
                self._state, self._reason, self._address = "registered", None, address
                self._failures = 0
            for payload in socket:
                frame = _reach_frame(payload)
                if frame.get("type") in ("result", "error"):
                    self._receive_reply(frame)
                else:
                    reply = reach_answer(frame, address, select, credential, operations=self._lane_operations)
                    socket.send(_encode_answer(reply, frame.get("op"), credential, settings.supplier_id))

    def ownership(self, request_id: str, store_id: str, params: dict[str, str]) -> dict[str, object]:
        """Diagnostic reverse call, with the instance supplied by the local bridge."""
        reach_diagnostic("ownership", params)
        return self.reverse_call("ownership", {"request_id": request_id}, params, _ownership_projection, timeout=5, timeout_code="ownership_reply_pending", store_id=store_id)

    def reverse_call(
        self,
        op: str,
        correlation: dict[str, str],
        params: dict[str, Any],
        project: ReplyProjection,
        *,
        timeout: float,
        timeout_code: str,
        store_id: str | None = None,
    ) -> dict[str, object]:
        """Send one developer-originated call on the current registration and wait for its correlated reply.

        The header is the registration address, op, a fresh call_id and the correlation fields, each a
        portable identifier; only a reply that repeats every header field settles the call, through
        project. A store_id, when given, must be the registration's store. A frame larger than
        _FRAME_LIMIT is refused with frame_too_large before it is sent, because the engine would close
        the connection on it and every other pending call would lose its reply.
        """
        call_id = uuid4().hex
        with self._lock:
            if self._state != "registered" or self._socket is None:
                raise ReachWireError("registration_pending")
            if store_id is not None and reach_id(store_id) != self._address["store_id"]:
                raise ReachWireError("wrong_store")
            socket = self._socket
            header = {**self._address, "op": op, "call_id": call_id, **{name: reach_id(value) for name, value in correlation.items()}}
            frame = {"type": "call", **header, "params": params}
            encoded = json.dumps(frame, allow_nan=False)
            if len(encoded.encode("utf-8")) > _FRAME_LIMIT:
                raise ReachWireError("frame_too_large")
            future: Future[dict[str, object]] = Future()
            self._pending[call_id] = (frame, project, future)
        try:
            socket.send(encoded)
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            raise ReachWireError(timeout_code) from exc
        except ReachWireError:
            raise
        except Exception as exc:
            raise ReachWireError("connection_closed") from exc
        finally:
            with self._lock:
                self._pending.pop(call_id, None)

    def _receive_reply(self, reply: dict[str, Any]) -> None:
        call_id = reply.get("call_id")
        with self._lock:
            if not isinstance(call_id, str) or call_id not in self._pending:
                return
            request, project, future = self._pending[call_id]
            header = {k: v for k, v in request.items() if k not in ("type", "params")}
            if any(reply.get(k) != v for k, v in header.items()):
                return
            self._pending.pop(call_id)
            try:
                projected = project(reply, header, request["params"])
            except ReachWireError as exc:
                future.set_exception(exc)
            else:
                future.set_result(projected)
