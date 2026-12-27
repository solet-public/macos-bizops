#!/usr/bin/env python3
"""Launch admission, truthful stage failures, and shutdown."""

from __future__ import annotations

import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
for path in (ROOT / "ananta/src", ROOT / "plugins/agent_messaging_plugin/src", ROOT / "ananta/tests/core/actions", Path(__file__).parent):
    sys.path.insert(0, str(path))

from async_job_fixture_support import JobState  # noqa: E402
from session_launch_fixture_support import (  # noqa: E402
    dispatch,
    effect_patch,
    finish_fixture,
    parameters,
    plugin_fixture,
)
from session_launch_owner_probe_support import (  # noqa: E402
    _error_code,
    _launch_with_advisories,
    _owner_job,
    conflict_probes_owner_once,
    null_pid_terminal_owner_released,
    own_start_token_read_once,
)

from agent_messaging_plugin.session_launch_store import release_launch, reserve_launch  # noqa: E402


def worker_admission_failure() -> None:
    state = JobState()
    plugin = plugin_fixture(state)
    calls: list[str] = []
    with effect_patch("spawn_session", plugin, lambda *_args, **_kwargs: calls.append("host") or {}), patch.object(plugin._launch_jobs._executor, "submit", side_effect=RuntimeError("injected admission refusal")):
        refused = dispatch("spawn_session", plugin)
    assert refused["action_status"] != "completed" and calls == []
    assert state.rows["job"][0]["status"] == "error" and state.rows["session_launch_reservation"] == []
    manager = plugin._try_acquire_async_job_manager()
    assert manager.get_job_payload(state.rows["job"][0]["id"], "error")["data"]["payload"]["code"] == "launch_admission_failed"
    finish_fixture(plugin)
    print("PASS executor_admission_failure_persists_error_without_host_work")


def request_and_outcome_failure() -> None:
    state = JobState()
    plugin = plugin_fixture(state)
    state.fail_write = "job_payload"
    with effect_patch("spawn_session", plugin, lambda *_args, **_kwargs: {"forbidden": True}):
        failed = dispatch("spawn_session", plugin)
    assert failed["action_status"] != "completed" and not state.rows.get("job")
    assert state.rows["session_launch_reservation"] == []
    state.fail_write = ""

    def side_effect(*_args: object, **_kwargs: object) -> dict[str, Any]:
        state.fail_write = "job_payload"
        return {"agent_instance_id": "agi-effect-completed"}

    with effect_patch("spawn_session", plugin, side_effect):
        receipt = dispatch("spawn_session", plugin)
        plugin._launch_jobs.future.result(timeout=5)
    job_id = receipt["data"]["job_id"]
    assert state.rows["job"][0]["status"] == "processing"
    owner = dict(state.rows["session_launch_reservation"][0])
    assert owner["job_id"] == job_id
    release_launch(cast(Any, state), "wrong-owner", os.getpid())
    assert state.rows["session_launch_reservation"] == [owner]
    state.fail_write = ""
    plugin._launch_jobs.stop()
    plugin._launch_jobs.start()
    other = plugin_fixture(state)
    for competitor in (plugin, other):
        busy = dispatch("spawn_session", competitor)
        assert busy["error"]["code"] == "launch_busy" and busy["data"]["job_id"] == job_id
    assert len(state.rows["job"]) == 1
    finish_fixture(plugin)
    finish_fixture(other)
    print("PASS request_failure_releases, terminal_failure_retains_owner_across_restart_and_colors")


def _exited_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    return child.pid


def orphan_owner_released_on_next_launch() -> None:
    state = JobState()
    plugin = plugin_fixture(state)
    manager = plugin._try_acquire_async_job_manager()
    job_id = _owner_job(manager, "processing")
    orphan = {"resource_key": "session_launch", "operation_id": "orphan-op", "job_id": job_id}
    state.rows["session_launch_reservation"] = [{**orphan, "owner_pid": _exited_pid(), "owner_started": "fixture start"}]
    receipt, advisories = _launch_with_advisories(plugin)
    assert receipt["action_status"] == "completed", "orphan_reservation_must_not_block_launch"
    released = f"Launch reservation released: operation=orphan-op job={job_id} reason=dead_owner"
    assert released in advisories, "advisory_names_operation_and_job"
    assert state.rows["session_launch_reservation"] == []
    reserve_launch(cast(Any, state), "live-op", _owner_job(manager, "processing"))
    busy, _ = _launch_with_advisories(plugin)
    assert _error_code(busy) == "launch_busy", "live_owner_in_orphan_routine_must_refuse"
    finish_fixture(plugin)
    print("PASS orphan_owner_released_on_next_launch")


