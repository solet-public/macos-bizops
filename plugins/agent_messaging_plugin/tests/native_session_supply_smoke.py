#!/usr/bin/env python3
"""Native session supply with host acceptance capture: cases N01 to N08.

``ensure_session`` launches one session per (asker, label) on a fixture host that keeps
each instance's accepted user-role turns in a temporary directory, the durable host
record. ``read_accepted_user_turn`` reads that record for the exact supply key and answers
pending, unavailable, or accepted with the turn's id, sequence, byte count and sha256,
never its text. A reply that is lost, a restarted solet, concurrent replays and a replay
after the session ended all find the one session and the one accepted turn. A stored
refusal, a launch interrupted before the host, and a launch whose host reference was lost
never launch again; the lost reference is reconciled from the same host.

The plugin runs over the launch fixture's in-memory state; calls go through the
platform's plugin-method dispatch. No database, real host, register or git is used.

Run:
    .venv/bin/python plugins/agent_messaging_plugin/tests/native_session_supply_smoke.py
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

from generic_spawn_smoke import _FIRST_MESSAGE, ROOT, _error_code, _install_driver, _RecordingChannel, _RecordingDriver
from session_launch_fixture_support import finish_fixture, plugin_fixture
from session_start_supply_smoke import _supply_fixture
from session_supply_start_smoke import _ASKER, _INVOCATION, _LABEL, _claims, _data, _end, _ensure, _params

import agent_messaging_plugin
from agent_messaging_plugin import session_supply_result, session_supply_start
from agent_messaging_plugin.plugin import AgentMessagingPlugin
from agent_messaging_plugin.schema import TABLE_MANAGED_SESSION
from agent_messaging_plugin.session_hosts import AcceptedTurnRecordingHost, AcceptedTurnUnavailableError, AcceptedUserTurn
from agent_messaging_plugin.session_supply_result import CallIdentity
from agent_messaging_plugin.session_supply_start import SupplyFailure

if TYPE_CHECKING:
    from collections.abc import Generator

    from generic_spawn_smoke import _Fixture

_KEY_FIELDS = ["agent_instance_id", "asker", "invocation_digest", "label"]
_ACCEPTED_KEYS = {"state", "turn_id", "sequence", "byte_count", "sha256"}
_SRC = ROOT / "plugins/agent_messaging_plugin/src/agent_messaging_plugin"
_KB = ROOT / "plugins/agent_messaging_plugin/knowledge_base/processes/read_accepted_user_turn.json"
_LOCAL_PATH = "/Users/fixture-person/.claude/projects/-private-lane/transcript-0001.jsonl"
_MARKER = "fixture-marker-9c1f"


def _strings(value: object) -> list[str]:
    """Every string in a decoded reply or error: keys and values, at any depth."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key, item in cast(dict[object, object], value).items() for text in (*_strings(key), *_strings(item))]
    if isinstance(value, (list, tuple)):
        return [text for item in cast(list[object], value) for text in _strings(item)]
    return []


def _no_leak(envelope: object, *secrets: str) -> None:
    """No secret, none of its lines and no JSON-escaped form of it appears in any string of the envelope."""
    pieces = {piece for secret in secrets for piece in (secret, secret.strip(), json.dumps(secret)[1:-1], *(line.strip() for line in secret.splitlines() if len(line.strip()) >= 8))}
    found = sorted({piece for text in _strings(envelope) for piece in pieces if piece and piece in text})
    assert not found, f"leaked into the reply: {found}"


class _AcceptingChannel(_RecordingChannel):
    """The host channel of one instance: a send is the host accepting a user-role turn."""

    def __init__(self, host: _DurableTurnHost, instance: str) -> None:
        super().__init__()
        self.host = host
        self.instance = instance

    def insert(self, text: str) -> None:
        self.host.accept(self.instance, text)

    def submit(self) -> None:
        return None

    def send(self, text: str) -> None:
        self.host.accept(self.instance, text)


