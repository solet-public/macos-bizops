"""Smoke coverage for the serving and current release pointer diagnostic."""

from __future__ import annotations

import logging
import os
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

from ananta.config.core_schemas import CoreSchemaDefinitions
from ananta.interfaces.lifecycle_result_types import RestartResult, RestartStatus
from ananta.types.schema_types import ColumnDefinition, ColumnType, SchemaDefinition, TableSchema
from macos_self_deployment_plugin.constants import COLOR_BLUE, ENV_SOLET_RELEASE_ID
from macos_self_deployment_plugin.cutover_preflight import classify_cutover_schema_preflight
from macos_self_deployment_plugin.platform_links import PlatformLinks
from macos_self_deployment_plugin.plugin import MacosSelfDeploymentPlugin
from macos_self_deployment_plugin.preflight_probe_runner import ProbeOutcome
from macos_self_deployment_plugin.release_manager import CURRENT_LINK_NAME, CandidatePaths, GcResult, ReleaseManager, ReleaseManagerError
from macos_self_deployment_plugin.router_client import RouterClient, RouterClientError
from macos_self_deployment_plugin.schema_preflight import PreflightVerdict
from macos_self_deployment_plugin.schema_snapshot_collector import build_snapshot
from macos_self_deployment_plugin.swap_executor import SwapExecutor
from macos_self_deployment_plugin.swap_orchestrator import SwapOrchestrator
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
        with patch.object(plugin.self_runtime.__class__, "require_client", return_value=client), patch.object(plugin.releases, "release_manager", manager):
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
            plugin.releases.release_manager = ReleaseManager(solet_name="fixture", source_root=releases_root, releases_root=releases_root)
            for unreachable in (False, True):
                with self.subTest(unreachable=unreachable):
                    current.symlink_to("rel-old")
                    client.status.return_value = router_status
                    client.status.side_effect = router_error if unreachable else None
                    with (
                        patch.object(plugin.self_runtime.__class__, "require_client", return_value=client),
                        patch("macos_self_deployment_plugin.release_manager.os.readlink", side_effect=unlink_then_readlink) as read,
                        patch.dict(os.environ, {ENV_SOLET_RELEASE_ID: "rel-serving"}),
                    ):
                        status = plugin.swap_status()
                    read.assert_called_once_with(current)
                    self.assertEqual(status["router_status"], {"error": str(router_error)} if unreachable else router_status)
                    self.assertEqual(status["serving_release_id"], "rel-serving")
                    self.assertIsNone(status["current_release_id"])
                    self.assertIs(status["release_pointer_stale"], False)


def _snapshot(*tables: str) -> dict[str, object]:
    """A snapshot of ``namespace.table`` names, each table with one column."""
    result: dict[str, Any] = {}
    for name in tables:
        namespace, table = name.split(".")
        result.setdefault(namespace, {})[table] = {"id": {}}
    return result


class _PointerRelease:
    """A release manager whose current pointer declares ``snapshot``."""

    def __init__(self, snapshot: dict[str, object], candidate: dict[str, object]) -> None:
        self.current_release = "rel-pointer"
        self.previous_release = None
        self._snapshot = snapshot
        self._candidate = candidate

    def gc(self, *, keep: int | None = None) -> GcResult:
        del keep
        return GcResult(deleted=(), retained=())

    def build_candidate(self, **_kwargs: object) -> CandidatePaths:
        base = Path("/nonexistent/rel-new")
        return CandidatePaths(
            release_id="rel-new",
            release_dir=base,
            code_root=base / "code",
            venv_python=base / "venv" / "bin" / "python3",
            version_file=base / "VERSION",
            missing_pth_targets=(),
            schema_snapshot=self._candidate,
        )

    def current_schema_snapshot(self) -> dict[str, object] | None:
        return self._snapshot

    def cutover(self, candidate: CandidatePaths) -> None:
        raise AssertionError(f"the executor is patched: no cutover of {candidate.release_id}")


def _classify(candidate: CandidatePaths, *, current_snapshot: dict[str, object] | None, current_release_exists: bool) -> PreflightVerdict:
    return classify_cutover_schema_preflight(candidate, current_snapshot=current_snapshot, current_release_exists=current_release_exists, logger=logging.getLogger("smoke"))


def _green_probe(*, candidate: CandidatePaths, app_home: Path) -> ProbeOutcome:
    del app_home
    return ProbeOutcome(ok=True, payload={"release_id": candidate.release_id})


def _deploy(
    release: _PointerRelease,
    serving_snapshot_fn: Callable[[], dict[str, object] | None] | None,
    serving_release_id: str = "",
) -> RestartResult:
    """Run a real ``restart`` up to the executor, which only records a QUEUED result."""
    router = SimpleNamespace(status=lambda: {"active_color": COLOR_BLUE, "active_instance_id": "blue-id"})
    queued = RestartResult(status=RestartStatus.QUEUED, restart_action_id="ae-1", message="queued", reason="r", expected_etag="e", dry_run=False)
    with tempfile.TemporaryDirectory() as runtime, patch.object(SwapExecutor, "execute", return_value=queued), patch.dict(os.environ, {ENV_SOLET_RELEASE_ID: serving_release_id}):
        orchestrator = SwapOrchestrator(
            router_client=cast("RouterClient", router),
            action_factory=Mock(),
            session_factory=lambda: "session",
            solet_name="smoke",
            release_manager=cast("Any", release),
            schema_preflight=_classify,
            preflight_probe=_green_probe,
            set_color_active=lambda _active: None,
            runtime_dir=Path(runtime),
            serving_snapshot_fn=serving_snapshot_fn,
        )
        return orchestrator.restart(
            reason="r",
            expected_etag="e",
            dry_run=False,
            app_home=Path("/nonexistent/profile"),
            self_instance_id="blue-id",
            self_color=COLOR_BLUE,
            set_active_targets=[],
        )


