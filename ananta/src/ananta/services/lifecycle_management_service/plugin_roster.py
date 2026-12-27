"""List the runtime and available plugin rosters."""

import logging
from collections.abc import Callable
from typing import Any

from ananta.core.domain.enums import ActionStatus
from ananta.core.plugins.capabilities import is_lifecycle_managed
from ananta.core.plugins.plugin_base import PluginBase
from ananta.services.lifecycle_management_service.interfaces.public import (
    LIST_PLUGINS_FILTER_VALUES,
)
from ananta.services.lifecycle_management_service.lifecycle_results import error_result
from ananta.services.lifecycle_management_service.plugin_inventory import (
    as_response_rows,
    enumerate_available_plugins,
)
from ananta.services.lifecycle_management_service.plugin_runtime import PluginRuntime

_FILTER_ENABLED = "enabled"
_FILTER_LOADED = "loaded"
_FILTER_LIFECYCLE_MANAGED = "lifecycle_managed"

_LIST_FILTER_PREDICATES: dict[str, Callable[[dict[str, Any]], bool]] = {
    _FILTER_ENABLED: lambda row: bool(row["enabled"]),
    _FILTER_LOADED: lambda row: row["status"] != "uninitialized",
    _FILTER_LIFECYCLE_MANAGED: lambda row: bool(row["lifecycle_managed"]),
}


logger = logging.getLogger(__name__)


class PluginRoster:
    """List the runtime and available plugin rosters."""

    def __init__(self, orchestrator: Any, runtime: PluginRuntime) -> None:
        self._orchestrator = orchestrator
        self._runtime = runtime

    # ------------------------------------------------------------------
    # Plugin lifecycle introspection / reregistration (D1, D2)
    # ------------------------------------------------------------------

    def list_plugins(self, filter: str | None = None) -> dict[str, Any]:  # noqa: A002 - public contract
        """Return the live plugin roster with status / config metadata."""
        try:
            if filter is not None and filter not in LIST_PLUGINS_FILTER_VALUES:
                return error_result(f"filter must be one of {list(LIST_PLUGINS_FILTER_VALUES)} or omitted; got {filter!r}")

            plugin_manager = self._runtime.require_plugin_manager()
            if isinstance(plugin_manager, dict):
                return plugin_manager  # Error result

            rows: list[dict[str, Any]] = [self._build_plugin_row(name, plugin) for name, plugin in plugin_manager.plugins.items()]
            filtered_rows = self._apply_list_filter(rows, filter)

            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {"plugins": filtered_rows},
                "actions": [],
            }

        except Exception as e:
            logger.error(f"Error listing plugins: {e}", exc_info=True)
            return error_result(f"Failed to list plugins: {e}")

    def list_available_plugins(self) -> dict[str, Any]:
        """Enumerate plugins that could be loaded into the next manifest.

        Walks ``importlib.metadata.entry_points(group="ananta.plugins")``
        for installed plugins and the repo's ``plugins/`` directory for
        source-tree candidates not yet installed. See
        :mod:`ananta.services.lifecycle_management_service.plugin_inventory`
        for the enumeration semantics.
        """
        try:
            rows = as_response_rows(enumerate_available_plugins())
            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {"plugins": rows},
                "actions": [],
            }
        except Exception as e:
            logger.error(f"Error listing available plugins: {e}", exc_info=True)
            return error_result(f"Failed to list available plugins: {e}")

    # ------------------------------------------------------------------
    # Internal helpers for D1 / D2
    # ------------------------------------------------------------------

    @staticmethod
    def _is_lifecycle_managed(plugin: PluginBase) -> bool:
        """Boolean wrapper around the lifecycle TypeGuard.

        Strips the ``TypeGuard[LifecycleManaged]`` return so calling this does
        not widen the caller's ``plugin`` reference to the union of PluginBase
        and LifecycleManaged.
        """
        return is_lifecycle_managed(plugin)

    def _build_plugin_row(self, name: str, plugin: PluginBase) -> dict[str, Any]:
        """Materialise a single roster row for ``list_plugins``."""
        config = self._get_plugin_config(name)
        enabled = bool(config.get("enabled", True))
        priority = self._resolve_priority(name, config)
        lifecycle_managed = self._is_lifecycle_managed(plugin)
        is_running = lifecycle_managed and bool(plugin.is_ready())
        readiness = plugin.readiness_state.value
        last_error = plugin.readiness_error
        warning = plugin.readiness_warning
        process_count = len(plugin.get_available_actions())
        version = self._resolve_version(plugin, config)

        row: dict[str, Any] = {
            "name": name,
            "version": version,
            "status": readiness,
            "enabled": enabled,
            "priority": priority,
            "process_count": process_count,
            "lifecycle_managed": lifecycle_managed,
            "is_running": is_running,
        }
        if last_error:
            row["last_error"] = last_error
        if warning:
            row["warning"] = warning
        return row

    def _resolve_version(self, plugin: PluginBase, config: dict[str, Any]) -> str:
        """Pick the most specific version known for a plugin."""
        config_version = config.get("version")
        if isinstance(config_version, str) and config_version:
            return config_version
        instance_version = getattr(plugin, "version", None)
        if isinstance(instance_version, str) and instance_version:
            return instance_version
        defaults = plugin.get_default_config()
        default_version = defaults.get("version")
        if isinstance(default_version, str) and default_version:
            return default_version
        return "unknown"

    def _resolve_priority(self, plugin_name: str, config: dict[str, Any]) -> int:
        """Resolve a plugin's load priority from config, falling back to defaults."""
        config_priority = config.get("priority")
        if isinstance(config_priority, int):
            return config_priority
        plugin_manager = self._orchestrator.plugin_manager
        config_manager = getattr(self._orchestrator, "config", None)
        return int(plugin_manager._discovery._get_plugin_priority(plugin_name, config_manager))

    def _get_plugin_config(self, plugin_name: str) -> dict[str, Any]:
        """Read a plugin's resolved config dict, returning an empty dict on absence."""
        config_manager = getattr(self._orchestrator, "config", None)
        if config_manager is None or not hasattr(config_manager, "get_plugin_config"):
            return {}
        return dict(config_manager.get_plugin_config(plugin_name))

    def _apply_list_filter(self, rows: list[dict[str, Any]], filter_value: str | None) -> list[dict[str, Any]]:
        """Filter the materialised roster after every row exists."""
        if filter_value is None:
            return rows
        predicate = _LIST_FILTER_PREDICATES.get(filter_value)
        if predicate is None:
            return rows
        return [row for row in rows if predicate(row)]
