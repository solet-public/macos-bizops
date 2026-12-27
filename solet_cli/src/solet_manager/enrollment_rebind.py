"""Accept a re-made solet folder again by replacing its inventory row (``solet-manager rebind``).

The new folder is enrolled by the import path, and the old row leaves in the same inventory write
that brings the new one.  Only Manager files are written.  The replaced row is kept in a file of its
own, which also lets a command that ended after the inventory write be finished.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from solet_setup_contracts import canonical_sha256

from .enrolled_target import enrollment_summary, identity_drift_message, observe_identity_mismatches
from .errors import ApprovalFingerprintRequiredError, ImportNotAllowedError, InstanceUnmanagedError, ProbeDriftError, StateConflictError
from .existing_install_inspection import import_refusal_repair
from .import_enrollment import (
    ImportPreview,
    ImportRequest,
    enroll_import_holding_instance_lock,
    import_resume_repair,
    inspect_plain_clone,
    preview_replacement,
)
from .maintenance_inventory import read_maintenance_inventory_v2, serialize_maintenance_inventory_v2, write_maintenance_inventory_v2
from .models import CommandResult, ExitCode, InstanceInventoryRecordV2, JsonValue, MaintenanceOperationKind
from .paths import ManagerPaths, rebound_row_path
from .state_io import instance_lock

RESULT_KIND = "existing_install_rebind"


@dataclass(frozen=True, slots=True)
class _Plan:
    old: InstanceInventoryRecordV2
    preview: ImportPreview
    fingerprint: str
    retained: Path

    def data(self) -> dict[str, JsonValue]:
        active = self.old.active_operation
        return {
            "name": self.old.name,
            "path": self.old.target.canonical_path,
            "old_instance_id": self.old.instance_id,
            "new_instance_id": self.preview.instance_id,
            "mismatches": list(observe_identity_mismatches(self.old)),
            "unfinished_operation": None if active is None else {"kind": active.kind.value, "operation_id": active.operation_id},
            "non_touch_surfaces": self.preview.to_command_result().data["non_touch_surfaces"],
            "approval_fingerprint": self.fingerprint,
            "retained_row_path": str(self.retained),
        }


def rebind_enrollment(name: str, paths: ManagerPaths, *, apply: bool, approved: str | None) -> CommandResult:
    """Preview, or under the instance lock perform, the replacement of one enrollment."""
    if apply and approved is None:
        raise ApprovalFingerprintRequiredError("--yes requires the rebind approval fingerprint")
    _enrolled_row(paths, name)
    if not apply:
        plan = _plan(paths, name)
        repair = f"Apply with `solet-manager rebind {name} --yes --approval-fingerprint {plan.fingerprint}`."
        return CommandResult(RESULT_KIND, "preview_ready", "Previewed the rebind of one enrollment.", ExitCode.OK, repair=repair, data=plan.data())
    with instance_lock(paths.lock_path(name), create=True):
        plan = _plan(paths, name)
        if plan.fingerprint != approved:
            raise ProbeDriftError("The approval does not match the current rebind preview.", repair=f"Look again with `solet-manager rebind {name} --dry-run`.")
        write_maintenance_inventory_v2(plan.retained, (plan.old,))
        enroll_import_holding_instance_lock(plan.preview)
    message = f"{name!r} is enrolled with the folder at {plan.old.target.canonical_path}."
    return CommandResult(RESULT_KIND, "rebound", message, ExitCode.OK, repair=f"Continue with `solet-manager update {name} --dry-run`.", data=plan.data())


def _enrolled_row(paths: ManagerPaths, name: str) -> InstanceInventoryRecordV2:
    record = next((item for item in read_maintenance_inventory_v2(paths.maintenance_inventory_path) if item.name == name), None)
    if record is None:
        raise InstanceUnmanagedError(f"no v2 inventory record is named {name!r}", repair=f"Enroll it with `solet-manager import {name} --target <path> --channel <channel> --dry-run`.")
    return record


def _replaced_row(paths: ManagerPaths, record: InstanceInventoryRecordV2) -> InstanceInventoryRecordV2:
    """The row to replace: this one, or, when the folder fits, the one an unfinished rebind already replaced."""
    reasons = observe_identity_mismatches(record)
    target = Path(record.target.canonical_path)
    if target.is_symlink() or not target.is_dir() or target.resolve() != target:
        message = identity_drift_message(record, reasons) if reasons else f"{enrollment_summary(record)}; no real folder stands there."
        raise StateConflictError(message, repair=f"Put the solet's folder back at {target} as a real folder, then run the command again.")
    if reasons:
        return record
    active = record.active_operation
    nothing = StateConflictError(f"{enrollment_summary(record)}; the folder matches, so there is nothing to rebind.", repair=f"Continue with `solet-manager update {record.name} --dry-run`.")
    if active is None or active.kind is not MaintenanceOperationKind.IMPORT:
        raise nothing
    retained = read_maintenance_inventory_v2(rebound_row_path(paths, record.instance_id, active.operation_id))
    if not retained:
        nothing.repair = import_resume_repair(record.name, record.target.canonical_path, record.channel.channel_id)
        raise nothing
    return retained[0]


def _plan(paths: ManagerPaths, name: str) -> _Plan:
    record = _enrolled_row(paths, name)
    old = _replaced_row(paths, record)
    request = ImportRequest(name, Path(record.target.canonical_path), record.channel.channel_id, paths)
    inspected = inspect_plain_clone(request)
    repair = import_refusal_repair(inspected.result)
    if repair is not None:
        kind = inspected.result.classification.installation_class.value
        raise ImportNotAllowedError(f"Rebind refused: the folder is classified {kind}.", repair=repair)
    preview = preview_replacement(request, inspected, replaces=record.instance_id, origin=old.management_origin, resume=not observe_identity_mismatches(record))
    fingerprint = canonical_sha256([serialize_maintenance_inventory_v2((old,)), preview.fingerprint])
    return _Plan(old, preview, fingerprint, rebound_row_path(paths, preview.instance_id, preview.operation_id))
