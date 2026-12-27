"""The start of a swap, the drain-window rollback and the swap status."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from ananta.interfaces.lifecycle_result_types import RestartResult

from macos_self_deployment_plugin import process_identity, runtime_paths
from macos_self_deployment_plugin.constants import (
    CONFIG_KEY_PREFLIGHT_PROBE_TIMEOUT_SECONDS,
    DEFAULT_PREFLIGHT_PROBE_TIMEOUT_SECONDS,
    ENV_SOLET_NAME,
    ENV_SOLET_RELEASE_ID,
    PLUGIN_NAME,
    STATUS_FAILED,
    STATUS_ROLLBACK_NOT_APPLICABLE,
    STATUS_ROLLED_BACK,
    is_valid_color,
)
from macos_self_deployment_plugin.cutover_preflight import classify_cutover_schema_preflight, run_cutover_preflight_probe
from macos_self_deployment_plugin.platform_links import PlatformLinks
from macos_self_deployment_plugin.preflight_probe_runner import ProbeOutcome
from macos_self_deployment_plugin.reconciliation_cutover import (
    CutoverProvenance,
    CutoverRefusalError,
    ReconciliationCutoverController,
    ReconciliationCutoverRequest,
    SwapEvidence,
    TargetRuntimeObservation,
    observation_from_attestation,
    swap_evidence_from_restart_result,
)
from macos_self_deployment_plugin.release_access import ReleaseAccess
from macos_self_deployment_plugin.release_manager import CandidatePaths
from macos_self_deployment_plugin.router_client import RouterClientError
from macos_self_deployment_plugin.runtime_attestation import RuntimeAttestation
from macos_self_deployment_plugin.schema_preflight import PreflightVerdict
from macos_self_deployment_plugin.self_runtime import SelfRuntime
from macos_self_deployment_plugin.swap_orchestrator import SwapOrchestrator, default_spawn


class SwapOperations:
    """The start of a swap, its rollback and its status."""

    def __init__(self, logger: logging.Logger, runtime: SelfRuntime, links: PlatformLinks, releases: ReleaseAccess, attestation: RuntimeAttestation) -> None:
        self._logger = logger
        self._runtime = runtime
        self._links = links
        self._releases = releases
        self._attestation = attestation
        self.orchestrator: SwapOrchestrator | None = None
        self.swap_in_progress: bool = False

    def restart_with_manifest(
        self,
        *,
        new_manifest: dict[str, Any],
        expected_etag: str,
        reason: str,
        dry_run: bool = False,
        allow_dirty: bool = False,
    ) -> RestartResult:
        """SelfDeploymentServiceInterface impl — router-mediated blue-green swap.

        The on-disk manifest at ``<APP_HOME>/config/manifest.yaml`` is
        the source of truth; ``new_manifest`` is carried for audit only.
        The on-disk ETag CAS is enforced at the apply_manifest layer;
        ``expected_etag`` is echoed in the result for caller correlation.
        """
        del new_manifest  # on-disk manifest is canonical per ABC.
        orchestrator = self.require_orchestrator()
        app_home = Path(os.environ.get("APP_HOME") or "/app")
        targets = list(self._links.collect_set_active_targets())
        self.swap_in_progress = True
        try:
            return orchestrator.restart(
                reason=reason,
                expected_etag=expected_etag,
                dry_run=dry_run,
                app_home=app_home,
                allow_dirty=allow_dirty,
                self_instance_id=self._runtime.instance_id,
                self_color=self._runtime.color,
                prior_pid=os.getpid(),
                prior_start_token=process_identity.start_token(os.getpid()),
                poller_gate="local_service_quiesced",
                set_active_targets=targets,
            )
        finally:
            self.swap_in_progress = False

    def rollback_release(
        self,
        *,
        reason: str,
        expected_etag: str,
        expected_current_release: str,
    ) -> RestartResult:
        """LocalSelfDeploymentServicePublicAPI impl — durable code rollback.

        DISTINCT from ``swap_rollback`` (the in-drain-window router re-point):
        this brings the prior materialized release back up and flips the
        durable ``current``/``previous`` symlinks, so it works at any time.
        Thin delegator into :meth:`SwapOrchestrator.rollback_release` —
        gathers ``app_home`` + self identity + quiesce targets exactly as
        ``restart_with_manifest`` does. ``expected_current_release`` is the
        ``rel-<id>`` the caller observed as ``current`` — the concurrency CAS
        (Architect ruling (c)): a mismatch returns FAILED before any spawn.
        Returns the RestartResult partition (queued / failed /
        needs_intervention).
        """
        orchestrator = self.require_orchestrator()
        app_home = Path(os.environ.get("APP_HOME") or "/app")
        targets = list(self._links.collect_set_active_targets())
        self.swap_in_progress = True
        try:
            return orchestrator.rollback_release(
                reason=reason,
                expected_etag=expected_etag,
                expected_current_release=expected_current_release,
                app_home=app_home,
                self_instance_id=self._runtime.instance_id,
                self_color=self._runtime.color,
                prior_pid=os.getpid(),
                prior_start_token=process_identity.start_token(os.getpid()),
                set_active_targets=targets,
            )
        finally:
            self.swap_in_progress = False

    def cutover_release(
        self,
        *,
        reconciliation_id: str,
        expected_source_surface_sha256: str,
        expected_release_surface_sha256: str,
        expected_manifest_etag: str,
        expected_current_release_id: str,
        expected_active_instance_id: str,
        expected_active_start_token: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """LocalSelfDeploymentServiceInterface impl — reconciliation-authorized cutover.

        The PUBLIC face of the shared cutover machinery, for targets that
        already run this interface.  The reconciliation path proper does NOT
        come through here: a pre-interface target cannot answer a new verb, so
        the refreshed adapter drives :class:`ReconciliationCutoverController`
        in-process instead (adjudication D4).  Both routes share this one state
        machine; neither reimplements it.

        Every compare-and-swap leg is evaluated before any spawn, so an
        ``approval_stale`` return means nothing was built and nothing moved.
        """
        request = ReconciliationCutoverRequest(
            reconciliation_id=reconciliation_id,
            expected_source_surface_sha256=expected_source_surface_sha256,
            expected_release_surface_sha256=expected_release_surface_sha256,
            expected_manifest_etag=expected_manifest_etag,
            expected_current_release_id=expected_current_release_id,
            expected_active_instance_id=expected_active_instance_id,
            expected_active_start_token=expected_active_start_token,
        )
        controller = ReconciliationCutoverController(
            observe=self.reconciliation_observation,
            execute_swap=self.reconciliation_swap,
        )
        try:
            outcome = controller.cutover(request, dry_run=dry_run)
        except CutoverRefusalError as refusal:
            return {
                "status": "approval_stale",
                "reason_code": refusal.code,
                "reconciliation_id": reconciliation_id,
                "expected": refusal.expected,
                "observed": refusal.observed,
                "dry_run": dry_run,
            }
        return outcome.to_dict()

    def reconciliation_observation(self) -> TargetRuntimeObservation:
        """CAS observation read through the T1 attestation — one identity reader."""
        return observation_from_attestation(
            self._attestation.attest_runtime_code(reconciliation_id="", verification_modules=()),
        )

    def reconciliation_swap(
        self,
        *,
        reason: str,
        expected_etag: str,
        dry_run: bool,
        provenance: CutoverProvenance,
        prior_pid: int,
        prior_instance_id: str,
        prior_color: str,
        prior_start_token: str,
    ) -> SwapEvidence:
        """Bind the controller to the ONE swap implementation (never a second)."""
        orchestrator = self.require_orchestrator()
        app_home = Path(os.environ.get("APP_HOME") or "/app")
        targets = list(self._links.collect_set_active_targets())
        self.swap_in_progress = True
        try:
            result = orchestrator.restart(
                reason=reason,
                expected_etag=expected_etag,
                dry_run=dry_run,
                app_home=app_home,
                self_instance_id=prior_instance_id,
                self_color=prior_color,
                prior_pid=prior_pid,
                prior_start_token=prior_start_token,
                poller_gate="local_service_quiesced",
                set_active_targets=targets,
                reconciliation_provenance=provenance.to_dict(),
            )
        finally:
            self.swap_in_progress = False
        return swap_evidence_from_restart_result(result)

    def swap_status(self) -> dict[str, Any]:
        """Report router status, local swap state and release-pointer divergence."""
        from macos_self_deployment_plugin.swap_orchestrator_preflight import release_pointer_diverges

        serving_release_id = os.environ.get(ENV_SOLET_RELEASE_ID, "")
        manager = self._releases.release_manager
        try:
            current_release_id = manager.current_release if manager is not None else None
        except FileNotFoundError:
            # First-cutover compensation can unlink current during the read.
            current_release_id = None
        release_pointer_stale = release_pointer_diverges(serving_release_id, current_release_id)
        client = self._runtime.require_client()
        try:
            router_snap = client.status()
        except RouterClientError as exc:
            return {
                "router_status": {"error": str(exc)},
                "swap_in_progress": self.swap_in_progress,
                "self_color": self._runtime.color,
                "self_instance_id": self._runtime.instance_id,
                "serving_release_id": serving_release_id,
                "current_release_id": current_release_id,
                "release_pointer_stale": release_pointer_stale,
            }
        return {
            "router_status": router_snap,
            "swap_in_progress": self.swap_in_progress,
            "self_color": self._runtime.color,
            "self_instance_id": self._runtime.instance_id,
            "serving_release_id": serving_release_id,
            "current_release_id": current_release_id,
            "release_pointer_stale": release_pointer_stale,
        }

    def swap_rollback(self, reason: str) -> dict[str, Any]:
        """LocalSelfDeploymentServiceInterface impl — drain-window rollback."""
        client = self._runtime.require_client()
        try:
            snap = client.status()
        except RouterClientError as exc:
            return {
                "status": STATUS_FAILED,
                "rolled_back_to": "",
                "reason": f"router status() failed: {exc}",
            }
        prior_target = self.resolve_prior_target(snap)
        if prior_target is None:
            return {
                "status": STATUS_ROLLBACK_NOT_APPLICABLE,
                "rolled_back_to": "",
                "reason": ("no prior color is currently inside its drain window — rollback is no longer applicable."),
            }
        prior_color, prior_instance_id = prior_target
        try:
            result = client.rollback(prior_color, prior_instance_id)
        except RouterClientError as exc:
            return {
                "status": STATUS_FAILED,
                "rolled_back_to": "",
                "reason": f"router rollback({prior_color}) failed: {exc}",
            }
        if not result.get("rolled_back"):
            return {
                "status": STATUS_ROLLBACK_NOT_APPLICABLE,
                "rolled_back_to": "",
                "reason": str(result.get("reason") or "router refused rollback"),
            }
        # C2: the router now points at the prior process, but this action is
        # running on the formerly active process.  The gate is process-local,
        # so the reactivated process's heartbeat observes that router
        # transition and restores its own gate; never flip ``self`` here.
        return {
            "status": STATUS_ROLLED_BACK,
            "rolled_back_to": str(result.get("active_color") or prior_color),
            "reason": reason,
        }

    def resolve_prior_target(self, snap: dict[str, Any]) -> tuple[str, str] | None:
        """Pick the most-recent drain entry's exact rollback target."""
        drain_entries = snap.get("drain_entries") or []
        if not isinstance(drain_entries, list) or not drain_entries:
            return None
        last = drain_entries[-1]
        if not isinstance(last, dict):
            return None
        color = last.get("color")
        instance_id = last.get("instance_id")
        if isinstance(color, str) and is_valid_color(color) and isinstance(instance_id, str) and instance_id:
            return color, instance_id
        return None

    def require_orchestrator(self) -> SwapOrchestrator:
        """Return a SwapOrchestrator bound to the current action_factory.

        Lazy / late binding (Task #19 fix). A smoke-injected orchestrator
        (``plugin.swaps.orchestrator = SwapOrchestrator(...)``) wins; otherwise
        we build fresh per verb. Building per verb matches the cloud
        sibling's ``_build_deployer`` pattern and ensures the orchestrator
        always sees the live ``self.action_factory`` rather than the
        ``None`` it had at ``prepare_for_readiness`` time (before the
        platform's ``init_actions`` step injects the factory).
        """
        if self.orchestrator is not None:
            return self.orchestrator
        router_client = self._runtime.lazy_router_client()
        if router_client is None:
            msg = f"{PLUGIN_NAME}: {ENV_SOLET_NAME} is unset; cannot resolve a router socket path to build the swap orchestrator"
            raise RuntimeError(msg)
        action_factory = self._links.action_factory()
        if action_factory is None:
            msg = f"{PLUGIN_NAME}: action_factory not yet injected — restart_with_manifest invoked before init_actions ran?"
            raise RuntimeError(msg)
        return SwapOrchestrator(
            router_client=router_client,
            action_factory=action_factory,
            session_factory=self._links.create_swap_session,
            solet_name=self._runtime.solet_name,
            release_manager=self._releases.get_release_manager(),
            schema_preflight=self.schema_preflight,
            preflight_probe=self._run_preflight_probe,
            set_color_active=self._links.set_color_active,
            spawn_fn=default_spawn,
            logger=self._logger,
            serving_snapshot_fn=self._links.serving_schema_snapshot,
        )

    def _run_preflight_probe(self, *, candidate: CandidatePaths, app_home: Path) -> ProbeOutcome:
        """Bind the platform entry to the shared target-local probe function."""
        return run_cutover_preflight_probe(
            candidate=candidate,
            app_home=app_home,
            solet_name=self._runtime.solet_name,
            runtime_dir=runtime_paths.runtime_dir(),
            timeout_seconds=self._preflight_probe_timeout_seconds(),
            logger=self._logger,
        )

    def _preflight_probe_timeout_seconds(self) -> float:
        """Q1 ruling: plugin-config-surfaced timeout, constants default."""
        provider = self._links.config_provider()
        if provider is None:
            return DEFAULT_PREFLIGHT_PROBE_TIMEOUT_SECONDS
        raw: object = provider.get(
            CONFIG_KEY_PREFLIGHT_PROBE_TIMEOUT_SECONDS,
            DEFAULT_PREFLIGHT_PROBE_TIMEOUT_SECONDS,
        )
        if not isinstance(raw, (int, float)) or isinstance(raw, bool):
            raise ValueError(f"{PLUGIN_NAME}: config key {CONFIG_KEY_PREFLIGHT_PROBE_TIMEOUT_SECONDS!r} must be a number of seconds; got {raw!r}")
        return float(raw)

    def schema_preflight(
        self,
        candidate: CandidatePaths,
        *,
        current_snapshot: dict[str, object] | None,
        current_release_exists: bool,
    ) -> PreflightVerdict:
        return classify_cutover_schema_preflight(
            candidate,
            current_snapshot=current_snapshot,
            current_release_exists=current_release_exists,
            logger=self._logger,
        )
