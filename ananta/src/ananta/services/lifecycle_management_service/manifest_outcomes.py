"""Build apply-manifest outcomes and restore the relevant snapshot on failure."""

import logging
from pathlib import Path
from typing import Any

from ananta.core.domain.enums import ActionStatus
from ananta.services.lifecycle_management_service.binding_validator import (
    ValidationResult,
)
from ananta.services.lifecycle_management_service.manifest_writer import (
    CurrentManifestState,
    ManifestDiff,
    ManifestPartialWriteError,
    ManifestWriteOutcome,
    read_current_manifest_state,
    restore_previous_manifest,
)

logger = logging.getLogger(__name__)


def diff_to_dict(diff: ManifestDiff) -> dict[str, list[str]]:
    """Render a :class:`ManifestDiff` into the response-shape dict."""
    return {
        "added_plugins": list(diff.added_plugins),
        "removed_plugins": list(diff.removed_plugins),
        "rebound_services": list(diff.rebound_services),
    }


def _probe_rejection_reasons(restart: dict[str, Any]) -> list[str]:
    """Render the ``rejection_reasons`` list for a probe-failed envelope."""
    reasons = [f"probe_failed: deployment plugin's L2 probe rejected the manifest before any restart fired: {restart['message']}"]
    probe_payload = restart.get("probe")
    if isinstance(probe_payload, dict):
        reasons.append(f"probe.failing_step={probe_payload.get('failing_step')!r}; probe.error_class={probe_payload.get('error_class')!r}; probe.detail={probe_payload.get('detail')!r}")
    return reasons


def format_binding_reasons(result: ValidationResult) -> list[str]:
    """Render a binding-validator result into a list of operator-readable reasons."""
    reasons: list[str] = []
    for miss in result.missing_bindings:
        if miss.replacement is None:
            reasons.append(f"required_service_unbound: '{miss.service}' is not present in new_manifest['service_bindings'] (current provider: {miss.current_provider or 'none'})")
        else:
            reasons.append(f"binding_provider_missing: '{miss.service}' is bound to '{miss.replacement}' but that plugin is not in new_manifest['plugins']")
    return reasons


def reject_apply_manifest(
    *,
    current_etag: str,
    reasons: list[str],
    message: str,
) -> dict[str, Any]:
    """Return the canonical rejection envelope for apply_manifest."""
    return {
        "action_status": ActionStatus.COMPLETED.value,
        "data": {
            "status": "rejected",
            "current_etag": current_etag,
            "rejection_reasons": list(reasons),
            "message": message,
        },
        "actions": [],
    }


def dry_run_apply_manifest(
    *,
    current: CurrentManifestState,
    diff: ManifestDiff,
    deferred_findings: list[str],
) -> dict[str, Any]:
    """Return the dry-run envelope without writing or restarting."""
    return {
        "action_status": ActionStatus.COMPLETED.value,
        "data": {
            "status": "dry_run",
            "diff": diff_to_dict(diff),
            "current_etag": current.etag,
            "preflight_deferred": list(deferred_findings),
            "message": ("Dry run: manifest validated and diff computed; no writes performed. Pass current_etag back as expected_etag on a follow-up call to commit."),
        },
        "actions": [],
    }


def partial_write_rollback_envelope(
    *,
    app_home: Path,
    current: CurrentManifestState,
    exc: ManifestPartialWriteError,
) -> dict[str, Any]:
    """Restore the CAS-time snapshot after a mid-flight write failure (T4)."""
    try:
        restore_previous_manifest(
            app_home,
            manifest_bytes=exc.pre_write_state.manifest_bytes,
            bindings_bytes=exc.pre_write_state.bindings_bytes,
        )
    except OSError as restore_exc:
        logger.error(
            "apply_manifest partial-write rollback FAILED: %s; manifest + bindings may be divergent on disk",
            restore_exc,
            exc_info=True,
        )
        return reject_apply_manifest(
            current_etag=current.etag,
            reasons=[
                "partial_write_rollback_failed: original write failed with "
                f"{exc.original!r}; restore-previous-manifest also failed with "
                f"{restore_exc!r}. On-disk manifest + bindings may be divergent; "
                "operator must inspect both files and restore by hand from a "
                "known-good source (e.g. profile/config/ in the source repo)."
            ],
            message=("apply_manifest partial-write rollback FAILED; on-disk state may be inconsistent. See rejection_reasons."),
        )
    return reject_apply_manifest(
        current_etag=current.etag,
        reasons=[f"partial_write_failed: write_new_manifest raised {exc.original!r}; previous manifest + bindings have been restored from the CAS-time pre-write snapshot."],
        message=("apply_manifest write failed mid-flight; on-disk state was restored to the CAS-time pre-write snapshot."),
    )