def terminal_owner_released_with_advisory() -> None:
    state = JobState()
    plugin = plugin_fixture(state)
    manager = plugin._try_acquire_async_job_manager()
    job_id = _owner_job(manager, "completed")
    reserve_launch(cast(Any, state), "terminal-op", job_id)
    receipt, advisories = _launch_with_advisories(plugin)
    assert receipt["action_status"] == "completed", "terminal_owner_must_release_with_advisory"
    assert f"Launch reservation released: operation=terminal-op job={job_id} reason=terminal_job" in advisories
    assert state.rows["session_launch_reservation"] == []
    finish_fixture(plugin)
    print("PASS terminal_owner_released_with_advisory")


def live_owner_still_refuses_launch() -> None:
    state = JobState()
    plugin = plugin_fixture(state)
    job_id = _owner_job(plugin._try_acquire_async_job_manager(), "processing")
    reserve_launch(cast(Any, state), "live-op", job_id)
    before = deepcopy(state.rows["session_launch_reservation"])
    busy, advisories = _launch_with_advisories(plugin)
    assert _error_code(busy) == "launch_busy" and busy["data"]["job_id"] == job_id, "live_owner_must_refuse"
    assert state.rows["session_launch_reservation"] == before and advisories == []
    finish_fixture(plugin)
    print("PASS live_owner_still_refuses_launch")


def legacy_null_pid_not_released() -> None:
    state = JobState()
    plugin = plugin_fixture(state)
    job_id = _owner_job(plugin._try_acquire_async_job_manager(), "processing")
    legacy = {"id": "slr-legacy", "resource_key": "session_launch", "operation_id": "legacy-op", "job_id": job_id}
    state.rows["session_launch_reservation"] = [dict(legacy)]
    busy, advisories = _launch_with_advisories(plugin)
    assert _error_code(busy) == "launch_busy", "legacy_null_pid_owner_must_refuse"
    assert state.rows["session_launch_reservation"] == [legacy]
    kept = f"Launch reservation kept: operation=legacy-op job={job_id} reason=owner_unproven"
    assert advisories == [kept], "legacy_owner_kept_with_advisory"
    finish_fixture(plugin)
    print("PASS legacy_null_pid_not_released")


def release_refuses_reused_owner_pid() -> None:
    state = JobState()
    reserve_launch(cast(Any, state), "owner-op", "owner-job")
    owner = deepcopy(state.rows["session_launch_reservation"])
    release_launch(cast(Any, state), "owner-op", _exited_pid())
    assert state.rows["session_launch_reservation"] == owner, "stale_owner_pid_release_must_not_delete"
    release_launch(cast(Any, state), "owner-op", os.getpid())
    assert state.rows["session_launch_reservation"] == []
    print("PASS release_refuses_reused_owner_pid")


def unregistered_runtime_host_pair_refused_before_any_job() -> None:
    """codex on the qualification host is a pair no driver serves: refused by name, with no job and no reservation."""
    state = JobState()
    plugin = plugin_fixture(state)
    calls: list[str] = []
    with effect_patch("spawn_session", plugin, lambda *_args, **_kwargs: calls.append("host") or {}):
        refused = dispatch("spawn_session", plugin, {**parameters("spawn_session"), "agent_runtime": "codex"})
    assert refused["action_status"] != "completed" and "host_mechanism_missing" in str(refused) and "codex" in str(refused), refused
    assert calls == []
    assert state.rows.get("job", []) == [] and state.rows.get("session_launch_reservation", []) == [], state.rows
    print("PASS unregistered_runtime_host_pair_refused_before_any_job")


def main() -> None:
    unregistered_runtime_host_pair_refused_before_any_job()
    worker_admission_failure()
    request_and_outcome_failure()
    orphan_owner_released_on_next_launch()
    terminal_owner_released_with_advisory()
    live_owner_still_refuses_launch()
    legacy_null_pid_not_released()
    release_refuses_reused_owner_pid()
    null_pid_terminal_owner_released()
    own_start_token_read_once()
    conflict_probes_owner_once()


if __name__ == "__main__":
    main()
