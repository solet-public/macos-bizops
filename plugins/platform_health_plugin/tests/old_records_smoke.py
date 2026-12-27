#!/usr/bin/env python3
"""Smoke: finished records and read messages older than 30 days are deleted, everything else stays.

Runs on a private PostgreSQL, through the real state service and the real token code:
    .venv/bin/python3 quality_gates/provision_test_pg.py --dir <new dir> --port <free port> --exec .venv/bin/python3 plugins/platform_health_plugin/tests/old_records_smoke.py
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / "ananta" / "src"), *(str(REPO_ROOT / "plugins" / name / "src") for name in ("platform_health_plugin", "postgres_state_management_plugin", "signal_plugin", "agent_messaging_plugin"))]

from ananta.config.core_schemas import CoreSchemaDefinitions  # noqa: E402
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph, TokenOwnerType  # noqa: E402
from ananta.services.flow_service.action_history_archive_run import archive_root  # noqa: E402
from ananta.services.schema_manager import SchemaManager  # noqa: E402
from platform_health_plugin import old_records  # noqa: E402

from quality_gates.private_test_pg import MANIFEST_ENV, ledger_fixture, skip_fixture  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from old_records_messages_cases import run_message_cases  # noqa: E402
from old_records_parents_cases import run_parent_cases  # noqa: E402

NOW = datetime.now(UTC).replace(tzinfo=None)
_failed: list[str] = []


def _check(condition: bool, label: str) -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        _failed.append(label)


class _World:
    def __init__(self, state: Any, app_home: Path) -> None:
        self.state = state
        self.app_home = str(app_home)
        self.made = 0

    def _write(self, table: str, prefix: str, days: float, record: dict[str, object]) -> str:
        """One row made ``days`` ago, its id made the way the state service makes it."""
        when = NOW - timedelta(days=days)
        self.made += 1
        key = f"{self.state.fields.id_start(prefix, when.replace(tzinfo=UTC).timestamp())}{self.made:05d}"
        result = self.state.write_state("core", {"table": table, "record": {"id": key, "created_at": when.isoformat(), **record}})
        assert result["action_status"] == "completed", result
        return key

    def action(self, flow: str, days: float, status: str = "completed", token: str | None = None) -> str:
        """One action with its token and, once finished, its result, as the platform stores them."""
        event = self._write("action_events", "ae", days, {"core__sessions_id": "sess-1", "core__flows_id": flow, "flow_id_trace": flow, "sequence": 1, "process_key": "test::a::b", "notes": "x", "status": status})
        finished = status in ("completed", "failed")
        self._write("flow_tokens", "ft", days, {"core__flows_id": flow, "flow_id_trace": flow, "owner_type": "process", "owner_ref": event, "process_key": "test::a::b", "state": token or (status if finished else "dispatched")})
        if finished:
            self._write("action_results", "ar", days, {"core__action_events_id": event, "result_data": "{}", "result_source": "test"})
        return event

    def rows(self) -> tuple[int, int, int]:
        counts = [self.state.count("core", {"table": table, "filters": {}})["data"]["result"]["value"] for table in ("action_events", "action_results", "flow_tokens")]
        return counts[0], counts[1], counts[2]

    def has(self, event: str) -> bool:
        return bool(self.state.count("core", {"table": "action_events", "filters": {"id": event}})["data"]["result"]["value"])

    def run(self, **arguments: Any) -> dict[str, Any]:
        arguments.setdefault("fleet_config", {})
        return old_records.delete_old_records(self.state, self.app_home, now=NOW, **arguments)


def _case_what_goes_and_what_stays(world: _World) -> None:
    young = [world.action("flow-never-closes", days) for days in (0.1, 29.9)]
    waiting = world.action("flow-waits", 50, "processing")
    world.action("flow-waits", 51, token="pending")
    world.action("flow-waits-for-a-job", 50, token="waiting_job")
    for days in (30.1, 45, 90, 200):
        world.action("flow-never-closes", days)
        world.action("flow-failed", days, "failed")
        world.action("flow-abandoned", days, token="pending")
    before = world.rows()
    preview = world.run()
    _check(preview["status"] == "preview" and world.rows() == before, "without confirm it only counts")
    report = world.run(confirm=True)
    _check(report["status"] == "done", f"one run does it all: {report}")
    _check([report[t] for t in ("action_events", "action_results")] == [preview[t] for t in ("action_events", "action_results")] == [14, 14], "it deletes as many actions and results as it counted")
    _check(all(world.has(event) for event in (*young, waiting)), "young actions and an action still processing stay, however old their flow")
    left = world.state.query_ordered("core", {"table": "flow_tokens", "filters": {}, "order_by": [["id", "asc"], ["created_at", "asc"]], "limit": 100})["data"]["records"]
    _check(
        sorted((row["core__flows_id"], row["state"]) for row in left) == [("flow-never-closes", "completed"), ("flow-never-closes", "completed"), ("flow-waits", "dispatched"), ("flow-waits", "pending"), ("flow-waits-for-a-job", "waiting_job")],
        "abandoned tokens go; those of a flow with an unfinished action or a waiting job stay",
    )
    after = world.rows()
    _check(world.run(confirm=True)["status"] == "not_due" and world.rows() == after, "a second run deletes nothing")


def _case_a_flow_goes_on(world: _World) -> None:
    graph = FlowRuntimeGraph(world.state)
    token = graph.create_token("flow-never-closes", TokenOwnerType.PROCESS, "ae-new", process_key="test::a::b")
    graph.complete_token(token)
    _check(graph.get_pending_token_count("flow-never-closes") == 0, "a flow whose old history is gone takes and finishes a new action")


def _case_weekly_and_in_steps(world: _World) -> None:
    world.action("flow-w", 36.9)
    _check(world.run(confirm=True)["status"] == "not_due", "it waits until the oldest is a week past 30 days")
    world.action("flow-w", 37.1)
    events = world.rows()[0]
    ticks = iter([0.0, 1.0, 100.0])
    stopped = world.run(confirm=True, clock=lambda: next(ticks))
    _check(stopped["status"] == "goes_on" and world.rows()[0] == events - 1, "when its time is up it stops after a step")
    world.action("flow-w", 38)
    _check(world.run(confirm=True)["status"] == "done" and world.rows()[0] == events - 2, "the next run goes on with the rest")


def _case_guards(world: _World) -> None:
    world.action("flow-g", 80)
    before = world.rows()
    try:
        world.run(confirm=True, days=29)
        _check(False, "fewer than 30 days is refused")
    except ValueError:
        _check(world.rows() == before, "fewer than 30 days is refused")
    archiving = {"duties": {"action-history-archive": {"first_month": "2026-01"}}}
    for confirm in (False, True):
        kept = world.run(confirm=confirm, fleet_config=archiving)
        _check(kept["status"] == "kept_by_archive" and world.rows() == before and not archive_root(world.app_home).exists(), f"a set first_month keeps all before the folder exists, confirm={confirm}")
    _check(world.run(fleet_config={"duties": {"action-history-archive": {}}})["status"] == "preview", "the duty without first_month keeps nothing")
    (archive_root(world.app_home) / "receipts").mkdir(parents=True)
    _check(world.run(confirm=True)["status"] == "kept_by_archive" and world.rows() == before, "a solet that keeps an archive is left alone")


def _case_abandoned_deadline(world: _World) -> None:
    event = world.action("flow-deadline", 37.1, token="pending")
    ticks = iter([0.0, 1.0, 100.0])
    stopped = world.run(confirm=True, clock=lambda: next(ticks, 100.0))
    remaining = world.state.count("core", {"table": "flow_tokens", "filters": {"core__flows_id": "flow-deadline"}})["data"]["result"]["value"]
    _check(stopped["status"] == "goes_on" and not world.has(event) and remaining == 1, "abandoned token pass respects its deadline")
    world.action("flow-next-due", 90)
    result = world.run(confirm=True)
    left = world.state.count("core", {"table": "flow_tokens", "filters": {"core__flows_id": "flow-deadline"}})["data"]["result"]["value"]
    _check(result["status"] == "done" and left == 0, "a later due run finishes abandoned tokens")


def main() -> int:
    print("=== old_records_smoke ===")
    if not os.environ.get(MANIFEST_ENV):
        return skip_fixture()
    with ledger_fixture("ledger_ingest", schema="old_records_" + uuid4().hex[:12]) as fixture:
        schemas = SchemaManager(fixture.state, fixture.plugin)  # type: ignore[arg-type]
        schemas.initialize_schemas([CoreSchemaDefinitions.get_action_events_schema(), CoreSchemaDefinitions.get_action_results_schema(), CoreSchemaDefinitions.get_flows_schema(), CoreSchemaDefinitions.get_flow_tokens_schema()])
        fixture.state.fields.set_schema_manager(schemas)
        world = _World(fixture.state, fixture.app_home)
        generated = fixture.state.fields._generate_table_id("core", "action_events")
        _check(generated[:-5] <= fixture.state.fields.id_start("ae", datetime.now(UTC).timestamp()) and len(generated) == 16, "ids carry the time they were made")
        for case in (_case_what_goes_and_what_stays, _case_a_flow_goes_on, _case_weekly_and_in_steps, _case_abandoned_deadline, _case_guards):
            case(world)
    _failed.extend(run_parent_cases())
    _failed.extend(run_message_cases())
    print(f"\n{len(_failed)} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
