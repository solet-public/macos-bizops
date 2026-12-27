#!/usr/bin/env python3
"""Smoke: an unreadable ``ananta.json`` stops all deleting (no pytest, no database).

Run:
    .venv/bin/python3 ananta/tests/core/config/unreadable_framework_settings_smoke.py
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from unittest.mock import Mock

REPO_ROOT = Path(__file__).resolve().parents[4]
for _source in ("ananta", "plugins/agent_messaging_plugin", "plugins/default_blob_storage_plugin", "plugins/platform_health_plugin"):
    sys.path.insert(0, str(REPO_ROOT / _source / "src"))

from ananta.cli import _initialize_logging_sync  # noqa: E402
from ananta.core.config.config_manager import CLEANUP_NAMES, deletion_hold_reason, initialize_config  # noqa: E402
from ananta.core.starting_actions import CLEANUP_SCHEDULES, cleanup_schedule_actions  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from platform_health_plugin import service_logs  # noqa: E402
from platform_health_plugin.plugin import PlatformHealthPlugin  # noqa: E402

from agent_messaging_plugin.http_routes import register_routes  # noqa: E402
from default_blob_storage_plugin.plugin import DefaultBlobStoragePlugin  # noqa: E402
from default_blob_storage_plugin.providers.filesystem_provider import FilesystemProvider  # noqa: E402

BROKEN = b'{"cleanup_schedules_off": ["old_records"],}'
HELD: tuple[tuple[str, bytes], ...] = (
    ("bad JSON", BROKEN),
    ("not UTF-8", b'{"a": "\xff"}'),
    ("a list", b"[]"),
    ("refused by validation", b'{"enabled": "yes"}'),
    ("off is not a list", b'{"cleanup_schedules_off": "old_records"}'),
    ("off names no clean-up", b'{"cleanup_schedules_off": ["old_record"]}'),
    ("retention is text", b'{"log_retention_days": "90d"}'),
    ("retention is null", b'{"log_retention_days": null}'),
    ("retention is negative", b'{"log_retention_days": -1}'),
    ("retention is a fraction", b'{"log_retention_days": 1.5}'),
    ("retention is a boolean", b'{"log_retention_days": true}'),
)
GOOD: tuple[bytes, ...] = (b"{}", b'{"log_retention_days": 90.0}', b'{"log_retention_days": "90"}', b'{"log_retention_days": 0}', b'{"cleanup_schedules_off": ["old_records"]}')

_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        _failed.append(label)


class _InlineJobs:
    def submit(self, _plugin: object, _name: str, params: dict[str, Any], _state: object, work: Any) -> dict[str, Any]:
        return work(params)


def _settings(app_home: Path, content: bytes | None) -> Path:
    path = app_home / "config" / "plugins" / "ananta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    if content is not None:
        path.write_bytes(content)
    return path


def _aged(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"old")
    aged = time.time() - 400 * 86400
    os.utime(path, (aged, aged))
    return path


def _asked_schedules() -> int:
    return len(cleanup_schedule_actions(set(), {"processes": {key: {} for key in CLEANUP_SCHEDULES.values()}}))


def _start(app_home: Path) -> list[int]:
    """Start logging as the process does; return the backup counts of its file handlers."""
    root = logging.getLogger()
    before = list(root.handlers)
    _initialize_logging_sync(app_home=app_home, log_level="info", log_outputs="file")
    added = [handler for handler in root.handlers if handler not in before]
    for handler in added:
        root.removeHandler(handler)
        handler.close()
    return [handler.backupCount for handler in added if isinstance(handler, RotatingFileHandler)]


def _health() -> dict[str, Any]:
    app = FastAPI()
    stub: Any = object()
    register_routes(app, bridge_manager=stub, peer_registry=stub, platform_surface=stub, agent_messaging_service=stub, config={"long_poll_timeout_seconds": 25})
    with TestClient(app) as client:
        return client.get("/api/v1/bridge/health").json()


def _blob_cleanup(app_home: Path) -> tuple[bool, dict[str, Any]]:
    """Apply a clean-up over one orphan; return whether it is still there, and the report."""
    provider = FilesystemProvider(str(app_home), {})
    state_service: Any = Mock()
    state_service.bootstrap_mode = False
    state_service.query_ordered.return_value = {"action_status": "completed", "error": None, "data": {"records": [], "count": 0}}
    provider.set_state_service(state_service)
    orphan = _aged(provider.blobs_dir / "bmd-aaaaaaaaaaaa")
    plugin: Any = object.__new__(DefaultBlobStoragePlugin)
    plugin.provider = provider
    manager: Any = Mock()
    manager.get_job.return_value = {"action_status": "completed", "data": {"job": {"status": "queued"}}}
    manager.update_job.return_value = {"action_status": "completed", "data": {}}
    plugin._run_cleanup(manager, "job-1", True)
    return orphan.exists(), manager.update_job.call_args.args[1]["result"]["data"]


def test_which_files_hold(app_home: Path) -> None:
    for label, content in HELD:
        path = _settings(app_home, content)
        initialize_config(str(app_home))
        reason = deletion_hold_reason()
        _check(reason is not None and str(path) in reason, f"held: {label} ({reason})")
    path = _settings(app_home, None)
    path.mkdir()
    initialize_config(str(app_home))
    _check(str(path) in (deletion_hold_reason() or ""), "held: cannot be opened")
    path.rmdir()
    initialize_config(str(app_home))
    _check(deletion_hold_reason() is None, "not held: no file")
    for content in GOOD:
        _settings(app_home, content)
        initialize_config(str(app_home))
        _check(deletion_hold_reason() is None, f"not held: {content.decode()}")


def test_nothing_is_deleted_until_repaired(app_home: Path) -> None:
    old_log = _aged(app_home / "data" / "logs" / "old.log")
    _settings(app_home, BROKEN)
    _check(_start(app_home) == [0] and old_log.exists(), "the start keeps the old log and rotates nothing away")
    reason = deletion_hold_reason()
    main_log = "".join(path.read_text() for path in (app_home / "data" / "logs").glob("*.log"))
    _check(reason is not None and "The clean-ups of old records, log files and stored files delete nothing until the file is repaired and the solet is restarted." in reason and reason in main_log, "the narrower sentence is in the log")
    _check(_asked_schedules() == 0, "no clean-up schedule is asked for")
    _check_verbs_hold(app_home, old_log, reason)

    _settings(app_home, b"{}")
    _check(_start(app_home) == [5] and not old_log.exists(), "after the repair the start deletes the old log and rotates")
    _check(_asked_schedules() == len(CLEANUP_SCHEDULES), "after the repair the schedules are asked for")
    kept, report = _blob_cleanup(app_home)
    _check(not kept and "deletion_held" not in report, "after the repair the blob clean-up removes the orphan")
    _check(_health()["deletion_held"] is None, "health says null")


def _check_verbs_hold(app_home: Path, old_log: Path, reason: str | None) -> None:
    plugin: Any = object.__new__(PlatformHealthPlugin)
    plugin._active = True
    plugin._operation_jobs = _InlineJobs()
    plugin.orchestrator_ref = Mock()
    data = plugin.compact_logs({}, {})["data"]
    _check(data == {"skipped": reason} and old_log.exists(), f"compact_logs deletes nothing (got {data})")
    data = plugin.delete_old_records({"confirm": True}, {})["data"]
    _check(data == {"status": "held", "reason": reason} and not plugin.orchestrator_ref.mock_calls, f"delete_old_records calls nothing (got {data})")

    kept, report = _blob_cleanup(app_home)
    _check(kept and report["deletion_held"] == reason and report["eligible"] == 1, f"the blob clean-up keeps the orphan (got {report})")

    body = _health()
    _check(body["status"] == "healthy" and body["deletion_held"] == reason, "health stays healthy and says why")


def main() -> int:
    print("=== unreadable_framework_settings_smoke ===")
    _check(set(CLEANUP_NAMES) == set(CLEANUP_SCHEDULES), "the names are the keys of CLEANUP_SCHEDULES")
    real_service_dir = service_logs.SERVICE_LOG_DIR
    for test in (test_which_files_hold, test_nothing_is_deleted_until_repaired):
        with tempfile.TemporaryDirectory() as tmp:
            service_logs.SERVICE_LOG_DIR = Path(tmp) / "service-logs"
            try:
                test(Path(tmp) / "app")
            finally:
                service_logs.SERVICE_LOG_DIR = real_service_dir
    print(f"\n{len(_failed)} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
