#!/usr/bin/env python3
"""Exercise expiring refusal rules through the managed session-end and admission paths."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from uuid import uuid4

from _real_state_fake import RealShapeState
from model_cell_enablement_smoke import NS, cell, change, model_cell, typed

from agent_messaging_plugin import model_cell_enablement as policy
from agent_messaging_plugin import session_end
from agent_messaging_plugin.host_end_notice import HostObservation
from agent_messaging_plugin.model_kind_rule_layer import NoRuleServesError, select_model_cell_for_kind
from agent_messaging_plugin.schema import TABLE_MANAGED_SESSION, TABLE_MODEL_CAPABILITY_CELL
from agent_messaging_plugin.session_claude_mapping_store import upsert_session_claude_mapping
from agent_messaging_plugin.session_end_reason import FINISHED, REFUSED_BY_PROVIDER
from agent_messaging_plugin.session_lifecycle_store import ManagedSessionSpec, insert_managed_session, read_managed_session
from agent_messaging_plugin.session_lifecycle_verbs import SpawnSessionRequest, StartRefusal, validate_spawn_admission

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

NOW = datetime(2026, 11, 25, 12, tzinfo=UTC)
RESET = NOW + timedelta(hours=1)
NEXT_RESET = NOW + timedelta(hours=2)
RUNTIME = "claude_code"
PROVIDER = "anthropic"
WINDOW = "seven_day"
SELECTOR = {"runtime": RUNTIME, "provider": PROVIDER}
RULE_ID = "provider-refusal-" + sha256(b"claude_code\0anthropic\0seven_day").hexdigest()[:16]
CLAUDE_ID = "12345678-1234-1234-1234-123456789abc"
MODEL = "claude-sonnet-5-5"
HOST_REF = "fixture-host"

# Sanitized records from fixture SHA-256 c4e66276ce25a241df9788840ced706062d16e69560005c59496b733315a0f2d.
# Weekly 308, allowance 444, clock text 1915, no-reset Fable 708, throttle 1286, billing 20.
WEEKLY = {"type": "assistant", "uuid": "fixture-record", "error": "rate_limit", "apiError": "usage_limit_reached"}
MODEL_ALLOWANCE = {**WEEKLY, "apiError": "model_requires_usage_credits"}
CLOCK_TEXT = {"type": "assistant", "uuid": "fixture-clock-text", "error": "rate_limit"}
NO_RESET = {**CLOCK_TEXT, "uuid": "fixture-no-reset"}
THROTTLE = {**CLOCK_TEXT, "uuid": "fixture-throttle"}
BILLING = {**CLOCK_TEXT, "uuid": "fixture-billing", "error": "billing_error"}
RECOVERED = {"type": "assistant", "uuid": "fixture-recovery"}


def weekly(reset: datetime = RESET, **changes: object) -> dict[str, object]:
    return {**WEEKLY, "apiErrorParams": {"rate_limit_info": {"rateLimitType": WINDOW, "resetsAt": int(reset.timestamp()), "isUsingOverage": False, **changes}}}


def projects(home: Path) -> Path:
    return home / ".claude" / "projects"


def transcript(home: Path, *records: Mapping[str, object]) -> Path:
    project = projects(home) / "fixture-project"
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{CLAUDE_ID}.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def finish(state: RealShapeState, home: Path, *, now: datetime = NOW, host_notice: bool = False, runtime: str = RUNTIME, mapped: bool = True, home_value: str | None = None) -> str:
    interface = typed(state)
    instance = f"agi-provider-refusal-{uuid4().hex}"
    insert_managed_session(interface, ManagedSessionSpec(agent_instance_id=instance, host="tmux", agent_runtime=runtime, session_origin="spawned"))
    if mapped:
        upsert_session_claude_mapping(interface, agent_instance_id=instance, claude_session_id=CLAUDE_ID, captured_at=now.isoformat(), capture_source="hook:startup")
    env = {"HOME": str(home) if home_value is None else home_value}
    with patch.dict(os.environ, env, clear=home_value is not None), patch.object(session_end, "datetime", wraps=datetime) as clock:
        clock.now.return_value = now
        if host_notice:
            state.update_state(NS, {"table": TABLE_MANAGED_SESSION, "filters": {"agent_instance_id": instance}}, {"host_ref": HOST_REF})
            with patch.object(session_end, "observe_host", return_value=HostObservation("gone", "fixture host gone")):
                result = session_end.on_host_session_closed(interface, host="tmux", host_ref=HOST_REF, directed_by="fixture")
            assert result["ended"] == [instance]
        else:
            result = session_end.end_reported_session(interface, agent_instance_id=instance, reason="fixture", outcome=FINISHED, directed_by="fixture")
            assert result["ended"]
    return str(read_managed_session(interface, instance)["end_reason"])


def configured_cell(state: RealShapeState) -> None:
    stamp = NOW.isoformat()
    state.write_state(NS, {"table": TABLE_MODEL_CAPABILITY_CELL, "record": {**cell(MODEL, runtime=RUNTIME), "measured_at": stamp, "accepted_at": stamp}})


def rules(state: RealShapeState) -> list[dict[str, Any]]:
    return policy.read_model_cell_policy(typed(state))["rules"]


def ids(state: RealShapeState) -> list[str]:
    return [rule["id"] for rule in rules(state)]


def enabled_by(state: RealShapeState, now: datetime = NOW) -> tuple[bool, str]:
    return policy.decision(policy.read_policy(typed(state)), model_cell(state, MODEL), now=now)


def spawn_rule(state: RealShapeState, home: Path, now: datetime) -> str:
    request = SpawnSessionRequest(agent_runtime=RUNTIME, model=MODEL, effort="medium", workspace=str(home), first_message="fixture", host="synthetic")
    with patch.object(policy, "_now", return_value=now):
        _, _, _, admitted = validate_spawn_admission(typed(state), request)
    return str(admitted["rule"])


def select(state: RealShapeState, now: datetime) -> dict[str, Any]:
    return select_model_cell_for_kind(
        typed(state),
        {"kind": "fix", "runtime": RUNTIME, "required_score": 40, "pin": {"runtime": RUNTIME, "model": MODEL, "effort": "medium"}, "pin_basis": "fixture"},
        now=now,
    )


def p1(home: Path) -> None:
    state = RealShapeState()
    configured_cell(state)
    # The reader skips a leading fragment of a record larger than its tail budget.
    transcript(home, {"type": "user", "message": "x" * 1024 * 1024}, weekly())
    assert finish(state, home, host_notice=True) == REFUSED_BY_PROVIDER, "P1: final Claude refusal should type the managed host end"
    [rule] = rules(state)
    assert rule["id"] == RULE_ID and rule["enabled"] is False and rule["selector"] == SELECTOR
    assert rule["ends_at"] == RESET.isoformat() and rule["words"] == f"anthropic seven_day exhausted; resets {RESET.isoformat()} (written by the solet)"
    assert model_cell(state, MODEL)["enabled"] is True


def p2(home: Path) -> None:
    state = RealShapeState()
    transcript(home, weekly())
    assert finish(state, home) == REFUSED_BY_PROVIDER
    with patch.object(policy, "_now", return_value=NOW):
        before = policy.read_model_cell_policy(typed(state))
        assert finish(state, home) == REFUSED_BY_PROVIDER
        assert policy.read_model_cell_policy(typed(state)) == before
    assert ids(state) == [RULE_ID]


def p3(home: Path) -> None:
    state = RealShapeState()
    configured_cell(state)
    transcript(home, weekly())
    assert finish(state, home) == REFUSED_BY_PROVIDER
    try:
        spawn_rule(state, home, NOW)
    except StartRefusal as exc:
        assert exc.code == "model_off" and exc.data["rule"] == RULE_ID
    else:
        raise AssertionError("P3: active rule should refuse generic spawn")
    assert_pin_refused(state, NOW)
    assert spawn_rule(state, home, RESET) == "default_on"
    assert select(state, RESET)["selected"]["model"] == MODEL
    assert ids(state) == [RULE_ID]


def p4(home: Path) -> None:
    state = RealShapeState()
    configured_cell(state)
    transcript(home, weekly())
    assert finish(state, home) == REFUSED_BY_PROVIDER
    change(state, action="retire", rule_id=RULE_ID)
    assert ids(state) == [] and spawn_rule(state, home, NOW) == "default_on"


def p5(home: Path) -> None:
    state = RealShapeState()
    allowance = {**MODEL_ALLOWANCE, "apiErrorParams": weekly(rateLimitType="seven_day_overage_included")["apiErrorParams"]}
    # Clock text, no-reset allowance and throttle have the same relevant fields.
    cases = (
        (CLOCK_TEXT, "unrecognized_rate_limit"),
        (NO_RESET, "unrecognized_rate_limit"),
        (THROTTLE, "unrecognized_rate_limit"),
        (allowance, "unrecognized_rate_limit"),
        (BILLING, "not_rate_limit"),
        (weekly(isUsingOverage=True), "overage_status_unknown_or_in_use"),
        (weekly(rateLimitType="unknown"), "unrecognized_window"),
        (weekly(resetsAt="2026-11-25T13:00:00Z"), "reset_unavailable"),
        (weekly(resetsAt=True), "reset_unavailable"),
        (weekly(resetsAt=int(RESET.timestamp()) * 1000), "reset_unavailable"),
    )
    for record, advisory in cases:
        transcript(home, record)
        with patch.object(session_end.logger, "warning") as warning:
            assert finish(state, home) == FINISHED
            assert advisory in str(warning.call_args)
        assert ids(state) == []


def p6(home: Path) -> None:
    state = RealShapeState()
    assert finish(state, home) == FINISHED  # Absent
    path = transcript(home, weekly(), RECOVERED)
    assert finish(state, home) == FINISHED
    transcript(home, weekly(), {"type": "user"})
    assert finish(state, home) == FINISHED
    transcript(home, weekly())
    with patch.object(Path, "open", side_effect=PermissionError) as open_path:
        assert finish(state, home) == FINISHED
        open_path.assert_called_once_with("rb")
    path.write_bytes(path.read_bytes() + b"{incomplete")
    assert finish(state, home) == FINISHED
    transcript(home, weekly())
    with patch.object(session_end.logger, "warning") as warning:
        assert finish(state, home, mapped=False) == FINISHED
        assert "transcript_mapping_absent" in str(warning.call_args)
    # Keeping the Claude-shaped transcript visible must not classify a Codex end.
    assert finish(state, home, runtime="codex") == FINISHED
    assert ids(state) == []


def p7(home: Path) -> None:
    state = RealShapeState()
    transcript(home, weekly(NOW - timedelta(seconds=1)))
    with patch.object(session_end.logger, "warning") as warning:
        assert finish(state, home) == REFUSED_BY_PROVIDER
        assert "reset_passed" in str(warning.call_args)
    assert ids(state) == []


def p8(home: Path) -> None:
    state = RealShapeState()
    transcript(home, weekly())
    with patch.object(Path, "glob", side_effect=AssertionError("P8: HOME-empty must not scan project names")) as scan, patch.object(session_end.logger, "warning") as warning:
        assert finish(state, home, home_value="") == FINISHED
        scan.assert_not_called()
        assert "transcript_home_unavailable" in str(warning.call_args)
    assert ids(state) == []


def assert_pin_refused(state: RealShapeState, now: datetime) -> None:
    try:
        select(state, now)
    except NoRuleServesError as exc:
        assert exc.evidence["rule_id"] == RULE_ID
    else:
        raise AssertionError("A pin must not bypass the last applicable disabling rule")


def p9(home: Path) -> None:
    state = RealShapeState()
    configured_cell(state)
    transcript(home, weekly())
    assert finish(state, home) == REFUSED_BY_PROVIDER
    human = change(state, selector=SELECTOR)["rule_id"]
    assert ids(state) == [RULE_ID, human] and enabled_by(state) == (True, human)
    assert select(state, NOW)["grant"]["rule_id"] == human


def p10(home: Path) -> None:
    state = RealShapeState()
    configured_cell(state)
    human = change(state, selector=SELECTOR)["rule_id"]
    transcript(home, weekly())
    assert finish(state, home) == REFUSED_BY_PROVIDER
    assert ids(state) == [human, RULE_ID] and enabled_by(state) == (False, RULE_ID)
    assert_pin_refused(state, NOW)


def p11(home: Path) -> None:
    state = RealShapeState()
    configured_cell(state)
    human = change(state, selector=SELECTOR)["rule_id"]
    transcript(home, weekly())
    assert finish(state, home) == REFUSED_BY_PROVIDER
    assert ids(state) == [human, RULE_ID]
    change(state, action="retire", rule_id=RULE_ID)
    assert ids(state) == [human] and enabled_by(state) == (True, human)
    assert spawn_rule(state, home, NOW) == human


def p12(home: Path) -> None:
    state = RealShapeState()
    configured_cell(state)
    transcript(home, weekly())
    assert finish(state, home) == REFUSED_BY_PROVIDER
    human = change(state, selector=SELECTOR)["rule_id"]
    assert ids(state) == [RULE_ID, human]
    transcript(home, weekly(NEXT_RESET))
    assert finish(state, home, now=RESET) == REFUSED_BY_PROVIDER
    current = policy.read_model_cell_policy(typed(state))
    assert [item["id"] for item in current["rules"]] == [human, RULE_ID]
    assert current["rules"][-1]["ends_at"] == NEXT_RESET.isoformat()
    replaced = json.loads(current["history"][0]["note"])["previous_rules"][0]
    assert replaced["id"] == RULE_ID and replaced["ends_at"] == RESET.isoformat()
    assert enabled_by(state, RESET) == (False, RULE_ID)
    assert_pin_refused(state, RESET)


def p13(home: Path) -> None:
    state = RealShapeState()
    configured_cell(state)
    transcript(home, weekly())
    assert finish(state, home) == REFUSED_BY_PROVIDER
    human = change(state, selector=SELECTOR)["rule_id"]
    transcript(home, weekly(NEXT_RESET))
    assert finish(state, home) == REFUSED_BY_PROVIDER
    assert ids(state) == [RULE_ID, human] and enabled_by(state) == (True, human)
    assert rules(state)[0]["ends_at"] == NEXT_RESET.isoformat()
    assert select(state, NOW)["grant"]["rule_id"] == human


def p14(home: Path) -> None:
    state = RealShapeState()
    configured_cell(state)
    transcript(home, weekly())
    with patch.object(policy, "_audit_run", side_effect=RuntimeError("fixture audit failure")), patch.object(session_end.logger, "warning") as warning:
        assert finish(state, home) == REFUSED_BY_PROVIDER
        assert "refusal_rule_write_failed" in str(warning.call_args)
    assert ids(state) == []  # Audit failure rolls the policy back, but the session stays ended.
    assert finish(state, home) == REFUSED_BY_PROVIDER
    change(state, action="correct", rule_id=RULE_ID, selector=SELECTOR, words="operator override")
    before = policy.read_model_cell_policy(typed(state))
    with patch.object(session_end.logger, "warning") as warning:
        assert finish(state, home) == REFUSED_BY_PROVIDER
        assert "refusal_rule_id_taken" in str(warning.call_args)
    assert policy.read_model_cell_policy(typed(state)) == before
    assert ids(state) == [RULE_ID] and enabled_by(state) == (True, RULE_ID)


def main() -> None:
    checks: tuple[Callable[[Path], None], ...] = (p1, p2, p3, p4, p5, p6, p7, p8, p9, p10, p11, p12, p13, p14)
    for index, check in enumerate(checks, 1):
        with TemporaryDirectory() as directory:
            check(Path(directory))
        print(f"P{index} OK")


if __name__ == "__main__":
    main()