def restart_failed_after_manifest_commit_envelope(
    *,
    app_home: Path,
    diff: ManifestDiff,
    current: CurrentManifestState,
    restart: dict[str, Any],
    outcome: ManifestWriteOutcome,
) -> dict[str, Any]:
    """Restore a failed restart's manifest commit and build its envelope.

    Codex review #2 Finding 1: when the manifest write succeeds but
    ``self_deployment_service::restart_with_manifest`` cannot schedule the
    cutover, the running color still has the old in-memory config but
    the on-disk manifest would otherwise point future boots at the new
    shape. Restore the CAS-time snapshot just as the probe-failure path
    does. The etag guard avoids overwriting another caller's acknowledged
    manifest commit during the restart window.
    """
    on_disk = read_current_manifest_state(app_home)
    if on_disk.etag != outcome.new_etag:
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "status": "restart_failed_after_manifest_commit",
                "diff": diff_to_dict(diff),
                "current_etag": current.etag,
                "new_etag": outcome.new_etag,
                "on_disk_etag": on_disk.etag,
                "manifest_written_to": str(outcome.manifest_path),
                "service_bindings_written_to": str(outcome.bindings_path),
                "restart_action_id": restart["restart_action_id"],
                "restart_status": restart["status"],
                "restart_reason_code": restart.get("reason_code"),
                "rejection_reasons": [
                    f"restart_failed_after_manifest_commit: deployment plugin returned status={restart['status']!r}: {restart['message']}",
                    "manifest_rollback_skipped: on-disk manifest changed after this flow wrote it; refusing to overwrite a concurrent commit",
                ],
                "message": ("Deployment restart failed after this flow wrote the manifest, but the on-disk manifest changed before rollback. It was not overwritten; inspect the current commit before retrying."),
            },
            "actions": [],
        }
    try:
        bindings_path, manifest_path = restore_previous_manifest(
            app_home,
            manifest_bytes=outcome.pre_write_state.manifest_bytes,
            bindings_bytes=outcome.pre_write_state.bindings_bytes,
        )
    except OSError as restore_exc:
        logger.exception("Restart-failed rollback could not restore prior manifest")
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "status": "restart_failed_after_manifest_commit",
                "diff": diff_to_dict(diff),
                "current_etag": current.etag,
                "new_etag": outcome.new_etag,
                "manifest_written_to": str(outcome.manifest_path),
                "service_bindings_written_to": str(outcome.bindings_path),
                "restart_action_id": restart["restart_action_id"],
                "restart_status": restart["status"],
                "restart_reason_code": restart.get("reason_code"),
                "rejection_reasons": [
                    f"restart_failed_after_manifest_commit: deployment plugin returned status={restart['status']!r}: {restart['message']}",
                    f"manifest_rollback_failed: {type(restore_exc).__name__}: {restore_exc}",
                ],
                "message": ("Deployment restart failed and restoration of the pre-swap manifest also failed. The running color remains unchanged; operator intervention is required before a future boot."),
            },
            "actions": [],
        }
    return {
        "action_status": ActionStatus.COMPLETED.value,
        "data": {
            "status": "restart_failed_after_manifest_commit",
            "diff": diff_to_dict(diff),
            "current_etag": current.etag,
            "new_etag": outcome.new_etag,
            "manifest_written_to": str(outcome.manifest_path),
            "service_bindings_written_to": str(outcome.bindings_path),
            "manifest_restored_to": str(manifest_path),
            "service_bindings_restored_to": str(bindings_path),
            "restart_action_id": restart["restart_action_id"],
            "restart_status": restart["status"],
            "restart_reason_code": restart.get("reason_code"),
            "rejection_reasons": [
                f"restart_failed_after_manifest_commit: deployment plugin returned status={restart['status']!r}: {restart['message']}",
                "manifest_rolled_back: restored the CAS-time pre-write snapshot",
            ],
            "message": ("Deployment restart failed after the manifest write. The running color remains on the old config and the on-disk profile manifest was restored to its CAS-time pre-write snapshot. Resolve the underlying deploy failure and re-invoke apply_manifest."),
        },
        "actions": [],
    }


