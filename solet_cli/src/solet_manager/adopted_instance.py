"""``status``, ``start`` and ``doctor`` for a solet adopted with ``solet-manager import``.

An adopted solet has a row in the maintenance inventory and no create record, setup journal or setup
contract.  Status asks the solet's own ``health``, doctor is the ``solet-manager`` doctor, and start asks
launchd.  ``start`` never stops or replaces a running process: it sends no ``bootout`` and no ``-k``.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from .errors import StateConflictError
from .existing_install_adapters import ExistingInstallAdapterRegistry
from .existing_install_doctor import run_doctor
from .launch_topology import launchagent_plist_path
from .lifecycle import adopted_entry, runtime_disagreement_status
from .lifecycle_reconciliation import LifecycleReconciliation, reconcile_lifecycle
from .maintenance_inventory import read_maintenance_inventory_v2
from .models import CommandResult, ExitCode, InstanceInventoryRecordV2
from .paths import ManagerPaths
from .registry import InstanceRegistry
from .state_io import instance_lock
from .update_execution import UpdateRequest
from .update_runtime_plan import RuntimeSeams

# The time the setup contract gives a created solet to start.
START_WAIT_SECONDS = 120
_POLL_SECONDS = 2.0
_LAUNCHCTL_TIMEOUT_SECONDS = 60
# A job's own fields are indented by one tab in ``launchctl print``; nested blocks are indented further.
_JOB_PID = re.compile(r"(?m)^\tpid = [1-9][0-9]*$")


def adopted_record(paths: ManagerPaths, name: str) -> InstanceInventoryRecordV2 | None:
    """The inventory row of ``name`` when no create record owns the name."""
    if InstanceRegistry(paths.registry_path).get(name) is not None:
        return None
    return next((item for item in read_maintenance_inventory_v2(paths.maintenance_inventory_path) if item.name == name), None)


def run_adopted(verb: str, paths: ManagerPaths, record: InstanceInventoryRecordV2) -> CommandResult:
    if verb == "status":
        return adopted_status(record)
    if verb == "start":
        return start_adopted(paths, record)
    if verb == "doctor":
        return run_doctor(UpdateRequest(record.name, paths))
    raise AssertionError(f"unhandled adopted verb: {verb}")


def adopted_status(record: InstanceInventoryRecordV2) -> CommandResult:
    reconciliation = _reconcile(record)
    if reconciliation.runtime.state == "healthy":
        return CommandResult(
            kind="instance_status",
            status="verified",
            message=f"Adopted instance {record.name!r} is healthy.",
            exit_code=ExitCode.OK,
            data={"instance": adopted_entry(record), "target_present": True, "reconciliation": reconciliation.to_dict()},
        )
    if reconciliation.runtime.state == "dead":
        reconciliation = replace(reconciliation, safe_next_action=f"{reconciliation.safe_next_action} Start it with `solet start {record.name}`.")
    return runtime_disagreement_status(record=adopted_entry(record), transaction=None, reconciliation=reconciliation)


def start_adopted(
    paths: ManagerPaths,
    record: InstanceInventoryRecordV2,
    *,
    seams: RuntimeSeams | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> CommandResult:
    seams = RuntimeSeams() if seams is None else seams
    with instance_lock(paths.lock_path(record.name), create=True):
        if _reconcile(record).runtime.state == "healthy":
            return _started(record, f"Adopted instance {record.name!r} is already healthy; nothing was started.")
        refused = _ask_launchd(record, seams)
        if refused is not None:
            return refused
        deadline = clock() + START_WAIT_SECONDS
        while True:
            observed = _reconcile(record).runtime
            if observed.state == "healthy":
                return _started(record, f"Adopted instance {record.name!r} is healthy.")
            if clock() >= deadline:
                logs = _app_home(record) / "data" / "logs"
                return _failed(
                    record,
                    "instance_start_unhealthy",
                    f"Adopted instance {record.name!r} was not healthy after {START_WAIT_SECONDS} seconds. Last answer: {observed.detail}",
                    f"Read the solet's logs in {logs}.",
                )
            sleep(_POLL_SECONDS)


def _ask_launchd(record: InstanceInventoryRecordV2, seams: RuntimeSeams) -> CommandResult | None:
    """Ask launchd to run the solet's job; ``None`` when there is now something to wait for."""
    service = record.service_identity
    registry = ExistingInstallAdapterRegistry(record.name, Path(record.target.canonical_path), Path(service.bridge_cli_path), None)
    domain = f"gui/{seams.uid}"
    label = f"{domain}/{service.launchagent_label}"
    printed = seams.launchctl(registry, "print", (label,), _LAUNCHCTL_TIMEOUT_SECONDS)
    if printed.returncode != 0:
        plist = launchagent_plist_path(seams.home, service.launchagent_label)
        if not plist.is_file():
            raise StateConflictError(f"adopted instance {record.name!r} is not loaded in launchd and its start file is not there: {plist}")
        verb, arguments = "bootstrap", (domain, str(plist))
    elif _JOB_PID.search(printed.stdout) is None:
        verb, arguments = "kickstart", (label,)
    else:
        return None
    ran = seams.launchctl(registry, verb, arguments, _LAUNCHCTL_TIMEOUT_SECONDS)
    if ran.returncode == 0:
        return None
    return _failed(
        record,
        "instance_start_launchctl_failed",
        f"`launchctl {verb}` for {record.name!r} exited {ran.returncode}: {ran.stderr.strip()}",
        f"Inspect `launchctl print {label}`.",
    )


def _reconcile(record: InstanceInventoryRecordV2) -> LifecycleReconciliation:
    return reconcile_lifecycle(name=record.name, registered=True, target=Path(record.target.canonical_path))


def _app_home(record: InstanceInventoryRecordV2) -> Path:
    app_home = record.service_identity.app_home
    return Path(app_home) if app_home else Path(record.target.canonical_path) / "profile"


def _started(record: InstanceInventoryRecordV2, message: str) -> CommandResult:
    return CommandResult(kind="instance_start", status="verified", message=message, exit_code=ExitCode.OK, data={"instance": adopted_entry(record)})


def _failed(record: InstanceInventoryRecordV2, error_kind: str, message: str, repair: str) -> CommandResult:
    return CommandResult(
        kind="instance_start",
        status="failed",
        message=message,
        exit_code=ExitCode.FAILED,
        error_kind=error_kind,
        repair=repair,
        data={"instance": adopted_entry(record)},
    )
