#!/usr/bin/env python3
"""Smoke: a solet asks for its clean-up schedules at its start (no pytest, no database).

Run:
    .venv/bin/python3 ananta/tests/core/actions/cleanup_schedules_start_smoke.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from ananta.core.config.config_manager import initialize_config  # noqa: E402
from ananta.core.starting_actions import CLEANUP_SCHEDULES, StartingActions  # noqa: E402

LOGS = CLEANUP_SCHEDULES["log_compaction"]
OTHER = "plugin::agent_messaging_plugin::start_interface"

_failed: list[str] = []


def _check(condition: bool, label: str) -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        _failed.append(label)


class _Factory:
    def __init__(self) -> None:
        self.submitted: list[str] = []

    def update_process_registry(self, _registry: object) -> None:
        """The start hands the registry over; nothing here reads it."""

    def submit_action_definition(self, action: dict[str, object], _context: object) -> str:
        self.submitted.append(str(action["process_key"]))
        return "ae-1"


def _start(file_keys: list[str], registered: list[str], settings: dict[str, object]) -> list[str]:
    """The process keys a start submits, with this start file, registry and settings."""
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config"
        (config / "plugins").mkdir(parents=True)
        (config / "starting_action_definitions.json").write_text(json.dumps([{"name": key, "process_key": key} for key in file_keys]))
        (config / "plugins" / "ananta.json").write_text(json.dumps(settings))
        initialize_config(tmp)
        factory = _Factory()
        StartingActions().initialize({}, tmp, factory, {"processes": {key: {} for key in registered}}, "sess-1", "flow-1")  # type: ignore[arg-type]
        return factory.submitted


def main() -> int:
    print("=== cleanup_schedules_start_smoke ===")
    every = list(CLEANUP_SCHEDULES.values())
    blobs = CLEANUP_SCHEDULES["blob_cleanup"]
    _check(_start([], [blobs], {}) == [blobs], "fresh install ensures only the blob schedule")
    _check(
        _start([OTHER, blobs], every, {}).count(blobs) == 1,
        "upgrade keeps one blob schedule request",
    )
    _check(
        blobs not in _start([], every, {"cleanup_schedules_off": ["blob_cleanup"]}),
        "blob opt-out survives startup",
    )
    _check(
        _start([OTHER], every, {}) == [OTHER, *every],
        "a start file without the entries still gives every clean-up schedule",
    )
    _check(
        _start([OTHER, LOGS], every, {}).count(LOGS) == 1,
        "a start file that names the entry asks for it once",
    )
    _check(
        LOGS not in _start([OTHER], every, {"cleanup_schedules_off": ["log_compaction"]}),
        "a schedule the owner turned off is not asked for",
    )
    _check(
        _start([OTHER], [], {}) == [OTHER],
        "a solet without the plugin starts, and asks for nothing it does not have",
    )
    print(f"\n{len(_failed)} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
