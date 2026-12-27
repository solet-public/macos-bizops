"""Lifecycle Management Service Implementation.

Provides runtime service lifecycle operations - starting and stopping services dynamically.
"""

import importlib
import logging
import sys
from typing import Any

from ananta.core.domain.enums import ActionStatus
from ananta.services.lifecycle_management_service.deployment_record_verbs import (
    DeploymentRecordVerbs,
)
from ananta.services.lifecycle_management_service.interfaces.public import (
    LifecycleManagementAPI,
)
from ananta.services.lifecycle_management_service.lifecycle_results import error_result
from ananta.services.lifecycle_management_service.manifest_apply import ManifestApply
from ananta.services.lifecycle_management_service.plugin_install import PluginInstall
from ananta.services.lifecycle_management_service.plugin_roster import PluginRoster
from ananta.services.lifecycle_management_service.plugin_runtime import PluginRuntime
from ananta.services.lifecycle_management_service.plugin_settings import PluginSettings
from ananta.services.lifecycle_management_service.service_start_stop import ServiceStartStop

_RELOAD_SAFE_ATTR = "RELOAD_SAFE"


logger = logging.getLogger(__name__)


class LifecycleManagementService(DeploymentRecordVerbs, LifecycleManagementAPI):
    """Service for managing lifecycle of plugins and services at runtime.

    Implements dynamic service start/stop operations for managing
    service plugins during orchestrator runtime.
    """

    def __init__(
        self,
        orchestrator_ref: Any,
        plugin_config: dict[str, Any] | None = None,
    ) -> None:
        """Initialize lifecycle management service.

        Args:
            orchestrator_ref: Reference to the event orchestrator
            plugin_config: Optional plugin configuration
        """
        self._orchestrator = orchestrator_ref
        self._config = plugin_config or {}
        self.runtime = PluginRuntime(orchestrator_ref)
        self.start_stop = ServiceStartStop(orchestrator_ref)
        self.roster = PluginRoster(orchestrator_ref, self.runtime)
        self.install = PluginInstall(self.runtime)
        self.settings = PluginSettings(self.runtime)
        self.manifest = ManifestApply(orchestrator_ref)
        logger.debug("LifecycleManagementService initialized")

    def start_service_via_interface(
        self,
        service: dict[str, Any] | str,
        start: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.start_stop.start_service_via_interface(service, start, config)

    def stop_service(self, service: str) -> dict[str, Any]:
        return self.start_stop.stop_service(service)

    def reload_python_module(self, module_name: str) -> dict[str, Any]:
        """Reload a Python module marked RELOAD_SAFE = True; refuse unmarked ones."""
        try:
            if not module_name:
                return error_result("module_name is required")

            module = sys.modules.get(module_name)
            if module is None:
                return error_result(f"Module '{module_name}' is not currently loaded; only modules already imported into sys.modules can be reloaded")

            if not getattr(module, _RELOAD_SAFE_ATTR, False):
                return error_result(f"Module '{module_name}' is not marked RELOAD_SAFE; add `RELOAD_SAFE = True` at module top level before reloading. Stateful modules MUST NOT be marked safe.")

            importlib.reload(module)
            logger.info(f"Reloaded module: {module_name}")

            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {
                    "success": True,
                    "module_name": module_name,
                    "message": f"Module '{module_name}' reloaded successfully",
                },
                "actions": [],
            }

        except Exception as e:
            logger.error(f"Error reloading module {module_name}: {e}", exc_info=True)
            return error_result(f"Failed to reload module '{module_name}': {e}")

    def list_plugins(self, filter: str | None = None) -> dict[str, Any]:  # noqa: A002 - public contract
        return self.roster.list_plugins(filter)

    def list_available_plugins(self) -> dict[str, Any]:
        return self.roster.list_available_plugins()

    def set_plugin_enabled(self, plugin_name: str, enabled: bool) -> dict[str, Any]:
        return self.settings.set_plugin_enabled(plugin_name, enabled)

    def set_plugin_priority(self, plugin_name: str, priority: int) -> dict[str, Any]:
        return self.settings.set_plugin_priority(plugin_name, priority)

    def reload_plugin_config(self, plugin_name: str) -> dict[str, Any]:
        return self.settings.reload_plugin_config(plugin_name)

    def update_platform_config(self, scope: str, key: str, value: Any) -> dict[str, Any]:
        return self.settings.update_platform_config(scope, key, value)

    def install_plugin_from_path(self, path: str) -> dict[str, Any]:
        return self.install.install_plugin_from_path(path)

    def apply_manifest(
        self,
        new_manifest: dict[str, Any],
        reason: str,
        expected_etag: str | None = None,
        dry_run: bool = False,
        allow_dirty: bool = False,
    ) -> dict[str, Any]:
        return self.manifest.apply_manifest(new_manifest, reason, expected_etag, dry_run, allow_dirty)
