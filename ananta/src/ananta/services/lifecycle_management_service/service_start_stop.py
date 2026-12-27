"""Start and stop service plugins during orchestrator runtime."""

import logging
from typing import Any

from ananta.core.domain.enums import ActionStatus
from ananta.services.lifecycle_management_service.lifecycle_results import error_result

logger = logging.getLogger(__name__)


class ServiceStartStop:
    """Start and stop service plugins during orchestrator runtime."""

    def __init__(self, orchestrator: Any) -> None:
        self._orchestrator = orchestrator

    def start_service_via_interface(
        self,
        service: dict[str, Any] | str,
        start: str | None = None,  # noqa: ARG002  # pyright: ignore[reportUnusedParameter]
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a service plugin with specified configuration."""
        try:
            config = config or {}
            extracted_name = self._extract_service_name(service)

            if not extracted_name:
                return error_result("service name is required (provide string or dict with 'name' key)")

            plugin = self._get_service_plugin(extracted_name)
            if isinstance(plugin, dict):
                return plugin  # Error result

            if self._is_already_running(plugin, extracted_name):
                return self._already_running_result(extracted_name)

            self._start_plugin(plugin, extracted_name)

            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {
                    "success": True,
                    "service_name": extracted_name,
                    "message": f"Service '{extracted_name}' started successfully",
                    "config": config,
                },
                "actions": [],
            }

        except Exception as e:
            logger.error(f"Error starting service: {e}", exc_info=True)
            return error_result(f"Failed to start service: {str(e)}")

    def stop_service(self, service: str) -> dict[str, Any]:
        """Stop a running service."""
        try:
            if not service:
                return error_result("service name is required")

            plugin = self._get_service_plugin(service)
            if isinstance(plugin, dict):
                return plugin  # Error result

            if self._is_already_stopped(plugin, service):
                return self._already_stopped_result(service)

            self._stop_plugin(plugin, service)

            return {
                "action_status": ActionStatus.COMPLETED.value,
                "data": {
                    "success": True,
                    "service_name": service,
                    "message": f"Service '{service}' stopped successfully",
                },
                "actions": [],
            }

        except Exception as e:
            logger.error(f"Error stopping service: {e}", exc_info=True)
            return error_result(f"Failed to stop service: {str(e)}")

    def _extract_service_name(self, service: dict[str, Any] | str) -> str | None:
        """Extract service name from various input formats."""
        if isinstance(service, dict):
            return service.get("name")
        return service

    def _get_service_plugin(self, name: str) -> Any | dict[str, Any]:
        """Get and validate service plugin. Returns plugin or error dict."""
        if not hasattr(self._orchestrator, "plugin_manager"):
            return error_result("Plugin manager not available")

        plugin = self._orchestrator.plugin_manager.plugins.get(name)
        if not plugin:
            return error_result(f"Plugin '{name}' not found")

        if not (hasattr(plugin, "is_service_plugin") and plugin.is_service_plugin):
            return error_result(f"Plugin '{name}' is not a service plugin")

        return plugin

    def _is_already_running(self, plugin: Any, name: str) -> bool:
        """Check if plugin is already running."""
        if hasattr(plugin, "is_ready") and plugin.is_ready():
            logger.debug(f"Service '{name}' is already running")
            return True
        return False

    def _already_running_result(self, name: str) -> dict[str, Any]:
        """Build result for already-running service."""
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "success": True,
                "service_name": name,
                "message": f"Service '{name}' is already running",
                "already_running": True,
            },
            "actions": [],
        }

    def _start_plugin(self, plugin: Any, name: str) -> None:
        """Start the plugin through its lifecycle methods."""
        logger.debug(f"Starting service: {name}")

        if hasattr(plugin, "prepare_for_readiness"):
            plugin.prepare_for_readiness()

        if hasattr(plugin, "start_services"):
            plugin.start_services()

        if hasattr(plugin, "is_ready") and not plugin.is_ready():
            if hasattr(plugin, "set_ready"):
                plugin.set_ready()

        logger.debug(f"✅ Service '{name}' started successfully")

    def _is_already_stopped(self, plugin: Any, name: str) -> bool:
        """Check if plugin is already stopped."""
        if hasattr(plugin, "is_ready") and not plugin.is_ready():
            logger.debug(f"Service '{name}' is already stopped")
            return True
        return False

    def _already_stopped_result(self, name: str) -> dict[str, Any]:
        """Build result for already-stopped service."""
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "success": True,
                "service_name": name,
                "message": f"Service '{name}' is already stopped",
                "already_stopped": True,
            },
            "actions": [],
        }

    def _stop_plugin(self, plugin: Any, name: str) -> None:
        """Stop the plugin through its lifecycle methods."""
        logger.debug(f"Stopping service: {name}")

        if hasattr(plugin, "stop_services"):
            plugin.stop_services()

        logger.debug(f"✅ Service '{name}' stopped successfully")