class _DurableTurnHost(_RecordingDriver):
    """A fixture host whose per-instance record (host reference and accepted turns) is a file.

    A new object over the same directory is the same host after a solet restart. ``hold``
    keeps accepted turns out of the record (the host has not accepted yet); ``lose_ref``
    records the launch, then raises before returning the reference.
    """

    def __init__(self, root: Path, *, hold: bool = False, lose_ref: bool = False) -> None:
        super().__init__()
        self.root = root
        self.hold = hold
        self.lose_ref = lose_ref

    def _path(self, instance: str) -> Path:
        return self.root / f"{instance}.json"

    def _record(self, instance: str) -> dict[str, Any] | None:
        path = self._path(instance)
        return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None

    def spawn(self, spec: object) -> str:
        ref = super().spawn(spec)
        instance = str(cast(dict[str, object], spec)["agent_instance_id"])
        self._path(instance).write_text(json.dumps({"agent_instance_id": instance, "host_ref": ref, "turns": []}), encoding="utf-8")
        if self.lose_ref:
            raise RuntimeError("host connection lost after launch; no reference returned")
        return ref

    def driver_channel(self, host_ref: str) -> _AcceptingChannel:
        for path in self.root.glob("*.json"):
            if json.loads(path.read_text(encoding="utf-8"))["host_ref"] == host_ref:
                return _AcceptingChannel(self, path.stem)
        raise AssertionError(f"no host record for {host_ref}")

    def accept(self, instance: str, text: str) -> None:
        if self.hold:
            return
        record = self._record(instance) or {"agent_instance_id": instance, "host_ref": None, "turns": []}
        turns = cast(list[dict[str, Any]], record["turns"])
        turns.append({"turn_id": f"turn-{instance}-{len(turns) + 1}", "sequence": len(turns) + 1, "content_hex": text.encode("utf-8").hex()})
        self._path(instance).write_text(json.dumps(record), encoding="utf-8")

    def turn_count(self, instance: str) -> int:
        record = self._record(instance)
        return 0 if record is None else len(record["turns"])

    def accepted_user_turn(self, agent_instance_id: str) -> AcceptedUserTurn | None:
        record = self._record(agent_instance_id)
        if record is None or not record["turns"]:
            return None
        first = record["turns"][0]
        return AcceptedUserTurn(turn_id=first["turn_id"], sequence=first["sequence"], content=bytes.fromhex(first["content_hex"]), agent_instance_id=record["agent_instance_id"])

    def recorded_host_ref(self, agent_instance_id: str) -> str | None:
        record = self._record(agent_instance_id)
        return None if record is None else cast(str | None, record["host_ref"])

    def accepted_start_turns(self, agent_instance_id: str) -> int | None:
        return None


class _ForgettingHost(_DurableTurnHost):
    """A host that records turns but cannot expose the original one for any instance."""

    def accepted_user_turn(self, agent_instance_id: str) -> AcceptedUserTurn | None:
        raise AcceptedTurnUnavailableError(f"no original turn identity for {agent_instance_id} in {_LOCAL_PATH}: {_FIRST_MESSAGE}")


class _FailingHost(_DurableTurnHost):
    """A host whose record read fails with an exception carrying the turn text and a local path."""

    def __init__(self, root: Path, error: Exception) -> None:
        super().__init__(root)
        self.error = error

    def accepted_user_turn(self, agent_instance_id: str) -> AcceptedUserTurn | None:
        raise self.error


class _ForeignTurnHost(_DurableTurnHost):
    """A host that answers one instance's read with a turn that names another instance."""

    def accepted_user_turn(self, agent_instance_id: str) -> AcceptedUserTurn | None:
        turn = SimpleNamespace(turn_id="turn-foreign", sequence=1, content=_MARKER.encode(), agent_instance_id="agi-foreign")
        return cast(AcceptedUserTurn, turn)


class _TurnIdHost(_DurableTurnHost):
    """A host that answers with its own turn under the given turn_id."""

    def __init__(self, root: Path, turn_id: str) -> None:
        super().__init__(root)
        self.turn_id = turn_id

    def accepted_user_turn(self, agent_instance_id: str) -> AcceptedUserTurn | None:
        turn = super().accepted_user_turn(agent_instance_id)
        return None if turn is None else replace(turn, turn_id=self.turn_id)


