"""The update discloses retired tables before approval and apply."""

from __future__ import annotations

import ast
import re
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from _step5_support import Fixture, advance_to_source_advanced, build_fixture
from solet_manager.existing_install_adapters import ExistingInstallAdapterRegistry
from solet_manager.update_dropped_tables import RETIRED_TABLES
from solet_manager.update_execution import apply_update, preview_update_instance
from solet_manager.update_preview import VERIFY_PREVIEW_STATUS
from solet_manager.update_service_offline import disclose_offline, offline_guidance


def check_first_preview(fixture: Fixture) -> Any:
    empty = preview_update_instance(fixture.request)
    check_offline_notice(fixture, empty)
    fixture.host.retired_rows = {"core__work_folder": 2, "core__work_folder_event": 3, "agent_messaging_plugin__lane_charter": 0}
    first = preview_update_instance(fixture.request)
    assert first.status == "preview_ready"
    assert first.data["approval_fingerprint"] == empty.data["approval_fingerprint"]
    assert first.data["dropped_tables"] == [{"table": "core__work_folder_event", "rows": 3}, {"table": "core__work_folder", "rows": 2}]
    assert "core__work_folder: 2 rows" in first.message and "core__work_folder_event: 3 rows" in first.message
    assert "hold data" in first.message
    fixture.host.state_read_fails = True
    unknown = preview_update_instance(fixture.request)
    assert unknown.status == "preview_ready" and "number of rows not known" in unknown.message
    assert "could not be looked at" in unknown.message and "hold data" not in unknown.message
    fixture.host.state_read_fails = False
    return first


def check_offline_notice(fixture: Fixture, empty: Any) -> None:
    assert "is not running" not in empty.message
    fixture.host.health = [{"status": "unhealthy"}]
    offline = preview_update_instance(fixture.request)
    assert "is not running" in offline.message and "solet start" not in offline.message
    assert "launchctl kickstart -k gui/501/" in offline.message
    assert offline.data["approval_fingerprint"] == empty.data["approval_fingerprint"]
    assert "changes the source" in offline.message
    verify = replace(empty, status=VERIFY_PREVIEW_STATUS)
    noticed = disclose_offline(verify, cast(Any, fixture.request.runtime_seams), fixture.record())
    assert "leaves the source as it is" in noticed.message and "changes the source" not in noticed.message
    fixture.host.health = [{"status": "healthy"}]


def check_runtime(fixture: Fixture, first: Any) -> None:
    advance_to_source_advanced(fixture)
    preview = preview_update_instance(fixture.request)
    assert preview.status == "runtime_preview_ready" and "core__work_folder: 2 rows" in preview.message
    preservation = cast(dict[str, Any], preview.data["preservation"])
    assert "postgresql_roles_databases_and_passwords" not in preservation["non_touch_surfaces"]
    assert "memories_and_knowledge_state" not in preservation["non_touch_surfaces"]
    fixture.host.retired_rows = {}
    empty_runtime = preview_update_instance(fixture.request)
    assert "memories_and_knowledge_state" in cast(dict[str, Any], empty_runtime.data["preservation"])["non_touch_surfaces"]
    fixture.host.retired_rows = {"core__work_folder": 2, "core__work_folder_event": 3}
    applied = apply_update(fixture.request, cast(str, preview.data["runtime_approval_fingerprint"]))
    assert "core__work_folder: 2 rows" in applied.message
    assert applied.data["dropped_tables"] == first.data["dropped_tables"]


