"""Regression smoke: a colourless process must not become a second live colour.

``launchctl load`` of the primary LaunchAgent while the blue-green router already
has a healthy active colour starts a second ``ananta.cli`` with no
``SOLET_COLOR``.  The plugin defaulted that process to blue, so it registered as
an inactive colour that never drained -- and, worse, its cold-start scrub deleted
the live active instance's socket and port files before it ever looked at the
router.  The production seam is ``MacosSelfDeploymentPlugin.check_start_before_database``.

Cases, with a scripted router, through the real ``check_start_before_database`` and
then ``prepare_for_readiness``, the order of a start (the re-install case calls
``prepare_for_readiness`` alone):

* live active colour, no ``SOLET_COLOR``  -> exit 0 (KeepAlive.SuccessfulExit=false
  must not relaunch it) and the live instance's runtime files are untouched;
* no router answering                     -> a genuine cold boot still proceeds;
* explicit ``SOLET_COLOR``                -> a swap candidate still proceeds;
* stale active binding that the router GC clears (crash relaunch) -> proceeds;
* a live plugin re-install (no start step) -> never exits;
* active binding whose heartbeat never advances and never clears -> fails loudly.

And what launchd's own process does (see ``stand_by``): beside a live colour it
stands by under the installed release; with no active colour it runs that
release when the working folder is at its commit.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator
from pathlib import Path
from types import ModuleType
from typing import NoReturn
from unittest.mock import patch

_PLUGIN_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_PLUGIN_SRC) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_SRC))

from macos_self_deployment_plugin import plugin as plugin_module  # noqa: E402
from macos_self_deployment_plugin import (  # noqa: E402
    runtime_paths,
    stale_runtime_cleanup,
    stand_by,
)

_NAME = "stray"
_LIVE_ID = "solet-green-live0001"
_LIVE_FILES = (f"{_NAME}.sock", f"{_NAME}.bridge.port", f"{_NAME}.rest.port")
_FAST_POLL_SECONDS = 0.005
_SHORT_WINDOW_SECONDS = 0.25


def _load_guard() -> ModuleType | None:
    """The guard module, or ``None`` before the fix exists (the RED run)."""
    try:
        return importlib.import_module("macos_self_deployment_plugin.stray_start_guard")
    except ImportError:
        return None


class ScriptedRouter:
    """A router whose ``status`` reply is a function of how often it was asked."""

    def __init__(
        self,
        *,
        answering: bool = True,
        active: bool = True,
        heartbeat_advances: bool = True,
        clears_after_calls: int | None = None,
    ) -> None:
        self.answering = answering
        self.active = active
        self.heartbeat_advances = heartbeat_advances
        self.clears_after_calls = clears_after_calls
        self.calls = 0

    def status(self, socket_path: Path) -> dict[str, object] | None:
        del socket_path
        self.calls += 1
        if not self.answering:
            return None
        cleared = self.clears_after_calls is not None and self.calls > self.clears_after_calls
        if not self.active or cleared:
            return {"active_color": None, "active_instance_id": None, "colors": [], "drain_entries": []}
        beat = 1000.0 + (self.calls * 10.0 if self.heartbeat_advances else 0.0)
        return {
            "active_color": "green",
            "active_instance_id": _LIVE_ID,
            "colors": [
                {
                    "color": "green",
                    "port": 8123,
                    "instance_id": _LIVE_ID,
                    "status": "active",
                    "last_heartbeat": beat,
                    "streamable_port": None,
                }
            ],
            "drain_entries": [],
        }


class _Replaced(BaseException):
    """Stands for the process becoming another command."""

    def __init__(self, command: list[str]) -> None:
        super().__init__(command)
        self.command = command


def _replace(command: list[str]) -> NoReturn:
    raise _Replaced(command)


class Outcome:
    def __init__(self) -> None:
        self.command: list[str] | None = None
        self.exit_code: int | None = None
        self.error: BaseException | None = None
        self.self_color: str = ""
        self.surviving_files: tuple[str, ...] = ()


@contextlib.contextmanager
def _scripted_runtime(
    router: ScriptedRouter,
    explicit_color: str | None,
    guard: ModuleType | None,
) -> Generator[Path]:
    """A temp runtime dir holding a live instance's files, with the router scripted."""
    with tempfile.TemporaryDirectory(prefix="stray-guard-") as temp_dir:
        runtime = Path(temp_dir) / ".ananta" / "runtime"
        runtime.mkdir(parents=True)
        for filename in _LIVE_FILES:
            (runtime / filename).write_text("live", encoding="utf-8")
        saved_env = {key: os.environ.get(key) for key in ("SOLET_NAME", "SOLET_COLOR", "SOLET_INSTANCE_ID")}
        saved = (
            stale_runtime_cleanup.runtime_dir,
            stale_runtime_cleanup.router_mgmt_status,
            plugin_module._wait_for_router_socket,
            runtime_paths.runtime_dir,
        )
        guard_saved = _patch_guard_timing(guard)
        try:
            stale_runtime_cleanup.runtime_dir = lambda: runtime
            stale_runtime_cleanup.router_mgmt_status = router.status  # type: ignore[assignment]
            plugin_module._wait_for_router_socket = lambda _path: None  # type: ignore[assignment]
            runtime_paths.runtime_dir = lambda: runtime  # type: ignore[assignment]
            os.environ["SOLET_NAME"] = _NAME
            os.environ.pop("SOLET_INSTANCE_ID", None)
            if explicit_color is None:
                os.environ.pop("SOLET_COLOR", None)
            else:
                os.environ["SOLET_COLOR"] = explicit_color
            yield runtime
        finally:
            (
                stale_runtime_cleanup.runtime_dir,
                stale_runtime_cleanup.router_mgmt_status,
                plugin_module._wait_for_router_socket,
                runtime_paths.runtime_dir,
            ) = saved
            _unpatch_guard_timing(guard, guard_saved)
            for key, value in saved_env.items():
                _restore_env(key, value)