class _CountingTurnHost(_DurableTurnHost):
    """A host that counts the accepted turns holding the first one's bytes."""

    def accepted_start_turns(self, agent_instance_id: str) -> int | None:
        record = self._record(agent_instance_id)
        if record is None or not record["turns"]:
            return None
        contents = [turn["content_hex"] for turn in record["turns"]]
        return contents.count(contents[0])


class _FailingCountHost(_DurableTurnHost):
    """A host whose count fails with an exception carrying the turn text and a local path."""

    def accepted_start_turns(self, agent_instance_id: str) -> int | None:
        raise RuntimeError(f"{_LOCAL_PATH}: {_FIRST_MESSAGE}")


@contextmanager
def _logged() -> Generator[list[logging.LogRecord]]:
    """Every record that reaches the root logger while the block runs."""
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append
    logging.getLogger().addHandler(handler)
    try:
        yield records
    finally:
        logging.getLogger().removeHandler(handler)


def _unavailable_with_one_warning(fx: _Fixture, *secrets: str) -> None:
    """The read answers unavailable, writes one warning line and shows no secret in either."""
    instance = _instance(fx)
    with _logged() as records:
        envelope = _read(fx, agent_instance_id=instance)
    assert _reply(envelope) == {"state": "unavailable"}, envelope
    warnings = [record.getMessage() for record in records if record.levelno == logging.WARNING]
    assert len(warnings) == 1 and instance in warnings[0], warnings
    _no_leak(envelope, *secrets)
    _no_leak([logging.Formatter().format(record) for record in records], *secrets)


def _host(fx: _Fixture, host: _RecordingDriver) -> _RecordingDriver:
    _install_driver(fx, host)
    return host


def _read(fx: _Fixture, **overrides: object) -> dict[str, Any]:
    params: dict[str, Any] = {"asker": _ASKER, "label": _LABEL, "invocation_digest": _INVOCATION, **overrides}
    return fx.call("read_accepted_user_turn", params, caller=None)


def _instance(fx: _Fixture, label: str = _LABEL) -> str:
    (claim,) = [claim for claim in _claims(fx) if claim["label"] == label]
    return str(claim["agent_instance_id"])


def _reply(envelope: dict[str, Any]) -> dict[str, Any]:
    assert envelope.get("action_status") == "completed", envelope
    return cast(dict[str, Any], envelope["data"])


def _accepted(envelope: dict[str, Any], content: str) -> dict[str, Any]:
    reply = _reply(envelope)
    raw = content.encode("utf-8")
    assert set(reply) == _ACCEPTED_KEYS and reply["state"] == "accepted", reply
    assert (reply["byte_count"], reply["sha256"]) == (len(raw), hashlib.sha256(raw).hexdigest()), reply
    assert isinstance(reply["turn_id"], str) and isinstance(reply["sequence"], int) and not isinstance(reply["sequence"], bool), reply
    _no_leak(envelope, content)
    return reply


def _failed(envelope: dict[str, Any], code: str) -> None:
    assert envelope.get("action_status") != "completed" and _error_code(envelope) == code, envelope
    _no_leak(envelope, _FIRST_MESSAGE, _LOCAL_PATH)


def case_n01_contract_declared() -> None:
    metadata = cast(Any, AgentMessagingPlugin.read_accepted_user_turn)._platform_process_metadata
    assert sorted(metadata.parameters) == _KEY_FIELDS and all(metadata.parameters[name].required for name in _KEY_FIELDS), metadata.parameters
    kb = json.loads(_KB.read_text(encoding="utf-8"))
    assert kb["process_key"] == "plugin::agent_messaging_plugin::read_accepted_user_turn", kb["process_key"]
    assert (sorted(kb["arguments"]["required"]), kb["arguments"]["optional"]) == (_KEY_FIELDS, []), kb["arguments"]
    assert isinstance(AcceptedTurnRecordingHost, type) and isinstance(_DurableTurnHost(Path()), AcceptedTurnRecordingHost)
    assert not isinstance(_RecordingDriver(), AcceptedTurnRecordingHost)
    importing = [path.name for path in _SRC.rglob("*.py") if "engine_client" in path.read_text(encoding="utf-8")]
    assert importing == [], f"messaging names engine_client in {importing}"


