"""Persist and apply plugin and platform settings."""

import logging
from collections.abc import Callable
from typing import Any, cast

from ananta.core.config.config_manager import ConfigManager
from ananta.core.domain.enums import ActionStatus
from ananta.core.plugins.plugin_installer import (
    PluginInstallError,
)
from ananta.services.lifecycle_management_service.interfaces.public import (
    PLATFORM_CONFIG_TAKES_EFFECT_NEXT_RESTART,
)
from ananta.services.lifecycle_management_service.lifecycle_results import error_result
from ananta.services.lifecycle_management_service.plugin_config_io import (
    PLATFORM_CONFIG_ALLOWLIST,
    diff_config_keys,
    is_scope_key_allowlisted,
    merge_platform_scope,
    read_platform_config_file,
    read_plugin_config_file,
    write_platform_config_file,
    write_plugin_config_file,
)
from ananta.services.lifecycle_management_service.plugin_runtime import PluginRuntime

# Platform-config (scope, key) pairs the service can apply without a restart.
# Pairs that are allowlisted but absent here are persisted with
# restart_required=True so the caller knows when to reboot.
_PLATFORM_CONFIG_IMMEDIATE_APPLIERS: dict[tuple[str, str], str] = {
    ("logging", "log_level"): "_apply_log_level",
}


logger = logging.getLogger(__name__)