def _build_plugin() -> plugin_module.MacosSelfDeploymentPlugin:
    instance = plugin_module.MacosSelfDeploymentPlugin()
    instance.releases.reconcile_releases = lambda: None  # type: ignore[method-assign]
    instance.set_ready = lambda: None  # type: ignore[method-assign]
    return instance


def _run(
    router: ScriptedRouter,
    *,
    explicit_color: str | None = None,
    reinstall: bool = False,
    guard: ModuleType | None,
) -> Outcome:
    outcome = Outcome()
    with _scripted_runtime(router, explicit_color, guard) as runtime:
        instance = _build_plugin()
        try:
            if not reinstall:
                instance.check_start_before_database()
            instance.prepare_for_readiness()
        except SystemExit as exc:
            outcome.exit_code = exc.code if isinstance(exc.code, int) else 1
        except _Replaced as exc:
            outcome.command = exc.command
        except Exception as exc:  # noqa: BLE001 -- the smoke records the failure mode
            outcome.error = exc
        outcome.self_color = instance.self_runtime.color
        outcome.surviving_files = tuple(f for f in _LIVE_FILES if (runtime / f).exists())
    return outcome


def _patch_guard_timing(guard: ModuleType | None) -> tuple[float, float] | None:
    if guard is None:
        return None
    previous = (guard.STRAY_GUARD_POLL_SECONDS, guard.STRAY_GUARD_WINDOW_SECONDS)
    guard.STRAY_GUARD_POLL_SECONDS = _FAST_POLL_SECONDS
    guard.STRAY_GUARD_WINDOW_SECONDS = _SHORT_WINDOW_SECONDS
    return previous


def _unpatch_guard_timing(guard: ModuleType | None, previous: tuple[float, float] | None) -> None:
    if guard is not None and previous is not None:
        guard.STRAY_GUARD_POLL_SECONDS, guard.STRAY_GUARD_WINDOW_SECONDS = previous


