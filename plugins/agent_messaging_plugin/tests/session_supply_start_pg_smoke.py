#!/usr/bin/env python3
"""``ensure_session`` (solet.session_supply.v1, exact start) on private PostgreSQL: cases P01 to P05.

Run only under the repository's private PostgreSQL provisioner
(``quality_gates/provision_test_pg.py --exec``); a missing fixture exits 77
(UNMEASURED), which is never a pass. Two state services each own a connection pool
through the PostgreSQL state plugin over one private schema, and two plugin
instances (two launch coordinators) run over them in this one process. The schema
is the plugin's own declarations, applied by the state plugin's declarative
lifecycle. A recording driver stands in for the tmux host. This module never opens
a driver connection or executes SQL, and never touches a live database.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from threading import Barrier, BrokenBarrierError, Event, Thread
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
for _source in (_ROOT / "ananta/src", _ROOT / "plugins/agent_messaging_plugin/src", _ROOT / "plugins/postgres_state_management_plugin/src", _ROOT / "ananta/tests/core/actions", Path(__file__).resolve().parent):
    sys.path.insert(0, str(_source))

import postgres_state_management_plugin  # noqa: E402
from ananta.config.core_schemas import CoreSchemaDefinitions  # noqa: E402
from ananta.core.state.async_job_manager import AsyncJobManager  # noqa: E402
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph  # noqa: E402
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE  # noqa: E402
from ananta.llm.agent_messaging.state_results import require_records  # noqa: E402
from ananta.services.plugin_schema_service.serialization import to_json  # noqa: E402
from ananta.types.schema_types import SchemaDefinition  # noqa: E402
from generic_spawn_smoke import _RecordingDriver  # noqa: E402
from session_launch_fixture_support import dispatch  # noqa: E402

import agent_messaging_plugin  # noqa: E402
import ananta  # noqa: E402
from agent_messaging_plugin import session_hosts, session_launch_jobs, session_supply_start  # noqa: E402
from agent_messaging_plugin.plugin import AgentMessagingPlugin  # noqa: E402
from agent_messaging_plugin.schema import LIFECYCLE_SPAWNING, LIFECYCLE_TERMINATED, TABLE_MANAGED_SESSION, TABLE_SESSION_TRANSITION  # noqa: E402
from agent_messaging_plugin.session_launch_jobs import active_supply_operations, begin_supply_operation, end_supply_operation, owner_is_gone, run_reserved_restart  # noqa: E402
from agent_messaging_plugin.session_launch_store import LAUNCH_TABLE, owner_alive, release_launch, reserve_launch  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import ManagedSessionSpec, managed_session_record  # noqa: E402
from agent_messaging_plugin.session_supply_store import (  # noqa: E402
    TABLE_SESSION_SUPPLY_CLAIM,
    LaunchOwner,
    SupplyIdentity,
    abandon_unstarted,
    canonical_json,
    insert_refused_claim,
    insert_started_claim_and_session,
)
from quality_gates.private_test_pg import MANIFEST_ENV, ledger_fixture, skip_fixture  # noqa: E402

_NS = AGENT_ROLE_BINDING_NAMESPACE
_ROUNDS = 20
_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


class _HoldingDriver(_RecordingDriver):
    """Records every host spec; ``hold`` may pause one spawn before it records."""

    def __init__(self) -> None:
        super().__init__()
        self.hold: Callable[[dict[str, object]], None] | None = None
        self._lock = threading.Lock()

    def spawn(self, spec: object) -> str:
        if self.hold is not None:
            self.hold(cast(dict[str, object], spec))
        with self._lock:
            return super().spawn(spec)


def _plugin(state: Any) -> Any:
    plugin: Any = AgentMessagingPlugin()
    plugin._get_state_service = lambda: state
    plugin._try_acquire_async_job_manager = lambda: AsyncJobManager(state, FlowRuntimeGraph(state))
    return plugin


def _merged(definitions: list[SchemaDefinition]) -> dict[str, SchemaDefinition]:
    """One schema per namespace holding every declared table, as the state service reads them."""
    merged: dict[str, SchemaDefinition] = {}
    for definition in definitions:
        current = merged.get(definition.namespace)
        merged[definition.namespace] = definition if current is None else replace(current, tables={**current.tables, **definition.tables})
    return merged


class Fixture:
    """Two state services and two plugin instances over one private schema."""

    def __init__(self) -> None:
        self.stack = ExitStack()
        self.states: list[Any] = []
        self.plugins: list[Any] = []
        self.driver = _HoldingDriver()
        self.workspace = tempfile.mkdtemp(prefix="session-supply-pg-")
        self.installs: list[str] = []

    def open(self) -> None:
        if not os.environ.get(MANIFEST_ENV):
            raise SystemExit(skip_fixture())
        for module in (ananta, agent_messaging_plugin, postgres_state_management_plugin):
            _check(Path(str(module.__file__)).resolve().is_relative_to(_ROOT), "lane_source_provenance_" + module.__name__)
        core = CoreSchemaDefinitions.get_job_schema()
        for extra in (CoreSchemaDefinitions.get_job_payload_schema(), CoreSchemaDefinitions.get_action_events_schema(), CoreSchemaDefinitions.get_flows_schema()):
            core.tables.update(extra.tables)
        definitions = [*AgentMessagingPlugin().get_schema_definitions(), core]
        merged = _merged(definitions)
        physical_schema = "session_supply_test_" + uuid4().hex[:12]
        for index in range(2):
            owner = self.stack.enter_context(ledger_fixture("messaging_write", schema=physical_schema))
            if index == 0:
                self.installs = [str(owner.plugin.install_plugin_schema(item.namespace, to_json(item))["status"]) for item in definitions]
            owner.state.set_schema_manager(SimpleNamespace(get_schema=merged.get))  # pyright: ignore[reportArgumentType]
            self.states.append(owner.state)
            self.plugins.append(_plugin(owner.state))
        self.stack.enter_context(patch.dict(session_hosts._REGISTRY, {(session_hosts.DEFAULT_AGENT_RUNTIME, session_hosts.DEFAULT_HOST): self.driver}))  # noqa: SLF001 -- test seam
        self.stack.enter_context(patch.dict(os.environ, {}, clear=False))
        os.environ.pop("FLEET_SESSION_HOST", None)

    def close(self) -> None:
        for plugin in self.plugins:
            with suppress(Exception):
                plugin._launch_jobs.stop()
        self.stack.close()
        shutil.rmtree(self.workspace, ignore_errors=True)

    def params(self, label: str, **overrides: object) -> dict[str, Any]:
        return {
            "agent_runtime": session_hosts.DEFAULT_AGENT_RUNTIME,
            "model": "claude-fixture-model",
            "effort": "high",
            "workspace": self.workspace,
            "first_message": "Supply smoke first turn.",
            "permission_mode": "bypassPermissions",
            "asker": "graph-pg-supplier",
            "label": label,
            "invocation_digest": "inv:pg",
            **overrides,
        }

    def ensure(self, index: int, label: str, **overrides: object) -> dict[str, Any]:
        """One ensure through plugin dispatch; wait for any launch it handed off."""
        plugin = self.plugins[index]
        envelope = dispatch("ensure_session", plugin, self.params(label, **overrides))
        _settle_worker(plugin)
        return envelope

    def claims(self, label: str) -> list[dict[str, Any]]:
        query = {"table": TABLE_SESSION_SUPPLY_CLAIM, "filters": {"label": label}}
        return [dict(row) for row in require_records(self.states[1].read_state(_NS, query))]

    def sessions(self, label: str) -> list[dict[str, Any]]:
        query = {"table": TABLE_MANAGED_SESSION, "filters": {"label": label}}
        return [dict(row) for row in require_records(self.states[1].read_state(_NS, query))]

    def slots(self) -> list[dict[str, Any]]:
        query = {"table": LAUNCH_TABLE, "filters": {"resource_key": "session_launch"}}
        return [dict(row) for row in require_records(self.states[1].read_state(_NS, query))]

    def transitions(self, instance: str) -> list[dict[str, Any]]:
        query = {"table": TABLE_SESSION_TRANSITION, "filters": {"agent_instance_id": instance}}
        return [dict(row) for row in require_records(self.states[1].read_state(_NS, query))]

    def specs(self, label: str) -> int:
        return sum(1 for spec in self.driver.specs if spec.get("local_name") == label)

    def job(self, job_id: str) -> dict[str, Any]:
        manager = self.plugins[1]._try_acquire_async_job_manager()
        return cast(dict[str, Any], manager.get_job(job_id)["data"]["job"])


def _settle_worker(plugin: Any) -> None:
    """Wait for the launch this plugin last handed to its worker, if any."""
    if plugin._launch_jobs.future is not None:
        plugin._launch_jobs.future.result(timeout=30)


def _kind(envelope: dict[str, Any]) -> str:
    if envelope.get("action_status") != "completed":
        return "failure:" + str((envelope.get("error") or {}).get("code"))
    return str(envelope["data"]["kind"])


def _field(envelope: dict[str, Any], name: str) -> Any:
    return (envelope.get("data") or {}).get(name)


def _shape(envelope: dict[str, Any]) -> tuple[str, object, object]:
    """The reply kind, already_started and the committed session_ref."""
    return _kind(envelope), _field(envelope, "already_started"), (_field(envelope, "committed") or {}).get("session_ref")


def _busy_owner(envelope: dict[str, Any]) -> tuple[str, object, object]:
    """The reply kind, its pending reason and the operation the busy slot names."""
    owner = (_field(envelope, "detail") or {}).get("owner") or {}
    return _kind(envelope), _field(envelope, "reason"), owner.get("operation_id")


def check_schema(fx: Fixture) -> None:
    _check(set(fx.installs) <= {"installed", "updated", "no_op", "adopted", "installed_and_adopted"}, f"declared_schemas_installed {sorted(set(fx.installs))}")
    _check(fx.claims("never-claimed") == [] and fx.slots() == [], "claim_and_slot_tables_readable_and_empty")


@contextmanager
def _missed_reads(misses: int) -> Generator[None]:
    """The first ``misses`` claim reads in each thread report no claim, as a stale read would."""
    real = session_supply_start.read_claim
    seen = threading.local()

    def read(state: Any, asker: str, label: str) -> dict[str, Any] | None:
        count = getattr(seen, "count", 0)
        seen.count = count + 1
        return None if count < misses else real(state, asker, label)

    with patch.object(session_supply_start, "read_claim", read):
        yield


def _meeting_reads(barrier: Barrier) -> Callable[[Any, str, str], dict[str, Any] | None]:
    """Claim reads that, once per thread and only on a miss, wait until both callers have read."""
    real = session_supply_start.read_claim
    waited = threading.local()

    def read_then_meet(state: Any, asker: str, claim_label: str) -> dict[str, Any] | None:
        claim = real(state, asker, claim_label)
        if claim is None and not getattr(waited, "done", False):
            waited.done = True
            with suppress(BrokenBarrierError):
                barrier.wait(timeout=5)
        return claim

    return read_then_meet


def _concurrent(fx: Fixture, label: str) -> list[dict[str, Any]]:
    """Both coordinators ensure one key at once, each having read no claim before either decides."""
    with patch.object(session_supply_start, "read_claim", _meeting_reads(Barrier(2))), ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(fx.ensure, index, label) for index in (0, 1)]
        return [future.result(timeout=60) for future in futures]


def _round(fx: Fixture, label: str) -> tuple[bool, str]:
    replies = _concurrent(fx, label)
    kinds = sorted(_kind(reply) for reply in replies)
    finals = [reply if _kind(reply) == "acknowledged" else fx.ensure(index, label) for index, reply in enumerate(replies)]
    observed = (
        sorted(_kind(final) for final in finals),
        len({_shape(final)[2] for final in finals}),
        [_shape(reply)[1] for reply in replies].count(False),
        (len(fx.claims(label)), len(fx.sessions(label)), fx.specs(label)),
        kinds in (["acknowledged", "acknowledged"], ["acknowledged", "pending"]),
    )
    return observed == (["acknowledged", "acknowledged"], 1, 1, (1, 1, 1), True), ",".join(kinds)


def check_p01_concurrent(fx: Fixture) -> None:
    outcomes = [_round(fx, f"p01-{index}") for index in range(_ROUNDS)]
    shapes = sorted({shape for _ok, shape in outcomes})
    passed = sum(1 for ok, _shape in outcomes if ok)
    print(f"        reach: {passed}/{_ROUNDS} rounds one claim, one row, one host spec; reply shapes {shapes}")
    _check(passed == _ROUNDS, "p01_two_coordinators_one_claim_one_row_one_spec_per_round")
    _check(fx.slots() == [] and active_supply_operations() == frozenset(), "p01_slot_released_and_record_empty")


def _check_refused_wins(fx: Fixture) -> None:
    """A started insert that meets a stored refusal rolls back and answers the refusal."""
    label = "p02-refused-wins"
    missing = os.path.join(fx.workspace, "p02-later")
    refused = fx.ensure(0, label, workspace=missing)
    os.mkdir(missing)
    with _missed_reads(2):
        loser = fx.ensure(1, label, workspace=missing)
    observed = (_kind(refused), _kind(loser), canonical_json(_field(loser, "fact")), canonical_json(_field(loser, "committed")))
    expected = ("refused", "refused", canonical_json(_field(refused, "fact")), canonical_json(_field(refused, "committed")))
    _check(observed == expected, "p02_started_insert_loses_to_stored_refusal_and_answers_it")
    _check((len(fx.claims(label)), len(fx.sessions(label)), fx.specs(label)) == (1, 0, 0), "p02_lost_started_insert_rolled_back_its_row")


def _check_started_wins(fx: Fixture) -> dict[str, Any]:
    """A refusal that meets a stored start writes nothing and answers the start."""
    label = "p02-started-wins"
    present = os.path.join(fx.workspace, "p02-present")
    os.mkdir(present)
    started = fx.ensure(0, label, workspace=present)
    os.rmdir(present)
    # The workspace refusal is raised before admission's own claim read, so one hidden read is the stale view.
    with _missed_reads(1):
        loser = fx.ensure(1, label, workspace=present)
    observed = (_kind(started), _kind(loser), canonical_json(_field(loser, "committed")), _field(loser, "already_started"))
    _check(observed == ("acknowledged", "acknowledged", canonical_json(_field(started, "committed")), True), "p02_refusal_insert_loses_to_stored_start_and_answers_it")
    (claim,) = fx.claims(label)
    _check((claim["decision"], claim["refusal_payload"], fx.specs(label)) == ("started", None, 1), "p02_stored_start_unchanged")
    return claim


def _check_direct_inserts(fx: Fixture, claim: dict[str, Any]) -> None:
    """Either kind of second insert, made directly, changes no stored row."""
    label = str(claim["label"])
    state = fx.states[0]
    identity = SupplyIdentity(str(claim["asker"]), label, "inv:direct", "sha256:direct", "", "supply-pg-smoke")
    before = canonical_json(fx.claims(label))
    inserted = insert_refused_claim(state, identity, {"code": "direct", "message": "direct", "data": {}})
    row = managed_session_record(ManagedSessionSpec(agent_instance_id="agi-p02-direct", host="tmux", label=label))
    try:
        insert_started_claim_and_session(state, identity, LaunchOwner(f"session-supply-{'1' * 32}", os.getpid(), "token"), row)
        raised = False
    except Exception:  # noqa: BLE001 -- the unique key refusal is the observation
        raised = True
    observed = (inserted, raised, canonical_json(fx.claims(label)), len(fx.sessions(label)))
    _check(observed == (False, True, before, 1), "p02_direct_second_inserts_change_nothing")


def check_p02_second_insert(fx: Fixture) -> None:
    _check_refused_wins(fx)
    _check_direct_inserts(fx, _check_started_wins(fx))


def _stop_after_bind(fx: Fixture) -> Any:
    real = session_supply_start.bind_launch_job

    def bind_then_stop(state: Any, claim_id: str, job_id: str) -> bool:
        bound = real(state, claim_id, job_id)
        fx.plugins[0]._launch_jobs.stop()
        return bound

    return patch.object(session_supply_start, "bind_launch_job", bind_then_stop)


def _processing_fails() -> Any:
    real = AsyncJobManager.update_job

    def update(manager: AsyncJobManager, job_id: str, updates: dict[str, object]) -> dict[str, object]:
        if updates == {"status": "processing"}:
            raise RuntimeError("injected update_job(processing) failure")
        return real(manager, job_id, updates)

    return patch.object(AsyncJobManager, "update_job", update)


def _failed_paths(fx: Fixture) -> dict[str, Callable[[], Any]]:
    return {
        "create_job": lambda: patch.object(AsyncJobManager, "create_job", side_effect=RuntimeError("injected create_job failure")),
        "bind": lambda: patch.object(session_supply_start, "bind_launch_job", side_effect=RuntimeError("injected bind failure")),
        "stopped": lambda: _stop_after_bind(fx),
        "submit": lambda: patch.object(fx.plugins[0]._launch_jobs._executor, "submit", side_effect=RuntimeError("injected executor submit failure")),
        "processing": _processing_fails,
        "closure": lambda: patch.object(session_supply_start, "mark_launch_started", side_effect=RuntimeError("injected failure before the mark")),
    }


def _settled_unrun(fx: Fixture, label: str) -> bool:
    """The claim is fenced, its row ended FAILED, no host was launched, the slot and record are free."""
    (claim,) = fx.claims(label)
    (row,) = fx.sessions(label)
    reasons = [str(item.get("reason")) for item in fx.transitions(str(claim["agent_instance_id"]))]
    observed = (claim["launch_abandoned_at"] is not None, claim["launch_started_at"], row["lifecycle_state"], row["end_reason"], reasons, fx.specs(label), fx.slots(), active_supply_operations())
    return observed == (True, None, LIFECYCLE_TERMINATED, "failed", ["ended: host launch never began"], 0, [], frozenset())


def _check_failed_path(fx: Fixture, name: str, inject: Callable[[], Any]) -> None:
    """The path settles unrun, the same request answers the stored start, and the next key still admits."""
    label = f"p03-{name}"
    with inject():
        first = fx.ensure(0, label)
    fx.plugins[0]._launch_jobs.start()
    print(f"        reach: {name}: first reply {_kind(first)}")
    settled = _settled_unrun(fx, label)
    (claim,) = fx.claims(label)
    job_status = fx.job(str(claim["launch_job_id"]))["status"] if claim["launch_job_id"] else "none"
    again = fx.ensure(0, label)
    fresh = fx.ensure(0, f"{label}-next")
    observed = (settled, job_status in {"error", "none"}, _shape(again), (len(fx.claims(label)), len(fx.sessions(label)), fx.specs(label)), _shape(fresh)[:2], fx.specs(f"{label}-next"))
    expected = (True, True, ("acknowledged", True, claim["agent_instance_id"]), (1, 1, 0), ("acknowledged", False), 1)
    _check(observed == expected, f"p03_{name}_settles_and_never_launches (job={job_status})")


def check_p03_failed_admission(fx: Fixture) -> None:
    for name, inject in _failed_paths(fx).items():
        _check_failed_path(fx, name, inject)


def _check_self_idle_release(fx: Fixture, operation_id: str) -> None:
    with patch.object(session_launch_jobs.logger, "warning") as advisory:
        fresh = fx.ensure(1, "p04-next")
    released = [(call.args[1], call.args[-1]) for call in advisory.call_args_list if str(call.args[0]).startswith("Launch reservation released")]
    _check((_kind(fresh), (operation_id, "self_idle") in released) == ("acknowledged", True), "p04_next_reservation_frees_the_retained_slot_by_self_idle")


def _check_cleanup_failure(fx: Fixture) -> None:
    """A not-run cleanup that fails retains the slot and still leaves the record; self-idle proof frees it."""
    label = "p04-cleanup-fails"
    with (
        patch.object(fx.plugins[0]._launch_jobs._executor, "submit", side_effect=RuntimeError("injected executor submit failure")),
        patch.object(session_supply_start, "read_managed_session", side_effect=RuntimeError("injected cleanup failure before the end")),
    ):
        first = fx.ensure(0, label)
    (claim,) = fx.claims(label)
    slots = fx.slots()
    _check((_kind(first), active_supply_operations()) == ("failure:session_supply_failed", frozenset()), "p04_cleanup_failure_still_leaves_the_record")
    retained = slots[0] if len(slots) == 1 else {}
    _check((retained.get("operation_id"), retained.get("owner_pid")) == (claim["launch_operation_id"], os.getpid()), "p04_slot_retained_by_the_failed_cleanup")
    manager = fx.plugins[1]._try_acquire_async_job_manager()
    _check(owner_is_gone(manager, retained, owner_alive(retained)) == "self_idle", "p04_self_idle_proof_holds_for_the_retained_slot")
    _check_self_idle_release(fx, str(claim["launch_operation_id"]))


def _check_active_record_owner(fx: Fixture) -> None:
    holder = begin_supply_operation()
    reserve_launch(fx.states[1], holder)
    try:
        busy = fx.ensure(0, "p04-under-active")
        kept = [row["operation_id"] for row in fx.slots()]
    finally:
        release_launch(fx.states[1], holder, os.getpid())
        end_supply_operation(holder)
    observed = (_busy_owner(busy), kept, fx.claims("p04-under-active"))
    _check(observed == (("pending", "launch_busy", holder), [holder], []), "p04_active_record_owner_answers_launch_busy")


def check_p04_cleanup_failure_and_holders(fx: Fixture) -> None:
    _check_cleanup_failure(fx)
    _check_active_record_owner(fx)
    _check_spawn_holder(fx)
    _check_restart_holder(fx)


def _check_spawn_holder(fx: Fixture) -> None:
    """A spawn_session launch held inside its host spawn, in the other coordinator, answers launch_busy."""
    entered, release = Event(), Event()

    def hold(spec: dict[str, object]) -> None:
        if spec.get("local_name") == "p04-spawn-holder":
            entered.set()
            assert release.wait(30), "spawn holder release"

    params = {name: value for name, value in fx.params("p04-spawn-holder", asker="graph-one-holder").items() if name != "invocation_digest"}
    fx.driver.hold = hold
    try:
        receipt = dispatch("spawn_session", fx.plugins[1], params)
        observed = fx.slots() if entered.wait(30) else []
        busy = fx.ensure(0, "p04-under-spawn")
        after = fx.slots()
    finally:
        release.set()
        fx.driver.hold = None
        _settle_worker(fx.plugins[1])
    holder = [str(row["operation_id"]) for row in observed]
    _check(
        (receipt["action_status"], [op[:7] for op in holder], _busy_owner(busy)) == ("completed", ["launch-"], ("pending", "launch_busy", "".join(holder))),
        "p04_active_spawn_session_holder_answers_launch_busy",
    )
    _check((after, fx.claims("p04-under-spawn"), fx.specs("p04-under-spawn"), fx.slots()) == (observed, [], 0, []), "p04_spawn_holder_row_preserved_no_claim_no_host")


def _check_restart_holder(fx: Fixture) -> None:
    """A restart held inside its effect, under the existing job's reservation, answers launch_busy."""
    state = fx.states[1]
    manager = fx.plugins[1]._try_acquire_async_job_manager()
    job_id = str(manager.create_job("agent_messaging_plugin", "restart_session", {"notes": "p04 restart holder"})["data"]["job_id"])
    entered, release = Event(), Event()

    def operation(request: dict[str, object]) -> dict[str, object]:
        del request
        entered.set()
        assert release.wait(30), "restart holder release"
        return {"restarted": True}

    worker = Thread(target=run_reserved_restart, args=(manager, state, job_id, operation))
    worker.start()
    try:
        observed = fx.slots() if entered.wait(30) else []
        busy = fx.ensure(0, "p04-under-restart")
        after = fx.slots()
    finally:
        release.set()
        worker.join(30)
    holder = [row["operation_id"] for row in observed]
    _check((holder, _busy_owner(busy)) == ([f"restart:{job_id}"], ("pending", "launch_busy", f"restart:{job_id}")), "p04_active_restart_holder_answers_launch_busy")
    _check((after, fx.claims("p04-under-restart"), fx.specs("p04-under-restart"), fx.slots()) == (observed, [], 0, []), "p04_restart_holder_row_preserved_no_claim_no_host")