def case_n02_pending_then_accepted() -> None:
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        assert _reply(_read(fx, agent_instance_id="agi-unclaimed")) == {"state": "pending"}
        host = cast(_DurableTurnHost, _host(fx, _DurableTurnHost(Path(root), hold=True)))
        _data(_ensure(fx), "acknowledged")
        instance = _instance(fx)
        assert _reply(_read(fx, agent_instance_id=instance)) == {"state": "pending"}
        host.hold = False
        host.accept(instance, _FIRST_MESSAGE)
        reply = _accepted(_read(fx, agent_instance_id=instance), _FIRST_MESSAGE)
        assert (reply["turn_id"], reply["sequence"]) == (f"turn-{instance}-1", 1), reply


def case_n03_exact_bytes() -> None:
    """One whitespace byte or reordered lines change the sha256; each key reads only its own turn."""
    reordered = "\n".join(reversed(_FIRST_MESSAGE.split("\n")))
    messages = {"base": _FIRST_MESSAGE, "space": _FIRST_MESSAGE + " ", "reordered": reordered}
    assert len(set(messages.values())) == 3
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        _host(fx, _DurableTurnHost(Path(root)))
        replies: dict[str, dict[str, Any]] = {}
        for label, message in messages.items():
            _data(_ensure(fx, label=label, invocation_digest=f"inv:{label}", first_message=message), "acknowledged")
            replies[label] = _accepted(_read(fx, label=label, invocation_digest=f"inv:{label}", agent_instance_id=_instance(fx, label)), message)
        assert len({reply["sha256"] for reply in replies.values()}) == 3, replies
        _failed(_read(fx, label="base", invocation_digest="inv:base", agent_instance_id=_instance(fx, "space")), "conflicting")


def case_n04_conflicting_and_unexpected() -> None:
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        _host(fx, _DurableTurnHost(Path(root)))
        _data(_ensure(fx), "acknowledged")
        instance = _instance(fx)
        _failed(_read(fx, agent_instance_id=instance, invocation_digest="inv:other"), "conflicting")
        _failed(_read(fx, agent_instance_id="agi-someone-else"), "conflicting")
        _failed(_read(fx, agent_instance_id=instance, include_text=True), "unexpected_fields")
        _failed(_read(fx, agent_instance_id=" "), "session_supply_request_invalid")
        _accepted(_read(fx, agent_instance_id=instance, asker=f"  {_ASKER} "), _FIRST_MESSAGE)


def case_n05_unavailable() -> None:
    with _supply_fixture() as fx:
        _data(_ensure(fx), "acknowledged")
        assert _reply(_read(fx, agent_instance_id=_instance(fx))) == {"state": "unavailable"}
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        _host(fx, _ForgettingHost(Path(root)))
        _data(_ensure(fx), "acknowledged")
        assert _reply(_read(fx, agent_instance_id=_instance(fx))) == {"state": "unavailable"}


def _effects(fx: _Fixture, spawns: int) -> tuple[int, int, int]:
    return len(_claims(fx)), len(fx.rows(TABLE_MANAGED_SESSION)), spawns


