"""Cases of the ``solet abandon`` smoke that interrupt it, change what it approved, or run it beside another writer."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import cast
from unittest.mock import patch

from _abandon_support import REPO, KilledError, Lab, World, check, comparable, completed, refused

for _source in (REPO, REPO / "plugins" / "github_midwife_plugin" / "src", REPO / "plugins" / "macos_vault_plugin" / "src"):
    sys.path.append(str(_source))

from contract_reconciliation_smoke import _environment as contract_environment  # noqa: E402
from github_midwife_plugin.genesis import GenesisError, PerCredentialKeychain, vault_stale_state_precheck  # noqa: E402
from identity_reconciliation_smoke import _fixture as identity_fixture  # noqa: E402
from identity_reconciliation_smoke import _manager as identity_manager  # noqa: E402
from solet_manager import abandon_list, abandon_work  # noqa: E402
from solet_manager import contract_reconciliation as contract_module  # noqa: E402
from solet_manager import identity_reconciliation as identity_module  # noqa: E402
from solet_manager.contract_reconciliation import ContractReconciliationManager, recover_contract_reconciliation  # noqa: E402
from solet_manager.errors import StateConflictError  # noqa: E402
from solet_manager.identity_reconciliation import IdentityReconciliationManager, recover_identity_reconciliation  # noqa: E402
from solet_manager.models import CommandResult  # noqa: E402
from solet_manager.registry import InstanceRegistry  # noqa: E402
from solet_manager.state_io import ensure_private_directory, instance_lock  # noqa: E402

from bootstrap_adapter.models import AdapterRuntime  # noqa: E402
from bootstrap_adapter.postgres import apply_postgres_configuration, role_policy_observation  # noqa: E402


def interrupted(lab: Lab) -> None:
    """(d) and 5a: the process ends at every point between two durable steps, and the same command finishes."""
    reference = lab.world()
    reference.full("alpha")
    points: list[str] = []
    abandon_work.checkpoint = points.append
    reference.abandon("alpha")
    expected, expected_calls = comparable(reference), reference.host.mutations()
    check({"approved", "intent:job", "effect:keychain", "done:zshrc", "intent:journal", "effect:journal", "done:journal", "complete"} <= set(points), "every step has its points")
    for stop in range(len(points)):
        world = lab.world()
        world.full("alpha")
        fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
        count: list[str] = []

        def kill(point: str, count: list[str] = count, stop: int = stop) -> None:
            count.append(point)
            if len(count) == stop + 1:
                raise KilledError

        abandon_work.checkpoint = kill
        try:
            world.yes("alpha", fingerprint)
        except KilledError:
            pass
        else:
            check(False, f"point {points[stop]} was not reached")
        label = f"after {points[stop]} #{stop}"
        if points[stop] not in ("approved", "complete", "done:journal"):
            still = world.paths.transaction_path("alpha").exists() or world.listed("alpha")
            try:
                abandon_work.refuse_pending_abandon(world.paths, "alpha")
            except StateConflictError:
                still = True
            check(still, f"{label}: the name is still taken")
        abandon_work.checkpoint = lambda _point: None
        outcome = world.yes("alpha", fingerprint)
        check(outcome.status == "abandoned", f"{label}: the same command ends well: {outcome.error_kind} {outcome.message}")
        check(world.host.mutations() == expected_calls, f"{label}: one effect each")
        found = comparable(world)
        check(found == expected, f"{label}: same final bytes: {set(found.items()) ^ set(expected.items())}")
    abandon_work.checkpoint = lambda _point: None


def drift_stops(lab: Lab) -> None:
    """5a: a remaining target that is edited or replaced between approval and effect stops the run."""

    def plist(world: World) -> None:
        with (world.home / "Library" / "LaunchAgents" / "local.solet.alpha.plist").open("ab") as handle:
            handle.write(b"\n")

    def inode(world: World) -> None:
        link = world.home / ".local" / "bin" / "alpha"
        target = link.readlink()
        link.rename(link.with_name("kept"))
        link.symlink_to(target)

    changes: tuple[tuple[str, str, Callable[[World], None]], ...] = (
        ("job definition", "intent:job", lambda world: world.host.jobs.__setitem__("local.solet.alpha.router", (None, "/other"))),
        ("edited start file", "done:job", plist),
        ("Keychain dates", "done:plist", lambda world: world.host.keychain.__setitem__(("alpha-vault", "master-key"), "20270101000000Z")),
        ("replaced file", "done:keychain", inode),
    )
    for label, point, change in changes:
        world = lab.world()
        world.full("alpha")
        fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
        fired: list[str] = []

        def act(current: str, fired: list[str] = fired, point: str = point, change: Callable[[World], None] = change, world: World = world) -> None:
            if current == point and not fired:
                fired.append(current)
                change(world)

        abandon_work.checkpoint = act
        refused(partial(world.yes, "alpha", fingerprint), "no longer what was approved", label)
        abandon_work.checkpoint = lambda _point: None
        check(world.listed("alpha") and world.target("alpha").is_dir(), f"{label}: later things are untouched")


def _at(point: str, change: Callable[[], object]) -> None:
    """Make ``change`` once, when the run reaches ``point``."""
    fired: list[str] = []

    def act(current: str) -> None:
        if current == point and not fired:
            fired.append(current)
            change()

    abandon_work.checkpoint = act


def _publish(path: Path) -> None:
    """What the loaded router does every few seconds: the same bytes in a new file."""
    staging = path.with_name(f".{path.name}.tmp")
    staging.write_bytes(path.read_bytes())
    os.replace(staging, path)


def gone_and_rewritten(lab: Lab) -> None:
    """A listed thing that has gone counts as done; a port file the loaded router rewrites is still the listed one."""
    for point in ("approved", "intent:move", "done:row"):
        world = lab.world()
        world.full("alpha")
        fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
        runtime = world.home / ".ananta" / "runtime"
        gone = [runtime / "alpha.draining", runtime / "alpha.router.sock", world.home / ".zshrc"]
        if point == "done:row":
            gone = [world.paths.transaction_path("alpha")]
        _at(point, lambda gone=gone: [path.unlink(missing_ok=True) for path in gone])
        outcome = world.yes("alpha", fingerprint)
        check(outcome.status == "abandoned" and not world.listed("alpha"), f"gone at {point}: {outcome.error_kind} {outcome.message}")
    _rewritten(lab)


def _rewritten(lab: Lab) -> None:
    world = lab.world()
    world.full("alpha")
    runtime = world.home / ".ananta" / "runtime"
    ports = [runtime / "alpha.router.port", runtime / "alpha.bridge.port"]
    fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
    for port in ports:
        _publish(port)
    _at("approved", lambda: [_publish(port) for port in ports])
    check(world.yes("alpha", fingerprint).status == "abandoned", "rewritten port files neither drift the approval nor stop the run")
    world = lab.world()
    world.full("alpha")
    mark = world.home / ".ananta" / "runtime" / "alpha.draining"
    fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
    _publish(mark)
    check(world.yes("alpha", fingerprint).error_kind == "probe_drift", "another file that was replaced is still noticed")
    abandon_work.checkpoint = lambda _point: None


def replay_edges(lab: Lab) -> None:
    """5a: a journal from before generations, a service that starts mid-run, a target that comes back, two callers."""
    world = lab.world()
    world.full("alpha")
    abandon_list.generation_path(world.paths, "alpha").unlink()
    fingerprint = str(world.preview("alpha").data["approval_fingerprint"])

    def killed_after_approval(point: str) -> None:
        if point == "approved":
            raise KilledError

    abandon_work.checkpoint = killed_after_approval
    try:
        world.yes("alpha", fingerprint)
    except KilledError:
        pass

    command = f"/x/python3 -m ananta.cli --app-home {world.target('alpha')}/profile"
    abandon_work.checkpoint = lambda point: world.host.processes.append((44, command)) if point == "done:plist" and not world.host.processes else None
    refused(lambda: world.yes("alpha", fingerprint), "running", "a service that starts mid-run, legacy journal")
    check(("alpha-vault", "master-key") in world.host.keychain, "stopped before the next change")
    world.host.processes = []
    abandon_work.checkpoint = lambda _point: None
    plist = world.home / "Library" / "LaunchAgents" / "local.solet.alpha.plist"
    plist.write_bytes(b"a new one")
    check(world.yes("alpha", fingerprint).status == "abandoned", "it ends with the original approval")
    check(plist.read_bytes() == b"a new one", "a completed target that came back is not removed again")
    _two_callers(lab)


def _two_callers(lab: Lab) -> None:
    world = lab.world()
    world.full("alpha")
    fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
    results: list[str] = []

    def caller() -> None:
        try:
            results.append(world.yes("alpha", fingerprint).status)
        except StateConflictError as error:
            results.append(str(error))

    callers = [threading.Thread(target=caller) for _ in range(2)]
    for thread in callers:
        thread.start()
    for thread in callers:
        thread.join(30)
    deletes = [call for call in world.host.mutations() if call[0] == "delete"]
    check("abandoned" in results and len(results) == 2 and len(deletes) == len(set(deletes)) == 3, f"two callers, one effect each: {results}")


def shared_list(lab: Lab) -> None:
    """(k): a writer that holds the list's lock from read to write, and the name whose lock is the list's."""
    world = lab.world()
    world.journal("alpha")
    world.journal("bravo")
    registry = InstanceRegistry(world.paths.registry_path, registry_lock_path=world.paths.registry_lock_path)
    fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
    done: list[CommandResult] = []
    worker = threading.Thread(target=lambda: done.append(world.yes("alpha", fingerprint)))
    with instance_lock(world.paths.registry_lock_path):
        read = json.loads(world.paths.registry_path.read_text(encoding="utf-8"))
        worker.start()
        worker.join(1.0)
        check(worker.is_alive(), "abandon waits for the writer between its read and its write")
        read["instances"]["bravo"]["updated_at"] = "2030-01-01T00:00:00+00:00"
        world.paths.registry_path.write_text(json.dumps(read), encoding="utf-8")
    worker.join(30)
    bravo = registry.get("bravo")
    check(done[0].status == "abandoned" and not world.listed("alpha") and bravo is not None and bravo.updated_at.startswith("2030"), "both changes are in the list")
    assert bravo is not None
    registry.discard_orphan(bravo)
    check(not world.listed("bravo") and not world.listed("alpha"), "an orphan discard does not bring the row back")
    world = lab.world()
    world.journal("registry")
    finished: list[CommandResult] = []
    worker = threading.Thread(target=lambda: finished.append(world.abandon("registry")), daemon=True)
    worker.start()
    worker.join(30)
    check(bool(finished) and finished[0].status == "abandoned", "abandon registry ends")


def _beside_writer(world: World, fingerprint: str, module: ModuleType, write: Callable[[], object]) -> None:
    """Run ``write`` and start the abandon of ``alpha`` at its first file write, after it has read the list."""
    actual = module.atomic_replace_bytes
    done: list[CommandResult] = []
    worker = threading.Thread(target=lambda: done.append(world.yes("alpha", fingerprint)))

    def at_write(path: Path, value: bytes, *, mode: int) -> None:
        if worker.ident is None:
            worker.start()
            worker.join(1.0)
            check(worker.is_alive() and world.listed("alpha"), "abandon waits for the writer between its read and its write")
        actual(path, value, mode=mode)

    with patch.object(module, "atomic_replace_bytes", at_write):
        write()
    worker.join(30)
    check(bool(done) and done[0].status == "abandoned" and not world.listed("alpha"), "the abandoned row stays gone")


def _interrupted_apply(module: ModuleType, apply: Callable[[], object]) -> None:
    """Leave a prepared receipt behind: the write after the first one fails."""
    actual = module.atomic_replace_bytes
    calls: list[Path] = []

    def fail(path: Path, value: bytes, *, mode: int) -> None:
        if "contract-reconciliation-staging" not in path.parts:  # Staging comes before the receipt.
            calls.append(path)
        if len(calls) == 2:
            raise OSError("fixture interruption")
        actual(path, value, mode=mode)

    try:
        with patch.object(module, "atomic_replace_bytes", fail):
            apply()
    except OSError:
        check(True, "the reconciliation is interrupted")
    else:
        check(False, "the reconciliation is interrupted")


def _approved_apply(manager: ContractReconciliationManager | IdentityReconciliationManager, name: str) -> object:
    """Preview and apply in one go: the preview writes nothing."""
    fingerprint = str(manager.run(name, dry_run=True, approved_fingerprint=None).data["approval_fingerprint"])
    return manager.run(name, dry_run=False, approved_fingerprint=fingerprint)


def _contract_writer(world: World) -> tuple[str, Callable[[], object], Callable[[], object]]:
    """``(other name, apply, recover)`` of a contract reconciliation in the same Manager home."""
    manager = contract_environment(world.home)[0]
    return "fixture", partial(_approved_apply, manager, "fixture"), partial(recover_contract_reconciliation, world.paths, "fixture")


def _identity_writer(world: World) -> tuple[str, Callable[[], object], Callable[[], object]]:
    """``(other name, apply, recover)`` of an identity reconciliation in the same Manager home."""
    for folder in (world.paths.config_dir, world.paths.state_dir, world.paths.transactions_dir, world.paths.reconciliations_dir):
        ensure_private_directory(folder)  # The fixture would make them with the umask's mode.
    paths, _target, seed = identity_fixture(world.manager)
    manager = identity_manager(paths, seed)
    return "bizopsb15", partial(_approved_apply, manager, "bizopsb15"), partial(recover_identity_reconciliation, world.paths, "bizopsb15")


def beside_reconciliations(lab: Lab) -> None:
    """(k): each reconciliation and each recovery writes the other name's row while abandon waits."""
    writers = ((_contract_writer, contract_module, "flow_contract_digest"), (_identity_writer, identity_module, "flow_source_revision"))
    for build, module, field in writers:
        for recovery in (False, True):
            world = lab.world()
            other, apply, recover = build(world)
            world.journal("alpha")
            registry = InstanceRegistry(world.paths.registry_path)
            before = getattr(registry.require(other), field)
            if recovery:
                _interrupted_apply(module, apply)
            fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
            _beside_writer(world, fingerprint, module, recover if recovery else apply)
            after = getattr(registry.require(other), field)
            check((after == before) is recovery, f"{module.__name__} recovery={recovery}: the other name's change is in place")