class ServingProcessComparisonSmoke(unittest.TestCase):
    def test_table_gone_before_the_running_process_is_only_told(self) -> None:
        release = _PointerRelease(_snapshot("core.jobs", "old.gone"), _snapshot("core.jobs"))
        result = _deploy(release, lambda: _snapshot("core.jobs"))
        self.assertIs(result.status, RestartStatus.QUEUED, result.message)
        self.assertTrue(result.message.startswith("queued "), result.message)
        self.assertIn("rel-pointer", result.message)
        self.assertIn("[namespace_removed] old", result.message)

    def test_running_process_table_missing_from_candidate_is_refused(self) -> None:
        release = _PointerRelease(_snapshot("core.jobs"), _snapshot("core.jobs"))
        for serving_id, named in (("", "started from the working folder"), ("rel-run", "release rel-run")):
            with self.subTest(serving=serving_id):
                result = _deploy(release, lambda: _snapshot("core.jobs", "core.runs"), serving_id)
                self.assertIs(result.status, RestartStatus.FAILED)
                self.assertIn("core.runs", result.message)
                self.assertIn(f"tables of the running process ({named})", result.message)
                self.assertIn("rel-pointer", result.message)
                self.assertNotIn("stale pointer", result.message)

    def test_table_both_declare_and_candidate_lacks_is_refused(self) -> None:
        both = _snapshot("core.jobs", "core.runs")
        result = _deploy(_PointerRelease(both, _snapshot("core.jobs")), lambda: both)
        self.assertIs(result.status, RestartStatus.FAILED)
        self.assertIn("core.runs", result.message)

    def test_agreeing_pointer_never_asks_the_running_process(self) -> None:
        release = _PointerRelease(_snapshot("core.jobs", "core.runs"), _snapshot("core.jobs"))
        ask = Mock()
        result = _deploy(release, ask, "rel-pointer")
        ask.assert_not_called()
        self.assertEqual(result.message, _deploy(release, None, "rel-pointer").message)
        self.assertTrue(result.message.endswith("core.runs: table no longer declared"), result.message)

    def test_collection_failure_is_refused_with_its_error(self) -> None:
        release = _PointerRelease(_snapshot("core.jobs"), _snapshot("core.jobs"))
        result = _deploy(release, Mock(side_effect=RuntimeError("plugin broke")))
        self.assertIs(result.status, RestartStatus.FAILED)
        self.assertIn("running process", result.message)
        self.assertIn("plugin broke", result.message)

    def test_unreadable_pointer_release_is_told_and_refuses_nothing(self) -> None:
        release = _PointerRelease({}, _snapshot("core.jobs"))
        release.current_schema_snapshot = Mock(side_effect=ReleaseManagerError("torn VERSION"))
        result = _deploy(release, lambda: _snapshot("core.jobs"))
        self.assertIs(result.status, RestartStatus.QUEUED, result.message)
        self.assertIn("torn VERSION", result.message)

    def test_without_a_callable_the_pointer_release_is_the_measure(self) -> None:
        release = _PointerRelease(_snapshot("core.jobs", "old.gone"), _snapshot("core.jobs"))
        for serving_snapshot_fn in (None, lambda: None):
            result = _deploy(release, serving_snapshot_fn)
            self.assertIs(result.status, RestartStatus.FAILED)
            self.assertIn("so a stale pointer may explain the refusal", result.message)


class _SchemaPlugin:
    def get_schema_definitions(self) -> list[SchemaDefinition]:
        table = TableSchema(table_name="things", columns={"id": ColumnDefinition(type=ColumnType.TEXT)})
        return [SchemaDefinition(namespace="double", tables={"things": table})]


class ServingSnapshotSmoke(unittest.TestCase):
    def test_snapshot_holds_core_namespaces_and_the_plugin_table(self) -> None:
        plugin = SimpleNamespace(orchestrator_ref=SimpleNamespace(plugin_manager=SimpleNamespace(plugins={"a": _SchemaPlugin(), "b": object()})))
        snapshot = PlatformLinks(cast("Any", plugin), logging.getLogger("smoke")).serving_schema_snapshot()
        assert snapshot is not None
        core = build_snapshot(CoreSchemaDefinitions.get_all_core_schemas())
        self.assertEqual(set(snapshot), set(core) | {"double"})
        self.assertIn("things", cast("Any", snapshot["double"]))

    def test_no_platform_gives_none(self) -> None:
        plugin = SimpleNamespace(orchestrator_ref=None)
        self.assertIsNone(PlatformLinks(cast("Any", plugin), logging.getLogger("smoke")).serving_schema_snapshot())


if __name__ == "__main__":
    unittest.main()
