"""iss_33637918, iss_2d4061a9, frq_cde695d7: each registry's names are served or refused with the right verb.

``solet create`` writes the v1 registry; ``solet-manager import`` writes only the v2 maintenance inventory.

* ``solet list|status|start|doctor`` serve an adopted (imported) solet; ``start`` asks launchd, here a double,
  and sends no ``bootout`` and no ``-k``;
* ``solet attest|reconcile-*`` of an adopted solet refuse as ``instance_imported`` and name ``solet-manager doctor``;
* ``solet-manager doctor`` of a create instance names the approved ``--yes`` that enrolls it.

Controls: a create instance, a create-origin enrolled name (both registries) and an unknown name keep their
behaviour; a refusal changes no byte under the manager home.  Fixture-free: the real registry and inventory
writers on a temporary manager home.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_ROOT / "solet_cli" / "src"), str(_ROOT / "solet_setup_contracts" / "src")]
from solet_manager import cli  # noqa: E402
from solet_manager.adopted_instance import adopted_record, start_adopted  # noqa: E402
from solet_manager.errors import InstanceUnmanagedV2Error, ManagerError, StateConflictError  # noqa: E402
from solet_manager.existing_install_doctor import _load_record, run_doctor  # noqa: E402
from solet_manager.maintenance_inventory import write_maintenance_inventory_v2  # noqa: E402
from solet_manager.models import (  # noqa: E402
    ChannelIdentity,
    CommandResult,
    ContractIdentities,
    FilesystemIdentity,
    InstanceInventoryRecordV2,
    InstanceRecord,
    ManagementOrigin,
    ManagementState,
    ObservedProvenanceIdentity,
    ReleaseIdentity,
    ServiceIdentity,
    TargetIdentity,
    UpdateEligibility,
    UpdateEligibilityState,
)
from solet_manager.paths import ManagerPaths  # noqa: E402
from solet_manager.registry import InstanceRegistry  # noqa: E402
from solet_manager.update_execution import UpdateRequest  # noqa: E402
from solet_manager.update_runtime_plan import RuntimeSeams  # noqa: E402

_NOW = "2026-09-30T00:00:00Z"
_REPOSITORY = "https://github.com/example/seed.git"
_IMPORTED = "dax"
_CREATED = "made"
_ENROLLED = "both"
_UNKNOWN = "nobody"
_REFUSED_VERBS = ("attest", "reconcile-contract", "reconcile-adapter", "reconcile-identity")
_CHECKS: list[str] = []


def _check(condition: object, label: str) -> None:
    _CHECKS.append(label)
    if not condition:
        raise AssertionError(label)


def _v2_row(name: str, digit: str, target: str) -> InstanceInventoryRecordV2:
    return InstanceInventoryRecordV2(
        "ins_" + digit * 32,
        name,
        TargetIdentity(target, FilesystemIdentity(1, 2), FilesystemIdentity(1, 3)),
        ManagementOrigin.IMPORT,
        ManagementState.DIAGNOSTIC,
        UpdateEligibility(UpdateEligibilityState.AVAILABLE, ()),
        ServiceIdentity(f"/tmp/{name}/.venv/bin/solet", f"/tmp/{name}/.venv/bin/solet-bridge", f"/tmp/bin/{name}", None, None, f"/tmp/{name}/profile", f"local.solet.{name}", None, None),
        ChannelIdentity("stable", "sha256:" + "1" * 64, _REPOSITORY),
        ObservedProvenanceIdentity("strict", "sha256:" + "2" * 64, "seed", "origin", "sha256:" + "3" * 64, None),
        ReleaseIdentity(_REPOSITORY, "4" * 40, "5" * 40, "r1"),
        ReleaseIdentity(_REPOSITORY, "4" * 40, "5" * 40, "r1"),
        None,
        ContractIdentities("sha256:" + "6" * 64, None, None, "sha256:" + "7" * 64, None),
        "sha256:" + "8" * 64,
        None,
        None,
        _NOW,
        _NOW,
        _NOW,
        _NOW,
    )


def _v1_row(name: str) -> InstanceRecord:
    return InstanceRecord(name, f"/tmp/{name}", f"/tmp/{name}/client/bin/{name}", _REPOSITORY, None, "a" * 40, "b" * 40, "profile", "flow", "revision", "sha256:" + "a" * 64, _NOW, _NOW)


def _target(home: Path) -> Path:
    return home.parent / _IMPORTED


def _health(home: Path, status: str) -> None:
    (_target(home) / "health.json").write_text(f'{{"status": "{status}"}}')


def _build(home: Path) -> ManagerPaths:
    """v1-only ``made``; v2-only ``dax``, with a target that has a health program; ``both`` in both registries."""
    paths = ManagerPaths.resolve(explicit_home=home)
    for directory in (paths.config_dir, paths.state_dir, paths.cache_dir):
        directory.mkdir(parents=True, mode=0o700)
    registry = InstanceRegistry(paths.registry_path)
    registry.add(_v1_row(_CREATED))
    registry.add(_v1_row(_ENROLLED))
    write_maintenance_inventory_v2(paths.maintenance_inventory_path, (_v2_row(_ENROLLED, "a", f"/tmp/{_ENROLLED}"), _v2_row(_IMPORTED, "b", str(_target(home)))))
    bridge = _target(home) / ".venv" / "bin" / "solet-bridge"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("#!/bin/sh\ncat health.json\n")
    bridge.chmod(0o755)
    return paths


def _snapshot(home: Path) -> dict[str, bytes | None]:
    return {str(path.relative_to(home)): path.read_bytes() if path.is_file() else None for path in sorted(home.rglob("*"))}


def _argv(home: Path, verb: str, name: str) -> list[str]:
    return ["--home", str(home), verb, name]


def _raised(action: Callable[[], object]) -> ManagerError | None:
    try:
        action()
    except ManagerError as exc:
        return exc
    return None


def _assert_still_refused(home: Path) -> None:
    before = _snapshot(home)
    for verb in _REFUSED_VERBS:
        exc = _raised(lambda verb=verb: cli.run(_argv(home, verb, _IMPORTED)))
        _check(exc is not None and exc.error_kind == "instance_imported", f"{verb}: an imported solet is refused as instance_imported, not {exc!r}")
        assert exc is not None
        _check(exc.exit_code == 3, f"{verb}: exit code 3: {exc.exit_code}")
        _check("does not exist" not in str(exc), f"{verb}: no raw 'does not exist': {exc}")
        _check(f"solet {verb}" in str(exc) and "solet create" in str(exc), f"{verb}: the refusal names the verb and why: {exc}")
        _check(f"solet-manager doctor {_IMPORTED}" in (exc.repair or ""), f"{verb}: the repair names the Manager verb: {exc.repair}")
    _check(_snapshot(home) == before, "refusals changed no byte or entry under the manager home")


def _assert_list(home: Path) -> None:
    result = cli.run(["--home", str(home), "list"])
    entries = result.data["instances"]
    assert isinstance(entries, list)
    rows = [entry for entry in entries if isinstance(entry, dict)]
    _check(sorted(str(row["name"]) for row in rows) == sorted((_CREATED, _ENROLLED, _IMPORTED)), f"list names each solet once: {rows}")
    _check([row["name"] for row in rows if row.get("adopted")] == [_IMPORTED], f"only the adopted one is marked: {rows}")
    _check("2 manager-created and 1 adopted" in result.message, f"list counts both kinds: {result.message}")


def _assert_status_and_doctor(home: Path) -> None:
    _health(home, "healthy")
    result = cli.run(_argv(home, "status", _IMPORTED))
    _check(result.status == "verified" and result.exit_code == 0, f"a healthy adopted solet is verified: {result}")
    _health(home, "degraded")
    result = cli.run(_argv(home, "status", _IMPORTED))
    _check(result.status == "failed" and result.exit_code == 1, f"a down adopted solet fails status: {result}")
    _check(f"solet start {_IMPORTED}" in (result.repair or ""), f"status names solet start: {result.repair}")
    ours = cli.run(_argv(home, "doctor", _IMPORTED))
    manager = run_doctor(UpdateRequest(_IMPORTED, ManagerPaths.resolve(explicit_home=home)))
    _check((ours.kind, ours.status, ours.exit_code, ours.error_kind) == (manager.kind, manager.status, manager.exit_code, manager.error_kind), f"doctor is solet-manager doctor: {ours} / {manager}")


class _Launchd:
    """A launchd double: ``printed`` is the job's ``launchctl print`` output, ``None`` when it is not loaded."""

    def __init__(self, home: Path, printed: str | None, *, comes_up: bool) -> None:
        self.home = home
        self.printed = printed
        self.comes_up = comes_up
        self.calls: list[tuple[str, ...]] = []
        self.now = 0.0

    def launchctl(self, _registry: object, verb: str, arguments: tuple[str, ...], _timeout: int) -> subprocess.CompletedProcess[str]:
        self.calls.append((verb, *arguments))
        if verb == "print":
            return subprocess.CompletedProcess([], 0 if self.printed is not None else 113, self.printed or "", "")
        if self.comes_up:
            _health(self.home, "healthy")
        return subprocess.CompletedProcess([], 0, "", "")

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def start(self, paths: ManagerPaths) -> CommandResult:
        record = adopted_record(paths, _IMPORTED)
        assert record is not None
        seams = RuntimeSeams(home=self.home.parent, uid=501, launchctl=self.launchctl)
        return start_adopted(paths, record, seams=seams, sleep=self.sleep, clock=lambda: self.now)


