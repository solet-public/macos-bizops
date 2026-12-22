#!/usr/bin/env python3
"""``submit_session_output`` and ``read_session_supply`` (solet.session_supply.v1, terminal half) on in-memory state.

Cases R01 to R05 and R08 to R10. The plugin runs over the launch fixture's in-memory
state with a recording host driver standing in for the default tmux host; sessions are
admitted through ``ensure_session`` and every call goes through the platform's
plugin-method dispatch, the caller identity carried as the server-derived trigger field.
No database, real host, register or git is used.

The in-memory store enforces no unique key, so the forced insert races (R06) and the
orphan proof and fence cases (R07) run only in ``session_supply_result_pg_smoke.py``.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/session_supply_result_smoke.py
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
for _path in (ROOT / "ananta/src", ROOT / "plugins/agent_messaging_plugin/src", ROOT / "ananta/tests/core/actions", Path(__file__).resolve().parent):
    sys.path.insert(0, str(_path))

from generic_spawn_smoke import _error_code  # noqa: E402
from session_launch_fixture_support import finish_fixture, plugin_fixture  # noqa: E402
from session_start_supply_smoke import _supply_fixture  # noqa: E402

import agent_messaging_plugin  # noqa: E402
from agent_messaging_plugin import session_supply_result  # noqa: E402
from agent_messaging_plugin.asker_change_signal import asker_change_signal  # noqa: E402
from agent_messaging_plugin.schema import LIFECYCLE_TERMINATED, TABLE_MANAGED_SESSION, TABLE_SESSION_TRANSITION  # noqa: E402
from agent_messaging_plugin.session_end import end_session_record, on_host_session_closed  # noqa: E402
from agent_messaging_plugin.session_end_reason import FINISHED  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import persist_session_liveness, read_managed_session  # noqa: E402
from agent_messaging_plugin.session_output_store import TABLE_SESSION_OUTPUT_FACT  # noqa: E402
from agent_messaging_plugin.session_supply_result import MAX_OUTPUT_BYTES, CallIdentity  # noqa: E402
from agent_messaging_plugin.session_supply_store import canonical_json  # noqa: E402

if TYPE_CHECKING:
    from generic_spawn_smoke import _Fixture

_ASKER = "graph-supplier-r"
_LABEL = "action-r-0001"
_INVOCATION = "inv:r-0001"
_BASE = {"contract", "kind", "supplier", "observed_at", "requested"}
_OUTPUT = {"answer": 42, "notes": "café ✓", "items": [3, 1, 2]}


def _ensure(fx: _Fixture, **overrides: object) -> dict[str, Any]:
    """Admit one session through ensure_session and wait for its launch; returns the reply data."""
    params = fx.generic_params(**{"asker": _ASKER, "label": _LABEL, "invocation_digest": _INVOCATION, **overrides})
    envelope = fx.call("ensure_session", params, caller=None)
    worker = fx.plugin._launch_jobs.future
    if worker is not None:
        worker.result(timeout=5)
    assert envelope.get("action_status") == "completed", envelope
    return cast(dict[str, Any], envelope["data"])


def _started(fx: _Fixture, **overrides: object) -> str:
    data = _ensure(fx, **overrides)
    assert data["kind"] == "acknowledged", data
    return str(data["committed"]["session_ref"])


def _submit(fx: _Fixture, output: object, caller: str | None) -> dict[str, Any]:
    return fx.call("submit_session_output", {"output": output}, caller=caller)


def _read(fx: _Fixture, session_ref: str, **overrides: object) -> dict[str, Any]:
    params = {"asker": _ASKER, "label": _LABEL, "invocation_digest": _INVOCATION, "agent_instance_id": session_ref, **overrides}
    return fx.call("read_session_supply", params, caller=None)


def _data(envelope: dict[str, Any], kind: str) -> dict[str, Any]:
    assert envelope.get("action_status") == "completed", envelope
    data = cast(dict[str, Any], envelope["data"])
    assert data["kind"] == kind, data
    assert data["contract"] == "solet.session_supply.v1" and {"contract", "kind", "supplier", "observed_at"} <= set(data), data
    return data


def _failure(envelope: dict[str, Any], code: str) -> dict[str, Any]:
    assert envelope.get("action_status") == "failed" and _error_code(envelope) == code, envelope
    return cast(dict[str, Any], envelope["data"])


def _facts(fx: _Fixture) -> list[dict[str, Any]]:
    return fx.rows(TABLE_SESSION_OUTPUT_FACT)


def _end(fx: _Fixture, instance: str) -> None:
    """The durable ledger end: one compare-and-set through end_session_record."""
    row = read_managed_session(cast(Any, fx.state), instance)
    assert end_session_record(cast(Any, fx.state), row, why="supply result smoke end", observation=None, directed_by="supply-result-smoke", reason_kind=FINISHED), row


def _pinned(data: dict[str, Any]) -> str:
    """The bytes an exact re-read must repeat: the fact, the stored claim and the echo."""
    return canonical_json({"fact": data["fact"], "committed": data["committed"], "requested": data["requested"]})


def _requested(session_ref: str) -> dict[str, object]:
    return {"asker": _ASKER, "label": _LABEL, "invocation_digest": _INVOCATION, "session_ref": session_ref}


def _check_full_echo(data: dict[str, Any], session_ref: str) -> None:
    committed = data["committed"]
    assert data["requested"] == _requested(session_ref), data["requested"]
    assert set(committed) == {"asker", "label", "invocation_digest", "request_digest", "decision", "session_ref", "start_receipt"}, committed
    assert (committed["asker"], committed["label"], committed["invocation_digest"], committed["decision"], committed["session_ref"]) == (_ASKER, _LABEL, _INVOCATION, "started", session_ref), committed
    assert str(committed["start_receipt"]).startswith("ssc_") and str(committed["request_digest"]).startswith("sha256:"), committed


def _check_live_submit(fx: _Fixture, session_ref: str) -> dict[str, Any]:
    receipt = _data(_submit(fx, _OUTPUT, session_ref), "output_recorded")
    assert (receipt["session_ref"], receipt["replayed"], receipt["fact_version"], str(receipt["fact_id"])[:4]) == (session_ref, False, 1, "sof_"), receipt
    live = _data(_read(fx, session_ref), "not_terminal")
    assert "fact" not in live and (live["lifecycle_state"], live["host_ref"]) == ("spawning", "generic-smoke-ref-1") and live["launch_started_at"], live
    _check_full_echo(live, session_ref)
    return receipt


def case_r01_output_after_durable_end() -> None:
    with _supply_fixture() as fx:
        session_ref = _started(fx)
        receipt = _check_live_submit(fx, session_ref)
        _end(fx, session_ref)
        first = _data(_read(fx, session_ref), "terminal")
        fact = first["fact"]
        _check_full_echo(first, session_ref)
        expected_digest = "sha256:" + hashlib.sha256(fact["payload_canonical"].encode("utf-8")).hexdigest()
        observed = (fact["kind"], fact["fact_id"], fact["digest"], fact["payload_canonical"], fact["session_ref"], json.loads(fact["evidence"]))
        assert observed == ("output", receipt["fact_id"], expected_digest, canonical_json(_OUTPUT), session_ref, {"caller_instance_id": session_ref, "lifecycle_state_at_submit": "spawning"}), observed
        assert receipt["digest"] == expected_digest and fact["recorded_by"] == session_ref, (receipt, fact)
        repeats = [_pinned(_data(_read(fx, session_ref), "terminal")) for _ in range(2)]
        finish_fixture(fx.plugin)
        fx.plugin = plugin_fixture(fx.state)  # a new plugin instance over the same durable state
        restarted = _pinned(_data(_read(fx, session_ref), "terminal"))
        assert [*repeats, restarted] == [_pinned(first)] * 3 and len(_facts(fx)) == 1, (repeats, restarted)


def case_r02_resubmit_replay_and_conflict() -> None:
    with _supply_fixture() as fx:
        session_ref = _started(fx)
        first = _data(_submit(fx, _OUTPUT, session_ref), "output_recorded")
        again = _data(_submit(fx, {"items": [3, 1, 2], "answer": 42, "notes": "café ✓"}, session_ref), "output_recorded")
        assert (again["fact_id"], again["digest"], again["replayed"]) == (first["fact_id"], first["digest"], True), again
        stored = canonical_json(_facts(fx))
        conflict = _failure(_submit(fx, {"answer": 43}, session_ref), "session_output_conflict")
        assert conflict["committed"] == {"kind": "output", "fact_id": first["fact_id"], "digest": first["digest"]} and conflict["session_ref"] == session_ref, conflict
        assert canonical_json(_facts(fx)) == stored and len(_facts(fx)) == 1, _facts(fx)


def case_r03_proved_no_output() -> None:
    with _supply_fixture() as fx:
        session_ref = _started(fx)
        _end(fx, session_ref)
        first = _data(_read(fx, session_ref), "terminal")
        fact = first["fact"]
        evidence = json.loads(fact["evidence"])
        row = read_managed_session(cast(Any, fx.state), session_ref)
        (audit,) = [item for item in fx.rows(TABLE_SESSION_TRANSITION) if item["agent_instance_id"] == session_ref and item["to_state"] == LIFECYCLE_TERMINATED]
        expected = {"lifecycle_state": "terminated", "end_reason": "finished", "last_transition_at": row["last_transition_at"], "directed_by": "supply-result-smoke", "transition_audit_id": audit["id"]}
        assert (fact["kind"], evidence, fact["payload_canonical"]) == ("no_output", expected, fact["evidence"]), fact
        assert fact["digest"] == "sha256:" + hashlib.sha256(fact["payload_canonical"].encode("utf-8")).hexdigest(), fact
        repeats = [_pinned(_data(_read(fx, session_ref), "terminal")) for _ in range(2)]
        assert repeats == [_pinned(first)] * 2, repeats
        stored = canonical_json(_facts(fx))
        late = _failure(_submit(fx, _OUTPUT, session_ref), "session_ended")
        assert late["session_ref"] == session_ref and canonical_json(_facts(fx)) == stored and len(_facts(fx)) == 1, late


def _hints(fx: _Fixture, session_ref: str) -> None:
    """Host-only exit hints: a dead host observation and an end notice the exact check does not confirm."""
    persist_session_liveness(cast(Any, fx.state), agent_instance_id=session_ref, liveness="dead", detail="smoke: host observed gone", observed_at=datetime.now(UTC))
    notice = on_host_session_closed(cast(Any, fx.state), host="tmux", host_ref="generic-smoke-ref-1", directed_by="supply-result-smoke", tmux=["/fake/tmux"])
    assert notice["ended"] == [] and notice["present"] == [session_ref], notice


def case_r04_live_and_hints_do_not_settle() -> None:
    with _supply_fixture() as fx:
        session_ref = _started(fx)
        before = _data(_read(fx, session_ref), "not_terminal")
        assert "fact" not in before and _facts(fx) == [], before
        _hints(fx, session_ref)
        hinted = _data(_read(fx, session_ref), "not_terminal")
        assert "fact" not in hinted and _facts(fx) == [] and hinted["lifecycle_state"] == "spawning", hinted
        _data(_submit(fx, _OUTPUT, session_ref), "output_recorded")
        _hints(fx, session_ref)
        with_output = _data(_read(fx, session_ref), "not_terminal")
        assert "fact" not in with_output and [row["kind"] for row in _facts(fx)] == ["output"], with_output
        assert read_managed_session(cast(Any, fx.state), session_ref)["lifecycle_state"] == "spawning", "a hint ended the ledger"


def _check_identity_conflicts(fx: _Fixture, session_ref: str) -> None:
    wrong_digest = _data(_read(fx, session_ref, invocation_digest="inv:other"), "conflicting")
    assert (wrong_digest["field"], wrong_digest["committed_value"], wrong_digest["observed_value"]) == ("invocation_digest", _INVOCATION, "inv:other"), wrong_digest
    assert wrong_digest["requested"] == {**_requested(session_ref), "invocation_digest": "inv:other"} and wrong_digest["committed"]["session_ref"] == session_ref, wrong_digest
    wrong_session = _data(_read(fx, "agi-not-this-one"), "conflicting")
    assert (wrong_session["field"], wrong_session["committed_value"], wrong_session["observed_value"]) == ("session_ref", session_ref, "agi-not-this-one"), wrong_session
    assert wrong_session["requested"] == _requested("agi-not-this-one") and wrong_session["committed"] == wrong_digest["committed"], wrong_session
    assert "fact" not in wrong_digest and "fact" not in wrong_session and _facts(fx) == [], _facts(fx)


def _check_unclaimed_refused_missing(fx: _Fixture, session_ref: str) -> None:
    unclaimed = _data(_read(fx, session_ref, label="never-ensured"), "not_claimed")
    assert set(unclaimed) == _BASE and unclaimed["requested"] == {**_requested(session_ref), "label": "never-ensured"}, unclaimed
    refused = _ensure(fx, label="refused-label", workspace=os.path.join(fx.workspace, "absent"))
    assert refused["kind"] == "refused", refused
    with patch.object(session_supply_result, "read_managed_session", side_effect=AssertionError("a refused read must read no session")):
        read = _data(_read(fx, "agi-anything", label="refused-label"), "refused")
    assert canonical_json([read["fact"], read["committed"], read["never_started"]]) == canonical_json([refused["fact"], refused["committed"], refused["never_started"]]), read
    fx.state.rows[TABLE_MANAGED_SESSION] = [row for row in fx.rows(TABLE_MANAGED_SESSION) if row["agent_instance_id"] != session_ref]
    missing = _data(_read(fx, session_ref), "conflicting")
    assert (missing["field"], missing["committed_value"], missing["observed_value"]) == ("session_row_missing", session_ref, None), missing
    blank = _failure(_read(fx, "  ", label=""), "session_supply_request_invalid")
    assert blank["requested"] == {**_requested("  "), "label": ""} and _facts(fx) == [], blank


def case_r05_exact_identity() -> None:
    with _supply_fixture() as fx:
        session_ref = _started(fx)
        _end(fx, session_ref)
        _check_identity_conflicts(fx, session_ref)
        _check_unclaimed_refused_missing(fx, session_ref)


def case_r08_hints_carry_no_authority() -> None:
    with _supply_fixture() as fx:
        session_ref = _started(fx)
        token = asker_change_signal.read_token(_ASKER)
        _hints(fx, session_ref)
        assert _facts(fx) == [], _facts(fx)
        hinted = asker_change_signal.read_token(_ASKER)
        _data(_submit(fx, _OUTPUT, session_ref), "output_recorded")
        after = asker_change_signal.read_token(_ASKER)
        assert after["epoch"] == token["epoch"] and after["counter"] > hinted["counter"] >= token["counter"], (token, hinted, after)
        _data(_submit(fx, _OUTPUT, session_ref), "output_recorded")
        assert asker_change_signal.read_token(_ASKER) == after, "a replay that wrote nothing must not wake readers"


def _without_read_time(value: object) -> object:
    """Drop the one field every session_status read re-observes (measured: two reads differ only there)."""
    if isinstance(value, dict):
        return {key: _without_read_time(item) for key, item in cast(dict[str, object], value).items() if key != "host_liveness_observed_at"}
    if isinstance(value, list):
        return [_without_read_time(item) for item in cast(list[object], value)]
    return value


def _graph_one_views(fx: _Fixture, instance: str) -> tuple[str, int]:
    """session_status and list_sessions without read-time fields, and the asker's change counter apart."""
    status = fx.call("session_status", {"agent_instance_id": instance}, caller=None)
    listed = fx.call("list_sessions", {"asker": "graph-one"}, caller=None)
    assert status["action_status"] == "completed" and listed["action_status"] == "completed", (status, listed)
    assert "host_liveness_observed_at" in status["data"], "the dropped read-time field must exist to be dropped"
    sessions = {key: value for key, value in cast(dict[str, Any], listed["data"]).items() if key != "change_token"}
    return canonical_json(_without_read_time([status["data"], sessions])), int(listed["data"]["change_token"]["counter"])


