"""The deployment plugin's access to the store of releases."""

from __future__ import annotations

import logging
import os

from macos_self_deployment_plugin import runtime_paths
from macos_self_deployment_plugin.autostart_manager import AutostartManager
from macos_self_deployment_plugin.constants import ENV_SOLET_NAME
from macos_self_deployment_plugin.release_manager import ReleaseManager, ReleaseManagerError
from macos_self_deployment_plugin.self_runtime import SelfRuntime


class ReleaseAccess:
    """The release store and the LaunchAgent manager, built on first use."""

    def __init__(self, logger: logging.Logger, runtime: SelfRuntime) -> None:
        self._logger = logger
        self._runtime = runtime
        self.release_manager: ReleaseManager | None = None
        self.autostart_manager: AutostartManager | None = None

    def get_release_manager(self) -> ReleaseManager:
        """Return the ReleaseManager, lazy-creating with production defaults.

        Smokes pre-set :attr:`release_manager` against a throwaway
        ``~/.ananta`` scratch root; production hits the canonical
        ``~/.ananta/releases/<name>/`` path and snapshots the live working
        tree (``source_root`` = repo root).
        """
        if self.release_manager is not None:
            return self.release_manager
        self.release_manager = ReleaseManager(
            solet_name=self._runtime.solet_name or os.environ.get(ENV_SOLET_NAME, ""),
            source_root=runtime_paths.resolve_project_root(),
            logger=self._logger,
        )
        return self.release_manager

    def lookup_current_release(self) -> str | None:
        """Release id ``current`` names — the B2·1 durability gate for the backstop.

        Pure read of the release ledger's ``current`` symlink (no ledger
        mutation). The pending-finisher backstop only acts once this equals the
        record's ``candidate_release_id``, i.e. once the swap is observably
        durable.
        """
        return self.get_release_manager().current_release

    def reconcile_releases(self) -> None:
        """§4.6 startup reconcile of the durable ``current``/``previous`` symlinks.

        Forward-completes an interrupted cutover/rollback to the ledger's
        recorded end state. No-ops cleanly when the releases root does not
        yet exist (pre-materialized-release state). Errors are logged, not
        raised — a reconcile failure must not block the solet from
        booting on its existing ``current`` (the swap path re-attempts on
        the next deploy).
        """
        manager = self.get_release_manager()
        try:
            result = manager.reconcile()
        except ReleaseManagerError as exc:
            self._logger.error("release reconcile failed at startup: %s", exc)
            return
        if result.action != "noop":
            self._logger.info(
                "release reconcile at startup: action=%s current=%s previous=%s",
                result.action,
                result.current,
                result.previous,
            )
        # §4.7 lifecycle GC at boot — reap any release left orphaned by a crash
        # between a build and a never-landed cutover (the per-build GC in the
        # swap path covers the running-session case; this covers crash-then-idle
        # restarts). Best-effort: a cleanup failure must not block boot.
        try:
            gc_result = manager.gc()
        except (ReleaseManagerError, OSError) as exc:
            self._logger.warning("release gc at startup failed (non-fatal): %s", exc)
            return
        if gc_result.deleted:
            self._logger.info(
                "release gc at startup reaped %d: %s",
                len(gc_result.deleted),
                gc_result.deleted,
            )

    def ensure_current_release(self) -> None:
        """Seed release-0 when no ``current`` exists (§4.5 role-1 guarantee).

        Pure filesystem (``cp -c`` clone + ``.pth`` rewrite + symlink/ledger
        via the passive :class:`ReleaseManager`) — no running the solet needed, so
        it is safe at install time. A no-op once a release has been
        materialized (a real deploy, or a prior seed).
        """
        manager = self.get_release_manager()
        if manager.current_release is not None:
            return
        candidate = manager.build_candidate()
        manager.cutover(candidate)
        self._logger.info(
            "seeded release-0 for autostart (no prior current): %s",
            candidate.release_id,
        )

    def get_autostart_manager(self) -> AutostartManager:
        """Return the AutostartManager, lazy-creating with production defaults.

        Smokes pre-set :attr:`autostart_manager` with a
        sandboxed ``plist_dir``; production verbs hit this on the
        canonical ``~/Library/LaunchAgents/`` path.
        """
        if self.autostart_manager is not None:
            return self.autostart_manager
        project_root = runtime_paths.resolve_project_root()
        self.autostart_manager = AutostartManager(
            solet_name=self._runtime.solet_name or os.environ.get(ENV_SOLET_NAME, ""),
            project_root=project_root,
            logger=self._logger,
        )
        return self.autostart_manager
