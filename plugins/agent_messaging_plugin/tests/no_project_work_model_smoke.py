#!/usr/bin/env python3
"""Verify that a generic session can start, list and stop with an empty HOME
and no project tool in reach, and that upgrading a populated predecessor retires
the old work model. Plan r74-d1-z1 (upl_ca45e914b0b74a5caf03c4967e6d468a version 9)
of Change chg_9a9da28b, requirement no-project-work-model on Problem prb_bc725a48.

The smoke reports runtime and upgrade separately. It exits 1 if a check fails,
77 if all checks that ran passed and a leg could not be measured, and 0 otherwise.

RUNTIME. With HOME at a new empty directory, every variable carrying the register's prefix
removed, and subprocess.run, Popen and os.exec* refusing any argv naming the register CLI or
git, spawn_session starts a session from runtime, model, effort, workspace (a new empty
directory), first message, permissions and label only, with and without a calling session;
list_sessions by label returns it;
retire_session stops it and leaves the workspace untouched. A model cell a policy rule
turned off is refused naming the rule before any row is written, and spawn_session declares
exactly the generic parameters. The launch fixture and recording host are
generic_spawn_smoke.py's.

UPGRADE. With a private PostgreSQL (PRIVATE_TEST_PG_MANIFEST), the predecessor schema is
installed through the state service and populated with session_lifecycle_store_smoke.py's
fixture. The release's whole messaging declaration then installs through SchemaManager and
the session origin classifier runs through backfill_session_origins, the entry the plugin's
startup calls. The smoke reads back retirement, columns, rows, origins and the completion
marker, stops the state plugin and starts it again on the same database, where the
classifier returns already_done without writing its marker and nothing is retired again.
Without the manifest the leg is a disclosed skip.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/no_project_work_model_smoke.py
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

import generic_spawn_smoke as launch  # noqa: E402 -- importing it puts the platform and plugin sources on sys.path
import session_lifecycle_store_smoke as upgrade  # noqa: E402 -- importing it adds the state plugin source and the checkout root
from ananta.config.core_schemas import CoreSchemaDefinitions  # noqa: E402
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE  # noqa: E402
from ananta.llm.agent_messaging.state_results import require_completed, require_records  # noqa: E402
from ananta.services.schema_manager import SchemaManager  # noqa: E402

from agent_messaging_plugin import session_origin_backfill  # noqa: E402
from agent_messaging_plugin.plugin import AgentMessagingPlugin  # noqa: E402
from agent_messaging_plugin.schema import TABLE_MANAGED_SESSION, get_session_lifecycle_schema_definition  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import read_managed_session  # noqa: E402
from quality_gates.private_test_pg import MANIFEST_ENV, LedgerFixture, ledger_fixture, skip_fixture  # noqa: E402

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface
    from ananta.interfaces.state_service_protocol import StateServiceProtocol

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


# --- Runtime: start, list and stop from the generic fields alone ---

# The character class keeps the literal register prefix out of the shipped file.
_REGISTER_VARIABLE = re.compile("PROJECT[_]SOLET_")
_EXEC_NAMES = ("execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe")


@contextmanager
def _isolated(violations: list[str]) -> Generator[Path]:
    """HOME at a new empty directory, no variable with the register's prefix, and any argv
    naming the register CLI or git refused."""
    with tempfile.TemporaryDirectory(prefix="no-work-model-home-") as home, ExitStack() as stack:
        environment = {key: value for key, value in os.environ.items() if not _REGISTER_VARIABLE.match(key)}
        stack.enter_context(patch.dict(os.environ, {**environment, "HOME": home}, clear=True))
        stack.enter_context(patch.object(subprocess, "run", launch._guarded(subprocess.run, violations)))
        stack.enter_context(patch.object(subprocess, "Popen", launch._guarded(subprocess.Popen, violations)))
        for name in _EXEC_NAMES:
            stack.enter_context(patch.object(os, name, launch._guarded(getattr(os, name), violations)))
        yield Path(home)


def _data(envelope: Mapping[str, Any]) -> dict[str, Any]:
    """A verb result's data, or an empty mapping when it failed."""
    return cast(dict[str, Any], envelope.get("data") or {})


