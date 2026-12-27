#!/usr/bin/env python3
"""Smoke: a stuck start names its step, ends, and leaves a started solet alone.

Each case runs ``ananta.cli.sync_main`` in a child process, with the real step
runner over made-up steps and with stages of a few seconds in place of 15 and 60
minutes.

Run with::

    .venv/bin/python3 ananta/tests/core/runtime/start_limit_smoke.py
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import os
import subprocess
import sys
import tempfile
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[4]
SOURCE = REPO_ROOT / "ananta" / "src"
sys.path.insert(0, str(SOURCE))

from ananta.core.orchestration import initialization_manager as manager  # noqa: E402
from ananta.core.orchestration.startup_sequence import StartupStep  # noqa: E402
from ananta.core.runtime import start_limit  # noqa: E402

from ananta import cli  # noqa: E402

LINE = "START STUCK: step "
_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


# ---------------------------------------------------------------- child process


def _stuck_function(_orchestrator: object) -> None:
    time.sleep(120)


def _holds_the_interpreter_lock(_orchestrator: object) -> None:
    ctypes.PyDLL(None).sleep(120)


def _fails(_orchestrator: object) -> None:
    raise RuntimeError("no such thing")


def _takes(seconds: float) -> Callable[[object], None]:
    return lambda _orchestrator: time.sleep(seconds)


# case -> (warn, stop, backstop, seconds the started solet serves, steps)
_CASES: dict[str, tuple[float, float, float, float, list[tuple[str, Callable[[object], None]]]]] = {
    "stuck": (1, 5, 3, 0, [("stuck_step", _stuck_function)]),
    "slow": (1, 30, 3, 0, [("slow_step", _takes(3))]),
    "moving": (3, 4, 1, 0, [(f"step_{n}", _takes(1.6)) for n in range(3)]),
    "served": (1, 2, 0.5, 4, [("quick_step", _takes(0))]),
    "failed": (30, 60, 3, 0, [("failing_step", _fails)]),
    "cleanup": (1, 2, 3, 0, [("failing_step", _fails)]),
    "lock": (1, 2, 1, 0, [("locked_step", _holds_the_interpreter_lock)]),
}


def _child(case: str, home: Path) -> None:
    warn, stop, backstop, serves, functions = _CASES[case]
    start_limit.WARN_SECONDS, start_limit.STOP_SECONDS, start_limit.BACKSTOP_SECONDS = warn, stop, backstop
    logging.basicConfig(filename=home / "log", level=logging.INFO)
    steps = [StartupStep(name, function, []) for name, function in functions]

    async def _serve() -> None:
        await asyncio.sleep(serves)

    def _components(_app_home: Path, _args: argparse.Namespace) -> Any:
        made = types.SimpleNamespace(plugin_manager=types.SimpleNamespace(plugins={}), run=_serve, sigterm_exit_code=0)
        manager.InitializationManager()._run_startup_sequence(made)  # type: ignore[arg-type]
        return logging.getLogger("child"), made

    def _stuck_cleanup(_orchestrator: object) -> None:
        time.sleep(120)

    cleanup = (lambda _orchestrator: None) if case == "failed" else _stuck_cleanup

    with (
        patch.object(manager, "STARTUP_SEQUENCE", steps),
        patch.object(manager.InitializationManager, "_stop_lifecycle_services_after_startup_failure", staticmethod(cleanup)),
        patch.object(cli, "parse_cli_arguments", argparse.Namespace),
        patch.object(cli, "_setup_environment_or_exit", lambda _args: home),
        patch.object(cli, "initialize_components_sync", _components),
        patch.object(cli, "emit_startup_diagnostic", lambda *_args: None),
    ):
        cli.sync_main()


# --------------------------------------------------------------- parent process


class _Run:
    """One case in a child process, with what it wrote."""

    def __init__(self, case: str, home: Path) -> None:
        self.home = home
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(SOURCE), os.environ.get("PYTHONPATH", "")]))
        with (home / "stderr").open("w") as stderr:
            self.process = subprocess.Popen([sys.executable, __file__, case, str(home)], env=env, stderr=stderr, stdout=subprocess.DEVNULL)

    def read(self, name: str) -> str:
        path = self.home / name
        return path.read_text(errors="replace") if path.exists() else ""

    def log(self) -> str:
        return self.read("log")

    def stacks(self) -> str:
        return self.read("data/logs/faulthandler_stacks.log")

    def lines(self, name: str) -> list[str]:
        return [line for line in self.read(name).splitlines() if LINE in line]

    def wait_for_line(self) -> bool:
        """True when the line is in both streams while the process still lives."""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and self.process.poll() is None:
            if self.lines("log") and self.lines("stderr"):
                return self.process.poll() is None
            time.sleep(0.05)
        return False

    def end(self) -> int | None:
        """The exit code, or None when the process did not end."""
        try:
            return self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            return None
        finally:
            self.process.kill()


def _case_stuck(run: _Run) -> None:
    _check(run.wait_for_line(), "stuck: the first stage names it while the process lives on")
    _check("step stuck_step " in "".join(run.lines("log")), "stuck: the log line names the step")
    _check("_stuck_function" in run.stacks(), "stuck: the stacks file holds the stuck function")
    _check(run.end() == 1, "stuck: the second stage ends the process with 1")
    for stream in ("log", "stderr"):
        lines = run.lines(stream)
        _check(len(lines) == 2 and "step stuck_step " in lines[1] and "stops" in lines[1], f"stuck: the {stream} names it again")


def _case_slow(run: _Run) -> None:
    _check(run.end() == 0, "slow: the start then completes as usual")
    _check(len(run.lines("log")) == 1, "slow: one line in the log")


def _case_moving(run: _Run) -> None:
    _check(run.end() == 0, "moving: steps longer together than the second stage start")
    _check(not run.lines("log") and not run.lines("stderr"), "moving: without a line")


def _case_served(run: _Run) -> None:
    _check(run.end() == 0, "served: the started solet lives on past the second stage")
    _check(not run.lines("log") and not run.lines("stderr"), "served: nothing is written")
    _check("most recent call first" not in run.stacks(), "served: no stacks are written")


def _cause_said_once(run: _Run, case: str) -> None:
    for stream in ("log", "stderr"):
        text = run.read(stream)
        _check(text.count("failing_step failed: no such thing") == 1, f"{case}: one header with step and cause in the {stream}")
        _check(text.count("Traceback (most") == 1 and text.count("RuntimeError: no such thing") == 1, f"{case}: one traceback, the first cause's, in the {stream}")


def _case_failed(run: _Run) -> None:
    _check(run.end() == 1, "failed: exit 1")
    _cause_said_once(run, "failed")


def _case_cleanup(run: _Run) -> None:
    _check(run.end() == 1, "cleanup: a clean-up that never returns is ended")
    lines = run.lines("log")
    _check(len(lines) == 2 and "step failing_step " in lines[1], "cleanup: under the failed step's name")
    _cause_said_once(run, "cleanup")


def _case_lock(run: _Run) -> None:
    started = time.monotonic()
    _check(run.end() == 1, "lock: a step that holds the interpreter lock is ended")
    _check(time.monotonic() - started < 60, "lock: before the C call returns")
    _check("Timeout (" in run.stacks(), "lock: by the faulthandler watchdog")


def main() -> int:
    print("=== start_limit_smoke ===")
    _check((start_limit.WARN_SECONDS, start_limit.STOP_SECONDS) == (900.0, 3600.0), "the stages are 15 and 60 minutes")
    for name, case in (
        ("stuck", _case_stuck),
        ("slow", _case_slow),
        ("moving", _case_moving),
        ("served", _case_served),
        ("failed", _case_failed),
        ("cleanup", _case_cleanup),
        ("lock", _case_lock),
    ):
        with tempfile.TemporaryDirectory() as folder:
            run = _Run(name, Path(folder))
            failures = len(_failed)
            try:
                case(run)
            finally:
                run.process.kill()
            if len(_failed) > failures:
                print(f"--- {name}: stderr ---\n{run.read('stderr')[-3000:]}")
    print(f"\n{_passed} passed, {len(_failed)} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    if len(sys.argv) == 3:
        _child(sys.argv[1], Path(sys.argv[2]))
    else:
        sys.exit(main())