def _restore_env(name: str, previous: str | None) -> None:
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def _case_live_active_colour_exits_zero(guard: ModuleType | None) -> bool:
    outcome = _run(ScriptedRouter(), guard=guard)
    return outcome.exit_code == 0 and outcome.error is None and outcome.surviving_files == _LIVE_FILES and outcome.self_color == ""


def _case_no_router_still_boots(guard: ModuleType | None) -> bool:
    outcome = _run(ScriptedRouter(answering=False), guard=guard)
    return outcome.exit_code is None and outcome.error is None and outcome.self_color == "blue"


def _case_explicit_colour_still_boots(guard: ModuleType | None) -> bool:
    outcome = _run(ScriptedRouter(), explicit_color="blue", guard=guard)
    return outcome.exit_code is None and outcome.error is None and outcome.self_color == "blue"


def _case_stale_active_binding_boots_after_gc(guard: ModuleType | None) -> bool:
    router = ScriptedRouter(heartbeat_advances=False, clears_after_calls=3)
    outcome = _run(router, guard=guard)
    return outcome.exit_code is None and outcome.error is None and outcome.self_color == "blue"


def _case_reinstall_never_exits(guard: ModuleType | None) -> bool:
    outcome = _run(ScriptedRouter(), reinstall=True, guard=guard)
    return outcome.exit_code is None and outcome.error is None and outcome.self_color == "blue"


def _case_undecidable_binding_fails_loudly(guard: ModuleType | None) -> bool:
    outcome = _run(ScriptedRouter(heartbeat_advances=False), guard=guard)
    return outcome.exit_code is None and isinstance(outcome.error, RuntimeError)


class _Launchd:
    """A home with an installed release and a working folder, as launchd's process sees them."""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.folder = root / "folder"
        self.profile = self.folder / "profile"
        self.profile.mkdir(parents=True)
        (self.folder / "pyproject.toml").write_text("", encoding="utf-8")
        git = ["git", "-C", str(self.folder), "-c", "user.name=smoke", "-c", "user.email=smoke@example.invalid"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "--no-verify", "-m", "folder"], check=True)
        head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
        self.head = head.stdout.strip()

    def install(self, git_sha: str, *, with_stand_by: bool = True) -> Path:
        releases = self.home / ".ananta" / "releases" / _NAME
        release = releases / "rel-smoke"
        (release / "venv" / "bin").mkdir(parents=True)
        (release / "venv" / "bin" / "python3").write_text("", encoding="utf-8")
        package = release / "code" / "plugins" / "macos_self_deployment_plugin" / "src" / "macos_self_deployment_plugin"
        package.mkdir(parents=True)
        if with_stand_by:
            (package / "stand_by.py").write_text("", encoding="utf-8")
        (release / "VERSION").write_text(f'{{"git_sha": "{git_sha}"}}', encoding="utf-8")
        (releases / "current").symlink_to(release.name)
        return release.resolve()


@contextlib.contextmanager
def _as_launchd() -> Generator[_Launchd]:
    with tempfile.TemporaryDirectory(prefix="stray-launchd-") as temp_dir:
        world = _Launchd(Path(temp_dir))
        env = {"HOME": str(world.home), "APP_HOME": str(world.profile), "XPC_SERVICE_NAME": f"local.solet.{_NAME}"}
        with patch.dict(os.environ, env), patch.object(os, "getppid", return_value=1), patch.object(stand_by, "replace_process", _replace):
            os.environ.pop("SOLET_RELEASE_ID", None)
            yield world


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def _case_launchd_beside_live_colour_stands_by(guard: ModuleType | None) -> bool:
    with _as_launchd() as world:
        release = world.install("abc123456")
        outcome = _run(ScriptedRouter(), guard=guard)
        python = str(release / "venv" / "bin" / "python3")
        expected = [python, "-m", "macos_self_deployment_plugin.stand_by", "--app-home", str(world.profile)]
    return outcome.command == expected and outcome.surviving_files == _LIVE_FILES


