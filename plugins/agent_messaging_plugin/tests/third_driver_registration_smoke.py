#!/usr/bin/env python3
"""A third worker harness registers from its own package and starts a worker (chg_cc341da9, Plan A).

The fixture plugin ``tests/fixtures/third_driver_plugin`` lives outside
``agent_messaging_plugin/src`` and supplies one host driver for
``("fixture_runtime", "fixture_host")`` and one runtime adapter. The messaging
plugin collects it when its services start, from the plugin manager's loaded
plugins. The public cases drive the published ``spawn_session`` and
``ensure_session`` over the launch fixture's in-memory state. No database, git,
register or real host is used.

Cases (acceptance numbers of plan a-author):
  (1a) spawn_session with agent_runtime="fixture_runtime" completes; the row holds
       that runtime and host; the fixture driver spawned once with the request's
       workspace and first message.
  (1b) ensure_session does the same.
  (2)  "nonesuch" is refused agent_runtime_unsupported on both processes, naming it
       and the registered runtimes (the fixture's included), with no job and no
       managed_session row; a blank runtime is refused generic_spawn_field_required.
  (3)  two providers for one (runtime, host), or a provider for a built-in key,
       fail collection naming both providers and the key, and leave the registry
       as it was.
  (5)  after collection the fixture adapter is visible through known_runtimes, the
       store's provider lookup and the fetch path, and a
       model-cell policy rule that names the fixture runtime turns its start off.
  (7)  an AST sweep of the plugin's src and tests finds no ManagedSessionSpec or
       SpawnSessionRequest construction without agent_runtime.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/third_driver_registration_smoke.py
"""

from __future__ import annotations

import ast
import sys
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
_TESTS = Path(__file__).resolve().parent
for _path in (ROOT / "ananta/src", ROOT / "plugins/agent_messaging_plugin/src", ROOT / "ananta/tests/core/actions", _TESTS):
    sys.path.insert(0, str(_path))

from ananta.core.plugins.plugin_manager import PluginManager  # noqa: E402
from ananta.error_handling import FrameworkError  # noqa: E402
from fixtures.third_driver_plugin import (  # noqa: E402
    FIXTURE_CREATOR,
    FIXTURE_EFFORT,
    FIXTURE_HOST,
    FIXTURE_MODEL,
    FIXTURE_PROVIDER,
    FIXTURE_RUNTIME,
    ThirdDriverPlugin,
)
from generic_spawn_smoke import _error_code  # noqa: E402
from session_launch_fixture_support import finish_fixture  # noqa: E402
from session_start_supply_smoke import _supply_fixture  # noqa: E402

import agent_messaging_plugin  # noqa: E402
from agent_messaging_plugin import plugin_startup, session_hosts  # noqa: E402
from agent_messaging_plugin.schema import TABLE_MANAGED_SESSION, TABLE_MODEL_CAPABILITY_CELL, TABLE_MODEL_CELL_POLICY  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from generic_spawn_smoke import _Fixture

_FIRST_MESSAGE = "  Start the fixture task.\n\nnaïve ✓\t\n"
_SRC = ROOT / "plugins/agent_messaging_plugin/src/agent_messaging_plugin"
_TEST_DIR = ROOT / "plugins/agent_messaging_plugin/tests"


class _ServiceProvider:
    """A plugin the manager guards: reachable only through its service interface."""


def _manager(*plugins: ThirdDriverPlugin) -> PluginManager:
    """A real plugin manager holding the given plugins and one guarded service provider."""
    manager = PluginManager()
    for plugin in plugins:
        manager.plugins[plugin.name] = plugin
    manager.plugins["state_provider_stub"] = cast("Any", _ServiceProvider())
    guarded = manager._dispatcher._get_service_name_for_plugin  # noqa: SLF001 -- the guard is the behaviour under test

    def service_of(name: str) -> str | None:
        return "state_service" if name == "state_provider_stub" else guarded(name)

    cast("Any", manager._dispatcher)._get_service_name_for_plugin = service_of  # noqa: SLF001
    return manager


