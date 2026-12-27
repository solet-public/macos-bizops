"""Validate and apply a manifest under owned deploy admission."""

import logging
from pathlib import Path
from typing import Any

from ananta.core.actions.owned_deploy_admission import run_admitted
from ananta.core.domain.enums import ActionStatus
from ananta.services.lifecycle_management_service.binding_validator import (
    validate_bindings_satisfied,
)
from ananta.services.lifecycle_management_service.lifecycle_results import error_result
from ananta.services.lifecycle_management_service.manifest_outcomes import diff_to_dict, dry_run_apply_manifest, format_binding_reasons, partial_write_rollback_envelope, probe_failed_rollback_envelope, reject_apply_manifest, restart_failed_after_manifest_commit_envelope
from ananta.services.lifecycle_management_service.manifest_preflight import (
    ENTRY_POINT_MISSING_ERROR_CLASS,
    PreflightResult,
    format_failure_reasons,
    run_manifest_preflight,
)
from ananta.services.lifecycle_management_service.manifest_writer import (
    CurrentManifestState,
    ManifestDiff,
    ManifestPartialWriteError,
    ManifestPreconditionFailedError,
    diff_manifest,
    read_current_manifest_state,
    write_new_manifest,
)

# Deployment-plugin restart statuses that confirm the new manifest is in
# effect (or will be once the async cutover completes). Anything outside
# this set means the restart did NOT take — apply_manifest must surface
# the failure instead of reporting ``status="applied"``. See Codex review
# #2 Finding 1 (workbench/2026-05-30_self_deployment_plugin_codex_review.md).
# The reachable values are the members of ``RestartStatus`` (queued /
# completed / failed / needs_intervention); ``"cutover_complete"`` was
# removed 2026-06-12 per workbench/2026-06-12_bug4_apply_manifest_cross_host_
# swap_engagement.md §3.1 + §5 AC #3 — the AWS wrapper now maps the
# deploy_self happy-path token onto ``RestartStatus.QUEUED`` before the
# value reaches this frozenset. ``needs_intervention`` (added for the local
# durable-rollback verb; a forward cutover can also reach it when a failed
# swap's router rollback does not take) is intentionally OUTSIDE this set:
# this is a deny-list (anything not present = "did NOT apply the manifest"),
# NOT an exhaustive match, so a new member surfaces as a non-applied failure
# automatically — no branch here needs to enumerate it.
_RESTART_STATUSES_THAT_APPLIED_THE_MANIFEST: frozenset[str] = frozenset(
    {
        "queued",  # cloud: blue-green cutover scheduled, finisher action enqueued
        "completed",  # synchronous restart finished — rare, only future in-process impls
    }
)

# Sentinel returned by the bound ``self_deployment_service`` plugin
# (currently ``macos_self_deployment_plugin``) when its L2 probe
# rejects the manifest. ``_commit_apply_manifest`` rolls the on-disk
# manifest back to the prior bytes (Architect's local blue/green
# design Coordinator review Finding 3) and surfaces the probe detail
# in the rejection envelope. Distinct from generic ``"failed"`` so
# the operator can tell pre-flight rejection from post-commit
# infrastructure failure.
_RESTART_STATUS_PROBE_FAILED = "probe_failed"

# Keys forbidden in v1 ``new_manifest`` payloads per Architect §15.1: full
# bundle externalization (bindings + per-plugin configs) is a v2 concern.
# Passing ``plugin_config_overrides`` is still rejected before any disk
# write so the cloud restart path's manifest-only S3 upload never desyncs
# the per-plugin configs (Codex review #2 Finding 2).
#
# v1.1: ``service_bindings`` IS now accepted as a caller-supplied rebind
# directive — required for plugin renames where the new manifest no
# longer lists the old provider. Caller-supplied bindings are atomically
# written alongside the manifest and validated against the new plugin
# list by the existing binding-validator pre-flight.
_V1_FORBIDDEN_MANIFEST_KEYS: tuple[str, ...] = ("plugin_config_overrides",)


logger = logging.getLogger(__name__)


