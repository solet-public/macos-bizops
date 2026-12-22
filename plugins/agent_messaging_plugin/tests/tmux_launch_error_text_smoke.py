#!/usr/bin/env python3
"""Records-only smoke: a fault from a tmux call never stores or logs a launch value.

A tmux argv carries the launch's provider environment, first turn and workspace
path, and a send-keys argv carries the dispatched message. ``str()`` of a
``TimeoutExpired`` repeats the argv, and a traceback prints a chained exception.
Each fault here carries marker values; none may reach the error text, the error's
traceback, or any record the plugin logs. Covered: the tmux spawn (the new-session
call and the server capability setup) and the Codex driver (its new-session call
and its send-keys channel).

A fake ``run_fn`` only; no real tmux. Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/tmux_launch_error_text_smoke.py
"""

from __future__ import annotations

import contextlib
import logging
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Callable, Generator
from functools import partial
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))

from agent_messaging_plugin.codex_tmux import CodexTmuxHostDriver  # noqa: E402
from agent_messaging_plugin.headless_adapter import _WORKER_INJECTED_HOOK_FILENAMES  # noqa: E402
from agent_messaging_plugin.session_hosts import DriverChannelSendError, HostCannotSpawnError  # noqa: E402
from agent_messaging_plugin.tmux_adapter import TmuxHostDriver  # noqa: E402

SECRET = "LAUNCHSECRET-7e21c0de"
FIRST_TURN = "LAUNCHFIRSTTURN-4c09a1f2"
WORKSPACE_LEAF = "LAUNCHWORKSPACE-9b13e7aa"
DISPATCHED = "LAUNCHDISPATCH-d41f08c2"

_passed = 0
_failed: list[str] = []


class _FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "tmux 3.7b\n", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _executable(path: Path, name: str) -> str:
    path.mkdir(parents=True, exist_ok=True)
    target = path / name
    target.write_text("#!/bin/sh\nexit 0\n")
    target.chmod(0o755)
    return str(target)


def _tmux_driver(root: Path, run_fn: Callable[..., Any]) -> TmuxHostDriver:
    mcp_config = root / ".mcp.json"
    mcp_config.write_text("{}")
    hooks_dir = root / ".claude" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for name in _WORKER_INJECTED_HOOK_FILENAMES:
        (hooks_dir / name).write_text("#!/usr/bin/env python3\n")
    return TmuxHostDriver(
        tmux_bin=_executable(root, "fake-tmux"),
        claude_bin=_executable(root, "fake-claude"),
        solet_name="testhom",
        solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
        permission_mode="bypassPermissions",
        mcp_config_path=mcp_config,
        cwd=root,
        python_executable=str(root / "venv" / "bin" / "python3"),
        sleep_fn=lambda _seconds: None,
        run_fn=run_fn,
    )


def _codex_driver(root: Path, run_fn: Callable[..., Any]) -> CodexTmuxHostDriver:
    codex_home = root / "codex-home"
    codex_home.mkdir()
    return CodexTmuxHostDriver(
        codex_bin=_executable(root, "codex"),
        tmux_bin=_executable(root, "tmux"),
        solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
        solet_name="testhom",
        codex_home=codex_home,
        cwd=root,
        python_executable=str(root / "venv" / "bin" / "python3"),
        run_fn=run_fn,
    )


def _fault_run_fn(fault_verb: str, make_fault: Callable[[list[str]], BaseException]) -> Callable[..., _FakeCompleted]:
    """Every tmux call succeeds except the first whose argv names ``fault_verb``, which raises."""

    def run_fn(cmd: list[str], **_kwargs: Any) -> _FakeCompleted:
        if fault_verb in cmd:
            raise make_fault(cmd)
        return _FakeCompleted()

    return run_fn


