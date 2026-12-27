#!/usr/bin/env python3
"""Exercise the rollout join and advisory recording through managed Codex ends."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from _real_state_fake import RealShapeState
from model_cell_enablement_smoke import NS, typed

from agent_messaging_plugin import codex_common, codex_window_ingest, session_end
from agent_messaging_plugin.host_end_notice import HostObservation
from agent_messaging_plugin.model_capability_store import CatalogError
from agent_messaging_plugin.provider_window_readings import read_provider_window_readings, record_provider_window_reading
from agent_messaging_plugin.schema import TABLE_MANAGED_SESSION, TABLE_MODEL_CELL_POLICY
from agent_messaging_plugin.session_lifecycle_store import ManagedSessionSpec, insert_managed_session

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ananta.interfaces.state_management_interface import StateManagementInterface

WORKSPACE = "/work/fixture--lsn-123456789abc"
INSTANCE = "agi-codex-window-fixture"
NOW = datetime.now(UTC)
CREATED = NOW - timedelta(minutes=4)
START = NOW - timedelta(minutes=3)
AS_OF = NOW - timedelta(minutes=2)
RESET = NOW + timedelta(hours=1)
REVIEW_START = datetime(2026, 11, 25, 12, tzinfo=UTC)
REVIEW_SAMPLE = REVIEW_START + timedelta(minutes=1)
REVIEW_END = REVIEW_START + timedelta(minutes=17)


def event(stamp: datetime, kind: str, payload: dict[str, object]) -> dict[str, object]:
    return {"timestamp": stamp.isoformat(), "type": kind, "payload": payload}


def rate_limits(credits: bool = True, reset: datetime | None = RESET) -> dict[str, object]:
    return {
        "primary": {"used_percent": 100.0, "window_minutes": 10080, "resets_at": reset.timestamp() if reset else None},
        "secondary": None,
        "credits": {"has_credits": credits, "unlimited": False, "balance": "omitted"},
    }


def rollout(
    root: Path,
    bucket: date,
    *,
    key: str = "one",
    cwd: str = WORKSPACE,
    start: datetime = START,
    sampled_at: datetime = AS_OF,
    limits: object = None,
) -> None:
    directory = root / bucket.strftime("%Y/%m/%d")
    directory.mkdir(parents=True, exist_ok=True)
    rows = [
        event(start, "session_meta", {"id": key, "cwd": cwd, "timestamp": start.isoformat()}),
        event(sampled_at, "event_msg", {"type": "token_count", "info": None, "rate_limits": limits}),
        event(sampled_at + timedelta(minutes=1), "event_msg", {"type": "token_count", "info": {"last_token_usage": {"total_tokens": 10}}, "rate_limits": None}),
    ]
    (directory / f"rollout-{key}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def state_with_session() -> RealShapeState:
    state = RealShapeState()
    insert_managed_session(
        typed(state),
        ManagedSessionSpec(agent_instance_id=INSTANCE, label="fixture", workspace=WORKSPACE, host="tmux", agent_runtime="codex", session_origin="spawned"),
    )
    state.update_state(NS, {"table": TABLE_MANAGED_SESSION, "filters": {"agent_instance_id": INSTANCE}}, {"created_at": CREATED, "host_ref": "fixture-host"})
    return state


def end(state: RealShapeState, root: Path, host: bool = False) -> dict[str, Any]:
    with patch.object(codex_common, "codex_sessions_root", return_value=root):
        if host:
            with patch.object(session_end, "observe_host", return_value=HostObservation("gone", "fixture host gone")):
                return session_end.on_host_session_closed(typed(state), host="tmux", host_ref="fixture-host", directed_by="fixture")
        return session_end.end_reported_session(typed(state), agent_instance_id=INSTANCE, reason="fixture", directed_by="fixture")


def history(state: RealShapeState) -> list[dict[str, Any]]:
    return read_provider_window_readings(typed(state), datetime.now(UTC), history=True)["history"]


def local_bucket() -> date:
    return NOW.astimezone().date()


def c1(root: Path) -> None:
    rollout(root, local_bucket(), limits=rate_limits())
    state = state_with_session()
    assert end(state, root)["ended"]
    [row] = history(state)
    assert (row["window_status"], row["funding_status"], row["call_status"]) == ("spent", "credits_available", "working")
    assert row["credits_in_use"] and row["window_name"] == "weekly"
    assert START <= datetime.fromisoformat(row["as_of"]) == AS_OF <= NOW


def c2(root: Path) -> None:
    rollout(root, local_bucket(), limits=rate_limits())
    rollout(root, local_bucket(), key="two", start=START + timedelta(seconds=1), limits=rate_limits())
    state = state_with_session()
    with patch.object(session_end.logger, "warning") as advisory:
        assert end(state, root, host=True)["ended"] == [INSTANCE]
    assert advisory.call_args.args[-1] == "rollout_ambiguous"
    assert history(state) == []


def c3(root: Path) -> None:
    rollout(root, local_bucket(), start=CREATED - timedelta(seconds=1), limits=rate_limits())
    state = state_with_session()
    with patch.object(session_end.logger, "warning") as advisory:
        assert end(state, root)["ended"]
    assert advisory.call_args.args[-1] == "rollout_absent"
    assert history(state) == []
    assert codex_window_ingest.find_rollout(root, WORKSPACE, CREATED, local_bucket()) == "rollout_absent"


def c4(root: Path) -> None:
    rollout(root, local_bucket(), cwd=WORKSPACE + "-other", limits=rate_limits())
    assert codex_window_ingest.find_rollout(root, WORKSPACE, CREATED, local_bucket()) == "rollout_absent"


def spent_without_credits(root: Path, limits: object, *, reset_missing: bool) -> None:
    rows, advisory = end_without_rules(root, limits)
    [row] = rows
    assert (row["window_status"], row["funding_status"], row["call_status"]) == ("spent", "credits_unavailable", "working")
    assert row["credits_in_use"] is False
    if reset_missing:
        assert advisory == "reset_unavailable"
        assert row["resets_at"] is None
        assert datetime.fromisoformat(row["expires_at"]) == AS_OF + timedelta(minutes=15)


def end_without_rules(root: Path, limits: object) -> tuple[list[dict[str, Any]], str | None]:
    rollout(root, local_bucket(), limits=limits)
    state = state_with_session()
    with patch.object(session_end.logger, "warning") as advisory:
        assert end(state, root)["ended"]
    assert state.query_state(NS, {"table": TABLE_MODEL_CELL_POLICY, "filters": {}})["data"]["records"] == []
    return history(state), advisory.call_args.args[-1] if advisory.called else None


def c5(root: Path) -> None:
    spent_without_credits(root / "reset", rate_limits(False), reset_missing=False)
    spent_without_credits(root / "no-reset", rate_limits(False, None), reset_missing=True)
    assert end_without_rules(root / "missing", None) == ([], "telemetry_unavailable")
    assert end_without_rules(root / "malformed", {"primary": {"used_percent": "100"}}) == ([], "telemetry_unavailable")


def c6(root: Path) -> None:
    rollout(root, local_bucket(), limits=rate_limits())
    state = state_with_session()
    assert end(state, root)["ended"]
    before = history(state)
    assert end(state, root)["already_ended"]
    assert history(state) == before and len(before) == 1


def c7(root: Path) -> None:
    rollout(root, local_bucket() - timedelta(days=1), limits=rate_limits())
    rollout(root, local_bucket() - timedelta(days=2), key="too-far", limits=rate_limits())
    state = state_with_session()
    assert end(state, root, host=True)["ended"] == [INSTANCE]
    assert len(history(state)) == 1


def c8(root: Path) -> None:
    row = {"workspace": WORKSPACE, "created_at": CREATED}
    state = state_with_session()
    with patch.dict(os.environ, {"HOME": ""}, clear=True):
        assert codex_window_ingest.record_ended_codex_window(typed(state), row, root / "missing", NOW) == "rollout_absent"
        with patch.object(Path, "iterdir", side_effect=PermissionError):
            assert codex_window_ingest.record_ended_codex_window(typed(state), row, root, NOW) == "rollout_absent"
        assert end(state, root / "missing")["ended"]
    assert history(state) == []


def record_review_rollout(state: RealShapeState, root: Path, limits: dict[str, object], end_at: datetime = REVIEW_END) -> str | None:
    rollout(root, end_at.astimezone().date(), start=REVIEW_START, sampled_at=REVIEW_SAMPLE, limits=limits)
    row = {"workspace": WORKSPACE, "created_at": REVIEW_START, "last_transition_at": end_at}
    return codex_window_ingest.record_ended_codex_window(typed(state), row, root, end_at)


def assert_expired_observation(root: Path, reset: datetime, expiry: datetime) -> None:
    state = RealShapeState()
    assert record_review_rollout(state, root, rate_limits(reset=reset)) is None, "expired telemetry should reach history without a write advisory"
    [row] = read_provider_window_readings(typed(state), REVIEW_END, history=True)["history"]
    assert row["state"] == "stale" and row["credits_in_use"] is True
    assert datetime.fromisoformat(row["as_of"]) == REVIEW_SAMPLE
    assert datetime.fromisoformat(row["recorded_at"]) == REVIEW_SAMPLE
    assert datetime.fromisoformat(row["resets_at"]) == reset
    assert datetime.fromisoformat(row["expires_at"]) == expiry


def c9(root: Path) -> None:
    assert_expired_observation(root, REVIEW_START + timedelta(hours=1), REVIEW_START + timedelta(minutes=16))


def c10(root: Path) -> None:
    reset = REVIEW_START + timedelta(minutes=5)
    assert_expired_observation(root, reset, reset)


def reject_weekly(state: StateManagementInterface, reading: Mapping[str, object], now: datetime) -> dict[str, Any]:
    if reading["window_name"] == "weekly":
        raise CatalogError("parameter_invalid", "fixture first window rejection")
    return record_provider_window_reading(state, reading, now)


def c11(root: Path) -> None:
    limits = rate_limits(reset=REVIEW_START + timedelta(minutes=3))
    limits["secondary"] = {"used_percent": 5.0, "window_minutes": 300, "resets_at": (REVIEW_START + timedelta(hours=4)).timestamp()}
    state = RealShapeState()
    end_at = REVIEW_START + timedelta(minutes=5)
    with patch.object(codex_window_ingest, "record_provider_window_reading", side_effect=reject_weekly):
        assert record_review_rollout(state, root, limits, end_at) == "state_write_failed"
    rows = read_provider_window_readings(typed(state), end_at, history=True)["history"]
    assert len(rows) == 1, "the rejected first window should not prevent recording the second"
    [row] = rows
    assert row["window_name"] == "five-hour" and row["state"] == "current"
    assert datetime.fromisoformat(row["recorded_at"]) == end_at


if __name__ == "__main__":
    for number, check in enumerate((c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, c11), start=1):
        print(f"C{number}", flush=True)
        with TemporaryDirectory() as tmp:
            check(Path(tmp))
        print(f"C{number} OK", flush=True)