class ManifestApply:
    """Validate and apply a manifest under owned deploy admission."""

    def __init__(self, orchestrator: Any) -> None:
        self._orchestrator = orchestrator

    # ------------------------------------------------------------------
    # apply_manifest (Coordinator dispatch 2026-05-30, Architect §4.2)
    # ------------------------------------------------------------------

    def apply_manifest(
        self,
        new_manifest: dict[str, Any],
        reason: str,
        expected_etag: str | None = None,
        dry_run: bool = False,
        allow_dirty: bool = False,
    ) -> dict[str, Any]:
        """Validate, atomically write, and delegate restart with a new manifest."""
        try:
            if not reason:
                return error_result("reason is required")

            app_home = self._resolve_app_home()
            if isinstance(app_home, dict):
                return app_home

            current = read_current_manifest_state(app_home)
            synthesized = self._v1_synthesize_manifest(new_manifest, current)
            if "rejection_envelope" in synthesized:
                return synthesized["rejection_envelope"]
            effective_manifest = synthesized["effective_manifest"]
            rejection, deferred_findings = self._preflight_apply_manifest(
                effective_manifest,
                current,
            )
            if rejection is not None:
                return rejection

            try:
                diff = diff_manifest(current, effective_manifest)
            except ValueError as exc:
                return reject_apply_manifest(
                    current_etag=current.etag,
                    reasons=[str(exc)],
                    message=f"new_manifest shape invalid: {exc}",
                )

            if dry_run:
                return dry_run_apply_manifest(
                    current=current,
                    diff=diff,
                    deferred_findings=deferred_findings,
                )

            return self._commit_apply_manifest(
                app_home=app_home,
                current=current,
                new_manifest=effective_manifest,
                diff=diff,
                expected_etag=expected_etag,
                reason=reason,
                deferred_findings=deferred_findings,
                allow_dirty=allow_dirty,
            )
        except Exception as exc:
            logger.error(
                f"apply_manifest crashed (reason={reason!r}): {exc}",
                exc_info=True,
            )
            return error_result(f"apply_manifest failed: {exc}")

    # ------------------------------------------------------------------
    # apply_manifest internal helpers
    # ------------------------------------------------------------------

    def _resolve_app_home(self) -> Path | dict[str, Any]:
        """Return ``Path(orchestrator.APP_HOME)`` or an error dict."""
        app_home_str = getattr(self._orchestrator, "APP_HOME", None)
        if app_home_str is None:
            return error_result("orchestrator.APP_HOME is not set; apply_manifest cannot locate the runtime config directory")
        return Path(app_home_str)

    def _v1_synthesize_manifest(
        self,
        new_manifest: dict[str, Any],
        current: CurrentManifestState,
    ) -> dict[str, Any]:
        """Narrow ``new_manifest`` to v1 scope per Architect §15.1.

        v1 ``apply_manifest`` accepts ``{plugins: list[str], profile_name?:
        str, service_bindings?: dict[str, str]}``. ``plugin_config_overrides``
        stays deferred to v2 (full-bundle externalization). Caller-supplied
        ``service_bindings`` are required for plugin renames where the new
        manifest no longer lists the old provider — the binding-validator
        pre-flight rejects plugin-list-only renames as ``binding_provider_missing``.

        The function returns one of two shapes:

        - ``{"effective_manifest": <dict>}`` — caller-supplied ``plugins`` +
          ``service_bindings`` (caller's if provided, else current snapshot)
          + optional ``profile_name``. Downstream validation / diff / write
          functions consume the effective manifest unchanged.
        - ``{"rejection_envelope": <dict>}`` — the canonical reject envelope
          when ``plugin_config_overrides`` is present (still v2 territory).
        """
        forbidden = tuple(key for key in _V1_FORBIDDEN_MANIFEST_KEYS if key in new_manifest)
        if forbidden:
            return {
                "rejection_envelope": reject_apply_manifest(
                    current_etag=current.etag,
                    reasons=[f"forbidden_v1_keys_present: new_manifest contains {sorted(forbidden)!r}; v1 apply_manifest accepts {{plugins, profile_name?, service_bindings?}} only. plugin_config_overrides is deferred to v2."],
                    message=(
                        "Pre-flight rejection: v1.1 apply_manifest accepts "
                        "{plugins, profile_name?, service_bindings?}; "
                        "plugin_config_overrides remains operator-tooling "
                        "territory until v2. See workbench/2026-05-30_"
                        "plugin_lifecycle_architect_pass.md §15.1 + "
                        "workbench/2026-06-07_tier_3_w_vault_local_keychain_brief.md §1.1."
                    ),
                ),
            }
        caller_bindings = new_manifest.get("service_bindings")
        effective_bindings: dict[str, str]
        if caller_bindings is not None:
            if not isinstance(caller_bindings, dict):
                return {
                    "rejection_envelope": reject_apply_manifest(
                        current_etag=current.etag,
                        reasons=[f"service_bindings_shape_invalid: new_manifest['service_bindings'] must be a dict; got {type(caller_bindings).__name__}"],
                        message=("Pre-flight rejection: service_bindings must be a mapping of service_name -> provider_plugin_name."),
                    ),
                }
            effective_bindings = {**current.service_bindings, **caller_bindings}
        else:
            effective_bindings = dict(current.service_bindings)
        effective_manifest: dict[str, Any] = {
            "plugins": new_manifest.get("plugins"),
            "service_bindings": effective_bindings,
        }
        profile_name = new_manifest.get("profile_name")
        if profile_name is not None:
            effective_manifest["profile_name"] = profile_name
        return {"effective_manifest": effective_manifest}

    def _preflight_apply_manifest(
        self,
        new_manifest: dict[str, Any],
        current: CurrentManifestState,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """Run pre-flight gates; return ``(rejection_envelope | None, deferred)``.

        Order:

        1. **Binding satisfaction** (existing) — every bound provider in the new
           manifest must be in the new plugin list.
        2. **L1.1 import + L1.2 instantiate/decorator + L1.3 kb_overlay** — the
           three new checks landed by the local blue/green design §2. They are
           grouped in :func:`manifest_preflight.run_manifest_preflight`; a
           single rejection envelope carries every failure so the operator
           sees the full set in one pass.

        GTE-06 A2 — deferral is decided HERE, at the L1 call site only:
        ``EntryPointMissingError`` findings do NOT reject (the live
        process's ``importlib.metadata`` scan can be stale for post-boot
        installs — the L1.1 boot-stale false-reject). They are returned as
        ``deferred`` reasons, surfaced on the dry-run/applied envelopes,
        and decided authoritatively by the L2 fresh-source probe.
        ``run_manifest_preflight`` itself stays context-free and fully
        rejecting, so the probe context still rejects a genuinely-missing
        entry point.
        """
        try:
            result = validate_bindings_satisfied(
                new_manifest=new_manifest,
                current_bindings=current.service_bindings,
            )
        except ValueError as exc:
            return reject_apply_manifest(
                current_etag=current.etag,
                reasons=[str(exc)],
                message=f"new_manifest shape invalid: {exc}",
            ), []
        if not result.satisfied:
            return reject_apply_manifest(
                current_etag=current.etag,
                reasons=format_binding_reasons(result),
                message=("Pre-flight validation rejected the manifest; see rejection_reasons for details."),
            ), []

        preflight = run_manifest_preflight(new_manifest)
        deferred = [failure for failure in preflight.failures if failure.error_class == ENTRY_POINT_MISSING_ERROR_CLASS]
        rejecting = [failure for failure in preflight.failures if failure.error_class != ENTRY_POINT_MISSING_ERROR_CLASS]
        deferred_reasons = format_failure_reasons(
            PreflightResult(failures=deferred),
        )
        if deferred_reasons:
            logger.warning(
                "L1 preflight deferred %d EntryPointMissingError finding(s) to the L2 fresh-source probe (live-process importlib.metadata can be stale for post-boot installs): %s",
                len(deferred_reasons),
                "; ".join(deferred_reasons),
            )
        if not rejecting:
            return None, deferred_reasons
        return reject_apply_manifest(
            current_etag=current.etag,
            reasons=format_failure_reasons(PreflightResult(failures=rejecting)),
            message=("Pre-flight import/decorator/kb-overlay checks rejected the manifest; see rejection_reasons for the per-plugin failures."),
        ), deferred_reasons

    def _commit_apply_manifest(
        self,
        *,
        app_home: Path,
        current: CurrentManifestState,
        new_manifest: dict[str, Any],
        diff: ManifestDiff,
        expected_etag: str | None,
        reason: str,
        deferred_findings: list[str],
        allow_dirty: bool,
    ) -> dict[str, Any]:
        """Admit as this solet's owned deploy, then write + delegate restart.

        Admission is taken BEFORE ``write_new_manifest`` and held across the
        delegate and every applied/rollback/error envelope, so a competing
        deploy, rollback or ``stop_self`` can never interleave with this
        commit. The bound deployment plugin's own restart admits again on
        this thread and joins this attempt rather than re-locking. A held
        lock returns the canonical rejected envelope with
        ``owned_deploy_in_progress`` and writes nothing; an admission that
        cannot be established at all is refused the same way with
        ``owned_deploy_exclusion_unavailable``.
        """
        return run_admitted(
            "apply_manifest",
            lambda _lease: self._commit_apply_manifest_owned(
                app_home=app_home,
                current=current,
                new_manifest=new_manifest,
                diff=diff,
                expected_etag=expected_etag,
                reason=reason,
                deferred_findings=deferred_findings,
                allow_dirty=allow_dirty,
            ),
            refused=lambda refusal: reject_apply_manifest(
                current_etag=current.etag,
                reasons=[refusal.reason_text],
                message=("apply_manifest refused before any write: another owned deploy, rollback or stop holds this solet's admission, or admission could not be established. Nothing was written or delegated; retry once the owner finishes."),
            ),
        )

    def _commit_apply_manifest_owned(
        self,
        *,
        app_home: Path,
        current: CurrentManifestState,
        new_manifest: dict[str, Any],
        diff: ManifestDiff,
        expected_etag: str | None,
        reason: str,
        deferred_findings: list[str],
        allow_dirty: bool,
    ) -> dict[str, Any]:
        """Atomic write + delegate restart under admission; return the applied envelope.

        Tier 3 §1.1 rollback contract: ``write_new_manifest`` writes
        ``service_bindings.json`` first then ``manifest.yaml``. If the
        second write throws (OSError / disk full / interrupted) after
        the first succeeded, the on-disk state has new bindings + old
        manifest — exactly the kind of divergence the Tier 2 sub-2
        complete-swap incident framing warned about. The
        :class:`ManifestPartialWriteError` catch below restores both
        files from the CAS-time ``pre_write_state`` snapshot the writer
        actually validated (GTE-06 T4 — NOT the entry-time ``current``
        read, which can be stale under concurrency) and returns a
        structured error envelope. CAS protection on the next
        apply_manifest call still holds because the etag computation
        depends on both files' bytes.
        """
        effective_etag = expected_etag if expected_etag is not None else current.etag
        try:
            outcome = write_new_manifest(
                app_home=app_home,
                new_manifest=new_manifest,
                expected_etag=effective_etag,
                profile_name=str(new_manifest.get("profile_name") or "local"),
            )
        except ManifestPreconditionFailedError as cas_fail:
            return reject_apply_manifest(
                current_etag=cas_fail.current_etag,
                reasons=[f"precondition_failed: expected etag {cas_fail.expected_etag!r} but on-disk etag is {cas_fail.current_etag!r}"],
                message=("CAS check failed; re-read current state via dry_run=true and re-submit with the fresh etag."),
            )
        except ValueError as exc:
            return reject_apply_manifest(
                current_etag=current.etag,
                reasons=[str(exc)],
                message=f"new_manifest shape invalid: {exc}",
            )
        except ManifestPartialWriteError as exc:
            return partial_write_rollback_envelope(
                app_home=app_home,
                current=current,
                exc=exc,
            )

        restart = self._delegate_restart(new_manifest=new_manifest, reason=reason, allow_dirty=allow_dirty)
        restart_status = restart["status"]
        if restart_status == _RESTART_STATUS_PROBE_FAILED:
            return probe_failed_rollback_envelope(
                app_home=app_home,
                current=current,
                diff=diff,
                restart=restart,
                outcome=outcome,
            )
        if restart_status not in _RESTART_STATUSES_THAT_APPLIED_THE_MANIFEST:
            return restart_failed_after_manifest_commit_envelope(
                app_home=app_home,
                diff=diff,
                current=current,
                restart=restart,
                outcome=outcome,
            )
        data: dict[str, Any] = {
            "status": "applied",
            "diff": diff_to_dict(diff),
            "current_etag": current.etag,
            "new_etag": outcome.new_etag,
            "manifest_written_to": str(outcome.manifest_path),
            "service_bindings_written_to": str(outcome.bindings_path),
            "restart_action_id": restart["restart_action_id"],
            "restart_status": restart_status,
            "preflight_deferred": list(deferred_findings),
            "message": restart["message"],
        }
        probe_evidence = restart.get("probe")
        if isinstance(probe_evidence, dict):
            # Q5: probe success evidence rides the applied envelope — the
            # live verify sequence reads it as the positive proof the L2
            # probe executed on the green path.
            data["probe"] = probe_evidence
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": data,
            "actions": [],
        }

    def _delegate_restart(
        self,
        *,
        new_manifest: dict[str, Any],
        reason: str,
        allow_dirty: bool,
    ) -> dict[str, Any]:
        """Invoke the bound ``self_deployment_service`` plugin's restart_with_manifest.

        Returns a dict with ``status``, ``restart_action_id``, and
        ``message`` keys (plus optional ``probe`` payload on
        ``probe_failed`` from the bound plugin's L2 probe). A result
        from the bound plugin also carries ``reason_code``: the plugin's
        typed cause, or ``None`` when it gave none, so a caller branches
        on it and never on ``message`` prose. The delegation-layer
        sentinels below carry no ``reason_code``.
        ``status`` is the plugin's own status — one of
        ``"queued"`` (async cutover scheduled — happy path), ``"completed"``
        (synchronous restart finished), or ``"failed"`` (restart could not
        be scheduled). Per Codex review #2 Finding 1, the caller MUST
        propagate ``status="failed"`` into the ``apply_manifest`` envelope;
        treating a failed restart as ``"applied"`` leaves a partial remote
        commit (manifest on disk / in S3, running color unchanged) with
        no durable recovery handle.

        Three additional internal sentinel statuses cover the
        delegation-layer failures the deployment plugin never sees:

        - ``"unbound"`` — no plugin is bound to ``self_deployment_service`` on
          this solet. The manifest is on disk but the caller will
          need a manual restart.
        - ``"plugin_protocol_error"`` — bound plugin returned a non-dict
          from ``restart_with_manifest``. Contract violation; treat as
          failed.
        - ``"plugin_raised"`` — bound plugin raised an unhandled
          exception. Logged via ``logger.exception``; treat as failed.
        """
        try:
            plugin = self._orchestrator.get_service("self_deployment_service")
        except Exception as exc:  # pragma: no cover — defensive
            logger.warning(
                "get_service('self_deployment_service') raised %s; treating as unbound",
                exc,
            )
            plugin = None
        if plugin is None or not hasattr(plugin, "restart_with_manifest"):
            return {
                "status": "unbound",
                "restart_action_id": "",
                "message": (f"Manifest written but no plugin is bound to self_deployment_service on this solet; restart manually via ./launch.py to pick up the new manifest. Reason: {reason}"),
            }
        try:
            result = plugin.restart_with_manifest(
                new_manifest=new_manifest,
                expected_etag="",
                reason=reason,
                dry_run=False,
                **({"allow_dirty": True} if allow_dirty else {}),
            )
        except Exception as exc:
            logger.exception(
                "Bound self-deployment plugin raised during restart_with_manifest",
            )
            return {
                "status": "plugin_raised",
                "restart_action_id": "",
                "message": (f"self-deployment plugin raised during restart_with_manifest: {type(exc).__name__}: {exc}. Manifest written locally; the running color is unchanged. Resolve the underlying plugin error and re-invoke apply_manifest."),
            }
        # The plugin contract returns a RestartResult dataclass. We
        # destructure into the legacy dict envelope the caller already
        # consumes; the dict carries the same six fields the new
        # RestartResult guarantees populated. Plugin protocol violations
        # (non-RestartResult returns) raise AttributeError below and the
        # delegate envelope surfaces a typed protocol_error.
        try:
            delegated: dict[str, Any] = {
                "status": result.status.value,
                "restart_action_id": result.restart_action_id,
                "message": (result.message or f"self-deployment plugin scheduled restart (reason: {reason})"),
                "reason_code": result.reason_code or None,
            }
            if result.probe is not None:
                # GTE-06: carry the L2 probe payload — the PROBE_FAILED
                # rejection detail, or the Q5 success evidence on QUEUED.
                delegated["probe"] = result.probe
        except AttributeError:
            return {
                "status": "plugin_protocol_error",
                "restart_action_id": "",
                "message": (f"self-deployment plugin returned a non-RestartResult from restart_with_manifest: {type(result).__name__}"),
            }
        return delegated