@contextlib.contextmanager
def _captured_plugin_log_text() -> Generator[list[str]]:
    """Every record the plugin logs, rendered as a log file shows it: message and any traceback."""
    texts: list[str] = []
    formatter = logging.Formatter()

    class _Sink(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            texts.append(formatter.format(record))

    target = logging.getLogger("agent_messaging_plugin")
    previous = target.level
    sink = _Sink(level=logging.DEBUG)
    target.addHandler(sink)
    target.setLevel(logging.DEBUG)
    try:
        yield texts
    finally:
        target.removeHandler(sink)
        target.setLevel(previous)


def _raised_by(call: Callable[[], object], error_type: type[Exception]) -> Exception | None:
    try:
        call()
    except error_type as exc:
        return exc
    return None


def _check_fault(
    label: str,
    raised: Exception | None,
    logs: list[str],
    markers: tuple[tuple[str, str], ...],
    type_name: str,
    seconds: str,
) -> None:
    _check(raised is not None, f"{label}: the call raises its error")
    if raised is None:
        return
    text = str(raised)
    for surface, surface_text in (
        ("error text", text),
        ("traceback", "".join(traceback.format_exception(raised))),
        ("log records", "".join(logs)),
    ):
        for marker_name, marker in markers:
            _check(marker not in surface_text, f"{label}: the {marker_name} is absent from the {surface}")
    _check(type_name in text, f"{label}: the error text names {type_name}")
    if seconds:
        _check(f"{seconds}s" in text, f"{label}: the error text names the timeout ({seconds}s)")


def _timeout(cmd: list[str], seconds: int) -> BaseException:
    return subprocess.TimeoutExpired(cmd=cmd, timeout=seconds)


def _os_error(text: str) -> Callable[[list[str]], BaseException]:
    return lambda _cmd: OSError(text)


def test_tmux_spawn_faults_carry_no_launch_value() -> None:
    markers = (("provider secret", SECRET), ("first turn", FIRST_TURN), ("workspace path", WORKSPACE_LEAF))
    leak = f"{SECRET} {FIRST_TURN} {WORKSPACE_LEAF}"
    cases: list[tuple[str, str, Callable[[list[str]], BaseException], str, str]] = [
        ("spawn new-session timeout", "new-session", lambda cmd: _timeout(cmd, 15), "TimeoutExpired", "15"),
        ("spawn new-session OSError", "new-session", _os_error(f"exec failed: {leak}"), "OSError", ""),
        ("spawn capability setup OSError", "set", _os_error(f"set failed: {leak}"), "OSError", ""),
        ("spawn capability setup timeout", "set", lambda cmd: _timeout(cmd, 5), "TimeoutExpired", "5"),
    ]
    for label, fault_verb, make_fault, type_name, seconds in cases:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / WORKSPACE_LEAF
            workspace.mkdir()
            driver = _tmux_driver(root, _fault_run_fn(fault_verb, make_fault))
            spec = {
                "agent_instance_id": "agi-launch-fault",
                "provider_env": {"ANTHROPIC_BASE_URL": f"https://{SECRET}.example.invalid"},
                "first_turn": FIRST_TURN,
                "workspace": str(workspace),
            }
            with _captured_plugin_log_text() as logs:
                raised = _raised_by(partial(driver.spawn, spec), HostCannotSpawnError)
        _check_fault(label, raised, logs, markers, type_name, seconds)


def test_codex_new_session_fault_carries_no_launch_value() -> None:
    markers = (("provider secret", SECRET), ("first turn", FIRST_TURN), ("workspace path", WORKSPACE_LEAF))
    leak = f"{SECRET} {FIRST_TURN} {WORKSPACE_LEAF}"
    cases: list[tuple[str, Callable[[list[str]], BaseException], str, str]] = [
        ("codex new-session timeout", lambda cmd: _timeout(cmd, 15), "TimeoutExpired", "15"),
        ("codex new-session OSError", _os_error(f"exec failed: {leak}"), "OSError", ""),
    ]
    for label, make_fault, type_name, seconds in cases:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / WORKSPACE_LEAF
            workspace.mkdir()
            driver = _codex_driver(root, _fault_run_fn("new-session", make_fault))
            new_session_cmd = [
                _executable(root, "tmux"),
                "new-session",
                "-d",
                "-s",
                "fleet-testhom-codex",
                "-e",
                f"PATH=/opt/bin:{SECRET}",
                "-c",
                str(workspace),
                "/bin/sh",
                "-c",
                f"echo {FIRST_TURN}",
            ]
            with _captured_plugin_log_text() as logs:
                raised = _raised_by(partial(driver._launch_tmux, new_session_cmd), HostCannotSpawnError)  # noqa: SLF001
        _check_fault(label, raised, logs, markers, type_name, seconds)


def test_codex_send_keys_fault_carries_no_dispatched_text() -> None:
    markers = (("dispatched message", DISPATCHED), ("provider secret", SECRET))
    leak = f"{DISPATCHED} {SECRET}"
    cases: list[tuple[str, Callable[[list[str]], BaseException], str, str]] = [
        ("codex send-keys timeout", lambda cmd: _timeout(cmd, 10), "TimeoutExpired", "10"),
        ("codex send-keys OSError", _os_error(f"send failed: {leak}"), "OSError", ""),
    ]
    for label, make_fault, type_name, seconds in cases:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            driver = _codex_driver(root, _fault_run_fn("send-keys", make_fault))
            channel = driver.driver_channel("fleet-testhom-codex")
            if channel is None:
                _check(False, f"{label}: the codex driver channel is available for the fault")
                continue
            argv = [_executable(root, "tmux"), "send-keys", "-t", "fleet-testhom-codex", "-l", "--", leak]
            with _captured_plugin_log_text() as logs:
                raised = _raised_by(partial(channel._run, argv), DriverChannelSendError)  # noqa: SLF001
        _check_fault(label, raised, logs, markers, type_name, seconds)


def main() -> int:
    test_tmux_spawn_faults_carry_no_launch_value()
    test_codex_new_session_fault_carries_no_launch_value()
    test_codex_send_keys_fault_carries_no_dispatched_text()

    print()
    print(f"PASSED: {_passed}")
    print(f"FAILED: {len(_failed)}")
    for label in _failed:
        print(f"  - {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