def _assert_start(home: Path, paths: ManagerPaths) -> None:
    label = f"local.solet.{_IMPORTED}"
    job = f"gui/501/{label}"
    plist = home.parent / "Library" / "LaunchAgents" / f"{label}.plist"
    every_call: list[tuple[str, ...]] = []

    def case(health: str, printed: str | None, *, comes_up: bool = True) -> tuple[_Launchd, CommandResult]:
        _health(home, health)
        launchd = _Launchd(home, printed, comes_up=comes_up)
        result = launchd.start(paths)
        every_call.extend(launchd.calls)
        return launchd, result

    launchd, result = case("healthy", None)
    _check(result.exit_code == 0 and launchd.calls == [], f"healthy already: no launchd call: {launchd.calls}")
    exc = _raised(lambda: case("down", None))
    _check(exc is not None and str(plist) in str(exc), f"a missing start file is refused with its path: {exc!r}")
    plist.parent.mkdir(parents=True)
    plist.write_text("")
    launchd, result = case("down", None)
    _check(result.exit_code == 0 and launchd.calls == [("print", job), ("bootstrap", "gui/501", str(plist))], f"not loaded: bootstrap: {launchd.calls}")
    launchd, result = case("down", "x = {\n\tstate = not running\n}\n")
    _check(result.exit_code == 0 and launchd.calls == [("print", job), ("kickstart", job)], f"loaded without a process: kickstart: {launchd.calls}")
    launchd, result = case("down", "x = {\n\tstate = running\n\tpid = 42\n}\n", comes_up=False)
    _check(launchd.calls == [("print", job)] and launchd.now >= 120, f"running but not healthy: no start, waits: {launchd.calls} {launchd.now}")
    _check(result.status == "failed" and result.exit_code == 1, f"running but not healthy fails: {result}")
    _check(str(Path(f"/tmp/{_IMPORTED}/profile/data/logs")) in (result.repair or ""), f"the failure names the log folder: {result.repair}")
    _check(not any(call[0] == "bootout" or "-k" in call for call in every_call), f"nothing is stopped or replaced: {every_call}")


