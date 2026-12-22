#!/usr/bin/env python3
"""Exercise advisory provider window storage, ordering, and readback."""

from __future__ import annotations

import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from _real_state_fake import RealShapeState
from ananta.interfaces.state_management_interface import StateManagementInterface, StateTransaction
from ananta.llm.agent_messaging.state_results import StateOperationError
from model_cell_enablement_smoke import CELLS, NS, cell, fixture, selected, typed

from agent_messaging_plugin import provider_window_readings as readings
from agent_messaging_plugin.model_capability_store import CatalogError
from agent_messaging_plugin.model_cell_enablement import CellPolicy, decision
from agent_messaging_plugin.plugin import AgentMessagingPlugin
from agent_messaging_plugin.schema import TABLE_PROVIDER_WINDOW_READING, TABLE_PROVIDER_WINDOW_READING_HISTORY

if TYPE_CHECKING:
    from collections.abc import Generator

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
EXPIRY = NOW + timedelta(hours=1)


def event(key: str, **changes: Any) -> dict[str, Any]:
    return {
        "runtime": "codex",
        "provider": "openai",
        "window_name": "weekly",
        "used_percent": 100,
        "window_status": "spent",
        "funding_status": "credits_available",
        "call_status": "working",
        "as_of": (NOW - timedelta(minutes=5)).isoformat(),
        "resets_at": (NOW + timedelta(hours=2)).isoformat(),
        "expires_at": EXPIRY.isoformat(),
        "source_session_id": "fixture-session",
        "source_event_key": key,
        **changes,
    }


def write(state: RealShapeState, key: str, **changes: Any) -> dict[str, Any]:
    return readings.record_provider_window_reading(typed(state), event(key, **changes), NOW)


def current(state: RealShapeState, now: datetime = NOW) -> list[dict[str, Any]]:
    return readings.read_provider_window_readings(typed(state), now)["readings"]


def history(state: RealShapeState, **params: Any) -> dict[str, Any]:
    return readings.read_provider_window_readings(typed(state), NOW, history=True, **params)


def r1() -> None:
    state = RealShapeState()
    write(state, "credits")
    [row] = current(state)
    assert (row["window_status"], row["funding_status"], row["call_status"]) == ("spent", "credits_available", "working")
    assert row["credits_in_use"] is True and row["state"] == "current"
    write(state, "other", runtime="claude_code", provider="anthropic", window_name="five-hour")
    assert [row["runtime"] for row in current(state)] == ["claude_code", "codex"]
    assert len(readings.read_provider_window_readings(typed(state), NOW, limit=1)["readings"]) == 1


def r2() -> None:
    state = RealShapeState()
    write(state, "refusal", resets_at=None, used_percent=None, funding_status="unknown", call_status="refused")
    [row] = current(state)
    assert row["call_status"] == "refused" and row["resets_at"] is None and row["used_percent"] is None
    assert "reset" in row["advisory"].lower() and row["credits_in_use"] is False
    assert current(state, EXPIRY)[0]["state"] == "stale"


def r3() -> None:
    state = RealShapeState()
    first = write(state, "original")
    before = current(state)
    assert len(before) == len(history(state)["history"]) == 1
    replay = readings.record_provider_window_reading(typed(state), event("original", used_percent=12), EXPIRY)
    assert replay == first and current(state) == before and len(history(state)["history"]) == 1
    state.fail_next("update")
    try:
        write(state, "rollback", as_of=NOW.isoformat())
    except StateOperationError:
        pass
    else:
        raise AssertionError("injected current-write failure was ignored")
    assert current(state) == before and len(history(state)["history"]) == 1


def r4() -> None:
    state = RealShapeState()
    for invalid in (
        {"used_percent": -1},
        {"used_percent": 101},
        {"used_percent": float("nan")},
        {"used_percent": True},
        {"as_of": NOW.replace(tzinfo=None).isoformat()},
        {"as_of": EXPIRY.isoformat()},
        {"expires_at": NOW.isoformat()},
        {"resets_at": (NOW - timedelta(minutes=5)).isoformat()},
        {"window_status": "refused"},
        {"funding_status": "spent"},
        {"call_status": "available"},
    ):
        try:
            write(state, "invalid", **invalid)
        except CatalogError as exc:
            assert exc.code == "parameter_invalid"
        else:
            raise AssertionError(f"accepted invalid reading {invalid}")
    assert current(state) == [] and history(state)["history"] == []


def r5() -> None:
    state = typed(RealShapeState())
    with TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}, clear=True):
        assert not list(Path(home).iterdir())
        with patch.object(AgentMessagingPlugin, "_get_state_service", return_value=state):
            answer = AgentMessagingPlugin().read_provider_window_readings({}, {})
        assert answer["action_status"] == "completed" and answer["data"]["readings"] == []
        assert not list(Path(home).iterdir())