def probe_failed_rollback_envelope(
    *,
    app_home: Path,
    current: CurrentManifestState,
    diff: ManifestDiff,
    restart: dict[str, Any],
    outcome: ManifestWriteOutcome,
) -> dict[str, Any]:
    """Restore the prior on-disk manifest and surface the probe failure.

    Per Architect's local blue/green design + Coordinator review
    Finding 3: when the L2 probe rejects the just-committed
    manifest, the new bytes on disk must NOT persist — otherwise a
    later boot would blindly adopt the un-validated manifest (the
    startup path runs no probe). The rollback restores
    ``manifest.yaml`` + ``service_bindings.json`` from the CAS-time
    ``pre_write_state`` snapshot (T4) via
    :func:`restore_previous_manifest`; both writes are temp+rename
    so the on-disk state never observes a half-restored shape.

    GTE-06 A1 — the restore is CAS-GUARDED: nothing mutexes the
    apply path, so during the build+probe window a second caller can
    legitimately commit over the bytes THIS flow wrote. The restore
    therefore re-reads the on-disk etag and proceeds ONLY when it
    still equals ``outcome.new_etag`` (the bytes this flow wrote);
    on mismatch it does NOT restore — the on-disk manifest is
    someone else's acknowledged commit — and returns the loud
    ``probe_failed_manifest_changed_during_probe`` envelope instead.
    """
    on_disk = read_current_manifest_state(app_home)
    if on_disk.etag != outcome.new_etag:
        return _probe_failed_but_manifest_changed_envelope(
            current=current,
            diff=diff,
            restart=restart,
            outcome=outcome,
            on_disk_etag=on_disk.etag,
        )
    try:
        bindings_path, manifest_path = restore_previous_manifest(
            app_home,
            manifest_bytes=outcome.pre_write_state.manifest_bytes,
            bindings_bytes=outcome.pre_write_state.bindings_bytes,
        )
        rollback_succeeded = True
        rollback_detail = "on-disk manifest restored to prior state."
    except OSError as exc:
        logger.exception("Probe-failed rollback could not restore prior manifest")
        bindings_path = app_home / Path("config") / "service_bindings.json"
        manifest_path = app_home / Path("config") / "manifest.yaml"
        rollback_succeeded = False
        rollback_detail = f"PROBE-FAILED ROLLBACK ALSO FAILED ({type(exc).__name__}: {exc}); the on-disk manifest at {manifest_path} now reflects the unvalidated proposal. Operator MUST manually restore."
    probe_payload = restart.get("probe")
    return {
        "action_status": ActionStatus.COMPLETED.value,
        "data": {
            "status": ("probe_failed_manifest_rolled_back" if rollback_succeeded else "probe_failed_rollback_failed"),
            "diff": diff_to_dict(diff),
            "current_etag": current.etag,
            "manifest_path": str(manifest_path),
            "service_bindings_path": str(bindings_path),
            "restart_action_id": str(restart.get("restart_action_id") or ""),
            "restart_status": str(restart.get("status") or ""),
            "probe": probe_payload if isinstance(probe_payload, dict) else {},
            "rejection_reasons": _probe_rejection_reasons(restart),
            "message": (f"L2 probe rejected the manifest BEFORE any restart fired; {rollback_detail} The live the solet is untouched. See rejection_reasons + probe for the failing-step detail."),
        },
        "actions": [],
    }


def _probe_failed_but_manifest_changed_envelope(
    *,
    current: CurrentManifestState,
    diff: ManifestDiff,
    restart: dict[str, Any],
    outcome: ManifestWriteOutcome,
    on_disk_etag: str,
) -> dict[str, Any]:
    """A1: probe rejected, but the on-disk manifest is no longer ours.

    A concurrent ``apply_manifest`` committed during this flow's
    build+probe window. Restoring OUR pre-write snapshot would
    silently STOMP that acknowledged commit, so nothing is restored;
    the operator gets a loud envelope naming both etags.
    """
    probe_payload = restart.get("probe")
    logger.error(
        "L2 probe rejected the manifest, but the on-disk manifest changed during the probe window (wrote etag %s, on-disk etag %s) — NOT rolling back over a concurrent commit.",
        outcome.new_etag,
        on_disk_etag,
    )
    return {
        "action_status": ActionStatus.COMPLETED.value,
        "data": {
            "status": "probe_failed_manifest_changed_during_probe",
            "diff": diff_to_dict(diff),
            "current_etag": current.etag,
            "written_etag": outcome.new_etag,
            "on_disk_etag": on_disk_etag,
            "restart_action_id": str(restart.get("restart_action_id") or ""),
            "restart_status": str(restart.get("status") or ""),
            "probe": probe_payload if isinstance(probe_payload, dict) else {},
            "rejection_reasons": _probe_rejection_reasons(restart),
            "message": ("L2 probe rejected this flow's manifest, but the on-disk manifest changed during the probe window (a concurrent apply_manifest committed). NOT rolling back — the on-disk bytes are someone else's acknowledged commit. This flow's proposal was NOT deployed; the live the solet is untouched."),
        },
        "actions": [],
    }