@contextmanager
def _started(fx: _Fixture, *plugins: ThirdDriverPlugin) -> Generator[None]:
    """Start the messaging plugin's services with the given plugins loaded; restore the built-ins after."""
    fx.plugin.orchestrator_ref = SimpleNamespace(plugin_manager=_manager(*plugins))
    with ExitStack() as stack:
        stack.enter_context(patch.object(fx.plugin._launch_jobs, "start"))  # noqa: SLF001
        stack.enter_context(patch.object(fx.plugin._choreography, "_start_choreography_worker"))
        started = plugin_startup._f5_start_services(fx.plugin)
    assert started.get("action_status") == "completed", started
    try:
        yield
    finally:
        session_hosts.collect_harness_providers(_manager())


def _params(fx: _Fixture, **overrides: object) -> dict[str, Any]:
    fixture: dict[str, object] = {"agent_runtime": FIXTURE_RUNTIME, "host": FIXTURE_HOST, "model": FIXTURE_MODEL, "effort": FIXTURE_EFFORT, "first_message": _FIRST_MESSAGE}
    return fx.generic_params(**{**fixture, **overrides})


def _job_result(fx: _Fixture, receipt: dict[str, Any]) -> dict[str, Any]:
    assert receipt.get("action_status") == "completed", receipt
    finish_fixture(fx.plugin)
    manager = fx.plugin._try_acquire_async_job_manager()  # noqa: SLF001
    payload = cast("dict[str, Any]", manager.get_job_payload(str(receipt["data"]["job_id"]), "result")["data"]["payload"])
    assert payload.get("action_status") == "completed", payload
    return cast("dict[str, Any]", payload["data"])


def _check_started(fx: _Fixture, plugin: ThirdDriverPlugin, instance: str, workspace: str) -> None:
    (row,) = fx.rows(TABLE_MANAGED_SESSION)
    assert (row["agent_instance_id"], row["agent_runtime"], row["host"]) == (instance, FIXTURE_RUNTIME, FIXTURE_HOST), row
    (spec,) = plugin.driver.specs
    assert (spec["workspace"], spec["first_turn"], spec["agent_runtime"]) == (workspace, _FIRST_MESSAGE, FIXTURE_RUNTIME), spec


def case_1a_spawn_session_starts_the_fixture_runtime() -> None:
    plugin = ThirdDriverPlugin()
    with _supply_fixture() as fx, _started(fx, plugin):
        data = _job_result(fx, fx.call("spawn_session", _params(fx), caller=None))
        assert (data["agent_runtime"], data["host"], data["first_turn_delivered"]) == (FIXTURE_RUNTIME, FIXTURE_HOST, True), data
        _check_started(fx, plugin, str(data["agent_instance_id"]), fx.workspace)
        assert fx.driver.specs == [], "the built-in default host was not used"


def case_1b_ensure_session_starts_the_fixture_runtime() -> None:
    plugin = ThirdDriverPlugin()
    with _supply_fixture() as fx, _started(fx, plugin):
        envelope = fx.call("ensure_session", _params(fx, asker="fixture-asker", label="fixture-1", invocation_digest="inv:fixture"), caller=None)
        finish_fixture(fx.plugin)
        assert envelope.get("action_status") == "completed", envelope
        data = cast("dict[str, Any]", envelope["data"])
        assert data["kind"] == "acknowledged" and data["committed"]["decision"] == "started", data
        _check_started(fx, plugin, str(data["committed"]["session_ref"]), fx.workspace)