def _assert_controls(home: Path) -> None:
    for name in (_CREATED, _ENROLLED):
        result = cli.run(_argv(home, "status", name))
        _check(result.error_kind != "instance_absent", f"status {name}: a registered name keeps its v1 status: {result}")
        for verb in ("doctor", "attest"):
            exc = _raised(lambda verb=verb, name=name: cli.run(_argv(home, verb, name)))
            _check(getattr(exc, "error_kind", None) != "instance_imported", f"{verb} {name}: the guard is silent for a name with a v1 row: {exc!r}")
    absent = cli.run(_argv(home, "status", _UNKNOWN))
    _check(absent.error_kind == "instance_absent" or "instance_absent" in str(absent), f"status of an unknown name keeps instance_absent: {absent}")
    for verb in ("start", "doctor", "attest"):
        exc = _raised(lambda verb=verb: cli.run(_argv(home, verb, _UNKNOWN)))
        _check(isinstance(exc, StateConflictError) and "does not exist" in str(exc), f"{verb}: an unknown name keeps 'does not exist': {exc!r}")


def _assert_doctor_repair(paths: ManagerPaths) -> None:
    exc = _raised(lambda: _load_record(paths, _CREATED))
    _check(isinstance(exc, InstanceUnmanagedV2Error) and exc.error_kind == "instance_unmanaged_v2" and exc.exit_code == 3, f"a create instance stays instance_unmanaged_v2: {exc!r}")
    assert exc is not None
    repair = exc.repair or ""
    _check("--dry-run` enrolls" not in repair and "--dry-run enrolls" not in repair, f"the repair no longer says --dry-run enrolls: {repair}")
    _check("enrolls nothing" in repair, f"the repair says the dry run enrolls nothing: {repair}")
    _check("--yes" in repair and "--approval-fingerprint" in repair, f"the repair names the approved --yes: {repair}")
    _check(f"solet doctor {_CREATED}" in repair, f"the repair keeps the working verb: {repair}")


def main() -> int:
    with TemporaryDirectory() as temporary:
        home = Path(temporary).resolve() / "home"
        paths = _build(home)
        _assert_doctor_repair(paths)
        _assert_still_refused(home)
        _assert_list(home)
        _assert_status_and_doctor(home)
        _assert_start(home, paths)
        _assert_controls(home)
    print(f"registry_owner_refusal_smoke OK ({len(_CHECKS)} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