def check_recovery_matrix(fixture: Fixture, preview: Any) -> None:
    original = fixture.record()
    record = replace(original, service_identity=replace(original.service_identity, router_label="local.router"))
    registry = ExistingInstallAdapterRegistry(record.name, Path(record.target.canonical_path), Path(record.service_identity.bridge_cli_path), None)
    base = fixture.request.runtime_seams
    assert base is not None
    home = Path("/tmp/home with space")
    service = record.service_identity.launchagent_label
    for router_rc, service_rc, expected in [(113, 113, ["local.router", service]), (113, 0, ["local.router"]), (0, 113, [service]), (0, 0, [])]:
        calls: list[str] = []

        def launchctl(_registry: Any, _verb: str, args: tuple[str, ...], _timeout: int, *, recorded: list[str] = calls, router: int = router_rc, service_status: int = service_rc) -> subprocess.CompletedProcess[str]:
            label = args[0].rsplit("/", 1)[-1]
            recorded.append(label)
            return subprocess.CompletedProcess(("launchctl",), router if label == "local.router" else service_status, "", "")

        seams = replace(base, home=home, launchctl=launchctl, read_health=lambda _registry, _timeout: {"status": "unhealthy"})
        _, repair = offline_guidance(registry, seams, record)
        preview_message = disclose_offline(preview, seams, record).message
        assert repair in preview_message and calls == ["local.router", service] * 2
        check_recovery_commands(repair, home, service, expected)
    check_uncertain_and_routerless(fixture, registry, record, home)


def check_inferred_router(fixture: Fixture, preview: Any, home: Path) -> None:
    record = fixture.record()
    service = record.service_identity.launchagent_label
    router = f"{service}.router"
    plist = home / "Library" / "LaunchAgents" / f"{router}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("router", encoding="utf-8")
    registry = ExistingInstallAdapterRegistry(record.name, Path(record.target.canonical_path), Path(record.service_identity.bridge_cli_path), None)
    base = fixture.request.runtime_seams
    assert base is not None
    for router_rc, service_rc, expected in [(113, 113, [router, service]), (113, 0, [router]), (0, 113, [service]), (0, 0, [])]:
        calls: list[str] = []

        def launchctl(_registry: Any, _verb: str, args: tuple[str, ...], _timeout: int, *, recorded: list[str] = calls, rr: int = router_rc, sr: int = service_rc) -> subprocess.CompletedProcess[str]:
            label = args[0].rsplit("/", 1)[-1]
            recorded.append(label)
            return subprocess.CompletedProcess(("launchctl",), rr if label == router else sr, "", "")

        seams = replace(base, home=home, launchctl=launchctl, read_health=lambda _r, _t: {"status": "unhealthy"})
        _, repair = offline_guidance(registry, seams, record)
        assert repair in disclose_offline(preview, seams, record).message
        assert calls == [router, service] * 2
        check_recovery_commands(repair, home, service, expected)
    calls.clear()
    plist.unlink()
    _, repair = offline_guidance(registry, seams, record)
    assert calls == [service]
    check_recovery_commands(repair, home, service, [])
    calls.clear()
    plist.mkdir()
    _, repair = offline_guidance(registry, seams, record)
    assert calls == [service]
    check_recovery_commands(repair, home, service, [])
    calls.clear()
    with patch.object(Path, "is_file", side_effect=OSError("inaccessible")):
        _, repair = offline_guidance(registry, seams, record)
    assert calls == [service]
    check_recovery_commands(repair, home, service, [])
    calls.clear()
    explicit = replace(record, service_identity=replace(record.service_identity, router_label="different.router"))
    _, repair = offline_guidance(registry, seams, explicit)
    assert calls == ["different.router", service]
    check_recovery_commands(repair, home, service, [])


def check_recovery_commands(repair: str, home: Path, service: str, expected: list[str]) -> None:
    commands = [f"launchctl bootstrap gui/501 '{home}/Library/LaunchAgents/{label}.plist'" for label in expected]
    if not commands:
        commands = [f"launchctl kickstart -k gui/501/{service}"]
    assert re.findall(r"`(launchctl [^`]+)`", repair) == commands
    assert "solet start" not in repair and " health" in repair and "--dry-run" in repair