def case_2_unknown_and_blank_runtime_are_refused_by_name() -> None:
    plugin = ThirdDriverPlugin()
    with _supply_fixture() as fx, _started(fx, plugin):
        spawned = fx.call("spawn_session", _params(fx, agent_runtime="nonesuch"), caller=None)
        assert _error_code(spawned) == "agent_runtime_unsupported", spawned
        message = str(spawned["error"]["message"])
        assert "'nonesuch'" in message and FIXTURE_RUNTIME in message and session_hosts.AGENT_RUNTIME_CODEX in message, message
        ensured = fx.call("ensure_session", _params(fx, agent_runtime="nonesuch", asker="a", label="l", invocation_digest="inv:n"), caller=None)
        finish_fixture(fx.plugin)
        data = cast("dict[str, Any]", ensured.get("data") or {})
        assert data.get("kind") == "refused" and '"agent_runtime_unsupported"' in data["fact"]["payload_canonical"], ensured
        assert "nonesuch" in data["fact"]["payload_canonical"] and FIXTURE_RUNTIME in data["fact"]["payload_canonical"], data["fact"]
        blank = fx.call("spawn_session", _params(fx, agent_runtime="  "), caller=None)
        assert _error_code(blank) == "generic_spawn_field_required", blank
        assert fx.rows("job") == [] and fx.rows(TABLE_MANAGED_SESSION) == [] and plugin.driver.specs == [], (fx.rows("job"), fx.rows(TABLE_MANAGED_SESSION))


def case_3_a_duplicate_provider_fails_collection_naming_both() -> None:
    from agent_messaging_plugin.session_hosts import HarnessProviderConflictError  # noqa: PLC0415 -- red on base by itself

    before = dict(session_hosts._REGISTRY)  # noqa: SLF001 -- the registry is the observation
    first, second = ThirdDriverPlugin("fixture_one"), ThirdDriverPlugin("fixture_two")
    try:
        session_hosts.collect_harness_providers(_manager(first, second))
    except HarnessProviderConflictError as exc:
        text = str(exc)
        assert text.startswith("harness_provider_conflict") and "'fixture_one'" in text and "'fixture_two'" in text and repr((FIXTURE_RUNTIME, FIXTURE_HOST)) in text, text
    else:
        raise AssertionError("two providers for one (runtime, host) were collected")
    assert dict(session_hosts._REGISTRY) == before, "a refused collection changed the registry"  # noqa: SLF001

    class _ClaimsBuiltIn(ThirdDriverPlugin):
        def host_drivers(self) -> dict[tuple[str, str], Any]:
            return {(session_hosts.AGENT_RUNTIME_CLAUDE_CODE, "tmux"): self.driver}

    try:
        session_hosts.collect_harness_providers(_manager(_ClaimsBuiltIn("shadow_plugin")))
    except HarnessProviderConflictError as exc:
        text = str(exc)
        assert session_hosts.BUILT_IN_PROVIDER in text and "'shadow_plugin'" in text and "('claude_code', 'tmux')" in text, text
    else:
        raise AssertionError("a provider replaced a built-in driver")
    assert dict(session_hosts._REGISTRY) == before, "a refused collection changed the registry"  # noqa: SLF001


def _harness_context() -> Any:
    from agent_messaging_plugin.model_capability_harness import HarnessContext, ProcessResult  # noqa: PLC0415

    def no_process(argv: Sequence[str], timeout: float) -> ProcessResult:
        del timeout
        return ProcessResult(127, "", f"not run: {argv[0]}")

    return HarnessContext(home=Path("/nonexistent-home"), codex_binary=Path("/nonexistent-codex"), run=no_process, now=datetime.now(UTC))