class PluginSettings:
    """Persist and apply plugin and platform settings."""

    def __init__(self, runtime: PluginRuntime) -> None:
        self._runtime = runtime

    # ------------------------------------------------------------------
    # Plugin enable/disable, priority, config (D3, D4, D5)
    # ------------------------------------------------------------------

    def set_plugin_enabled(self, plugin_name: str, enabled: bool) -> dict[str, Any]:
        """Toggle a plugin's enabled state, persisting and applying live."""
        try:
            if not plugin_name:
                return error_result("plugin_name is required")

            plugin_manager = self._runtime.require_plugin_manager()
            if isinstance(plugin_manager, dict):
                return plugin_manager
            config_manager = self._runtime.require_config_manager()
            if isinstance(config_manager, dict):
                return config_manager

            self._persist_plugin_config_field(
                config_manager,
                plugin_name,
                "enabled",
                enabled,
            )

            if enabled:
                return self._apply_plugin_enable(plugin_manager, plugin_name)
            return self._apply_plugin_disable(plugin_manager, plugin_name)

        except Exception as e:
            logger.error(
                f"Error toggling plugin '{plugin_name}' enabled={enabled}: {e}",
                exc_info=True,
            )
            return error_result(f"Failed to set plugin '{plugin_name}' enabled={enabled}: {e}")

    def set_plugin_priority(self, plugin_name: str, priority: int) -> dict[str, Any]:
        """Persist a plugin's load priority; takes effect on the next start."""
        try:
            if not plugin_name:
                return error_result("plugin_name is required")

            config_manager = self._runtime.require_config_manager()
            if isinstance(config_manager, dict):
                return config_manager

            self._persist_plugin_config_field(
                config_manager,
                plugin_name,
                "priority",
                priority,
            )

            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {
                    "applied": True,
                    "takes_effect": PLATFORM_CONFIG_TAKES_EFFECT_NEXT_RESTART,
                    "plugin_name": plugin_name,
                    "message": (f"Plugin '{plugin_name}' priority set to {priority}; takes effect on the next solet restart"),
                },
                "actions": [],
            }

        except Exception as e:
            logger.error(
                f"Error setting plugin '{plugin_name}' priority={priority}: {e}",
                exc_info=True,
            )
            return error_result(f"Failed to set plugin '{plugin_name}' priority={priority}: {e}")

    def reload_plugin_config(self, plugin_name: str) -> dict[str, Any]:
        """Re-read a plugin's config and push the new view into the plugin."""
        try:
            if not plugin_name:
                return error_result("plugin_name is required")

            plugin_manager = self._runtime.require_plugin_manager()
            if isinstance(plugin_manager, dict):
                return plugin_manager
            config_manager = self._runtime.require_config_manager()
            if isinstance(config_manager, dict):
                return config_manager

            plugin = plugin_manager.plugins.get(plugin_name)
            if plugin is None:
                return error_result(f"Plugin '{plugin_name}' is not loaded; nothing to reload")

            previous_config = dict(config_manager._plugin_configs.get(plugin_name, {}))
            new_config = read_plugin_config_file(config_manager, plugin_name)
            config_manager._plugin_configs[plugin_name] = dict(new_config)
            dirty_keys = diff_config_keys(previous_config, new_config)

            if hasattr(plugin, "initialize"):
                plugin.initialize(cast(dict[str, object], dict(new_config)))

            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {
                    "success": True,
                    "plugin_name": plugin_name,
                    "dirty_keys": dirty_keys,
                    "message": (f"Plugin '{plugin_name}' config reloaded ({len(dirty_keys)} key(s) changed)"),
                },
                "actions": [],
            }

        except Exception as e:
            logger.error(
                f"Error reloading config for plugin '{plugin_name}': {e}",
                exc_info=True,
            )
            return error_result(f"Failed to reload plugin '{plugin_name}' config: {e}")

    # ------------------------------------------------------------------
    # Platform config + plugin installation (D6, D7)
    # ------------------------------------------------------------------

    def update_platform_config(self, scope: str, key: str, value: Any) -> dict[str, Any]:
        """Persist a single platform-level config entry and apply it live where possible."""
        try:
            if not scope:
                return error_result("scope is required")
            if not key:
                return error_result("key is required")
            if not is_scope_key_allowlisted(scope, key):
                return error_result(f"(scope={scope!r}, key={key!r}) is not in the platform-config allowlist; permitted entries: {PLATFORM_CONFIG_ALLOWLIST}")

            config_manager = self._runtime.require_config_manager()
            if isinstance(config_manager, dict):
                return config_manager

            document = read_platform_config_file(config_manager)
            previous_value = merge_platform_scope(document, scope, key, value)
            write_platform_config_file(config_manager, document)

            applier_name = _PLATFORM_CONFIG_IMMEDIATE_APPLIERS.get((scope, key))
            if applier_name is None:
                return self._platform_update_result(
                    scope=scope,
                    key=key,
                    previous_value=previous_value,
                    restart_required=True,
                    detail="persisted; takes effect on next solet restart",
                )

            applier = cast(
                Callable[[Any], None],
                getattr(self, applier_name),
            )
            applier(value)
            return self._platform_update_result(
                scope=scope,
                key=key,
                previous_value=previous_value,
                restart_required=False,
                detail="persisted and applied live",
            )

        except Exception as e:
            logger.error(
                f"Error updating platform config {scope}.{key}={value!r}: {e}",
                exc_info=True,
            )
            return error_result(f"Failed to update platform config {scope}.{key}: {e}")

    # ------------------------------------------------------------------
    # Internal helpers for D3 / D4 / D5 / D6 / D7
    # ------------------------------------------------------------------

    def _persist_plugin_config_field(
        self,
        config_manager: ConfigManager,
        plugin_name: str,
        field: str,
        value: Any,
    ) -> None:
        """Merge ``field=value`` into the per-plugin config and write to disk."""
        document = read_plugin_config_file(config_manager, plugin_name)
        document[field] = value
        write_plugin_config_file(config_manager, plugin_name, document)

    def _apply_plugin_enable(self, plugin_manager: Any, plugin_name: str) -> dict[str, Any]:
        """Enable a plugin live: load if absent; start if LifecycleManaged."""
        plugin = plugin_manager.plugins.get(plugin_name)
        if plugin is None:
            return self._install_plugin_for_enable(plugin_manager, plugin_name)

        self._runtime.start_lifecycle_plugin_if_managed(plugin, plugin_name)
        self._runtime.refresh_registry_for_plugin(plugin_name)
        return self._enable_result(
            plugin_name,
            applied=True,
            restart_required=False,
            detail="enabled and active in the live roster",
        )

    def _install_plugin_for_enable(self, plugin_manager: Any, plugin_name: str) -> dict[str, Any]:
        """Load a not-yet-loaded plugin via the atomic installer (C1b).

        Stages, wires (``_wire_plugin_instance`` — the same boot-order replay
        used by ``install_plugin_from_path``), and commits with a single
        atomic dict store. Unlike the legacy ``_rediscover_plugins`` path,
        this never touches any other roster entry: a failure here leaves the
        live roster, allowlist, and every pre-existing plugin instance
        byte-identical.

        ``phase="staging_discovery"`` (entry-point genuinely not installed,
        OR excluded by the solet's profile manifest allowlist) is the
        ONLY ``restart_required=True`` case — same wording as before, so the
        card's contract does not change shape. Every other phase
        (``contract_validation``, ``wiring``) reports an error with the
        platform unchanged, instead of the pre-fix silent roster-wide brick.

        The manifest check runs BEFORE the installer call: ``installer.install``
        stages discovery scoped to ``{plugin_name}`` alone (it has no notion
        of the manifest), so an entry-point that exists on disk but is
        deliberately excluded from this solet's profile would otherwise
        load anyway and get unioned into the live allowlist — silently
        overriding the manifest's exclusion. Pre-fix, ``_rediscover_plugins``
        re-ran full discovery scoped to the real ``_allowed_plugins``, so a
        manifest-excluded plugin never appeared and this case fell through to
        the same "not found" envelope; this check preserves that.
        """
        allowed_plugins = plugin_manager._allowed_plugins  # noqa: SLF001
        if allowed_plugins is not None and plugin_name not in allowed_plugins:
            return self._entry_point_not_found_result(plugin_name)

        try:
            plugin_manager.installer.install(
                plugin_name,
                wire=lambda p: self._runtime.wire_plugin_instance(plugin_manager, p),
            )
        except PluginInstallError as exc:
            if exc.phase == "staging_discovery":
                return self._entry_point_not_found_result(plugin_name)
            return error_result(f"Failed to enable plugin {plugin_name!r} at phase {exc.phase}: {exc}; live roster unchanged")

        self._runtime.refresh_registry_for_plugin(plugin_name)
        return self._enable_result(
            plugin_name,
            applied=True,
            restart_required=False,
            detail="enabled and active in the live roster",
        )

    def _entry_point_not_found_result(self, plugin_name: str) -> dict[str, Any]:
        """The one ``restart_required=True`` envelope for a not-yet-loadable enable."""
        return self._enable_result(
            plugin_name,
            applied=False,
            restart_required=True,
            detail=("enabled=true persisted but the plugin's entry-point was not found via discovery; install or restart to load it"),
        )

    def _apply_plugin_disable(self, plugin_manager: Any, plugin_name: str) -> dict[str, Any]:
        """Disable a plugin live: stop services, drop from roster, refresh registry."""
        plugin = plugin_manager.plugins.get(plugin_name)
        if plugin is None:
            return self._enable_result(
                plugin_name,
                applied=True,
                restart_required=False,
                detail="enabled=false persisted; plugin was not in the live roster",
            )

        self._runtime.stop_lifecycle_plugin_if_running(plugin, plugin_name)
        plugin_manager.plugins.pop(plugin_name, None)
        self._runtime.refresh_registry_for_plugin(plugin_name)
        return self._enable_result(
            plugin_name,
            applied=True,
            restart_required=False,
            detail="disabled and removed from the live roster",
        )

    def _enable_result(
        self,
        plugin_name: str,
        *,
        applied: bool,
        restart_required: bool,
        detail: str,
    ) -> dict[str, Any]:
        """Build the canonical ``set_plugin_enabled`` envelope."""
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "applied": applied,
                "restart_required": restart_required,
                "plugin_name": plugin_name,
                "message": f"Plugin '{plugin_name}': {detail}",
            },
            "actions": [],
        }

    def _platform_update_result(
        self,
        *,
        scope: str,
        key: str,
        previous_value: Any,
        restart_required: bool,
        detail: str,
    ) -> dict[str, Any]:
        """Build the canonical ``update_platform_config`` envelope."""
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "applied": True,
                "prev_value": previous_value,
                "restart_required": restart_required,
                "scope": scope,
                "key": key,
                "message": f"platform.{scope}.{key} {detail}",
            },
            "actions": [],
        }

    def _apply_log_level(self, value: Any) -> None:
        """Apply ``logging.log_level`` to the root logger in-process."""
        if not isinstance(value, str):
            raise TypeError(f"logging.log_level must be a string; got {type(value).__name__}")
        level_name = value.upper()
        level_map = logging.getLevelNamesMapping()
        if level_name not in level_map:
            raise ValueError(f"logging.log_level={value!r} does not resolve to a numeric level")
        logging.getLogger().setLevel(level_map[level_name])
        logger.info("Root logger level set to %s via update_platform_config", level_name)
