"""Smoke coverage for the serving and current release pointer diagnostic."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from macos_self_deployment_plugin.constants import ENV_SOLET_RELEASE_ID
from macos_self_deployment_plugin.plugin import MacosSelfDeploymentPlugin
from macos_self_deployment_plugin.release_manager import CURRENT_LINK_NAME, ReleaseManager
from macos_self_deployment_plugin.router_client import RouterClientError
from macos_self_deployment_plugin.swap_orchestrator_preflight import (
    describe_release_pointer_divergence,
    release_pointer_diverges,
)


class ReleasePointerDivergenceSmoke(unittest.TestCase):
    def test_unknown_serving_release_diverges_from_current(self) -> None:
        self.assertTrue(release_pointer_diverges("", "rel-old"))
        message = describe_release_pointer_divergence("", "rel-old")
        self.assertIn("none", message)
        self.assertIn("rel-old", message)

    def test_matching_releases_do_not_diverge(self) -> None:
        self.assertFalse(release_pointer_diverges("rel-old", "rel-old"))
        self.assertEqual(describe_release_pointer_divergence("rel-old", "rel-old"), "")

    def test_different_releases_both_appear_in_the_message(self) -> None:
        self.assertTrue(release_pointer_diverges("rel-new", "rel-old"))
        message = describe_release_pointer_divergence("rel-new", "rel-old")
        self.assertIn("rel-new", message)
        self.assertIn("rel-old", message)

    def test_missing_current_release_has_no_divergence(self) -> None:
        for serving in ("", "rel-new"):
            with self.subTest(serving=serving):
                self.assertFalse(release_pointer_diverges(serving, None))
                self.assertEqual(describe_release_pointer_divergence(serving, None), "")

    def test_swap_status_reports_divergence_even_when_router_is_unreachable(self) -> None:
        plugin = MacosSelfDeploymentPlugin()
        router_status = {"active_color": "blue"}
        client = Mock()
        manager = SimpleNamespace(current_release="rel-old")
        with patch.object(plugin, "_require_client", return_value=client), patch.object(plugin, "_release_manager", manager):
            for unreachable in (False, True):
                client.status.return_value = router_status
                error = RouterClientError("status", "unreachable")
                client.status.side_effect = error if unreachable else None
                for serving, stale in (("", True), ("rel-old", False)):
                    with self.subTest(unreachable=unreachable, serving=serving), patch.dict(os.environ):
                        if serving:
                            os.environ[ENV_SOLET_RELEASE_ID] = serving
                        else:
                            os.environ.pop(ENV_SOLET_RELEASE_ID, None)
                        status = plugin.swap_status()
                        self.assertEqual(status["router_status"], {"error": str(error)} if unreachable else router_status)
                        self.assertEqual(status["serving_release_id"], serving)
                        self.assertEqual(status["current_release_id"], "rel-old")
                        self.assertIs(status["release_pointer_stale"], stale)

    def test_swap_status_reports_absent_pointer_if_it_disappears_during_read(self) -> None:
        plugin = MacosSelfDeploymentPlugin()
        router_status = {"active_color": "blue"}
        client = Mock()
        router_error = RouterClientError("status", "unreachable")
        readlink = os.readlink

        def unlink_then_readlink(link: Path) -> str:
            link.unlink()
            return readlink(link)

        with tempfile.TemporaryDirectory() as directory:
            releases_root = Path(directory)
            current = releases_root / CURRENT_LINK_NAME
            plugin.set_release_manager(ReleaseManager(solet_name="fixture", source_root=releases_root, releases_root=releases_root))
            for unreachable in (False, True):
                with self.subTest(unreachable=unreachable):
                    current.symlink_to("rel-old")
                    client.status.return_value = router_status
                    client.status.side_effect = router_error if unreachable else None
                    with (
                        patch.object(plugin, "_require_client", return_value=client),
                        patch("macos_self_deployment_plugin.release_manager.os.readlink", side_effect=unlink_then_readlink) as read,
                        patch.dict(os.environ, {ENV_SOLET_RELEASE_ID: "rel-serving"}),
                    ):
                        status = plugin.swap_status()
                    read.assert_called_once_with(current)
                    self.assertEqual(status["router_status"], {"error": str(router_error)} if unreachable else router_status)
                    self.assertEqual(status["serving_release_id"], "rel-serving")
                    self.assertIsNone(status["current_release_id"])
                    self.assertIs(status["release_pointer_stale"], False)


if __name__ == "__main__":
    unittest.main()
