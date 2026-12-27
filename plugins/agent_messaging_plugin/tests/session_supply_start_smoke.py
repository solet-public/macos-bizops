#!/usr/bin/env python3
"""``ensure_session`` (solet.session_supply.v1, exact start) on in-memory state.

The plugin runs over the launch fixture's in-memory state with a recording host
driver standing in for the default tmux host; calls go through the platform's
plugin-method dispatch. No database, real host, register or git is used.

The in-memory transaction enforces no unique key, so a composite (asker, label)
conflict inside the claim transaction cannot be represented here. Those cases
(P01, P02) run only in ``session_supply_start_pg_smoke.py``.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/session_supply_start_smoke.py
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
for _path in (ROOT / "ananta/src", ROOT / "plugins/agent_messaging_plugin/src", ROOT / "ananta/tests/core/actions", Path(__file__).resolve().parent):
    sys.path.insert(0, str(_path))

from generic_spawn_smoke import _error_code  # noqa: E402
from session_launch_fixture_support import finish_fixture, plugin_fixture  # noqa: E402
from session_start_supply_smoke import _limit, _model_policy, _supply_fixture  # noqa: E402

import agent_messaging_plugin  # noqa: E402
from agent_messaging_plugin import session_supply_start  # noqa: E402
from agent_messaging_plugin.plugin import AgentMessagingPlugin  # noqa: E402
from agent_messaging_plugin.schema import LIFECYCLE_SPAWNING, LIFECYCLE_TERMINATED, TABLE_MANAGED_SESSION, TABLE_MODEL_CELL_POLICY  # noqa: E402
from agent_messaging_plugin.session_launch_jobs import active_supply_operations, begin_supply_operation, end_supply_operation  # noqa: E402
from agent_messaging_plugin.session_launch_store import LAUNCH_TABLE, release_launch, reserve_launch  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import ManagedSessionSpec, managed_session_record, transition_lifecycle_state  # noqa: E402
from agent_messaging_plugin.session_supply_start import request_digest  # noqa: E402
from agent_messaging_plugin.session_supply_store import (  # noqa: E402
    TABLE_SESSION_SUPPLY_CLAIM,
    LaunchOwner,
    SupplyIdentity,
    abandon_unstarted,
    bind_launch_job,
    canonical_json,
    insert_started_claim_and_session,
    mark_launch_started,
    sha256_digest,
)

if TYPE_CHECKING:
    from generic_spawn_smoke import _Fixture

_ASKER = "graph-supplier-a"
_LABEL = "action-0001"
_INVOCATION = "inv:0001"
_REPLY_BLOCKS = {"contract", "kind", "supplier", "observed_at", "requested"}
_SPAWN_PARAMETERS = sorted(
    [
        "agent_runtime",
        "model",
        "effort",
        "workspace",
        "first_message",
        "label",
        "asker",
        "kind",
        "permission_mode",
        "allowed_tools",
        "allow_askuserquestion",
        "host",
        "visibility",
        "local_name",
        "report_by_seconds",
        "ends_when_done",  # Session completion is part of the generic spawn verb.
        "transport",
        "provider_env",
        "degraded_hooks_acknowledged",
        "spawned_by_instance_id",
    ]
)


def _params(fx: _Fixture, **overrides: object) -> dict[str, Any]:
    return fx.generic_params(**{"asker": _ASKER, "label": _LABEL, "invocation_digest": _INVOCATION, **overrides})


def _ensure(fx: _Fixture, **overrides: object) -> dict[str, Any]:
    """One ensure call through plugin dispatch, then wait for any launch it handed off."""
    envelope = fx.call("ensure_session", _params(fx, **overrides), caller=None)
    worker = fx.plugin._launch_jobs.future
    if worker is not None:
        worker.result(timeout=5)
    return envelope


def _data(envelope: dict[str, Any], kind: str) -> dict[str, Any]:
    assert envelope.get("action_status") == "completed", envelope
    data = cast(dict[str, Any], envelope["data"])
    assert data["kind"] == kind, data
    assert data["contract"] == "solet.session_supply.v1" and _REPLY_BLOCKS <= set(data), data
    return data


def _claims(fx: _Fixture) -> list[dict[str, Any]]:
    return fx.rows(TABLE_SESSION_SUPPLY_CLAIM)


def _effects(fx: _Fixture) -> tuple[int, int, int, int]:
    """Claims, managed_session rows, host spawn specs and launch jobs written so far."""
    return len(_claims(fx)), len(fx.rows(TABLE_MANAGED_SESSION)), len(fx.driver.specs), len(fx.rows("job"))


def _end(fx: _Fixture, instance: str) -> None:
    transition_lifecycle_state(cast(Any, fx.state), agent_instance_id=instance, from_state=LIFECYCLE_SPAWNING, to_state=LIFECYCLE_TERMINATED, directed_by="supply-smoke", reason="end the session")


def _fact_code(data: dict[str, Any]) -> str:
    return str(json.loads(data["fact"]["payload_canonical"])["code"])


def _solet() -> str | None:
    return os.environ.get("SOLET_NAME", "").strip() or None


def _check_first_reply(data: dict[str, Any], claim: dict[str, Any]) -> None:
    committed = data["committed"]
    requested = {"asker": _ASKER, "label": _LABEL, "invocation_digest": _INVOCATION, "request_digest": committed["request_digest"]}
    assert committed == {**requested, "decision": "started", "session_ref": claim["agent_instance_id"], "start_receipt": claim["id"]}, committed
    assert (data["requested"], data["already_started"], data["supplier"]) == (requested, False, {"solet": _solet(), "release": None}), data
    assert (str(committed["session_ref"])[:4], str(committed["start_receipt"])[:4]) == ("agi-", "ssc_"), committed


def _check_first_claim(fx: _Fixture, claim: dict[str, Any], at_spawn: list[dict[str, Any]]) -> None:
    """One row, spec and job; the claim recorded its start before the driver ran and holds the owner proof."""
    (row,) = fx.rows(TABLE_MANAGED_SESSION)
    observed = (
        _effects(fx),
        [(bool(seen.get("launch_started_at")), seen.get("launch_abandoned_at")) for seen in at_spawn],
        (claim["launch_owner_pid"], bool(str(claim["launch_owner_started"]).strip())),
        (claim["launch_job_id"], str(claim["launch_operation_id"])[:15]),
        (row["agent_instance_id"], row["asker"], row["label"], row["host_ref"]),
        (active_supply_operations(), fx.rows(LAUNCH_TABLE)),
    )
    expected = (
        (1, 1, 1, 1),
        [(True, None)],
        (os.getpid(), True),
        (fx.rows("job")[0]["id"], "session-supply-"),
        (claim["agent_instance_id"], _ASKER, _LABEL, "generic-smoke-ref-1"),
        (frozenset(), []),
    )
    assert observed == expected, (observed, expected)


def case_s01_first_admission() -> None:
    with _supply_fixture() as fx:
        at_spawn: list[dict[str, Any]] = []
        spawn = fx.driver.spawn

        def spawn_after_claim(spec: object) -> str:
            at_spawn.append(dict(_claims(fx)[0]) if _claims(fx) else {})
            return spawn(spec)

        with patch.object(fx.driver, "spawn", spawn_after_claim):
            data = _data(_ensure(fx), "acknowledged")
        (claim,) = _claims(fx)
        _check_first_reply(data, claim)
        _check_first_claim(fx, claim, at_spawn)


def case_s02_lost_reply() -> None:
    with _supply_fixture() as fx:
        first = _data(_ensure(fx), "acknowledged")
        before = _effects(fx)
        repeat = _data(_ensure(fx), "acknowledged")
        assert canonical_json(repeat["committed"]) == canonical_json(first["committed"]) and repeat["already_started"] is True, repeat
        assert _effects(fx) == before == (1, 1, 1, 1), _effects(fx)


def case_s03_restart_after_terminal() -> None:
    with _supply_fixture() as fx:
        first = _data(_ensure(fx), "acknowledged")
        _end(fx, str(first["committed"]["session_ref"]))
        finish_fixture(fx.plugin)
        fx.plugin = plugin_fixture(fx.state)  # a restarted solet over the same durable state
        before = _effects(fx)
        again = _data(_ensure(fx), "acknowledged")
        assert canonical_json(again["committed"]) == canonical_json(first["committed"]) and again["already_started"] is True, again
        assert _effects(fx) == before, (before, _effects(fx))
        # Contrast: session_start_supply_smoke T4 shows spawn_session starting a second instance here.


def case_s04_identity_proof() -> None:
    with _supply_fixture() as fx:
        first = _data(_ensure(fx), "acknowledged")
        before = _effects(fx)
        changed = _data(_ensure(fx, invocation_digest="inv:0002"), "conflicting")
        assert (changed["field"], changed["committed_value"], changed["observed_value"]) == ("invocation_digest", _INVOCATION, "inv:0002"), changed
        assert changed["committed"] == first["committed"] and changed["requested"]["invocation_digest"] == "inv:0002", changed
        model = _data(_ensure(fx, model="claude-other-model"), "conflicting")
        assert model["field"] == "request_digest" and model["committed_value"] == first["committed"]["request_digest"], model
        assert model["observed_value"] == model["requested"]["request_digest"] != model["committed_value"], model
        assert model["committed"] == first["committed"] and model["requested"]["invocation_digest"] == _INVOCATION, model
        assert _effects(fx) == before, (before, _effects(fx))


def _refused_then_same(fx: _Fixture, code: str, cure: Any, **overrides: object) -> tuple[int, int, int, int]:
    """A refused fact, then the same bytes once its cause is gone; returns the effects."""
    refused = _data(_ensure(fx, **overrides), "refused")
    fact = refused["fact"]
    assert _fact_code(refused) == code and fact["digest"] == sha256_digest(fact["payload_canonical"]), refused
    assert (fact["kind"], fact["fact_version"], fact["session_ref"]) == ("refused", 1, None), fact
    assert refused["committed"]["decision"] == "refused" and refused["committed"]["session_ref"] is None, refused
    assert refused["never_started"] == {"claim_id": fact["fact_id"], "session_allocated": False} == {"claim_id": refused["committed"]["start_receipt"], "session_allocated": False}, refused
    cure()
    again = _data(_ensure(fx, **overrides), "refused")
    assert canonical_json(again["fact"]) == canonical_json(fact) and canonical_json(again["committed"]) == canonical_json(refused["committed"]), again
    return _effects(fx)


def case_s05_refusal_definitive() -> None:
    with _supply_fixture() as fx:
        later = os.path.join(fx.workspace, "later")
        effects = _refused_then_same(fx, "generic_workspace_invalid", lambda: os.mkdir(later), workspace=later)
        assert effects == (1, 0, 0, 0), effects
    with _supply_fixture() as fx:
        _model_policy(fx)
        effects = _refused_then_same(fx, "model_off", lambda: fx.rows(TABLE_MODEL_CELL_POLICY)[0]["rules"].append({"id": "on-rule", "selector": {}, "enabled": True}))
        assert effects == (1, 0, 0, 0), effects
    with _supply_fixture() as fx:
        _limit(fx)
        holder = _data(_ensure(fx, label="first-action", invocation_digest="inv:first"), "acknowledged")
        effects = _refused_then_same(fx, "limit_reached", lambda: _end(fx, str(holder["committed"]["session_ref"])))
        assert effects == (2, 1, 1, 1), effects


def case_s06_busy() -> None:
    with _supply_fixture() as fx:
        holder = begin_supply_operation()
        reserve_launch(cast(Any, fx.state), holder)
        try:
            busy = _data(_ensure(fx), "pending")
            assert busy["reason"] == "launch_busy" and busy["detail"]["owner"]["operation_id"] == holder, busy
            assert set(busy) == {*_REPLY_BLOCKS, "reason", "detail"} and busy["requested"]["asker"] == _ASKER, busy
            assert _effects(fx) == (0, 0, 0, 0) and [row["operation_id"] for row in fx.rows(LAUNCH_TABLE)] == [holder], fx.rows(LAUNCH_TABLE)
            assert active_supply_operations() == {holder}, active_supply_operations()
        finally:
            release_launch(cast(Any, fx.state), holder, os.getpid())
            end_supply_operation(holder)
        admitted = _data(_ensure(fx), "acknowledged")
        repeat = _data(_ensure(fx), "acknowledged")
        assert (admitted["already_started"], repeat["already_started"]) == (False, True) and _effects(fx) == (1, 1, 1, 1), _effects(fx)


def case_s07_graph_one_unchanged() -> None:
    metadata = cast(Any, AgentMessagingPlugin.spawn_session_action)._platform_process_metadata
    assert sorted(metadata.parameters) == _SPAWN_PARAMETERS and metadata.is_async is True, sorted(metadata.parameters)
    assert sorted(metadata.return_value_schema.properties) == ["job_id", "status"], metadata.return_value_schema.properties
    with _supply_fixture() as fx:
        receipt = fx.call("spawn_session", fx.generic_params(asker="graph-one", label="graph-one-label"), caller=None)
        assert receipt["action_status"] == "completed" and receipt["data"]["job_id"] and "kind" not in receipt["data"], receipt
        fx.plugin._launch_jobs.future.result(timeout=5)
        assert _claims(fx) == [] and len(fx.rows(TABLE_MANAGED_SESSION)) == 1, fx.rows(TABLE_MANAGED_SESSION)


def case_s08_secrets() -> None:
    secret = "sk-supply-smoke-" + "7" * 24
    with _supply_fixture() as fx:
        _data(_ensure(fx, provider_env={"ANTHROPIC_BASE_URL": secret}), "acknowledged")
        first_message = str(fx.generic_params()["first_message"])
        stored = json.dumps([_claims(fx), fx.rows("job"), fx.rows("job_payload")], default=str, ensure_ascii=False)
        assert secret not in stored and first_message not in stored and "Read the task file" not in stored, "a secret or the first message text was stored"
        manager = fx.plugin._try_acquire_async_job_manager()
        request = manager.get_job_payload(str(fx.rows("job")[0]["id"]), "request")["data"]["payload"]
        parameters = cast(dict[str, Any], request["parameters"])
        assert "provider_env" not in parameters and "first_message" not in parameters, parameters
        assert parameters["first_message_sha256"] == hashlib.sha256(first_message.encode("utf-8")).hexdigest(), parameters
        assert secret in json.dumps(fx.driver.specs[0], default=str), "the overlay must still reach the host in process"


def _digest_vector() -> tuple[dict[str, Any], str]:
    base: dict[str, Any] = {"agent_runtime": "claude_code", "model": "m", "effort": "high", "workspace": "/w", "first_message": "hello", "asker": "a", "label": "l"}
    literal = {
        "spec": "solet.session_supply.request.v1",
        **dict.fromkeys(("kind", "host", "visibility", "local_name", "permission_mode", "transport"), ""),
        "agent_runtime": "claude_code",
        "model": "m",
        "effort": "high",
        "workspace": "/w",
        "asker": "a",
        "label": "l",
        "first_message_sha256": hashlib.sha256(b"hello").hexdigest(),
        "allowed_tools": None,
        "allow_askuserquestion": False,
        "degraded_hooks_acknowledged": False,
        "report_by_seconds": 0,
        "provider_env_keys": [],
    }
    text = json.dumps(literal, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return base, "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


_DIGEST_CHANGES: dict[str, object] = {
    "agent_runtime": "codex",
    "model": "m2",
    "effort": "low",
    "workspace": "/w2",
    "kind": "k",
    "host": "tmux",
    "visibility": "visible",
    "local_name": "n",
    "permission_mode": "p",
    "transport": "watch",
    "first_message": "hello!",
    "asker": "b",
    "label": " l",
    "allowed_tools": [],
    "allow_askuserquestion": True,
    "degraded_hooks_acknowledged": True,
    "report_by_seconds": 30,
    "provider_env": {"K": "v"},
}
_INVALID_REQUESTS: tuple[dict[str, object], ...] = (
    {"invocation_digest": "has space"},
    {"invocation_digest": "x" * 129},
    {"invocation_digest": "caf\u00e9"},
    {"label": "  "},
    {"report_by_seconds": "30"},
)


def _check_digest_rules() -> None:
    """The literal vector, the equal normalizations, and every field that must change the digest."""
    base, expected = _digest_vector()
    digest = request_digest(base)
    same = [
        {**base, **dict.fromkeys(("kind", "host", "visibility", "local_name", "permission_mode", "transport"), "")},
        {**base, "allow_askuserquestion": False, "degraded_hooks_acknowledged": False, "report_by_seconds": 0, "provider_env": {}},
        {**base, "asker": "  a \t"},
    ]
    tools = request_digest({**base, "allowed_tools": ["a", "b"]})
    env = request_digest({**base, "provider_env": {"K": "one"}})
    observed = (
        digest,
        [request_digest(fields) for fields in same],
        (request_digest({**base, "allowed_tools": ["b", "a", "a"]}) == tools, tools != digest),
        (request_digest({**base, "provider_env": {"K": "two"}}) == env, env != digest),
        [name for name, value in _DIGEST_CHANGES.items() if request_digest({**base, name: value}) == digest],
    )
    assert observed == (expected, [expected] * 3, (True, True), (True, True), []), observed


def _check_invalid_requests() -> None:
    with _supply_fixture() as fx:
        replies = [fx.call("ensure_session", _params(fx, **bad), caller=None) for bad in _INVALID_REQUESTS]
        observed = [(reply["action_status"], _error_code(reply), reply["data"]["kind"], reply["data"]["requested"]["request_digest"]) for reply in replies]
        assert observed == [("failed", "session_supply_request_invalid", "failure", None)] * len(_INVALID_REQUESTS), observed
        assert (_effects(fx), active_supply_operations()) == ((0, 0, 0, 0), frozenset()), _effects(fx)


def case_s09_digest_normalization() -> None:
    _check_digest_rules()
    _check_invalid_requests()


def _direct_claim(fx: _Fixture, label: str) -> str:
    identity = SupplyIdentity(_ASKER, label, _INVOCATION, "sha256:direct", "", "supply-smoke")
    row = managed_session_record(ManagedSessionSpec(agent_instance_id=f"agi-{label}", host="tmux", asker=_ASKER, label=label, agent_runtime="claude_code"))
    claim = insert_started_claim_and_session(cast(Any, fx.state), identity, LaunchOwner(f"session-supply-{'0' * 32}", os.getpid(), "token"), row)
    return str(claim["id"])


def _claim(fx: _Fixture, claim_id: str) -> dict[str, Any]:
    return next(row for row in _claims(fx) if row["id"] == claim_id)


def _check_fence_orders(fx: _Fixture, state: Any) -> None:
    """Abandon first: nothing later moves the claim. Mark first: abandon updates nothing."""
    abandoned, started = _direct_claim(fx, "fenced"), _direct_claim(fx, "marked")
    first = (abandon_unstarted(state, abandoned), bind_launch_job(state, abandoned, "job-a"))
    fenced = canonical_json(_claim(fx, abandoned))
    after_fence = (abandon_unstarted(state, abandoned), mark_launch_started(state, abandoned), bind_launch_job(state, abandoned, "job-b"))
    unchanged = canonical_json(_claim(fx, abandoned)) == fenced
    marked_order = (mark_launch_started(state, started), abandon_unstarted(state, started), mark_launch_started(state, started))
    marked = _claim(fx, started)
    observed = (first, after_fence, unchanged, marked_order, bool(marked["launch_started_at"]), marked.get("launch_abandoned_at"))
    assert observed == ((True, True), (False, False, False), True, (True, False, False), True, None), observed


def case_s10_set_once_guards() -> None:
    with _supply_fixture() as fx:
        _data(_ensure(fx), "acknowledged")
        state = cast(Any, fx.state)
        claim_id = str(_claims(fx)[0]["id"])
        before = canonical_json(_claim(fx, claim_id))
        second = (bind_launch_job(state, claim_id, "job-second"), mark_launch_started(state, claim_id), abandon_unstarted(state, claim_id))
        assert (second, canonical_json(_claim(fx, claim_id))) == ((False, False, False), before), second
        _check_fence_orders(fx, state)


def case_s11_unproven_owner() -> None:
    with _supply_fixture() as fx, patch.object(session_supply_start, "_own_start_token", return_value=""):
        pending = _data(_ensure(fx), "pending")
        assert pending["reason"] == "launch_owner_unproven" and "committed" not in pending, pending
        assert _effects(fx) == (0, 0, 0, 0) and fx.rows(LAUNCH_TABLE) == [] and active_supply_operations() == frozenset(), _effects(fx)


def case_s12_supplier_workspace_provenance() -> None:
    metadata = cast(Any, AgentMessagingPlugin.ensure_session)._platform_process_metadata
    assert "supplier_workspace" not in metadata.parameters, metadata.parameters
    context = {"session_id": "supply-policy-smoke", "flow_id": "supply-policy-start"}
    with _supply_fixture() as fx:
        params = _params(fx)
        path = Path(params["workspace"]).resolve()
        serialized = {**context, "supplier_workspace": str(path)}
        earlier = _data(fx.plugin.ensure_session({**params, "supplier_workspace": str(path)}, serialized), "acknowledged")
        fx.plugin._launch_jobs.future.result(timeout=5)
        assert "supplier_workspace" not in fx.driver.specs[0], fx.driver.specs
        supplied = {**context, "supplier_workspace": path}
        replay = _data(fx.plugin.ensure_session(params, supplied), "acknowledged")
        assert replay["already_started"] is True and replay["committed"] == earlier["committed"], replay
        assert _effects(fx) == (1, 1, 1, 1), _effects(fx)

        params = _params(fx, label="new-supplier-workspace")
        started = _data(fx.plugin.ensure_session(params, supplied), "acknowledged")
        fx.plugin._launch_jobs.future.result(timeout=5)
        assert started["requested"]["request_digest"] == request_digest(params), started
        assert fx.driver.specs[1]["supplier_workspace"] == path, fx.driver.specs


def main() -> int:
    assert Path(str(agent_messaging_plugin.__file__)).resolve().is_relative_to(ROOT), "lane source provenance"
    cases = (
        case_s01_first_admission,
        case_s02_lost_reply,
        case_s03_restart_after_terminal,
        case_s04_identity_proof,
        case_s05_refusal_definitive,
        case_s06_busy,
        case_s07_graph_one_unchanged,
        case_s08_secrets,
        case_s09_digest_normalization,
        case_s10_set_once_guards,
        case_s11_unproven_owner,
        case_s12_supplier_workspace_provenance,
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