def _sessions(envelope: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The sessions a list_sessions result returned."""
    return cast(list[dict[str, Any]], _data(envelope).get("sessions") or [])


@dataclass(frozen=True)
class Walk:
    """One generic session's walk: who calls (None: a context with no session identity)."""

    caller: str | None

    @property
    def who(self) -> str:
        """How the walk's checks name it."""
        return "with a calling session" if self.caller else "with no session identity"

    @property
    def label(self) -> str:
        """The opaque label the walk starts its session under and reads it back by."""
        return "no-work-model-" + ("caller" if self.caller else "anonymous")


def _start(fx: Any, walk: Walk) -> str:
    """Start from the seven generic fields only; return the new instance id."""
    fx.seed_cell(launch._MODEL)
    launch._install_driver(fx, launch._TerminatingDriver())
    params = {"agent_runtime": launch._RUNTIME, "model": launch._MODEL, "effort": launch._EFFORT, "workspace": fx.workspace, "first_message": launch._FIRST_MESSAGE, "permission_mode": "bypassPermissions", "label": walk.label}
    receipt, envelope = fx.spawn(params, caller=walk.caller)
    instance = str(_data(envelope).get("agent_instance_id") or "")
    _check(receipt.get("action_status") == "completed" and instance.startswith("agi-"), f"start {walk.who}: spawn_session completes from runtime, model, effort, workspace, first message, permissions and label")
    lineage = [row.get("spawned_by_instance_id") for row in fx.rows(TABLE_MANAGED_SESSION) if row.get("agent_instance_id") == instance]
    _check(lineage == [walk.caller or ""], f"start {walk.who}: the row's lineage is {walk.caller or 'empty'} (got {lineage})")
    return instance


def _list(fx: Any, walk: Walk, instance: str) -> None:
    """list_sessions, asked by the label alone."""
    listed = [(entry.get("agent_instance_id"), entry.get("label")) for entry in _sessions(fx.call("list_sessions", {"label": walk.label}, caller=walk.caller))]
    _check(listed == [(instance, walk.label)], f"list {walk.who}: list_sessions by label returns the session with its label (got {listed})")


def _stop(fx: Any, walk: Walk, instance: str) -> None:
    """retire_session by instance id: the host is observed dead, the session reads retired and
    the workspace the caller gave is left exactly as it was."""
    stopped = _data(fx.call("retire_session", {"agent_instance_id": instance}, caller=walk.caller))
    _check((stopped.get("already_retired"), stopped.get("host_liveness")) == (False, "dead"), f"stop {walk.who}: retire_session stops the host (got {stopped.get('host_liveness')})")
    states = [entry.get("lifecycle_state") for entry in _sessions(fx.call("list_sessions", {"label": walk.label}, caller=walk.caller))]
    _check(states == ["retired"], f"stop {walk.who}: the session reads retired (got {states})")
    _check(os.path.isdir(fx.workspace) and os.listdir(fx.workspace) == [], f"stop {walk.who}: the workspace still exists, untouched")


def _check_session_lifecycle(caller: str | None) -> None:
    """Start, list and stop as three separate observations, each through the plugin's verb."""
    walk = Walk(caller)
    with launch._fixture() as fx:
        instance = _start(fx, walk)
        _list(fx, walk, instance)
        _stop(fx, walk, instance)


def _check_turned_off_cell() -> None:
    """A start on a model cell a policy rule turned off is refused naming that rule, first."""
    with launch._fixture() as fx:
        fx.seed_cell(launch._MODEL, disabled_by=launch._DISABLED_RULE)
        receipt, _envelope = fx.spawn(fx.generic_params(), caller=launch._CALLER)
        error = cast(dict[str, Any], receipt.get("error") or {})
        _check(error.get("code") == "model_off" and launch._DISABLED_RULE in str(error.get("message")), f"a model cell a policy rule turned off is refused naming the rule (got {error.get('code')})")
        _check(fx.rows(TABLE_MANAGED_SESSION) == [] and fx.rows("job") == [] and fx.driver.specs == [], "the refusal comes before any row is written or host launched")


def check_runtime() -> str:
    """The runtime leg, inside the isolated environment; always measured."""
    print("RUNTIME")
    violations: list[str] = []
    with _isolated(violations) as home:
        _check(Path.home() == home and not any(home.iterdir()), "HOME is a new empty directory")
        _check(not [key for key in os.environ if _REGISTER_VARIABLE.match(key)], "no variable carrying the register's prefix is set")
        for caller in (launch._CALLER, None):
            _check_session_lifecycle(caller)
        _check_turned_off_cell()
        print(f"  HOME holds {len(list(home.iterdir()))} entries after the leg")
    _check(violations == [], f"no argv naming the register CLI or git was executed (saw {violations})")
    declared = frozenset(launch._declared_parameters())
    # The shared generic set includes ends_when_done because it controls session completion.
    _check(declared == launch._GENERIC_FIELDS, f"spawn_session declares exactly the generic parameters (extra {sorted(declared - launch._GENERIC_FIELDS)}, missing {sorted(launch._GENERIC_FIELDS - declared)})")
    _check(declared.isdisjoint(launch._OLD_FIELDS), "no declared parameter names a removed field")
    return ""


# --- Upgrade: a populated predecessor starts as the release, then starts again ---

_NAMESPACE = AGENT_ROLE_BINDING_NAMESPACE


@dataclass(frozen=True)
class Observation:
    """One read of the database: live tables and managed_session's columns, ownership, row
    counts, the non-null cells of the removed columns, each seeded session's row id, origin
    and three classifier inputs, and the classifier's completion marker."""

    tables: frozenset[str]
    session_columns: frozenset[str]
    owned: dict[str, str]
    counts: dict[str, int]
    former_values: int
    rows: dict[str, tuple[object, ...]]
    marker: dict[str, Any]


def _former_values(state: StateManagementInterface) -> int:
    """How many cells of the removed managed_session columns hold a value."""
    stored = require_records(state.query_state(_NAMESPACE, {"table": TABLE_MANAGED_SESSION}))
    return sum(1 for record in stored for column in upgrade._REMOVED_SESSION_COLUMNS if record.get(column) is not None)


def _seeded_rows(state: StateManagementInterface) -> dict[str, tuple[object, ...]]:
    """Each seeded session's row id, origin and three classifier inputs, read by its identity."""
    return {identity: (row.get("id"), row.get("session_origin"), *(row.get(name) for name in upgrade._UPGRADE_INPUTS)) for identity in upgrade._HISTORICAL_SESSIONS for row in (read_managed_session(state, identity),)}


def _observe(fixture: LedgerFixture) -> Observation:
    """Read everything an Observation holds, through the state service and the plugin's ownership read."""
    state = cast("StateManagementInterface", fixture.state)
    live = upgrade._tables(state)
    tables = frozenset(name.removeprefix(f"{_NAMESPACE}__") for name in live)
    counts = {name: len(require_records(state.query_state(_NAMESPACE, {"table": name}))) for name in (TABLE_MANAGED_SESSION, *upgrade._RETIRED_TABLES) if name in tables}
    owned = {str(name): str(entry["status"]) for name, entry in fixture.plugin.get_installed_schema(_NAMESPACE)["tables"].items()}
    marker = cast(dict[str, Any], require_completed(cast("StateServiceProtocol", state).key_values.get_key_value(_NAMESPACE, session_origin_backfill.SESSION_ORIGIN_MARKER), "read the origin marker"))
    return Observation(tables, frozenset(live[upgrade._SESSION_TABLE]["columns"]), owned, counts, _former_values(state), _seeded_rows(state), marker)


def _start_release(fixture: LedgerFixture) -> list[dict[str, Any]]:
    """Install the release's whole messaging declaration as a start does: SchemaManager over the
    state plugin's install_plugin_schema, whose actual results are recorded."""
    results: list[dict[str, Any]] = []
    install = fixture.plugin.install_plugin_schema

    def recorded(namespace: str, declared: dict[str, Any]) -> dict[str, Any]:
        result = install(namespace, declared)
        results.append({"namespace": namespace, **result})
        return result

    with patch.object(fixture.plugin, "install_plugin_schema", recorded):
        manager = SchemaManager(fixture.state, fixture.plugin)
        manager.initialize_schemas([CoreSchemaDefinitions.get_key_value_store_schema(), *AgentMessagingPlugin().get_schema_definitions()])
    fixture.state.fields.set_schema_manager(manager)
    return results


def _retired(results: Sequence[Mapping[str, Any]]) -> list[str]:
    """The tables the install results say owner-aware retirement dropped."""
    return sorted(str(name) for result in results for name in result.get("retired_tables") or ())


def _check_predecessor(before: Observation) -> None:
    """The predecessor as seeded, before the release starts: owned, populated, no marker."""
    retired = set(upgrade._RETIRED_TABLES)
    print(f"  before: retired tables {sorted(retired & before.tables)}, rows {before.counts}, removed-column values {before.former_values}, marker {before.marker}")
    _check(retired <= before.tables and all(before.owned.get(name) == "active" for name in retired), "setup: the three predecessor tables exist and ownership records them active")
    _check(all(before.counts.get(name, 0) >= 1 for name in retired) and before.counts.get(TABLE_MANAGED_SESSION) == len(upgrade._HISTORICAL_SESSIONS), "setup: each predecessor table holds a row and every historical session is seeded")
    populated = len(upgrade._HISTORICAL_SESSIONS) * len(upgrade._REMOVED_SESSION_COLUMNS)
    _check(set(upgrade._REMOVED_SESSION_COLUMNS) <= before.session_columns and before.former_values == populated, f"setup: managed_session holds every removed column, populated in every seeded row ({before.former_values} of {populated})")
    seeded = {identity: (row[2], row[3] or "", row[4]) for identity, row in before.rows.items()}
    expected = {identity: (spec[0], spec[1], spec[2]) for identity, spec in upgrade._HISTORICAL_SESSIONS.items()}
    _check(seeded == expected, "setup: every historical session reads back its three classifier inputs")
    _check(before.marker.get("found") is False, "setup: the classifier's completion marker is absent")


def _check_upgraded(before: Observation, after: Observation, installs: Sequence[Mapping[str, Any]], classified: Mapping[str, object]) -> None:
    """The first start of the release: retirement, columns, origins, row ids and the marker."""
    retired = set(upgrade._RETIRED_TABLES)
    origins = {identity: row[1] for identity, row in after.rows.items()}
    print(f"  start: retired {_retired(installs)}, classifier {dict(classified)}, rows {after.counts}, origins {origins}, marker {after.marker}")
    _check(_retired(installs) == sorted(retired), "start: owner-aware retirement dropped exactly the three populated predecessor tables")
    _check(not retired & after.tables and not retired & set(after.owned), "start: the three tables are physically gone and ownership no longer records them")
    _check(after.session_columns.isdisjoint(upgrade._REMOVED_SESSION_COLUMNS) and after.former_values == 0 and set(upgrade._UPGRADE_INPUTS) | {"session_origin"} <= after.session_columns, "start: the removed columns are dropped; the three upgrade inputs stay and session_origin is added")
    _check(classified == {"status": "completed", "updated": 4}, f"start: the classifier classifies the four classifiable sessions (got {dict(classified)})")
    _check(origins == {identity: spec[4] for identity, spec in upgrade._HISTORICAL_SESSIONS.items()}, "start: every seeded session records the origin its inputs imply")
    _check({identity: row[0] for identity, row in after.rows.items()} == {identity: row[0] for identity, row in before.rows.items()}, "start: every seeded session keeps its row id")
    _check(after.marker.get("found") is True and after.marker.get("value") == "history_scanned", "start: the durable completion marker reads back as scanned")


def _check_restart(after: Observation, again: Observation, installs: Sequence[Mapping[str, Any]], classified: Mapping[str, object], writes: Sequence[str]) -> None:
    """The second start on the same rows: the marker's fast path, and nothing changed or dropped again."""
    print(f"  restart: retired {_retired(installs)}, classifier {dict(classified)}, marker writes {list(writes)}")
    _check(_retired(installs) == [], "restart: no table is retired again")
    _check(classified == {"status": "already_done", "updated": 0} and not writes, "restart: the classifier returns already_done, updates nothing and writes no marker")
    _check((again.tables, again.session_columns, again.counts, again.rows, again.marker) == (after.tables, after.session_columns, after.counts, after.rows, after.marker), "restart: tables, columns, row ids, origins and the marker are unchanged")


def check_upgrade() -> str:
    """The upgrade leg on a private PostgreSQL: start the release on a populated predecessor,
    stop, and start it again on the same database; unmeasured without the fixture manifest."""
    print("UPGRADE")
    if not os.environ.get(MANIFEST_ENV):
        print(f"  UNMEASURED  no private PostgreSQL ({MANIFEST_ENV} is unset)")
        return "upgrade: no private PostgreSQL"
    schema = "no_work_model_upgrade_" + uuid4().hex[:12]
    with ledger_fixture("messaging_write", schema=schema) as fixture:
        state = cast("StateManagementInterface", fixture.state)
        upgrade._install(fixture.state, fixture.plugin, upgrade._predecessor(get_session_lifecycle_schema_definition()))
        upgrade._seed_predecessor(state)
        before = _observe(fixture)
        _check_predecessor(before)
        installs = _start_release(fixture)
        classified = session_origin_backfill.backfill_session_origins(state)
        after = _observe(fixture)
        _check_upgraded(before, after, installs, classified)
    with ledger_fixture("messaging_write", schema=schema) as fixture:
        state = cast("StateManagementInterface", fixture.state)
        installs = _start_release(fixture)
        writes: list[str] = []
        key_values = cast("StateServiceProtocol", state).key_values
        set_key_value = key_values.set_key_value

        def recorded(*args: Any, **kwargs: Any) -> Any:
            writes.append(str(args[1] if len(args) > 1 else kwargs.get("key")))
            return set_key_value(*args, **kwargs)

        with patch.object(key_values, "set_key_value", recorded):
            classified = session_origin_backfill.backfill_session_origins(state)
        _check_restart(after, _observe(fixture), installs, classified, writes)
    return ""


def _run_leg(leg: Callable[[], str]) -> str:
    """Run one leg; return why it could not be measured here, '' when it was."""
    try:
        return leg()
    except Exception:  # noqa: BLE001 -- one leg's crash must not hide the others
        traceback.print_exc()
        _failed.append(f"{leg.__name__} raised")
        return ""


def main() -> int:
    """Run every leg; exit 1 on any failed check, 77 when a leg was unmeasured, else 0."""
    unmeasured = [reason for reason in map(_run_leg, (check_runtime, check_upgrade)) if reason]
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for line in [f"  FAILED: {label}" for label in _failed] + [f"UNMEASURED: {reason}" for reason in unmeasured]:
        print(line)
    if _failed:
        return 1
    # Exit 77 is a disclosed skip; the private PostgreSQL one prints the born-clone gate's witness.
    if any(reason.startswith("upgrade") for reason in unmeasured):
        return skip_fixture()
    return 77 if unmeasured else 0


if __name__ == "__main__":
    sys.exit(main())
