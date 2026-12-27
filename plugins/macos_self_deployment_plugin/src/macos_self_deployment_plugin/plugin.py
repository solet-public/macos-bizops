"""macOS self-deployment plugin entry point.

Implements two service interfaces (per D16' strict-tuple-membership):

- :class:`SelfDeploymentServiceInterface` — the generic single-verb
  ``restart_with_manifest`` surface that ``apply_manifest`` delegates
  to. The local implementation runs an L2 probe (the canonical local
  L2 probe pattern), spawns the next color via ``python -m ananta.cli``
  (NOT ``launch.py``, which would kill blue before green is up), polls
  the router until green registers, activates green, quiesces local
  plugins via ``set_active(False)``, and enqueues a durable
  ``complete_swap`` action for green's ``action_queue_poller`` to pick
  up.
- :class:`LocalSelfDeploymentServiceInterface` — the local-blue-green
  3-verb operational surface (``complete_swap`` / ``swap_status`` /
  ``swap_rollback``) for the durable finisher, status introspection,
  and operator-triggered drain-window rollback.

Following the cloud sibling pattern at
``plugins/aws_self_deployment_plugin/.../plugin.py``: each verb has a
paired interface method (matching the ABC signature) and an
``@platform_process`` action method (matching the platform action
dispatcher's ``(params, state)`` signature). The orchestration
mechanics live in :mod:`swap_orchestrator`; this module keeps the
class body thin so the god-class gate stays well under threshold.

See ``workbench/2026-06-01_local_blue_green_L3_implementation_plan.md``
§3.3 for the slice spec.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final

from ananta.core.actions.action_metadata import (
    ContextHandling,
    MergeErrorProcessorCustomizations,
    MergeResultProcessorCustomizations,
    ParameterMetadata,
    ParameterType,
    platform_process,
)
from ananta.core.domain.enums import ActionStatus, ProcessorPolicyCategory
from ananta.core.plugins.plugin_base import PluginBase
from ananta.interfaces.edge_process_provider import (
    EdgeProcessDefinition,
    EdgeProcessProvider,
)
from ananta.interfaces.lifecycle_result_types import (
    AutostartResult,
    RestartResult,
    StopSelfResult,
)
from ananta.interfaces.local_self_deployment_service_interface import (
    LocalSelfDeploymentServiceInterface,
)
from ananta.interfaces.self_deployment_service_interface import (
    SelfDeploymentServiceInterface,
)
from ananta.utils.dry_run import coerce_dry_run

from macos_self_deployment_plugin import (
    runtime_paths,
    stale_runtime_cleanup,
    stop_self_runner,
    stop_self_watchdog,
    stray_start_guard,
)
from macos_self_deployment_plugin.async_jobs import JOB_RETURN_SCHEMA, AsyncJobs
from macos_self_deployment_plugin.constants import (
    COLOR_BLUE,
    DEFAULT_ROUTER_SOCKET_POLL_INTERVAL_SECONDS,
    DEFAULT_ROUTER_SOCKET_WAIT_SECONDS,
    ENV_SOLET_COLOR,
    ENV_SOLET_INSTANCE_ID,
    ENV_SOLET_NAME,
    PLUGIN_NAME,
    RESULT_TYPE_AUTOSTART_INSTALL,
    RESULT_TYPE_AUTOSTART_STATUS,
    RESULT_TYPE_AUTOSTART_UNINSTALL,
    RESULT_TYPE_COMPLETE_SWAP,
    RESULT_TYPE_RESTART,
    RESULT_TYPE_ROLLBACK,
    RESULT_TYPE_ROLLBACK_RELEASE,
    RESULT_TYPE_STATUS,
    RESULT_TYPE_STOP_SELF,
    ROUTER_PORT_SUFFIX,
    ROUTER_SOCKET_SUFFIX,
    STATUS_FAILED,
    is_valid_color,
)
from macos_self_deployment_plugin.platform_links import PlatformLinks, set_claims_own_rows_only
from macos_self_deployment_plugin.release_access import ReleaseAccess
from macos_self_deployment_plugin.router_client import (
    RouterClient,
)
from macos_self_deployment_plugin.runtime_attestation import RuntimeAttestation
from macos_self_deployment_plugin.self_registration import SelfRegistration
from macos_self_deployment_plugin.self_runtime import SelfRuntime
from macos_self_deployment_plugin.swap_completion import SwapCompletion
from macos_self_deployment_plugin.swap_operations import SwapOperations

if TYPE_CHECKING:
    from ananta.core.actions.action_factory import ActionFactory


# ---------------------------------------------------------------------
# Parameter metadata (verb signatures)
# ---------------------------------------------------------------------

_NEW_MANIFEST_PARAM = ParameterMetadata(
    description=("The manifest dict apply_manifest just wrote to disk. Carried for audit + forward-compat; the on-disk file at <APP_HOME>/config/manifest.yaml is canonical."),
    required=True,
    type=ParameterType.OBJECT,
)
_REASON_PARAM = ParameterMetadata(
    description="Operator-supplied audit string recorded in the restart envelope.",
    required=True,
    type=ParameterType.STRING,
)
_EXPECTED_ETAG_PARAM = ParameterMetadata(
    description="Manifest ETag CAS lock (see lifecycle_interfaces_design §13.2).",
    required=True,
    type=ParameterType.STRING,
)
_EXPECTED_CURRENT_RELEASE_PARAM = ParameterMetadata(
    description=("Concurrency CAS for rollback_release: the rel-<id> the caller observed as the live `current` release. A mismatch against the actual ReleaseManager.current_release returns FAILED(stale_current_release) before any spawn (someone else deployed/rolled back since)."),
    required=True,
    type=ParameterType.STRING,
)
_DRY_RUN_PARAM = ParameterMetadata(
    description="Omitting dry_run performs no action. If true, plan + report without spawning or activating.",
    required=False,
    type=ParameterType.BOOLEAN,
    default=True,
)
_PRIOR_PID_PARAM = ParameterMetadata(
    description="OS pid of the prior color, recorded at enqueue time.",
    required=True,
    type=ParameterType.INTEGER,
)
_PRIOR_INSTANCE_ID_PARAM = ParameterMetadata(
    description="Router-side instance id of the prior color.",
    required=True,
    type=ParameterType.STRING,
)
_PRIOR_COLOR_PARAM = ParameterMetadata(
    description="Color token of the prior color (blue/green).",
    required=True,
    type=ParameterType.STRING,
)
_ROLLBACK_REASON_PARAM = ParameterMetadata(
    description="Operator-supplied reason for the rollback, recorded for audit.",
    required=True,
    type=ParameterType.STRING,
)
_RECONCILIATION_ID_PARAM = ParameterMetadata(
    description="Reconciliation operation identity for provenance correlation.",
    required=False,
    type=ParameterType.STRING,
    default="",
)
_CUTOVER_ID_PARAM = ParameterMetadata(
    description="Approved reconciliation identity authorizing this cutover.",
    required=True,
    type=ParameterType.STRING,
)
_CUTOVER_EXPECT_PARAMS: Final[dict[str, ParameterMetadata]] = {
    name: ParameterMetadata(description=description, required=True, type=ParameterType.STRING)
    for name, description in (
        ("expected_source_surface_sha256", "Approved reconciliation-surface digest."),
        ("expected_release_surface_sha256", "Approved complete release-surface digest."),
        ("expected_manifest_etag", "Manifest ETag observed at approval time."),
        ("expected_current_release_id", "Release the caller observed as current."),
        ("expected_active_instance_id", "Router-active instance observed at approval time."),
        ("expected_active_start_token", "Start token of that exact active instance."),
    )
}
_CUTOVER_DRY_RUN_PARAM = ParameterMetadata(
    description="If true, run every compare-and-swap leg and plan without touching router state.",
    required=False,
    type=ParameterType.BOOLEAN,
    default=False,
)
_VERIFICATION_MODULES_PARAM = ParameterMetadata(
    description="Closed list of already-loaded module names to attest without importing.",
    required=True,
    type=ParameterType.LIST,
)
_AUTOSTART_DRY_RUN_PARAM = ParameterMetadata(
    description=("Omitting dry_run performs no action. If true, plan + report without writing the LaunchAgent plist or invoking launchctl."),
    required=False,
    type=ParameterType.BOOLEAN,
    default=True,
)
_STOP_SELF_REASON_PARAM = ParameterMetadata(
    description=("Operator-supplied audit string for the stop. Required — a stop without an audit message is undisciplined operator action."),
    required=True,
    type=ParameterType.STRING,
)
_STOP_SELF_DRY_RUN_PARAM = ParameterMetadata(
    description=("Omitting dry_run performs no action. If true, plan + report without writing the drain sentinel or spawning the SIGTERM watchdog."),
    required=False,
    type=ParameterType.BOOLEAN,
    default=True,
)


# ---------------------------------------------------------------------


def _restart_result_to_envelope(result: RestartResult) -> dict[str, object]:
    """Flatten a :class:`RestartResult` into the success-envelope ``data`` dict.

    Shared by ``restart_with_manifest_action`` + ``rollback_release_action`` so
    the envelope shape (incl. the ``reason_code`` partition field) is built in
    one place and both action wrappers stay thin (plugin.py is MI-sensitive).
    """
    return {
        "status": result.status.value,
        "restart_action_id": result.restart_action_id,
        "message": result.message,
        "reason": result.reason,
        "expected_etag": result.expected_etag,
        "dry_run": result.dry_run,
        "reason_code": result.reason_code,
    }


def _wait_for_router_socket(socket_path: Path) -> None:
    """Bounded wait for a router that ANSWERS, then fail loudly if none does.

    The router is a SEPARATE KeepAlive LaunchAgent that comes up independently
    of the solet; at a fresh BIRTH both agents load ~simultaneously (RunAtLoad), so
    the main boot can reach the readiness router-socket check a beat before the
    router has created its socket. Poll a bounded window rather than failing
    one-shot on that benign race (the FATAL first-boot + LaunchAgent-restart
    cycle observed on fresh seed births). Still raises past the window -- a
    genuinely absent router is a real error (L3 plan §3.5).

    Readiness is a CONVERSATION, not a stat. This check previously polled
    ``socket_path.exists()``, which is wrong in both directions: a stale socket
    file left by a dead router read as healthy and let the boot proceed against
    nothing, while a live router holding an unlinked socket read as absent. The
    probe fixes the first direction outright. It does NOT fix the second — no
    path-based check can reach an already-unlinked socket — it only DIAGNOSES
    it; ``MgmtServer.stop()``'s ownership check is what prevents it. The failure
    text below names all three states apart so the next person reading a FATAL
    log knows which one they are in.
    """
    deadline = time.monotonic() + DEFAULT_ROUTER_SOCKET_WAIT_SECONDS
    while True:
        if stale_runtime_cleanup.router_mgmt_status(socket_path) is not None:
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(DEFAULT_ROUTER_SOCKET_POLL_INTERVAL_SECONDS)
    raise RuntimeError(f"{PLUGIN_NAME}: no router answered the mgmt `status` verb at {socket_path} after waiting {DEFAULT_ROUTER_SOCKET_WAIT_SECONDS:.0f}s. {_router_socket_failure_diagnosis(socket_path)}")


def _router_socket_failure_diagnosis(socket_path: Path) -> str:
    """Name which of the three no-router states the evidence points at.

    The three are genuinely different failures with different fixes, and the
    old existence check could not tell any of them apart:

      (a) nothing installed      - no socket file, no router.port sibling
      (b) stale socket file      - file present, nothing answering on it
      (c) socket held + unlinked - router alive, path gone (restart overlap)

    (c) is an INFERENCE, not a measurement: the router.port file that
    ``install_router`` wrote is still there while the socket path is not, which
    is the fingerprint an overlapping restart leaves. Stated as an inference on
    purpose — a path-based check cannot observe an unlinked socket, so the
    honest output is a named hypothesis plus the command that would confirm it.
    """
    port_sibling = socket_path.with_name(socket_path.name.replace(ROUTER_SOCKET_SUFFIX, ROUTER_PORT_SUFFIX))
    if socket_path.exists():
        return "The socket FILE is present but nothing answered on it: a router died without cleaning up, or is wedged. Remove the stale file and restart the router LaunchAgent."
    if port_sibling.is_file():
        return (
            f"No socket file, but {port_sibling.name} is still present — this "
            "is the fingerprint of an overlapping router restart (an outgoing "
            "router unlinking the incoming router's socket on shutdown). "
            "INFERENCE, not a measurement: a path-based check cannot see a "
            f"socket that is held but unlinked. Confirm with `lsof -U | grep "
            f"{socket_path.name}` — if a live router IS holding it, restart "
            "that router to re-create the path."
        )
    return "No socket file and no router.port sibling: no router is installed for this solet. Install it via plugins/macos_self_deployment_plugin/src/macos_self_deployment_plugin/blue_green_router/install_router.py before binding deployment_service to this plugin."


def _autostart_envelope(result: AutostartResult) -> dict[str, Any]:
    """Flatten AutostartResult → action-method success-envelope dict."""
    return {
        "status": result.status.value,
        "verb": result.verb,
        "solet_name": result.solet_name,
        "label": result.label,
        "plist_path": result.plist_path,
        "prior_state": result.prior_state,
        "last_run_at": result.last_run_at,
        "dry_run": result.dry_run,
        "message": result.message,
    }


# ---------------------------------------------------------------------
# Plugin class
# ---------------------------------------------------------------------


class MacosSelfDeploymentPlugin(  # noqa: D101 — class docstring on first line below
    PluginBase,
    EdgeProcessProvider,
    LocalSelfDeploymentServiceInterface,
):
    """Local blue-green self-deployment plugin (router-mediated swap)."""

    name: str = PLUGIN_NAME

    service_interfaces: ClassVar[tuple[type, ...]] = (
        SelfDeploymentServiceInterface,
        LocalSelfDeploymentServiceInterface,
    )
    supported_interface_versions: ClassVar[dict[type, str]] = {
        SelfDeploymentServiceInterface: SelfDeploymentServiceInterface.INTERFACE_VERSION,
        LocalSelfDeploymentServiceInterface: (LocalSelfDeploymentServiceInterface.LOCAL_INTERFACE_VERSION),
    }

    def __init__(self) -> None:
        super().__init__()
        self.name = PLUGIN_NAME
        self.logger: logging.Logger = logging.getLogger(self.name)
        self.self_runtime = SelfRuntime()
        self.platform_links = PlatformLinks(self, self.logger)
        self.releases = ReleaseAccess(self.logger, self.self_runtime)
        self.attestation = RuntimeAttestation(self.self_runtime, self.releases)
        self.completion = SwapCompletion(self.logger, self.self_runtime)
        self.registration = SelfRegistration(self.logger, self.self_runtime, self.platform_links, self.releases)
        self.swaps = SwapOperations(self.logger, self.self_runtime, self.platform_links, self.releases, self.attestation)
        # Smokes replace this; production spawns the real detached watchdog.
        self.watchdog_spawner: stop_self_watchdog.WatchdogSpawner = stop_self_watchdog.spawn
        self._jobs = AsyncJobs()

    # ------------------------------------------------------------------
    # Lifecycle / dependency wiring
    # ------------------------------------------------------------------

    def set_action_factory(self, action_factory: ActionFactory) -> None:
        """Platform-injected; required so restart_with_manifest can enqueue complete_swap."""
        self.action_factory = action_factory

    def check_start_before_database(self) -> None:
        """End or replace a start that must not go on, before the database is touched.

        See ``stray_start_guard``.
        """
        solet_name = os.environ.get(ENV_SOLET_NAME)
        if not solet_name:
            msg = f"{PLUGIN_NAME}: {ENV_SOLET_NAME} env var is required (set by the launching script)."
            raise RuntimeError(msg)
        stray_start_guard.decline_if_stray_start(
            solet_name=solet_name,
            socket_path=runtime_paths.router_socket_path(solet_name),
            explicit_color=bool(os.environ.get(ENV_SOLET_COLOR, "")),
            logger=self.logger,
        )

    def prepare_for_readiness(self) -> None:
        """Validate router socket and prepare the later self-registration lifecycle.

        Per L3 plan §3.5: fail loudly if the router socket is absent — after a
        bounded wait (`_wait_for_router_socket`) that tolerates the birth-time
        race where the router KeepAlive agent creates its socket a beat after
        the main boot. Do NOT silently fall back to L0 — that violates fast-fail
        discipline and hides install gaps.
        """
        solet_name = os.environ.get(ENV_SOLET_NAME)
        if not solet_name:
            msg = f"{PLUGIN_NAME}: {ENV_SOLET_NAME} env var is required (set by the launching script)."
            raise RuntimeError(msg)
        self.self_runtime.solet_name = solet_name

        # F2 Phase 0c: scrub stale runtime files (left by a crashed prior
        # the solet or router) BEFORE the router-socket check or any port-
        # binding fires. Per the two-phase platform startup contract,
        # prepare_for_readiness runs before any plugin's start_services
        # (where port-binding happens), so this is the canonical cold-
        # start safety net for the crash-mid-drain window per Slice 1.5.
        # Scrub first, before any port binding.  Restoration must wait until
        # the router's mgmt socket is known live below: a mid-flow router
        # restart can otherwise land between this scrub and the one-shot
        # restore probe, leaving the canonical bridge pointer absent.
        stale_runtime_cleanup.cleanup_stale_runtime_files(solet_name)

        # §4.6 startup reconcile: if a prior cutover/rollback died mid-swap,
        # forward-complete the durable current/previous symlinks to the
        # ledger's recorded end state before anything (autostart, a later
        # swap) reads `current`. No-ops cleanly when no releases root exists
        # (the pre-materialized-release state). Has no DB/action_factory
        # dependency, so it is safe this early in readiness.
        self.releases.reconcile_releases()

        socket_path = runtime_paths.router_socket_path(solet_name)
        _wait_for_router_socket(socket_path)
        # The bounded wait above establishes the same liveness condition the
        # restore requires, so this re-materializes the router-owned pointer
        # after a restart instead of losing the pre-wait one-shot race.
        stale_runtime_cleanup.restore_router_owned_bridge_port_file_if_router_live(solet_name)
        self.self_runtime.router_client = RouterClient(socket_path)

        self.self_runtime.color = os.environ.get(ENV_SOLET_COLOR, "") or COLOR_BLUE
        if not is_valid_color(self.self_runtime.color):
            msg = f"{PLUGIN_NAME}: {ENV_SOLET_COLOR}={self.self_runtime.color!r} is not a recognized color (expected blue/green)."
            raise RuntimeError(msg)
        self.self_runtime.instance_id = os.environ.get(ENV_SOLET_INSTANCE_ID, "").strip() or f"solet-{self.self_runtime.color}-{uuid.uuid4().hex[:8]}"
        set_claims_own_rows_only(getattr(self, "orchestrator_ref", None), True, self.logger)

        # SwapOrchestrator is lazily constructed by swaps.require_orchestrator on
        # first use (Task #19 fix). Platform-side injection order is
        # `start_service_plugins` (which runs `prepare_for_readiness`) THEN
        # `init_actions` (which calls `set_action_factory`), so building the
        # orchestrator here would capture `self.action_factory=None`
        # permanently, so a plugin must read self.action_factory at each call. We
        # mirror `aws_self_deployment_plugin._build_deployer` — the deployer
        # is constructed per-verb with the live factory; same pattern here.
        self.set_ready()

    def arm_registration_deadline(self) -> None:
        """Start strict-I2 only when runtime action dispatch has begun.

        ``prepare_for_readiness`` runs before synchronous inference prewarm and
        knowledge-base hydration.  The bridge is instead a starting action,
        dispatched only after the runtime starts the action-queue poller.  Arm
        the unified bind/register budget at that dispatch boundary so it keeps
        bounding a missing bridge without charging deterministic hydration work
        to the registration invariant.
        """
        self.registration.spawn_heartbeat_thread()

    # ------------------------------------------------------------------
    # EdgeProcessProvider implementation
    # ------------------------------------------------------------------

    def get_edge_process_definitions(self) -> dict[str, EdgeProcessDefinition]:
        return {
            "restart_with_manifest": EdgeProcessDefinition(
                name="restart_with_manifest",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type=RESULT_TYPE_RESTART,
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "rollback_release": EdgeProcessDefinition(
                name="rollback_release",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type=RESULT_TYPE_ROLLBACK_RELEASE,
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "stop_self": EdgeProcessDefinition(
                name="stop_self",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type=RESULT_TYPE_STOP_SELF,
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "complete_swap": EdgeProcessDefinition(
                name="complete_swap",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type=RESULT_TYPE_COMPLETE_SWAP,
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "swap_status": EdgeProcessDefinition(
                name="swap_status",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type=RESULT_TYPE_STATUS,
                    result_description="Plugin action job_id/status receipt; public service result unchanged. Poll job_service.get_job.",
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "attest_runtime_code": EdgeProcessDefinition(
                name="attest_runtime_code",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type="local_runtime_code_attestation",
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "cutover_release": EdgeProcessDefinition(
                name="cutover_release",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type="local_reconciliation_cutover",
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    # A refused or unproven cutover must not be retried
                    # automatically: the expected values it was approved
                    # against are exactly what the target has moved away from.
                    retryable=False,
                ),
            ),
            "swap_rollback": EdgeProcessDefinition(
                name="swap_rollback",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type=RESULT_TYPE_ROLLBACK,
                    result_description="Plugin action job_id/status receipt; public service result unchanged. Poll job_service.get_job.",
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "install_autostart": EdgeProcessDefinition(
                name="install_autostart",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type=RESULT_TYPE_AUTOSTART_INSTALL,
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "uninstall_autostart": EdgeProcessDefinition(
                name="uninstall_autostart",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type=RESULT_TYPE_AUTOSTART_UNINSTALL,
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "status_autostart": EdgeProcessDefinition(
                name="status_autostart",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type=RESULT_TYPE_AUTOSTART_STATUS,
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
        }

    # ------------------------------------------------------------------
    # Interface methods (direct callables)
    # ------------------------------------------------------------------

    def admit_registered_operation(
        self,
        action_name: str,
        parameters: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Admit selected registered entries; internal callers keep final results.

        The shared registered dispatcher supplies server-derived state. Both
        service aliases and plugin keys select this same owner, while the
        operation bodies below retain their original ordering and authority.
        """
        if action_name not in {
            "attest_runtime_code",
            "complete_swap",
            "cutover_release",
            "install_autostart",
            "rollback_release",
            "restart_with_manifest",
            "status_autostart",
            "stop_self",
            "swap_rollback",
            "swap_status",
            "uninstall_autostart",
        }:
            return None
        body = getattr(self, f"{action_name}_action")
        captured_state = dict(state)
        if action_name in {"swap_status", "swap_rollback"}:
            # These entries already own a job; never enqueue their admission.
            return body(parameters, captured_state)
        return self._jobs.submit(
            self,
            action_name,
            parameters,
            captured_state,
            lambda request: body(request, captured_state),
        )

    def restart_with_manifest(
        self,
        *,
        new_manifest: dict[str, Any],
        expected_etag: str,
        reason: str,
        dry_run: bool = False,
        allow_dirty: bool = False,
    ) -> RestartResult:
        """SelfDeploymentServiceInterface impl — router-mediated blue-green swap."""
        return self.swaps.restart_with_manifest(new_manifest=new_manifest, expected_etag=expected_etag, reason=reason, dry_run=dry_run, allow_dirty=allow_dirty)

    def rollback_release(
        self,
        *,
        reason: str,
        expected_etag: str,
        expected_current_release: str,
    ) -> RestartResult:
        """LocalSelfDeploymentServicePublicAPI impl — durable code rollback."""
        return self.swaps.rollback_release(reason=reason, expected_etag=expected_etag, expected_current_release=expected_current_release)

    def stop_self(
        self,
        *,
        reason: str,
        dry_run: bool = False,
    ) -> StopSelfResult:
        """SelfDeploymentServiceInterface impl — see ABC docstring for the contract.

        Slice 4.5. Thin delegator into :func:`stop_self_runner.run`; the
        body lives there to keep the class under the god-class threshold.
        """
        return stop_self_runner.run(
            solet_name=self.self_runtime.solet_name,
            reason=reason,
            dry_run=dry_run,
            watchdog_spawner=self.watchdog_spawner,
        )

    def complete_swap(
        self,
        prior_pid: int,
        prior_instance_id: str,
        prior_color: str,
    ) -> dict[str, Any]:
        """LocalSelfDeploymentServiceInterface impl — identity-verified SIGTERM + unregister."""
        return self.completion.complete_swap(prior_pid, prior_instance_id, prior_color)

    def swap_status(self) -> dict[str, Any]:
        """Report router status, local swap state and release-pointer divergence."""
        return self.swaps.swap_status()

    def attest_runtime_code(
        self,
        *,
        reconciliation_id: str,
        verification_modules: tuple[str, ...],
    ) -> dict[str, Any]:
        """Return a read-only attestation of this process's immutable release."""
        return self.attestation.attest_runtime_code(reconciliation_id=reconciliation_id, verification_modules=verification_modules)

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
        """LocalSelfDeploymentServiceInterface impl — reconciliation-authorized cutover."""
        return self.swaps.cutover_release(
            reconciliation_id=reconciliation_id,
            expected_source_surface_sha256=expected_source_surface_sha256,
            expected_release_surface_sha256=expected_release_surface_sha256,
            expected_manifest_etag=expected_manifest_etag,
            expected_current_release_id=expected_current_release_id,
            expected_active_instance_id=expected_active_instance_id,
            expected_active_start_token=expected_active_start_token,
            dry_run=dry_run,
        )

    def swap_rollback(self, reason: str) -> dict[str, Any]:
        """LocalSelfDeploymentServiceInterface impl — drain-window rollback."""
        return self.swaps.swap_rollback(reason)

    # ------------------------------------------------------------------
    # Action-method wrappers (@platform_process — action dispatcher shape)
    # ------------------------------------------------------------------

    @platform_process(
        name="restart_with_manifest",
        context_handling=ContextHandling.NONE,
        parameters={
            "new_manifest": _NEW_MANIFEST_PARAM,
            "expected_etag": _EXPECTED_ETAG_PARAM,
            "reason": _REASON_PARAM,
            "dry_run": _DRY_RUN_PARAM,
        },
        output_type="object",
        output_description="Blue-green restart envelope.",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        is_long_running=True,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type=RESULT_TYPE_RESTART,
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
    )
    def restart_with_manifest_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        del state
        new_manifest_raw = params.get("new_manifest") or {}
        new_manifest = new_manifest_raw if isinstance(new_manifest_raw, dict) else {}
        expected_etag = str(params.get("expected_etag") or "")
        reason = str(params.get("reason") or "operator-restart")
        dry_run = coerce_dry_run(params.get("dry_run"))
        try:
            result = self.restart_with_manifest(
                new_manifest=new_manifest,
                expected_etag=expected_etag,
                reason=reason,
                dry_run=dry_run,
            )
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("restart_with_manifest crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(_restart_result_to_envelope(result))

    @platform_process(
        name="rollback_release",
        context_handling=ContextHandling.NONE,
        parameters={
            "reason": _REASON_PARAM,
            "expected_etag": _EXPECTED_ETAG_PARAM,
            "expected_current_release": _EXPECTED_CURRENT_RELEASE_PARAM,
        },
        output_type="object",
        output_description="rollback_release envelope (durable code rollback).",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        is_long_running=True,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type=RESULT_TYPE_ROLLBACK_RELEASE,
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
    )
    def rollback_release_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        del state
        expected_etag = str(params.get("expected_etag") or "")
        expected_current_release = str(params.get("expected_current_release") or "")
        reason = str(params.get("reason") or "operator-rollback-release")
        try:
            result = self.rollback_release(
                reason=reason,
                expected_etag=expected_etag,
                expected_current_release=expected_current_release,
            )
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("rollback_release crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(_restart_result_to_envelope(result))

    @platform_process(
        name="stop_self",
        context_handling=ContextHandling.NONE,
        parameters={
            "reason": _STOP_SELF_REASON_PARAM,
            "dry_run": _STOP_SELF_DRY_RUN_PARAM,
        },
        output_type="object",
        output_description="stop_self envelope (drain sentinel + detached watchdog).",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        is_long_running=True,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type=RESULT_TYPE_STOP_SELF,
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
    )
    def stop_self_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        del state
        reason = str(params.get("reason") or "")
        dry_run = coerce_dry_run(params.get("dry_run"))
        if not reason:
            return self._error_envelope(
                "missing_args",
                "stop_self requires a non-empty reason string.",
            )
        try:
            result = self.stop_self(reason=reason, dry_run=dry_run)
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("stop_self crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(
            {
                "status": result.status.value,
                "reason": result.reason,
                "duration_seconds": result.duration_seconds,
                "stopped_at": result.stopped_at,
                "backend_action_id": result.backend_action_id,
                "dry_run": result.dry_run,
                "message": result.message,
            },
        )

    @platform_process(
        name="complete_swap",
        context_handling=ContextHandling.NONE,
        parameters={
            "prior_pid": _PRIOR_PID_PARAM,
            "prior_instance_id": _PRIOR_INSTANCE_ID_PARAM,
            "prior_color": _PRIOR_COLOR_PARAM,
        },
        output_type="object",
        output_description="complete_swap outcome.",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        is_long_running=True,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type=RESULT_TYPE_COMPLETE_SWAP,
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
    )
    def complete_swap_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        del state
        prior_pid = int(params.get("prior_pid") or 0)
        prior_instance_id = str(params.get("prior_instance_id") or "")
        prior_color = str(params.get("prior_color") or "")
        if prior_pid <= 0 or not prior_instance_id:
            return self._error_envelope(
                "missing_args",
                "complete_swap requires prior_pid + prior_instance_id.",
            )
        try:
            data = self.complete_swap(prior_pid, prior_instance_id, prior_color)
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("complete_swap crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(data)

    @platform_process(
        name="swap_status",
        context_handling=ContextHandling.NONE,
        parameters={},
        output_type="object",
        output_description="swap_status outcome.",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type=RESULT_TYPE_STATUS,
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=True),
    )
    def swap_status_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        return self._jobs.submit(self, "swap_status", {}, state, self._run_swap_status)

    def _run_swap_status(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        try:
            data = self.swap_status()
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("swap_status crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(data)

    @platform_process(
        name="attest_runtime_code",
        context_handling=ContextHandling.NONE,
        parameters={
            "reconciliation_id": _RECONCILIATION_ID_PARAM,
            "verification_modules": _VERIFICATION_MODULES_PARAM,
        },
        output_type="object",
        output_description="Router-served runtime code attestation.",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type="local_runtime_code_attestation",
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=True),
    )
    def attest_runtime_code_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        del state
        raw_modules = params.get("verification_modules")
        if not isinstance(raw_modules, list) or not all(isinstance(item, str) for item in raw_modules):
            return self._error_envelope("invalid_args", "verification_modules must be a list of strings")
        try:
            data = self.attest_runtime_code(
                reconciliation_id=str(params.get("reconciliation_id") or ""),
                verification_modules=tuple(raw_modules),
            )
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("attest_runtime_code crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(data)

    @platform_process(
        name="cutover_release",
        context_handling=ContextHandling.NONE,
        parameters={
            "reconciliation_id": _CUTOVER_ID_PARAM,
            **_CUTOVER_EXPECT_PARAMS,
            "dry_run": _CUTOVER_DRY_RUN_PARAM,
        },
        output_type="object",
        output_description="Reconciliation-authorized cutover outcome.",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type="local_reconciliation_cutover",
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
    )
    def cutover_release_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        del state
        missing = [name for name in _CUTOVER_EXPECT_PARAMS if not params.get(name)]
        if not params.get("reconciliation_id"):
            missing.append("reconciliation_id")
        if missing:
            return self._error_envelope(
                "missing_args",
                f"cutover_release requires: {', '.join(sorted(missing))}",
            )
        try:
            data = self.cutover_release(
                reconciliation_id=str(params["reconciliation_id"]),
                expected_source_surface_sha256=str(params["expected_source_surface_sha256"]),
                expected_release_surface_sha256=str(params["expected_release_surface_sha256"]),
                expected_manifest_etag=str(params["expected_manifest_etag"]),
                expected_current_release_id=str(params["expected_current_release_id"]),
                expected_active_instance_id=str(params["expected_active_instance_id"]),
                expected_active_start_token=str(params["expected_active_start_token"]),
                dry_run=coerce_dry_run(params.get("dry_run")),
            )
        except ValueError as err:
            # A malformed identity is the caller's error, not a crashed cutover.
            return self._error_envelope("invalid_args", str(err))
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("cutover_release crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(data)

    @platform_process(
        name="swap_rollback",
        context_handling=ContextHandling.NONE,
        parameters={"reason": _ROLLBACK_REASON_PARAM},
        output_type="object",
        output_description="swap_rollback outcome.",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type=RESULT_TYPE_ROLLBACK,
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
    )
    def swap_rollback_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        return self._jobs.submit(self, "swap_rollback", {"reason": str(params.get("reason") or "operator-rollback")}, state, self._run_swap_rollback)

    def _run_swap_rollback(self, params: dict[str, Any]) -> dict[str, Any]:
        reason = str(params.get("reason") or "operator-rollback")
        try:
            data = self.swap_rollback(reason)
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("swap_rollback crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(data)

    # ------------------------------------------------------------------
    # Autostart verbs (LaunchAgent install / uninstall / status)
    # ------------------------------------------------------------------

    def install_autostart(self, *, dry_run: bool = False) -> AutostartResult:
        """Seed ``current`` if absent, then render + load the LaunchAgent.

        Idempotent: unloads any pre-existing definition, rewrites the
        plist, re-loads. Operator runs this once per machine post-birth
        (or via the macos_midwife runbook); the LaunchAgent then fires
        at every subsequent user login.

        §4.5 role 1 (Architect verdict 2026-06-28): the plist bakes the
        literal ``current/venv/bin/python3`` symlink path with no dev-venv
        fallback, so ``current`` MUST exist before the LaunchAgent can fire
        or a cold-start would exec a dangling path. The install verb
        therefore SEEDS release-0 from the working tree when no ``current``
        exists yet — orchestrated HERE (not in the plist renderer, which
        only depends on ``current``). Skipped on ``dry_run`` (a preview must
        not materialize a release).
        """
        if not dry_run:
            self.releases.ensure_current_release()
        return self.releases.get_autostart_manager().install(dry_run=dry_run)

    def uninstall_autostart(self, *, dry_run: bool = False) -> AutostartResult:
        """Unload + remove the per-solet LaunchAgent.

        Idempotent: an already-absent LaunchAgent returns success with
        ``prior_state='absent'``. After this verb, the solet no
        longer auto-starts at operator login; only manual
        ``SOLET_NAME=<name> ./launch.py`` or blue-green
        ``restart_with_manifest`` brings it up.
        """
        return self.releases.get_autostart_manager().uninstall(dry_run=dry_run)

    def status_autostart(self) -> AutostartResult:
        """Report whether the LaunchAgent is installed + loaded.

        Read-only. The expected steady state under ``KeepAlive=false``
        is ``status=INSTALLED_LOADED`` with no live PID — the
        LaunchAgent ran once at login, booted the solet, and
        exited cleanly. Operators should NOT panic at the absent PID.
        """
        return self.releases.get_autostart_manager().status()

    @platform_process(
        name="install_autostart",
        context_handling=ContextHandling.NONE,
        parameters={"dry_run": _AUTOSTART_DRY_RUN_PARAM},
        output_type="object",
        output_description="install_autostart outcome.",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type=RESULT_TYPE_AUTOSTART_INSTALL,
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
    )
    def install_autostart_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        del state
        dry_run = coerce_dry_run(params.get("dry_run"))
        try:
            result = self.install_autostart(dry_run=dry_run)
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("install_autostart crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(_autostart_envelope(result))

    @platform_process(
        name="uninstall_autostart",
        context_handling=ContextHandling.NONE,
        parameters={"dry_run": _AUTOSTART_DRY_RUN_PARAM},
        output_type="object",
        output_description="uninstall_autostart outcome.",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type=RESULT_TYPE_AUTOSTART_UNINSTALL,
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=False),
    )
    def uninstall_autostart_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        del state
        dry_run = coerce_dry_run(params.get("dry_run"))
        try:
            result = self.uninstall_autostart(dry_run=dry_run)
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("uninstall_autostart crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(_autostart_envelope(result))

    @platform_process(
        name="status_autostart",
        context_handling=ContextHandling.NONE,
        parameters={},
        output_type="object",
        output_description="status_autostart outcome.",
        return_value_schema=JOB_RETURN_SCHEMA,
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        result_processor_customizations=MergeResultProcessorCustomizations(
            result_type=RESULT_TYPE_AUTOSTART_STATUS,
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(retryable=True),
    )
    def status_autostart_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        del params, state
        try:
            result = self.status_autostart()
        except Exception as err:  # noqa: BLE001 — return structured failure
            self.logger.exception("status_autostart crashed")
            return self._error_envelope(STATUS_FAILED, str(err))
        return self._success_envelope(_autostart_envelope(result))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _success_envelope(self, data: dict[str, Any]) -> dict[str, Any]:
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": data,
            "actions": [],
            "error": None,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    def _error_envelope(self, code: str, message: str) -> dict[str, Any]:
        return {
            "action_status": ActionStatus.ERROR.value,
            "data": {},
            "actions": [],
            "error": {"code": code, "message": message, "details": {}},
            "timestamp": datetime.now(UTC).isoformat(),
        }
