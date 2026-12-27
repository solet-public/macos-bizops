"""Who this running copy is, and how it reaches its router."""

from __future__ import annotations

import os
from dataclasses import dataclass

from macos_self_deployment_plugin import runtime_paths
from macos_self_deployment_plugin.constants import ENV_SOLET_NAME, PLUGIN_NAME
from macos_self_deployment_plugin.router_client import RouterClient


@dataclass(slots=True)
class SelfRuntime:
    """This copy's solet name, color, router instance id and router client."""

    solet_name: str = ""
    color: str = ""
    instance_id: str = ""
    router_client: RouterClient | None = None

    def lazy_router_client(self) -> RouterClient | None:
        """Return the router client, building one on demand if readiness hasn't run yet.

        ``RouterClient`` construction is stateless — no socket connection, no
        I/O (see its own docstring: "no connection cached"). The
        ``prepare_for_readiness`` step that assigns ``self.router_client``
        is a bookkeeping ordering artifact, not a real dependency: the solet
        name it derives the socket path from is available from the launch
        environment (``ENV_SOLET_NAME``) well before readiness completes.
        A half-booted color — readiness blocked before that assignment —
        can therefore still get a usable client here, so a restart/status/
        rollback call reaches the router RPC and gets the router's own
        clean, typed answer (``ROUTER_UNREACHABLE`` / ``NOT_ACTIVE_INSTANCE``
        in ``SwapOrchestrator._prepare_swap``) instead of an opaque
        "prepare_for_readiness not called?" crash that leaves an operator
        with no recovery but SIGKILL (LIF-02).
        """
        if self.router_client is not None:
            return self.router_client
        solet_name = self.solet_name or os.environ.get(ENV_SOLET_NAME, "")
        if not solet_name:
            return None
        return RouterClient(runtime_paths.router_socket_path(solet_name))

    def require_client(self) -> RouterClient:
        client = self.lazy_router_client()
        if client is None:
            msg = f"{PLUGIN_NAME}: router client not initialized and {ENV_SOLET_NAME} is unset; cannot resolve a router socket path"
            raise RuntimeError(msg)
        return client
