"""The private-database world of the job, flow and session cases of ``old_records_smoke.py``."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ananta.config.core_schemas import CoreSchemaDefinitions
from ananta.core.state.job_completion_route import clear_bridge_waiter
from ananta.llm.agent_messaging.schema import get_agent_messaging_schema
from ananta.services.inference_service.schema import get_inference_deferred_vertex_schema
from ananta.types.column_types import ColumnType
from ananta.types.schema_types import ColumnDefinition, SchemaDefinition, TableSchema
from platform_health_plugin import old_records
from signal_plugin.schema import get_signal_schema

NOW = datetime.now(UTC).replace(tzinfo=None)
failed: list[str] = []


def check(condition: bool, label: str) -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        failed.append(label)


def _stand_in(namespace: str, table: str, prefix: str, *columns: str) -> SchemaDefinition:
    """Only the columns the cleaner reads of a table whose plugin is not loaded here."""
    wanted = {name: ColumnDefinition(type=ColumnType.TEXT) for name in columns}
    return SchemaDefinition(namespace=namespace, tables={table: TableSchema(table_name=table, id_prefix=prefix, columns=wanted)})


def parent_schemas() -> list[SchemaDefinition]:
    core = [getattr(CoreSchemaDefinitions, f"get_{name}_schema")() for name in ("action_events", "action_results", "flows", "flow_tokens", "sessions", "job", "job_payload")]
    return [
        *core,
        get_inference_deferred_vertex_schema(),
        get_agent_messaging_schema(),
        get_signal_schema(),
        _stand_in("default_scheduling_plugin", "schedules", "sch", "flow_id", "session_id"),
        _stand_in("default_thinking_plugin", "thinking_joseki_run", "jrun", "flow_id", "session_id"),
        _stand_in("agent_messaging_plugin", "session_launch_reservation", "slr", "job_id"),
    ]


class Hooked:
    """The state service, with one step of its transactions changed by the test."""

    def __init__(self, state: Any, method: str, table: str, hook: Callable[..., Any]) -> None:
        self._state, self._method, self._table, self._hook = state, method, table, hook

    def __getattr__(self, name: str) -> Any:
        return getattr(self._state, name)

    @contextmanager
    def transactional(self) -> Generator[Any]:
        with self._state.transactional() as transaction:
            yield _HookedTransaction(transaction, self._method, self._table, self._hook)


class _HookedTransaction:
    def __init__(self, transaction: Any, method: str, table: str, hook: Callable[..., Any]) -> None:
        self._transaction, self._method, self._table, self._hook = transaction, method, table, hook

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._transaction, name)
        if name != self._method:
            return real

        def call(namespace: str, query: dict[str, Any], *more: Any) -> Any:
            if query.get("table") != self._table:
                return real(namespace, query, *more)
            return self._hook(lambda: real(namespace, query, *more))

        return call


class Family:
    """Sessions, flows and jobs made ``days`` ago, and what names them."""

    def __init__(self, state: Any, app_home: Path) -> None:
        self.state = state
        self.app_home = str(app_home)
        self.made = 0

    def write(self, table: str, prefix: str, days: float, record: dict[str, object], namespace: str = "core") -> str:
        when = NOW - timedelta(days=days)
        self.made += 1
        key = f"{self.state.fields.id_start(prefix, when.replace(tzinfo=UTC).timestamp())}{self.made:05d}"
        row = {"id": key, "created_at": when.isoformat(), **record}
        result = self.state.write_state(namespace, {"table": table, "record": row})
        assert result["action_status"] == "completed", result
        return key

    def session(self, days: float, expires: bool = True) -> str:
        when = (NOW - timedelta(days=days)).isoformat()
        return self.write("sessions", "sess", days, {"namespace": "test", "context_type": "test", "status": "active", "last_activity": when, "expires_at": when if expires else None})

    def flow(self, days: float, session: str, status: str = "completed", work: int = 0, ended: bool = True) -> str:
        when = (NOW - timedelta(days=days)).isoformat()
        return self.write("flows", "flow", days, {"core__sessions_id": session, "trigger_type": "test", "status": status, "work_count": work, "completed_at": when if ended else None})

    def job(self, days: float, flow: str = "", status: str = "completed", ended: bool = True, **more: object) -> str:
        when = (NOW - timedelta(days=days)).isoformat()
        record: dict[str, object] = {"provider_type": "plugin", "provider_name": "test.a", "description": "d", "notes": "n", "status": status, "completed_at": when if ended else None, "flow_id_trace": flow or None, "metadata": "{}", **more}
        job = self.write("job", "job", days, record)
        for number, kind in enumerate(("request", "result", "error")):
            self.write("job_payload", "jpl", days, {"job_id": job, "payload_type": kind, "payload_data": "{}", "sequence": number})
        return job

    def ids(self, table: str, namespace: str = "core") -> set[str]:
        response = self.state.query_ordered(namespace, {"table": table, "filters": {}, "order_by": [["id", "asc"], ["created_at", "asc"]], "limit": 100, "include_deleted": True})
        return {str(row["id"]) for row in response["data"]["records"]}

    def values(self, table: str, column: str, namespace: str = "core") -> set[str]:
        response = self.state.query_ordered(namespace, {"table": table, "filters": {}, "order_by": [["id", "asc"], ["created_at", "asc"]], "limit": 100, "include_deleted": True})
        return {str(row[column]) for row in response["data"]["records"] if row.get(column)}

    def last_activity(self, session: str) -> Any:
        return self.state.min_value("core", {"table": "sessions", "column": "last_activity", "filters": {"id": session}})["data"]["result"]["value"]

    def payloads_of(self, job: str) -> int:
        return int(self.state.count("core", {"table": "job_payload", "filters": {"job_id": job}})["data"]["result"]["value"])

    def orphans(self) -> set[tuple[str, str]]:
        flows, sessions, jobs = self.ids("flows"), self.ids("sessions"), self.ids("job")
        links = [
            ("flows", "core__sessions_id", sessions, "core"),
            ("action_events", "core__flows_id", flows, "core"),
            ("flow_tokens", "core__flows_id", flows, "core"),
            ("job", "flow_id_trace", flows, "core"),
            ("job_payload", "job_id", jobs, "core"),
            ("inference_deferred_vertex", "flow_id", flows, "core"),
            ("schedules", "flow_id", flows, "default_scheduling_plugin"),
            ("schedules", "session_id", sessions, "default_scheduling_plugin"),
            ("conversation_binding", "session_id", sessions, "signal_plugin"),
        ]
        return {(f"{table}.{column}", value) for table, column, parents, namespace in links for value in self.values(table, column, namespace) - parents}

    def run(self, state: Any = None, **arguments: Any) -> dict[str, Any]:
        arguments.setdefault("fleet_config", {})
        return old_records.delete_old_records(state or self.state, self.app_home, now=NOW, **arguments)


def in_thread(work: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append(work())
        except Exception as error:
            outcome.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def paused(reached: threading.Event, release: threading.Event, *, after: bool) -> Callable[[Callable[[], Any]], Any]:
    def hook(real: Callable[[], Any]) -> Any:
        result = real() if after else None
        reached.set()
        assert release.wait(20)
        return result if after else real()

    return hook


def attached_job(world: Family) -> str:
    owner = {"flow_id": "flow-b", "bridge_id": "agc-b", "session_id": "sess-b"}
    return world.job(60, metadata=json.dumps({"flow_id": "flow-b", "session_id": "sess-b", "bridge_wait_attached": True, "bridge_wait_owner": owner}))


def release(world: Family, job: str) -> object:
    return clear_bridge_waiter(world.state, "core", job, bridge_id="agc-b", session_id="sess-b")


class Schedules:
    def __init__(self) -> None:
        self.actions: list[dict[str, Any]] = []

    def get_schedules_by_tag(self, **_arguments: object) -> dict[str, object]:
        return {"action_status": "completed", "data": {"schedules": []}}

    def create_cron_schedule(self, *, actions: list[dict[str, Any]], **_arguments: object) -> dict[str, object]:
        self.actions = actions
        return {"action_status": "completed", "data": {"schedule_id": "sch-1"}}