def r6() -> None:
    state = fixture()
    model = cell()
    state.write_state(NS, {"table": CELLS, "record": model})
    baseline = selected(state)["selected"]
    write(state, "refusal", funding_status="credits_unavailable", call_status="refused", resets_at=None)
    with patch.object(state, "query_ordered", wraps=state.query_ordered) as ordered:
        assert decision(CellPolicy((), None), model, now=NOW) == (True, "default_on")
        assert selected(state)["selected"] == baseline
    assert all(not call.args[1]["table"].startswith("provider_window_reading") for call in ordered.call_args_list)


def r7() -> None:
    state = RealShapeState()
    write(state, "T2", call_status="refused", as_of=(NOW - timedelta(minutes=2)).isoformat())
    older = write(state, "T1")
    equal = write(state, "equal", as_of=(NOW - timedelta(minutes=2)).isoformat())
    assert older["status"] == equal["status"] == "current_unchanged"
    assert older["reason"] == "older_than_current" and equal["reason"] == "equal_to_current"
    assert current(state)[0]["source_event_key"] == "T2" and current(state)[0]["call_status"] == "refused"
    assert {row["source_event_key"] for row in history(state)["history"]} == {"T1", "T2", "equal"}
    write(state, "T3", as_of=NOW.isoformat())
    assert current(state)[0]["source_event_key"] == "T3"
    assert write(state, "T1") == older


def r8() -> None:
    state = RealShapeState()
    for minute in range(3):
        now = NOW + timedelta(minutes=minute)
        readings.record_provider_window_reading(typed(state), event(str(minute)), now)
    start = history(state, limit=1)
    assert start["next_cursor"] == start["history"][0]["id"]
    tail = readings.read_provider_window_readings(typed(state), EXPIRY, history=True, limit=2, after_id=start["next_cursor"])
    assert tail["next_cursor"] is None and [row["state"] for row in tail["history"]] == ["stale", "stale"]
    assert [row["source_event_key"] for row in start["history"] + tail["history"]] == ["0", "1", "2"]


def race(state: StateManagementInterface, table: str, left: dict[str, Any], right: dict[str, Any]) -> list[dict[str, Any]]:
    """Force two transactions to observe the target absent before either writes."""
    barrier = Barrier(2, timeout=15)
    transactional = state.transactional

    @contextmanager
    def align_reads() -> Generator[StateTransaction]:
        with transactional() as txn:
            query_state = txn.query_state

            def query(namespace: str, filters: dict[str, object]) -> list[dict[str, object]]:
                rows = query_state(namespace, filters)
                if not rows and filters["table"] == table:
                    barrier.wait()
                return rows

            with patch.object(txn, "query_state", side_effect=query):
                yield txn

    with patch.object(state, "transactional", side_effect=align_reads), ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(readings.record_provider_window_reading, state, payload, NOW) for payload in (left, right)]
        return [future.result(timeout=30) for future in futures]


def postgres_contract() -> None:
    """The provisioned gate also proves schema parsing and concurrent writes."""
    from quality_gates.private_test_pg import MANIFEST_ENV

    if not os.environ.get(MANIFEST_ENV):
        return
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "ananta/tests/llm/session_ledger"))
    from ananta.services.plugin_schema_service.serialization import to_json
    from session_usage_totals_smoke import Fixture  # pyright: ignore[reportMissingImports]

    from agent_messaging_plugin.schema import get_session_lifecycle_schema_definition

    pg = Fixture()
    try:
        definition = get_session_lifecycle_schema_definition()
        pg.schemas[definition.namespace] = definition
        pg.plugin.install_plugin_schema(definition.namespace, to_json(definition))
        state = pg.state
        older = event("older")
        newer = event("newer", as_of=NOW.isoformat(), call_status="refused", resets_at=None)
        race(state, TABLE_PROVIDER_WINDOW_READING, older, newer)
        repeated = event("replay", as_of=NOW.isoformat())
        left, right = race(state, TABLE_PROVIDER_WINDOW_READING_HISTORY, repeated, repeated)
        assert left == right and left["reason"] == "equal_to_current"
        [winner] = readings.read_provider_window_readings(state, NOW)["readings"]
        assert winner["source_event_key"] == "newer" and winner["call_status"] == "refused"
        assert winner["resets_at"] is None and winner["used_percent"] == 100.0
        snapshots = readings.read_provider_window_readings(state, NOW, history=True)["history"]
        assert len(snapshots) == 3 and {row["source_event_key"] for row in snapshots} == {"older", "newer", "replay"}
    finally:
        pg.close()
    print("PostgreSQL schema and concurrent replay OK")


if __name__ == "__main__":
    for case in (r1, r2, r3, r4, r5, r6, r7, r8):
        case()
    postgres_contract()
    print("R1 R2 R3 R4 R5 R6 R7 R8 OK")