def _policy_runtime(world: World, name: str, made: list[str]) -> AdapterRuntime:
    """The runtime create's PostgreSQL policy runs on, answering from the same double."""

    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        program, statement = Path(command[0]).name, command[-1]
        if program in {"createuser", "createdb"}:
            (world.host.roles if program == "createuser" else world.host.databases).add(statement)
            made.append(program)
            return completed(0)
        if "current_user" in statement:
            return completed(0, "t\n")
        if "FROM pg_roles" in statement:
            return completed(0, "1\n" if name in world.host.roles else "")
        if "FROM pg_database" in statement:
            return completed(0, "1\n" if name in world.host.databases else "")
        return completed(0)

    def which(program: str) -> str | None:
        return None if program == "brew" else program

    return AdapterRuntime(run=run, which=which, now=lambda: datetime.now(UTC), name=name, target=world.target(name))


class _Keys:
    def __init__(self, world: World, name: str) -> None:
        self.world, self.name = world, name

    def exists(self, account: str) -> bool:
        return (f"{self.name}-vault", account) in self.world.host.keychain


def create_after_abandon(lab: Lab) -> None:
    """(e): abandon frees the installer; what stays in PostgreSQL meets create's own policy until the owner clears it."""
    for role, database, error in ((True, False, "postgres_role_database_inconsistent"), (False, True, "postgres_role_database_inconsistent"), (True, True, None)):
        world = lab.world()
        world.journal("alpha")
        world.keys("alpha")
        if role:
            world.host.roles.add("alpha")
        if database:
            world.host.databases.add("alpha")
        _refused_by_vault(world, "alpha")
        check(world.abandon("alpha").status == "abandoned", "abandoned")
        vault_stale_state_precheck("alpha", cast(PerCredentialKeychain, _Keys(world, "alpha")))
        made: list[str] = []
        policy = role_policy_observation(_policy_runtime(world, "alpha", made))
        check((policy.role_exists, policy.database_exists) == (role, database), "create sees what stayed")
        if error is not None:
            check(policy.error_kind == error, f"one object alone blocks create: {policy.error_kind}")
        else:
            check(policy.error_kind != "postgres_role_database_inconsistent", "both present are reused with their old contents")
        world.host.roles.discard("alpha")
        world.host.databases.discard("alpha")
        runtime = _policy_runtime(world, "alpha", made)
        cleared = role_policy_observation(runtime)
        check(cleared.error_kind is None and not cleared.role_exists, "after the owner clears them")
        apply_postgres_configuration(runtime, cleared, [{"id": "postgres.create_role"}])
        check(made == ["createuser", "createdb"], "both creation actions succeed")


def _refused_by_vault(world: World, name: str) -> None:
    try:
        vault_stale_state_precheck(name, cast(PerCredentialKeychain, _Keys(world, name)))
    except GenesisError:
        check(True, "leftover keys block a re-creation")
    else:
        check(False, "leftover keys block a re-creation")