def _check_abandon_first(fx: Fixture) -> None:
    """The fence lands while the launch waits to mark: the mark loses and the driver never runs."""
    real_mark = session_supply_start.mark_launch_started
    paused, resume = Event(), Event()

    def mark_after_pause(state: Any, claim_id: str) -> bool:
        paused.set()
        assert resume.wait(30), "mark resume"
        return real_mark(state, claim_id)

    label = "p05-abandon-first"
    with patch.object(session_supply_start, "mark_launch_started", mark_after_pause):
        first = dispatch("ensure_session", fx.plugins[0], fx.params(label))
        fenced = abandon_unstarted(fx.states[1], str(fx.claims(label)[0]["id"])) if paused.wait(30) else None
        resume.set()
        _settle_worker(fx.plugins[0])
    (claim,) = fx.claims(label)
    job_id = str(claim["launch_job_id"])
    error = fx.plugins[1]._try_acquire_async_job_manager().get_job_payload(job_id, "error")["data"]["payload"]
    observed = (_kind(first), fenced, fx.job(job_id)["status"], error.get("code"))
    _check(observed == ("acknowledged", True, "error", "launch_abandoned"), "p05_abandon_first_mark_loses_job_ends_launch_abandoned")
    _check(_settled_unrun(fx, label), "p05_abandon_first_driver_never_called_row_ended")


