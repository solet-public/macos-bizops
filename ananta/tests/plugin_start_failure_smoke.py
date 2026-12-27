"""An initialization exception is visible and does not stop service startup."""

from __future__ import annotations

import unittest

from ananta.core.orchestration.service_foundation import ServiceBindingsProtocol
from ananta.core.orchestration.service_manager import ServiceManager
from ananta.core.plugins import plugin_initializer
from ananta.core.plugins.plugin_base import PluginBase
from ananta.core.plugins.plugin_manager import PluginManager


class _Config:
    def get_plugin_config(
        self,
        plugin_name: str,
        default_config: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return {**(default_config or {}), "plugin_name": plugin_name}


class _FailingPlugin(PluginBase):
    fails = True

    def initialize(self, config: dict[str, object]) -> None:
        if self.fails:
            raise AttributeError("missing startup dependency")


class _FollowingPlugin(PluginBase):
    initialized = False

    def initialize(self, config: dict[str, object]) -> None:
        self.initialized = config["plugin_name"] == "following_plugin"


class _Orchestrator:
    def __init__(self, plugin_manager: PluginManager) -> None:
        self.plugin_manager: PluginManager | None = plugin_manager
        self.service_bindings: ServiceBindingsProtocol = self

    def get_plugin_name(self, service_name: str) -> str | None:
        return None

    def get_service(self, service_name: str) -> object | None:
        return None


class PluginStartFailureSmoke(unittest.TestCase):
    def test_initialization_failure_is_logged_and_startup_continues(self) -> None:
        manager = PluginManager()
        failed = _FailingPlugin()
        following = _FollowingPlugin()
        manager.plugins.update(failed_plugin=failed, following_plugin=following)
        config = _Config()
        service_manager = ServiceManager()
        orchestrator = _Orchestrator(manager)

        with self.assertLogs(plugin_initializer.__name__, level="ERROR") as captured:
            results = manager.initialize_all_plugins(config)
            service_manager.foundation.initialize_plugin_system(orchestrator)

        self.assertEqual(results, {"failed_plugin": False, "following_plugin": True})
        self.assertTrue(following.initialized)
        self.assertTrue(following.is_ready())
        self.assertIsNone(following.readiness_warning)
        self.assertTrue(failed.is_ready())
        self.assertEqual(failed.readiness_warning, "initialize failed: AttributeError: missing startup dependency")
        self.assertEqual(len(captured.records), 1)
        self.assertEqual(captured.records[0].levelname, "ERROR")
        self.assertIn("failed_plugin", captured.records[0].getMessage())
        self.assertIn("Traceback (most recent call last)", captured.output[0])
        self.assertIn("AttributeError: missing startup dependency", captured.output[0])

        failed.fails = False
        self.assertTrue(manager.initialize_all_plugins(config)["failed_plugin"])
        service_manager.foundation.initialize_plugin_system(orchestrator)
        self.assertTrue(failed.is_ready())
        self.assertIsNone(failed.readiness_warning)


if __name__ == "__main__":
    unittest.main()
