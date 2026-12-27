"""The deployment plugin's links into the platform."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from ananta.config.core_schemas import CoreSchemaDefinitions
from ananta.core.plugins.capabilities import collect_schemas
from ananta.core.plugins.plugin_base import PluginBase

from macos_self_deployment_plugin.constants import AGENT_MESSAGING_PLUGIN_NAME, BRIDGE_PORT_ATTRIBUTE, PLUGIN_NAME, STREAMABLE_PORT_ATTRIBUTE
from macos_self_deployment_plugin.schema_snapshot_collector import build_snapshot
from macos_self_deployment_plugin.swap_orchestrator import SetActiveTarget

if TYPE_CHECKING:
    from ananta.core.actions.action_factory import ActionFactory
    from ananta.core.config.config_provider import ConfigProvider


def set_claims_own_rows_only(
    orchestrator: Any,
    restricted: bool,
    logger: logging.Logger,
) -> None:
    """Restrict or release this instance's poller to its own pinned rows.

    Set at readiness: until the router names this instance active, its poller
    claims only rows pinned to it (its starting actions), never the live
    instance's work (iss_faf5802c). Released when the router names it active.
    Logs only on a change, since the release runs on every healthy heartbeat.
    """
    if orchestrator is None or getattr(orchestrator, "claims_own_rows_only", None) is restricted:
        return
    orchestrator.claims_own_rows_only = restricted
    logger.info(
        "%s: CLAIM_RESTRICTION %s: %s",
        PLUGIN_NAME,
        "on" if restricted else "off",
        "this instance claims only rows pinned to it until the router names it active" if restricted else "the router named this instance active; it claims unpinned rows too",
    )


class PlatformLinks:
    """What the platform injects into the plugin object, read from it at each call."""

    def __init__(self, plugin: PluginBase, logger: logging.Logger) -> None:
        self._plugin = plugin
        self._logger = logger

    def start_post_registration_work(self) -> None:
        """Release inference-dependent startup work after router activation."""
        from ananta.core.orchestration.startup_sequence import start_post_registration_work

        orch = getattr(self._plugin, "orchestrator_ref", None)
        set_claims_own_rows_only(orch, False, self._logger)
        if orch is not None:
            start_post_registration_work(orch)

    def set_color_active(self, active: bool) -> None:
        """C2: flip the platform poller's color-active gate for this process.

        Assigns the EXISTING public ``EventOrchestrator.is_active_color``
        attribute (the Slice-D consumer's setter half — Architect-sanctioned,
        not a new core method). The orchestrator flips it ``False`` at quiesce
        so the draining color's action-queue poller stops claiming actions —
        crucially, before the ``complete_swap`` row exists, so the prior
        process can never claim its own finisher. ``swap_rollback`` restores
        it ``True`` on reactivation; a fresh next-color process inits ``True``.
        Duck-typed through ``orchestrator_ref`` (the injected EventOrchestrator)
        — the same seam ``collect_set_active_targets`` uses; a no-op when the
        ref is absent (smoke wiring without a platform orchestrator).
        """
        orch = getattr(self._plugin, "orchestrator_ref", None)
        if orch is not None:
            orch.is_active_color = active

    def create_swap_session(self) -> str:
        """Mint a real ``core.sessions`` row via the orchestrator's SessionManager.

        Goes through state_service per ``[[state-service-is-the-only-postgres-path]]``
        — synthetic id-shaped strings would violate the row-without-row
        invariant (``core__action_events.core__sessions_id`` referring to
        a session that doesn't exist in ``core.sessions``).
        """
        orch = getattr(self._plugin, "orchestrator_ref", None)
        if orch is None:
            raise RuntimeError(
                f"{PLUGIN_NAME}: orchestrator_ref not injected; cannot mint session for complete_swap durable handoff.",
            )
        return orch.create_session(
            namespace=PLUGIN_NAME,
            context_type="self_deployment_swap",
            metadata={
                "purpose": "complete_swap_durable_handoff",
            },
        )

    def collect_set_active_targets(self) -> Iterable[SetActiveTarget]:
        """Iterate orchestrator's plugins; yield those with set_active.

        Skips self so the swap-initiator doesn't quiesce its own
        finisher-enqueue path. duck-type per advisor guidance + Slice D
        convention.
        """
        orch = getattr(self._plugin, "orchestrator_ref", None)
        if orch is None:
            return
        plugin_manager = getattr(orch, "plugin_manager", None)
        if plugin_manager is None:
            return
        plugins = getattr(plugin_manager, "plugins", None)
        if plugins is None:
            return
        for plugin in plugins.values():
            if plugin is self._plugin:
                continue
            if hasattr(plugin, "set_active"):
                yield plugin

    def serving_schema_snapshot(self) -> dict[str, object] | None:
        """The tables this running process declares, or ``None`` with no platform.

        Asked of the loaded plugins, not of the disk: the files may have changed
        since this process started.
        """
        orch = getattr(self._plugin, "orchestrator_ref", None)
        plugins = getattr(getattr(orch, "plugin_manager", None), "plugins", None)
        if plugins is None:
            return None
        return build_snapshot([*CoreSchemaDefinitions.get_all_core_schemas(), *collect_schemas(plugins)])

    def lookup_bridge_port(self) -> int | None:
        """Read ``agent_messaging_plugin.bridge_port`` via the plugin manager.

        Mirrors :meth:`collect_set_active_targets`'s duck-typed
        cross-plugin lookup so the contract surface stays consistent.
        Returns the port held in-process by ``agent_messaging_plugin``
        once its ``start_interface`` has allocated and bound, or
        ``None`` during the readiness ordering window.
        """
        orch = getattr(self._plugin, "orchestrator_ref", None)
        if orch is None:
            return None
        plugin_manager = getattr(orch, "plugin_manager", None)
        if plugin_manager is None:
            return None
        plugins = getattr(plugin_manager, "plugins", None)
        if plugins is None:
            return None
        plugin = plugins.get(AGENT_MESSAGING_PLUGIN_NAME)
        if plugin is None or not hasattr(plugin, BRIDGE_PORT_ATTRIBUTE):
            return None
        port = getattr(plugin, BRIDGE_PORT_ATTRIBUTE)
        return port if isinstance(port, int) else None

    def lookup_streamable_port(self) -> int | None:
        """Read ``agent_messaging_plugin.streamable_bound_port`` (BLG-04).

        Same cross-plugin duck-typed lookup as :meth:`lookup_bridge_port`.
        ``None`` whenever the peer plugin doesn't run, hasn't bound a
        streamable listener yet, or runs with streamable disabled — all
        indistinguishable here and all fine, since this lookup is best-effort
        (see :func:`heartbeat_lifecycle.run`'s own docstring on why it never
        gates the strict-I2 SIGTERM budget the bridge port lookup does).
        """
        orch = getattr(self._plugin, "orchestrator_ref", None)
        if orch is None:
            return None
        plugin_manager = getattr(orch, "plugin_manager", None)
        if plugin_manager is None:
            return None
        plugins = getattr(plugin_manager, "plugins", None)
        if plugins is None:
            return None
        plugin = plugins.get(AGENT_MESSAGING_PLUGIN_NAME)
        if plugin is None or not hasattr(plugin, STREAMABLE_PORT_ATTRIBUTE):
            return None
        port = getattr(plugin, STREAMABLE_PORT_ATTRIBUTE)
        return port if isinstance(port, int) else None

    def action_factory(self) -> ActionFactory | None:
        """The factory the platform injected last, or None before it did."""
        return self._plugin.action_factory

    def config_provider(self) -> ConfigProvider | None:
        """The config provider the platform injected, or None."""
        return self._plugin.config_provider