def case_5_the_fixture_adapter_reaches_every_catalog_reader() -> None:
    from agent_messaging_plugin import model_capability_fetch, model_capability_store, model_capability_verbs  # noqa: PLC0415

    plugin = ThirdDriverPlugin()
    with _supply_fixture() as fx, _started(fx, plugin):
        assert FIXTURE_RUNTIME in model_capability_store.known_runtimes(), model_capability_store.known_runtimes()
        assert model_capability_verbs._runtime_constraint(FIXTURE_RUNTIME) == FIXTURE_RUNTIME  # noqa: SLF001
        assert model_capability_store._runtime_providers()[FIXTURE_RUNTIME] == FIXTURE_PROVIDER  # noqa: SLF001
        lists = model_capability_fetch._read_harnesses(_harness_context())  # noqa: SLF001
        assert lists[FIXTURE_RUNTIME].offered_models[0].model_id == FIXTURE_MODEL and plugin.harness_reads == 1, lists[FIXTURE_RUNTIME]
        assert FIXTURE_CREATOR not in {creator for creator, _count in model_capability_fetch._unmapped_creators(())}  # noqa: SLF001
        now = datetime.now(UTC)
        fx.state.rows.setdefault(TABLE_MODEL_CAPABILITY_CELL, []).append(
            {"id": "mcc-fixture", "provider": FIXTURE_PROVIDER, "runtime": FIXTURE_RUNTIME, "model": FIXTURE_MODEL, "effort": FIXTURE_EFFORT, "enabled": True, "acceptance": "accepted", "created_at": now, "updated_at": now},
        )
        fx.state.rows.setdefault(TABLE_MODEL_CELL_POLICY, []).append(
            {"id": "mcp-current", "rules": [{"id": "fixture-off", "selector": {"runtime": FIXTURE_RUNTIME}, "enabled": False}], "created_at": now, "updated_at": now},
        )
        refused = fx.call("spawn_session", _params(fx), caller=None)
        finish_fixture(fx.plugin)
        assert _error_code(refused) == "model_off" and "fixture-off" in str(refused["error"]["message"]), refused
        assert plugin.driver.specs == [] and fx.rows(TABLE_MANAGED_SESSION) == [], plugin.driver.specs


class _Unruntimed(ast.NodeVisitor):
    """Constructions of the two runtime-bearing types that name no agent_runtime."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.found: list[str] = []

    def visit_Call(self, node: ast.Call) -> None:
        name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""
        spread = any(keyword.arg is None for keyword in node.keywords)
        named = any(keyword.arg == "agent_runtime" for keyword in node.keywords)
        positional = len(node.args) >= (3 if name == "ManagedSessionSpec" else 1)
        if name in {"ManagedSessionSpec", "SpawnSessionRequest"} and not (spread or named or positional):
            self.found.append(f"{self.path.relative_to(ROOT)}:{node.lineno}")
        self.generic_visit(node)


def case_7_no_construction_omits_the_runtime() -> None:
    found: list[str] = []
    for path in sorted([*_SRC.rglob("*.py"), *_TEST_DIR.rglob("*.py")]):
        sweep = _Unruntimed(path)
        sweep.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        found.extend(sweep.found)
    assert found == [], f"{len(found)} constructions without agent_runtime: {found[:10]}"


def case_service_provider_plugins_are_skipped_not_refused() -> None:
    manager = _manager()
    try:
        manager.get_plugin("state_provider_stub")
    except FrameworkError:
        pass
    else:
        raise AssertionError("the stub service provider was not guarded, so this case proves nothing")
    session_hosts.collect_harness_providers(manager)
    assert FIXTURE_RUNTIME not in session_hosts.supported_agent_runtimes(), session_hosts.supported_agent_runtimes()


def main() -> int:
    assert Path(str(agent_messaging_plugin.__file__)).resolve().is_relative_to(ROOT), "lane source provenance"
    fixture_file = Path(str(sys.modules[ThirdDriverPlugin.__module__].__file__)).resolve()
    assert not fixture_file.is_relative_to(_SRC.parent), f"the fixture lives outside agent_messaging_plugin/src: {fixture_file}"
    cases = (
        case_1a_spawn_session_starts_the_fixture_runtime,
        case_1b_ensure_session_starts_the_fixture_runtime,
        case_2_unknown_and_blank_runtime_are_refused_by_name,
        case_3_a_duplicate_provider_fails_collection_naming_both,
        case_5_the_fixture_adapter_reaches_every_catalog_reader,
        case_7_no_construction_omits_the_runtime,
        case_service_provider_plugins_are_skipped_not_refused,
    )
    failures = 0
    for case in cases:
        try:
            case()
        except Exception as exc:  # noqa: BLE001 -- each case reports its own failure, red on base included
            failures += 1
            print(f"FAIL {case.__name__}: {type(exc).__name__}: {exc}")
        else:
            print(f"PASS {case.__name__}")
    print(f"\n{len(cases) - failures} passed, {failures} failed")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
