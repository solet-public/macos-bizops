"""This copy's report to the router: register, then heartbeat."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from macos_self_deployment_plugin import heartbeat_lifecycle, runtime_paths
from macos_self_deployment_plugin.constants import PLUGIN_NAME
from macos_self_deployment_plugin.pending_finisher import pending_finisher_path
from macos_self_deployment_plugin.platform_links import PlatformLinks
from macos_self_deployment_plugin.release_access import ReleaseAccess
from macos_self_deployment_plugin.self_runtime import SelfRuntime


class SelfRegistration:
    """The heartbeat thread that reports this copy to the router."""

    def __init__(self, logger: logging.Logger, runtime: SelfRuntime, links: PlatformLinks, releases: ReleaseAccess) -> None:
        self._logger = logger
        self._runtime = runtime
        self._links = links
        self._releases = releases
        self.heartbeat_thread: threading.Thread | None = None
        self.heartbeat_stop: threading.Event = threading.Event()
        # None means the real callback and the lifecycle's own budget; smokes set them.
        self.sigterm_callback: heartbeat_lifecycle.SigtermCallback | None = None
        self.budget_seconds: float | None = None

    def spawn_heartbeat_thread(self) -> None:
        """Spawn the daemon thread that runs the heartbeat lifecycle.

        The lifecycle itself (bind-wait → bounded-window register →
        steady-state heartbeat) lives in :mod:`heartbeat_lifecycle`
        outside the class body so the god-class gate stays under
        threshold. The plugin owns only the threading primitives plus
        the cross-plugin port lookup (which needs ``orchestrator_ref``).
        """
        if self.heartbeat_thread is not None or self._runtime.router_client is None:
            return
        sigterm_callback = self.sigterm_callback if self.sigterm_callback is not None else heartbeat_lifecycle.real_sigterm_callback(self._logger)
        target = self._build_heartbeat_runner(sigterm_callback)
        thread = threading.Thread(
            target=target,
            name=f"{PLUGIN_NAME}-heartbeat",
            daemon=True,
        )
        thread.start()
        self.heartbeat_thread = thread

    def _build_heartbeat_runner(
        self,
        sigterm_callback: heartbeat_lifecycle.SigtermCallback,
    ) -> Callable[[], None]:
        """Return a thread target bound to the current plugin state."""
        client = self._runtime.router_client
        if client is None:
            return lambda: None
        self_color = self._runtime.color
        self_instance_id = self._runtime.instance_id
        stop_event = self.heartbeat_stop
        logger = self._logger
        port_lookup = self._links.lookup_bridge_port
        streamable_port_lookup = self._links.lookup_streamable_port
        budget_override = self.budget_seconds
        # B2: the active color's heartbeat loop runs the pending-finisher
        # backstop against this path each tick (live runtime dir; the same
        # file the swap executor writes + complete_swap clears). The
        # current-release lookup gates the backstop on durability (B2·1): it
        # only acts once ``current`` names the candidate the record describes.
        pending_finisher_file = pending_finisher_path(
            runtime_paths.runtime_dir(),
            self._runtime.solet_name,
        )
        current_release_lookup = self._releases.lookup_current_release

        def _run() -> None:
            kwargs: dict[str, Any] = {
                "client": client,
                "self_color": self_color,
                "self_instance_id": self_instance_id,
                "port_lookup": port_lookup,
                "stop_event": stop_event,
                "sigterm_callback": sigterm_callback,
                "pending_finisher_file": pending_finisher_file,
                "current_release_lookup": current_release_lookup,
                "logger": logger,
                "set_color_active": self._links.set_color_active,
                "post_registration_callback": self._links.start_post_registration_work,
                "streamable_port_lookup": streamable_port_lookup,
            }
            if budget_override is not None:
                kwargs["budget_seconds"] = budget_override
            heartbeat_lifecycle.run(**kwargs)

        return _run
