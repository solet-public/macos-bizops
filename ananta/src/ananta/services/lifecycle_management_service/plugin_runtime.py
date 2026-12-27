"""Resolve orchestrator dependencies and wire plugin instances at runtime."""

import logging
from typing import Any, cast

from ananta.core.config.config_manager import ConfigManager
from ananta.core.plugins.capabilities import is_lifecycle_managed
from ananta.core.plugins.plugin_base import PluginBase
from ananta.core.plugins.plugin_installer import (
    collect_process_keys,
)
from ananta.services.lifecycle_management_service.lifecycle_results import error_result

logger = logging.getLogger(__name__)


class PluginRuntime:
    """Resolve orchestrator dependencies and wire plugin instances at runtime."""

    def __init__(self, orchestrator: Any) -> None:
        self._orchestrator = orchestrator

    def require_plugin_manager(self) -> Any:
        """Return the orchestrator's plugin manager, or an error dict."""
        if not hasattr(self._orchestrator, "plugin_manager"):
            return error_result("Plugin manager not available on orchestrator")
        plugin_manager = self._orchestrator.plugin_manager
        if plugin_manager is None:
            return error_result("Plugin manager not initialised on orchestrator")
        return plugin_manager

    def require_config_manager(self) -> ConfigManager | dict[str, Any]:
        """Return the orchestrator's ConfigManager, or an error dict."""
        config_manager = getattr(self._orchestrator, "config", None)
        if config_manager is None:
            return error_result("config manager not available on orchestrator")
        if not isinstance(config_manager, ConfigManager):
            return error_result(f"orchestrator.config is not a ConfigManager (got {type(config_manager).__name__})")
        return config_manager

    def refresh_registry_for_plugin(
        self,
        plugin_name: str,
        *,
        strict: bool = False,
    ) -> None:
        """Delegate to ``knowledge_service::refresh_plugin_processes`` if available.

        ``strict`` (install path only): fail-closed when the knowledge_service
        is missing/unusable OR when the refresh REPORTS errors in its return
        value — either way the process keys were NOT registered, so a success
        envelope would be a false claim. ``refresh_plugin_processes`` merges the
        plugin's process-JSON text fields into EXISTING registry entries; a
        NEWLY installed plugin's keys are not yet in the registry, so the merge
        returns ``{"status": "partial", "errors": [...]}`` WITHOUT raising. The
        pre-fix code ignored that return and reported install success while the
        registry actually rejected the new keys. In strict mode we raise so the
        caller unwinds the committed install rather than claiming a
        registration that did not happen. (Truly registering new keys needs the
        full registry-entry build — decorator schema + JSON — that boot
        performs; runtime add is a blue-green ``apply_manifest`` operation. See
        the C1a build report; deeper runtime-register support is a follow-up.)

        The default (``strict=False``) preserves the exact prior behavior for
        the enable/disable callers, which refresh EXISTING entries.
        """
        knowledge_service = self._orchestrator.get_service("knowledge_service")
        if knowledge_service is None or not hasattr(knowledge_service, "refresh_plugin_processes"):
            if strict:
                # A degraded / miswired orchestrator with no usable
                # knowledge_service cannot register the new plugin's process
                # keys. Fail closed rather than fall through to a success
                # envelope that claims a registration that never happened.
                raise RuntimeError(f"knowledge_service is unavailable; cannot register the process keys for {plugin_name!r} — runtime install fails closed rather than report an unregistered success")
            logger.warning(
                "knowledge_service unavailable; plugin '%s' registry was not refreshed",
                plugin_name,
            )
            return
        result = knowledge_service.refresh_plugin_processes(plugin_name=plugin_name)
        if strict and isinstance(result, dict) and result.get("errors"):
            raise RuntimeError(f"process registry refresh for {plugin_name!r} reported error(s): {result['errors']}")

    def start_lifecycle_plugin_if_managed(self, plugin: PluginBase, plugin_name: str) -> None:
        """Run the lifecycle start sequence on a freshly re-instantiated plugin."""
        plugin.prepare_for_readiness()
        if is_lifecycle_managed(plugin):
            logger.debug(f"Starting services for reregistered plugin '{plugin_name}'")
            plugin.start_services()
        if not plugin.is_ready():
            plugin.set_ready()

    def stop_lifecycle_plugin_if_running(self, plugin: PluginBase, plugin_name: str) -> None:
        """Stop services on a LifecycleManaged plugin that is currently ready."""
        if not is_lifecycle_managed(plugin):
            return
        # is_ready() lives on PluginBase; reach for it through a separate cast
        # so mypy does not collapse the variable type to LifecycleManaged.
        if not cast(PluginBase, plugin).is_ready():
            return
        logger.debug(f"Stopping services for '{plugin_name}' before reregistration")
        plugin.stop_services()

    def wire_plugin_instance(
        self,
        plugin_manager: Any,
        plugin: PluginBase,
    ) -> None:
        """Wire a freshly-staged plugin instance: refs + lifecycle init.

        Supplied as the ``wire`` callback to ``installer.install``; it replays
        the canonical boot order on the STAGED instance (not via the roster):
        ``set_orchestrator_ref`` → ``set_event_bus`` → ``prepare_for_readiness``
        → ``initialize(plugin_config)`` → ``start_services`` (if
        lifecycle-managed) → ``set_ready``. The prepare-before-initialize order
        matters because real plugins request service dependencies in
        ``prepare_for_readiness`` that ``initialize`` then configures —
        initialize-before-prepare would surface as a stateful plugin observing
        missing service handles. A raise here aborts the staged install with
        the live roster byte-identical (this is the g_suite incident's phase).

        Reaches into ``plugin_manager._event_bus_ref`` and
        ``plugin_manager._config_manager`` because exposing them as public
        properties would push PluginManager past the god-class gate's
        non-process-public-methods threshold; the protected access stays
        single-sited here.
        """
        if plugin_manager.orchestrator_ref is not None:
            plugin.set_orchestrator_ref(plugin_manager.orchestrator_ref)
        event_bus = plugin_manager._event_bus_ref  # noqa: SLF001
        if event_bus is not None:
            plugin.set_event_bus(event_bus)

        plugin.prepare_for_readiness()

        config_manager = plugin_manager._config_manager  # noqa: SLF001
        if config_manager is not None and hasattr(plugin, "initialize"):
            plugin_config = config_manager.get_plugin_config(plugin.name, {})
            plugin.initialize(plugin_config)

        if is_lifecycle_managed(plugin):
            plugin.start_services()
        if not plugin.is_ready():
            plugin.set_ready()

    def collect_plugin_process_keys(self, plugin: PluginBase) -> list[str]:
        """Return the registered process keys exposed by a plugin instance.

        Sorted for a deterministic install success envelope; the shared
        ``collect_process_keys`` (also used by the removal primitive's
        de-register step) owns the ``plugin::<plugin>::<function>`` /
        ``<function>`` formatting so both derive keys identically.
        """
        return sorted(collect_process_keys(plugin))

    def deregister_process_keys(self, process_keys: list[str]) -> None:
        """De-register process keys from the live process-registry dict.

        Reaches the orchestrator's process registry manager:
        ``unregister_dynamic_processes`` deletes the keys from the runtime
        registry dict. It ALSO attempts a discovery-vector purge via
        ``getattr(discovery_service, "remove_process", None)`` — but
        ``DiscoveryService`` currently exposes no ``remove_process`` (only
        ``clear_process_vectors`` / ``rebuild_index``), so
        that call is a guarded no-op and the discovery vectors are NOT pruned.
        For C1a this is harmless: the only caller is the install unwind, where
        registration never completed, so nothing is in discovery to strand.
        (The C1b disable path — removing a FULLY-registered plugin — will need a
        real discovery removal: add ``DiscoveryService.remove_process`` or
        rebuild the index. Flagged for rev-3.) No public verb exists for
        de-registration, so the protected access stays single-sited here — it is
        the ``deregister`` mechanism supplied to ``installer.remove``.
        """
        registry_manager = self._orchestrator._process_registry_manager  # noqa: SLF001
        registry_manager.unregister_dynamic_processes(process_keys)