def check_uncertain_and_routerless(fixture: Fixture, registry: Any, record: Any, home: Path) -> None:
    base = fixture.request.runtime_seams
    assert base is not None
    original = fixture.record()
    service = record.service_identity.launchagent_label
    uncertain = replace(base, home=home, launchctl=lambda _r, _v, _a, _t: subprocess.CompletedProcess(("launchctl",), 5, "", "failed"))
    _, repair = offline_guidance(registry, uncertain, record)
    assert "uncertain" in repair and "restart the Mac" in repair and "bootstrap" not in repair
    assert "local.router.plist" in repair and f"{service}.plist" in repair

    def failing_probe(_registry: Any, _verb: str, _args: tuple[str, ...], _timeout: int) -> subprocess.CompletedProcess[str]:
        raise OSError("launchctl unavailable")

    _, failed_repair = offline_guidance(registry, replace(base, home=home, launchctl=failing_probe), record)
    assert "uncertain" in failed_repair and "restart the Mac" in failed_repair and "bootstrap" not in failed_repair
    assert "local.router.plist" in failed_repair and f"{service}.plist" in failed_repair
    calls = []

    def routerless(_registry: Any, _verb: str, args: tuple[str, ...], _timeout: int) -> subprocess.CompletedProcess[str]:
        calls.append(args[0])
        return subprocess.CompletedProcess(("launchctl",), 113, "", "")

    _, repair = offline_guidance(registry, replace(base, home=home, launchctl=routerless), original)
    assert calls == [f"gui/501/{service}"] and "local.router" not in repair


def check_router_strategy(root: Path) -> None:
    fixture = build_fixture(root, router=True, roster=("github_midwife_plugin", "macos_self_deployment_plugin"))
    fixture.host.health = [{"status": "unhealthy"}]
    record = fixture.record()
    seams = fixture.request.runtime_seams
    assert seams is not None
    registry = ExistingInstallAdapterRegistry(record.name, Path(record.target.canonical_path), Path(record.service_identity.bridge_cli_path), None)
    _, advice = offline_guidance(registry, seams, record)
    source = preview_update_instance(fixture.request)
    assert advice in source.message
    advance_to_source_advanced(fixture)
    runtime = preview_update_instance(fixture.request)
    assert cast(dict[str, Any], runtime.data["lifecycle"])["unproven_reason"] == "lifecycle_strategy_unproven"
    assert runtime.repair == advice
    assert any(row["subject"] == "lifecycle" and row["reason"] == "lifecycle_strategy_unproven" and row["repair"] == advice for row in cast(list[dict[str, Any]], runtime.data["blocked"]))


def check_inferred_strategy(fixture: Fixture) -> None:
    from solet_manager.update_preview_render import _offline_reason

    record = fixture.record()
    seams = fixture.request.runtime_seams
    assert seams is not None
    router = f"{record.service_identity.launchagent_label}.router"
    plist = seams.home / "Library" / "LaunchAgents" / f"{router}.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text("router", encoding="utf-8")
    context = cast(Any, type("Context", (), {"seams": replace(seams, read_health=lambda _r, _t: {"status": "unhealthy"}), "registry": None})())
    assert _offline_reason(context, record, "lifecycle_strategy_unproven")
    assert not _offline_reason(context, record, "another_reason")
    context.seams = replace(seams, read_health=lambda _r, _t: {"status": "healthy"})
    assert not _offline_reason(context, record, "lifecycle_strategy_unproven")
    assert _offline_reason(context, record, "service_offline_before_transition")


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        fixture = build_fixture(Path(tmp))
        first = check_first_preview(fixture)
        check_recovery_matrix(fixture, first)
        check_inferred_router(fixture, first, Path(tmp) / "home with spaces")
        check_inferred_strategy(fixture)
        check_runtime(fixture, first)
        check_router_strategy(Path(tmp) / "router strategy")


def retired_names(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.keyword) and node.arg == "retired_tables" and isinstance(node.value, ast.Tuple):
            names.update(item.value for item in node.value.elts if isinstance(item, ast.Constant) and isinstance(item.value, str))
    return names


def check_declarations() -> None:
    root = Path(__file__).resolve().parents[2]
    declarations: set[str] = set()
    for path in [*(root / "ananta/src").rglob("*.py"), *(root / "plugins").glob("*/src/**/*.py")]:
        declarations.update(retired_names(path))
    assert declarations == {table for _, table in RETIRED_TABLES}
    from ananta.services.lifecycle_management_service.deployment_record_schema import (
        get_deployment_record_schema,
    )

    from agent_messaging_plugin.schema import get_session_lifecycle_schema_definition

    assert {get_deployment_record_schema().namespace, get_session_lifecycle_schema_definition().namespace} == {namespace for namespace, _ in RETIRED_TABLES}


if __name__ == "__main__":
    main()
    check_declarations()
    print("update dropped tables smoke passed")