def _case_launchd_without_release_exits_zero(guard: ModuleType | None) -> bool:
    with _as_launchd():
        outcome = _run(ScriptedRouter(), guard=guard)
    return outcome.exit_code == 0 and outcome.command is None


def _case_launchd_with_release_lacking_stand_by_exits_zero(guard: ModuleType | None) -> bool:
    with _as_launchd() as world:
        world.install("abc123456", with_stand_by=False)
        outcome = _run(ScriptedRouter(), guard=guard)
    return outcome.exit_code == 0 and outcome.command is None


def _case_launchd_with_colour_set_is_a_candidate(guard: ModuleType | None) -> bool:
    with _as_launchd() as world:
        world.install(world.head[:9])
        outcome = _run(ScriptedRouter(), explicit_color="blue", guard=guard)
    return outcome.command is None and outcome.exit_code is None and outcome.self_color == "blue"


def _case_launchd_same_commit_runs_the_release(guard: ModuleType | None) -> bool:
    with _as_launchd() as world:
        release = world.install(world.head[:9])
        outcome = _run(ScriptedRouter(active=False), guard=guard)
        python = str(release / "venv" / "bin" / "python3")
        expected = [python, "-m", "ananta.cli", "--app-home", str(world.profile)]
        release_id = os.environ.get("SOLET_RELEASE_ID")
    return outcome.command == expected and release_id == "rel-smoke"


def _case_launchd_other_commit_runs_the_folder(guard: ModuleType | None) -> bool:
    handler = _Lines()
    logger = logging.getLogger("macos_self_deployment_plugin")
    logger.addHandler(handler)
    try:
        with _as_launchd() as world:
            world.install("0000000ff")
            outcome = _run(ScriptedRouter(active=False), guard=guard)
    finally:
        logger.removeHandler(handler)
    named = any(world.head[:12] in line and "0000000ff" in line for line in handler.lines)
    return outcome.command is None and outcome.exit_code is None and outcome.self_color == "blue" and named


def _case_launchd_release_already_set_runs_on(guard: ModuleType | None) -> bool:
    with _as_launchd() as world:
        world.install(world.head[:9])
        os.environ["SOLET_RELEASE_ID"] = "rel-smoke"
        outcome = _run(ScriptedRouter(active=False), guard=guard)
    return outcome.command is None and outcome.self_color == "blue"


_CASES: tuple[tuple[str, Callable[[ModuleType | None], bool]], ...] = (
    ("live active colour, no SOLET_COLOR: exit 0, live files untouched", _case_live_active_colour_exits_zero),
    ("no router answering: cold boot proceeds", _case_no_router_still_boots),
    ("explicit SOLET_COLOR: candidate boot proceeds", _case_explicit_colour_still_boots),
    ("stale active binding cleared by router GC: crash relaunch proceeds", _case_stale_active_binding_boots_after_gc),
    ("live plugin re-install: never exits", _case_reinstall_never_exits),
    ("active binding that neither beats nor clears: fails loudly", _case_undecidable_binding_fails_loudly),
    ("launchd's process beside a live colour: stands by, live files untouched", _case_launchd_beside_live_colour_stands_by),
    ("launchd's process, no installed release: exit 0", _case_launchd_without_release_exits_zero),
    ("launchd's process, release without stand_by: exit 0", _case_launchd_with_release_lacking_stand_by_exits_zero),
    ("launchd's environment with SOLET_COLOR: candidate boot proceeds", _case_launchd_with_colour_set_is_a_candidate),
    ("launchd's process, folder at the release's commit: runs the release", _case_launchd_same_commit_runs_the_release),
    ("launchd's process, folder at another commit: folder's code, both logged", _case_launchd_other_commit_runs_the_folder),
    ("SOLET_RELEASE_ID set: not replaced again", _case_launchd_release_already_set_runs_on),
)


def main() -> int:
    guard = _load_guard()
    failures = 0
    for label, case in _CASES:
        passed = case(guard)
        failures += 0 if passed else 1
        print(f"{label}: {'PASS' if passed else 'FAIL'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
