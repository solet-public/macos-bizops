"""The data service's row functions and its parts, without a database and with a stand-in plugin.

Run::

    .venv/bin/python3 ananta/tests/services/state_service/state_service_parts_smoke.py
"""

from __future__ import annotations

import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

from ananta.core.actions.plugin_calls import PluginCalls
from ananta.error_handling import FrameworkError
from ananta.services.state_service import StateService

_ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(_ROOT), str(_ROOT / "quality_gates" / "tests")]

from fast_return_census_context import RecordingState  # noqa: E402

_failures: list[str] = []


def _check(condition: object, label: str) -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        _failures.append(label)


def _completed(data: dict[str, object] | None = None) -> dict[str, object]:
    return {"action_status": "completed", "data": data or {}, "actions": [], "error": None, "timestamp": "now"}


def _stand_in_plugin() -> MagicMock:
    plugin = MagicMock()
    plugin.is_ready.return_value = True
    plugin.write_state.return_value = _completed()
    plugin.create_schema.return_value = _completed()
    plugin.get_key_value.return_value = _completed({"found": True, "value": "stored"})
    plugin.transactional.return_value = nullcontext("transaction")
    plugin.acquire_lease.return_value = _completed({"acquired": True})
    plugin.count.return_value = _completed({"result": {"value": 3}})
    return plugin


def _write_row(state: StateService) -> None:
    result = state.write_state("core", {"table": "sessions", "record": {}})
    _check(result.get("action_status") == "completed", "write_state completes")


def _check_row(row: dict[str, Any], mode: str) -> None:
    _check(row.get("namespace") == "core", f"{mode}: the row has its namespace")
    _check(str(row.get("id", "")).startswith("sess-"), f"{mode}: the id has the prefix of its table ({row.get('id')})")
    _check(row.get("name") == row.get("id"), f"{mode}: the row has a name")
    author = "ananta.services.state_service"
    _check(row.get("created_by") == author and row.get("updated_by") == author, f"{mode}: the row has the author fields")


def _error_code(call: Any) -> str | None:
    try:
        call()
    except FrameworkError as error:
        return error.error_code
    return None


def check_without_database() -> None:
    state = StateService()
    _write_row(state)
    _check_row(cast("dict[str, Any]", state.memory_data["core"]["sessions"][0]), "no database")
    _check(state.fields.generate_id(prefix="x-").startswith("x-"), "no database: fields answers")
    state.key_values.set_key_value("parts", "key", "value")
    got = cast("dict[str, Any]", state.key_values.get_key_value("parts", "key"))
    _check(got["data"]["value"] == "value", "no database: key_values answers")
    schema: dict[str, object] = {"namespace": "parts", "tables": {"thing": {"columns": {"id": {"type": "TEXT", "primary_key": True}}}}}
    _check(state.schemas.create_schema("parts", schema).get("action_status") == "completed", "no database: schemas answers")
    _check(_error_code(state.transactional) == "state_service.transactional_unavailable", "no database: transactional error code")
    _check(_error_code(lambda: state.acquire_lease("core", {})) == "state_service.acquire_lease_unavailable", "no database: acquire_lease error code")
    _check(_error_code(lambda: state.count("core", {})) == "state_service.plugin_not_initialized", "no database: count error code")


def check_with_stand_in_plugin() -> None:
    plugin = _stand_in_plugin()
    manager = SimpleNamespace(get_plugin=lambda _name: plugin)
    state = StateService(cast(Any, manager), "", state_plugin_name="stand_in")
    _check(state._state_plugin is plugin, "plugin: _state_plugin is that plugin")  # pyright: ignore[reportPrivateUsage]
    _write_row(state)
    _check_row(cast("dict[str, Any]", plugin.write_state.call_args.args[1]["record"]), "plugin")
    _check(state.fields.generate_id(prefix="x-").startswith("x-"), "plugin: fields answers")
    got = cast("dict[str, Any]", state.key_values.get_key_value("parts", "key"))
    _check(got["data"]["value"] == "stored", "plugin: key_values answers")
    schema: dict[str, object] = {"namespace": "parts", "tables": {"thing": {"columns": {"id": {"type": "TEXT", "primary_key": True}}}}}
    _check(state.schemas.create_schema("parts", schema).get("action_status") == "completed", "plugin: schemas answers")
    with state.transactional() as transaction:
        _check(cast(object, transaction) == "transaction", "plugin: transactional reaches it")
    state.acquire_lease("core", {"table": "sessions"})
    plugin.acquire_lease.assert_called_once_with("core", {"table": "sessions"})
    state.count("core", {"table": "sessions"})
    plugin.count.assert_called_once_with("core", {"table": "sessions"})


def check_action_processor_wrapper() -> None:
    state = StateService()
    write = MagicMock(return_value=_completed())
    state.write_state = write
    calls = PluginCalls(cast(Any, SimpleNamespace(state_service=state)), cast(Any, None), cast(Any, None), cast(Any, None))
    wrapped = cast(Any, calls._create_state_service_wrapper())  # pyright: ignore[reportPrivateUsage]
    for part in ("fields", "key_values", "schemas"):
        _check(getattr(wrapped, part) is getattr(state, part), f"wrapper reaches {part}")
    wrapped.write_state("core", {})
    write.assert_called_once_with("core", {}, calling_service="ActionProcessor", calling_namespace="ananta.core.action_processor")


def check_census_records_the_parts() -> None:
    state = StateService()
    calls: list[dict[str, Any]] = []
    RecordingState(state, "parts", calls)
    state.key_values.set_key_value("parts", "key", "value")
    state.fields.prepare_record("core", "sessions", {})
    recorded = [(call["method"], call["write"]) for call in calls]
    _check(recorded == [("set_key_value", True), ("prepare_record", False)], f"census records the parts' calls ({recorded})")


def main() -> int:
    check_without_database()
    check_with_stand_in_plugin()
    check_action_processor_wrapper()
    check_census_records_the_parts()
    print(f"\n{len(_failures)} failed")
    return 1 if _failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