def _check_mark_first(fx: Fixture) -> None:
    """The mark lands first: the late fence updates nothing and the host launch proceeds."""
    real_mark = session_supply_start.mark_launch_started
    marked, resume = Event(), Event()

    def mark_then_pause(state: Any, claim_id: str) -> bool:
        result = real_mark(state, claim_id)
        marked.set()
        assert resume.wait(30), "spawn resume"
        return result

    label = "p05-mark-first"
    with patch.object(session_supply_start, "mark_launch_started", mark_then_pause):
        first = dispatch("ensure_session", fx.plugins[0], fx.params(label))
        late_fence = abandon_unstarted(fx.states[1], str(fx.claims(label)[0]["id"])) if marked.wait(30) else None
        during = [row["lifecycle_state"] for row in fx.sessions(label)]
        resume.set()
        _settle_worker(fx.plugins[0])
    (claim,) = fx.claims(label)
    (row,) = fx.sessions(label)
    _check((_kind(first), late_fence, during) == ("acknowledged", False, [LIFECYCLE_SPAWNING]), "p05_mark_first_fence_updates_no_row")
    observed = (claim["launch_started_at"] is not None, claim["launch_abandoned_at"], row["lifecycle_state"], bool(row["host_ref"]), fx.specs(label))
    _check(observed == (True, None, LIFECYCLE_SPAWNING, True, 1), "p05_mark_first_row_not_ended_host_launched")


def check_p05_start_fence(fx: Fixture) -> None:
    _check_abandon_first(fx)
    _check_mark_first(fx)


def main() -> int:
    fixture = Fixture()
    try:
        fixture.open()
        check_schema(fixture)
        check_p01_concurrent(fixture)
        check_p02_second_insert(fixture)
        check_p03_failed_admission(fixture)
        check_p04_cleanup_failure_and_holders(fixture)
        check_p05_start_fence(fixture)
    finally:
        fixture.close()
    print()
    print(f"PASSED: {_passed}")
    print(f"FAILED: {len(_failed)}")
    for label in _failed:
        print(f"  - {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
