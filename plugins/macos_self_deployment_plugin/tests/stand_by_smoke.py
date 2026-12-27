"""Smoke: launchd's process stands by for the active colour and takes over from the installed release.

Cases, through ``stand_by.main`` with a scripted router, clock and process
replacement: an active colour is waited for; a colour gone for less than two
heartbeat intervals is waited for; gone for longer, the installed release runs
``ananta.cli`` with the same profile; the drain sentinel with no colour ends
with 0 and with a colour waits; no router and no sentinel waits.  Then the
kickstart of the start job.  Nothing reaches launchd or replaces this process.

Run::

    .venv/bin/python3 plugins/macos_self_deployment_plugin/tests/stand_by_smoke.py
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "plugins" / "macos_self_deployment_plugin" / "src"))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from macos_self_deployment_plugin import stale_runtime_cleanup, stand_by  # noqa: E402

_NAME = "standing"
_PROFILE = "/nowhere/folder/profile"
_ACTIVE: dict[str, object] = {"active_color": "green"}
_NONE: dict[str, object] = {"active_color": None}


class _ScriptEnd(BaseException):
    """The script ran out while the process was still waiting."""


class _Replaced(BaseException):
    def __init__(self, command: list[str]) -> None:
        super().__init__(command)
        self.command = command


def _replace(command: list[str]) -> NoReturn:
    raise _Replaced(command)


class _Run:
    """One run of ``main``: a scripted router answer per poll, ten seconds apart."""

    def __init__(self, answers: list[dict[str, object] | None], *, draining: bool = False) -> None:
        self.answers = list(answers)
        self.draining = draining
        self.now = 0.0
        self.exit_code: int | None = None
        self.command: list[str] | None = None
        self.release_id: str | None = None
        self.release = Path()

    def status(self, socket_path: Path) -> dict[str, object] | None:
        del socket_path
        if not self.answers:
            raise _ScriptEnd
        return self.answers.pop(0)

    def sleep(self, seconds: float) -> None:
        del seconds
        self.now += 10.5

    @property
    def still_waiting(self) -> bool:
        return self.exit_code is None and self.command is None

    def start(self) -> _Run:
        with tempfile.TemporaryDirectory(prefix="stand-by-") as home:
            releases = Path(home) / ".ananta" / "releases" / _NAME
            release = releases / "rel-smoke"
            (release / "venv" / "bin").mkdir(parents=True)
            (release / "venv" / "bin" / "python3").write_text("", encoding="utf-8")
            (releases / "current").symlink_to(release.name)
            self.release = release.resolve()
            clock = SimpleNamespace(sleep=self.sleep, monotonic=lambda: self.now)
            with (
                patch.dict(os.environ, {"HOME": home, "SOLET_NAME": _NAME}),
                patch.object(stale_runtime_cleanup, "router_mgmt_status", self.status),
                patch.object(stand_by, "is_draining", lambda _name: self.draining),
                patch.object(stand_by, "replace_process", _replace),
                patch.object(stand_by, "time", clock),
            ):
                try:
                    self.exit_code = stand_by.main(["--app-home", _PROFILE])
                except _ScriptEnd:
                    pass
                except _Replaced as exc:
                    self.command = exc.command
                    self.release_id = os.environ.get("SOLET_RELEASE_ID")
        return self


def _case_active_colour_waits() -> bool:
    run = _Run([_ACTIVE] * 5).start()
    return run.still_waiting and not run.answers


def _case_short_gap_waits() -> bool:
    # Polls are 10.5 s apart: one gap of 10.5 s is under two intervals of 10 s.
    run = _Run([_NONE, _NONE, _ACTIVE, _NONE, _NONE, _ACTIVE]).start()
    return run.still_waiting and not run.answers


def _case_long_gap_takes_over() -> bool:
    run = _Run([_ACTIVE, _NONE, _NONE, _NONE]).start()
    python = str(run.release / "venv" / "bin" / "python3")
    return run.command == [python, "-m", "ananta.cli", "--app-home", _PROFILE] and run.release_id == "rel-smoke"


def _case_sentinel_without_colour_ends() -> bool:
    return all(_Run([answer], draining=True).start().exit_code == 0 for answer in (_NONE, None))


def _case_sentinel_with_colour_waits() -> bool:
    run = _Run([_ACTIVE] * 3, draining=True).start()
    return run.still_waiting and not run.answers


def _case_no_router_waits() -> bool:
    run = _Run([_NONE, None, None, None, _NONE]).start()
    return run.still_waiting and not run.answers


def _kickstart(code: int) -> tuple[list[list[str]], list[logging.LogRecord]]:
    commands: list[list[str]] = []
    records: list[logging.LogRecord] = []
    logger = logging.getLogger("stand_by_smoke.kickstart")
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logger.addHandler(handler)
    try:
        stand_by.start_job(_NAME, logger, runner=lambda command: commands.append(command) or code)
    finally:
        logger.removeHandler(handler)
    return commands, records


def _case_kickstart_command() -> bool:
    commands, records = _kickstart(0)
    return commands == [["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/local.solet.{_NAME}"]] and not records


def _case_return_code_113_is_one_line() -> bool:
    commands, records = _kickstart(113)
    return len(commands) == 1 and len(records) == 1 and records[0].levelno == logging.WARNING and "113" in records[0].getMessage()


_CASES: tuple[tuple[str, Callable[[], bool]], ...] = (
    ("an active colour: wait", _case_active_colour_waits),
    ("no colour for less than two intervals, then a colour: wait", _case_short_gap_waits),
    ("no colour for longer: the release runs ananta.cli, same profile", _case_long_gap_takes_over),
    ("sentinel and no colour: end with 0", _case_sentinel_without_colour_ends),
    ("sentinel and an active colour: wait", _case_sentinel_with_colour_waits),
    ("no router and no sentinel: wait", _case_no_router_waits),
    ("kickstart command, without -k", _case_kickstart_command),
    ("return code 113: one log line, no error", _case_return_code_113_is_one_line),
)


def main() -> int:
    failures = 0
    for label, case in _CASES:
        passed = case()
        failures += 0 if passed else 1
        print(f"{label}: {'PASS' if passed else 'FAIL'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