def case_r09_graph_one_unchanged() -> None:
    with _supply_fixture() as fx:
        receipt = fx.call("spawn_session", fx.generic_params(asker="graph-one", label="graph-one-label"), caller=None)
        assert receipt["action_status"] == "completed", receipt
        fx.plugin._launch_jobs.future.result(timeout=5)
        (row,) = fx.rows(TABLE_MANAGED_SESSION)
        instance = str(row["agent_instance_id"])
        before, counter = _graph_one_views(fx, instance)
        _data(_submit(fx, {"graph_one": True}, instance), "output_recorded")
        unclaimed = _data(fx.call("read_session_supply", {"asker": "graph-one", "label": "graph-one-label", "invocation_digest": "inv:any", "agent_instance_id": instance}, caller=None), "not_claimed")
        # The output insert is a hint to the asker's waiters (R08); everything the views report is unchanged.
        assert _graph_one_views(fx, instance) == (before, counter + 1) and set(unclaimed) == _BASE, "session_status or list_sessions changed for an unclaimed session"
        assert fx.rows("session_supply_claim") == [] and len(fx.rows(TABLE_MANAGED_SESSION)) == 1, fx.rows("session_supply_claim")


def _check_output_bounds(fx: _Fixture, session_ref: str) -> None:
    state = cast(Any, fx.state)
    call = CallIdentity(session_ref, "smoke:bounds")
    supplier: dict[str, str | None] = {"solet": None, "release": None}
    limit_text = "a" * (MAX_OUTPUT_BYTES - len(canonical_json({"x": ""})))
    for bad, code in (([1, 2], "session_output_invalid"), ({"x": float("nan")}, "session_output_invalid"), ({"x": limit_text + "a"}, "session_output_too_large")):
        try:
            session_supply_result.submit_session_output(state, supplier, bad, call)
        except session_supply_result.SupplyFailure as exc:
            assert exc.code == code, (exc.code, code)
        else:
            raise AssertionError(f"{code} was not raised")
    assert _facts(fx) == [], _facts(fx)
    at_limit = session_supply_result.submit_session_output(state, supplier, {"x": limit_text}, call)
    assert at_limit["kind"] == "output_recorded" and len(_facts(fx)[0]["payload_canonical"].encode("utf-8")) == MAX_OUTPUT_BYTES, at_limit