def case_n06_replay() -> None:
    """Lost reply, solet restart, concurrent replays and a replay after exit: one session, one turn."""
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        first_host = cast(_DurableTurnHost, _host(fx, _DurableTurnHost(Path(root))))
        first = _data(_ensure(fx), "acknowledged")
        instance = _instance(fx)
        accepted = _accepted(_read(fx, agent_instance_id=instance), _FIRST_MESSAGE)
        assert _data(_ensure(fx), "acknowledged")["already_started"] is True
        finish_fixture(fx.plugin)
        fx.plugin = plugin_fixture(fx.state)  # a restarted solet over the same durable state
        host = cast(_DurableTurnHost, _host(fx, _DurableTurnHost(Path(root))))  # the same durable host record
        with ThreadPoolExecutor(max_workers=4) as pool:
            ensures = [pool.submit(fx.call, "ensure_session", _params(fx), caller=None) for _ in range(3)]
            reads = [pool.submit(_read, fx, agent_instance_id=instance) for _ in range(3)]
            replies = [_data(future.result(timeout=10), "acknowledged") for future in ensures] + [_reply(future.result(timeout=10)) for future in reads]
        assert all(reply == accepted for reply in replies[3:]) and all(reply["committed"] == first["committed"] for reply in replies[:3]), replies
        _end(fx, instance)
        after_exit = _data(_ensure(fx), "acknowledged")
        assert after_exit["committed"] == first["committed"] and _reply(_read(fx, agent_instance_id=instance)) == accepted, after_exit
        assert _effects(fx, len(first_host.specs) + len(host.specs)) == (1, 1, 1) and host.turn_count(instance) == 1


def case_n07_refusal_and_interrupt() -> None:
    """A stored refusal replays as stored and an interrupted launch never reaches the host."""
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        host = cast(_DurableTurnHost, _host(fx, _DurableTurnHost(Path(root))))
        missing = str(Path(root) / "absent-workspace")
        refused = _data(_ensure(fx, workspace=missing), "refused")
        assert _data(_ensure(fx, workspace=missing), "refused")["fact"] == refused["fact"]
        _failed(_read(fx, agent_instance_id="agi-any"), "conflicting")
        assert _effects(fx, len(host.specs)) == (1, 0, 0), _effects(fx, len(host.specs))
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        host = cast(_DurableTurnHost, _host(fx, _DurableTurnHost(Path(root))))
        with patch.object(session_supply_start, "mark_launch_started", return_value=False):
            _data(_ensure(fx), "acknowledged")
        assert _data(_ensure(fx), "acknowledged")["already_started"] is True
        assert _reply(_read(fx, agent_instance_id=_instance(fx))) == {"state": "pending"}
        assert _effects(fx, len(host.specs)) == (1, 1, 0), _effects(fx, len(host.specs))


def case_n08_lost_host_ref() -> None:
    """The host launched but its reference was lost: reconciled from the same host, never relaunched."""
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        host = cast(_DurableTurnHost, _host(fx, _DurableTurnHost(Path(root), lose_ref=True)))
        _data(_ensure(fx), "acknowledged")
        instance = _instance(fx)
        (row,) = fx.rows(TABLE_MANAGED_SESSION)
        assert row["host_ref"] == "generic-smoke-ref-1", row
        host.lose_ref = False
        assert _data(_ensure(fx), "acknowledged")["already_started"] is True
        assert _reply(_read(fx, agent_instance_id=instance)) == {"state": "pending"}
        assert _effects(fx, len(host.specs)) == (1, 1, 1), _effects(fx, len(host.specs))


def case_n09_host_fault_leaks_nothing() -> None:
    """A host fault carrying the turn text and a local path answers session_supply_failed with neither."""
    faults: list[Exception] = [ValueError(f"cannot parse turn {_FIRST_MESSAGE!r}: {_FIRST_MESSAGE}"), FileNotFoundError(2, "No such file or directory", _LOCAL_PATH)]
    for fault in faults:
        with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
            _host(fx, _FailingHost(Path(root), fault))
            _data(_ensure(fx), "acknowledged")
            _failed(_read(fx, agent_instance_id=_instance(fx)), "session_supply_failed")
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        _host(fx, _ForgettingHost(Path(root)))
        _data(_ensure(fx), "acknowledged")
        envelope = _read(fx, agent_instance_id=_instance(fx))
        assert _reply(envelope) == {"state": "unavailable"}
        _no_leak(envelope, _FIRST_MESSAGE, _LOCAL_PATH)


def _supply_failure(call: Any) -> SupplyFailure:
    try:
        call()
    except SupplyFailure as exc:
        return exc
    raise AssertionError("no SupplyFailure was raised")