def case_r10_caller_identity() -> None:
    with _supply_fixture() as fx:
        session_ref = _started(fx)
        blank = _failure(_submit(fx, _OUTPUT, None), "session_output_caller_unknown")
        assert blank["session_ref"] is None and _facts(fx) == [], blank
        unknown = _failure(_submit(fx, _OUTPUT, "agi-no-such-session"), "session_not_found")
        assert unknown["session_ref"] == "agi-no-such-session" and _facts(fx) == [], unknown
        _check_output_bounds(fx, session_ref)
    with _supply_fixture() as fx:
        session_ref = _started(fx)
        passed = _data(_submit(fx, _OUTPUT, session_ref), "output_recorded")
        assert passed["session_ref"] == session_ref and [row["recorded_by"] for row in _facts(fx)] == [session_ref], passed


def main() -> int:
    assert Path(str(agent_messaging_plugin.__file__)).resolve().is_relative_to(ROOT), "lane source provenance"
    cases = (
        case_r01_output_after_durable_end,
        case_r02_resubmit_replay_and_conflict,
        case_r03_proved_no_output,
        case_r04_live_and_hints_do_not_settle,
        case_r05_exact_identity,
        case_r08_hints_carry_no_authority,
        case_r09_graph_one_unchanged,
        case_r10_caller_identity,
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