def case_n10_storage_fault_leaks_nothing() -> None:
    """ensure_session, read_session_supply and submit_session_output answer a fault without its text."""
    fault = OSError(f"{_LOCAL_PATH}: {_FIRST_MESSAGE}")
    with _supply_fixture() as fx:
        with patch.object(session_supply_start, "read_claim", side_effect=fault):
            _failed(fx.call("ensure_session", _params(fx), caller=None), "session_supply_failed")
        with patch.object(session_supply_start, "admit_start", side_effect=fault):
            _failed(fx.call("ensure_session", _params(fx), caller=None), "session_supply_failed")
        _data(_ensure(fx), "acknowledged")
        with patch.object(session_supply_result, "read_managed_session", side_effect=fault):
            _failed(fx.call("read_session_supply", {"asker": _ASKER, "label": _LABEL, "invocation_digest": _INVOCATION, "agent_instance_id": _instance(fx)}, caller=None), "session_supply_failed")
            failure = _supply_failure(lambda: session_supply_result.submit_session_output(cast(Any, fx.state), {}, {"done": True}, CallIdentity(_instance(fx), "supply-smoke")))
        assert failure.code == "session_supply_failed", failure.code
        _no_leak({"code": failure.code, "message": failure.message, "data": failure.data}, _FIRST_MESSAGE, _LOCAL_PATH)


def case_n11_turn_of_another_instance() -> None:
    with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
        _host(fx, _ForeignTurnHost(Path(root)))
        _data(_ensure(fx), "acknowledged")
        _unavailable_with_one_warning(fx, _MARKER, "agi-foreign", "turn-foreign")


def case_n12_turn_id_is_no_token() -> None:
    for turn_id in (f"{_LOCAL_PATH}.{_MARKER}", "", "a" * 129):
        with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
            _host(fx, _TurnIdHost(Path(root), turn_id))
            _data(_ensure(fx), "acknowledged")
            _unavailable_with_one_warning(fx, turn_id, _FIRST_MESSAGE)


def case_n13_start_turns_counted() -> None:
    cases: tuple[tuple[type[_DurableTurnHost], tuple[str, ...], int | None], ...] = (
        (_CountingTurnHost, (), 1),
        (_CountingTurnHost, (_FIRST_MESSAGE,), 2),
        (_CountingTurnHost, ("another turn",), 1),
        (_DurableTurnHost, (_FIRST_MESSAGE,), None),
        (_FailingCountHost, (), None),
    )
    raw = _FIRST_MESSAGE.encode("utf-8")
    for kind, later, count in cases:
        with _supply_fixture() as fx, tempfile.TemporaryDirectory() as root:
            host = cast(_DurableTurnHost, _host(fx, kind(Path(root))))
            _data(_ensure(fx), "acknowledged")
            instance = _instance(fx)
            for text in later:
                host.accept(instance, text)
            with _logged() as records:
                envelope = _read(fx, agent_instance_id=instance)
            expected: dict[str, object] = {"state": "accepted", "turn_id": f"turn-{instance}-1", "sequence": 1, "byte_count": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
            if count is not None:
                expected["accepted_start_turns"] = count
            assert _reply(envelope) == expected, envelope
            _no_leak(envelope, _FIRST_MESSAGE, _LOCAL_PATH)
            _no_leak([logging.Formatter().format(record) for record in records], _FIRST_MESSAGE, _LOCAL_PATH)


def main() -> int:
    assert Path(str(agent_messaging_plugin.__file__)).resolve().is_relative_to(ROOT), "lane source provenance"
    cases = (
        case_n01_contract_declared,
        case_n02_pending_then_accepted,
        case_n03_exact_bytes,
        case_n04_conflicting_and_unexpected,
        case_n05_unavailable,
        case_n06_replay,
        case_n07_refusal_and_interrupt,
        case_n08_lost_host_ref,
        case_n09_host_fault_leaks_nothing,
        case_n10_storage_fault_leaks_nothing,
        case_n11_turn_of_another_instance,
        case_n12_turn_id_is_no_token,
        case_n13_start_turns_counted,
    )
    failures = 0
    for case in cases:
        try:
            case()
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {case.__name__}: {exc}")
        else:
            print(f"PASS {case.__name__}")
    print(f"\n{len(cases) - failures} passed, {failures} failed")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
