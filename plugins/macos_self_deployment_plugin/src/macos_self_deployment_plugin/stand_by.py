"""launchd's own process stands by for the serving colour and takes over from the installed release.

macOS watches only the process it started.  A blue-green swap ends that process
and leaves a colour nobody watches.  So the process of the start job, instead of
ending beside a live colour, becomes this module under the installed release's
Python: same process number, so launchd goes on watching it.  When the router
has had no active colour for longer than two heartbeat intervals it becomes
``ananta.cli`` of the installed release and is the solet again.  A solet with
the drain sentinel and no active colour was stopped on purpose.

Run as ``python -m macos_self_deployment_plugin.stand_by --app-home <profile>``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, NoReturn

from ananta.core.runtime import is_draining

from macos_self_deployment_plugin import runtime_paths, stale_runtime_cleanup
from macos_self_deployment_plugin.child_spawn import build_child_command
from macos_self_deployment_plugin.constants import (
    AUTOSTART_LABEL_PREFIX,
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    DEFAULT_SUPERVISOR_POLL_INTERVAL_SECONDS,
    ENV_SOLET_COLOR,
    ENV_SOLET_NAME,
    ENV_SOLET_RELEASE_ID,
    PLUGIN_NAME,
)
from macos_self_deployment_plugin.release_manager import (
    CODE_DIRNAME,
    CURRENT_LINK_NAME,
    RELEASES_ROOT_DEFAULT,
    VENV_DIRNAME,
    VERSION_FILENAME,
)

_LOG_TAG: Final[str] = f"{PLUGIN_NAME}.stand_by"
_MODULE: Final[str] = f"{PLUGIN_NAME}.stand_by"
_LAUNCHCTL: Final[str] = "/bin/launchctl"
_COMMAND_TIMEOUT_SECONDS: Final[float] = 30.0
_NO_COLOR_LIMIT_SECONDS: Final[float] = 2 * DEFAULT_HEARTBEAT_INTERVAL_SECONDS


def launchd_label(solet_name: str) -> str:
    return f"{AUTOSTART_LABEL_PREFIX}.{solet_name}"


def is_launchd_process(solet_name: str) -> bool:
    """True in the process launchd itself started for this solet's start job."""
    return os.getppid() == 1 and os.environ.get("XPC_SERVICE_NAME") == launchd_label(solet_name) and not os.environ.get(ENV_SOLET_COLOR)


def installed_release(solet_name: str) -> Path | None:
    """The release ``current`` names, when it has a Python to run."""
    current = Path(RELEASES_ROOT_DEFAULT).expanduser() / solet_name / CURRENT_LINK_NAME
    if not _release_python(current).exists():
        return None
    return current.resolve()


def _release_python(release: Path) -> Path:
    return release / VENV_DIRNAME / "bin" / "python3"


def replace_process(command: list[str]) -> NoReturn:
    """Become ``command`` under the same process number."""
    logging.shutdown()
    os.execv(command[0], command)


def _run_release(release: Path, app_home: Path) -> NoReturn:
    os.environ[ENV_SOLET_RELEASE_ID] = release.name
    replace_process(build_child_command(str(_release_python(release)), app_home))


def stand_by_if_launchd(solet_name: str) -> None:
    """In launchd's process, stand by under the installed release; otherwise return.

    A release built before this module existed cannot stand by: launchd would
    restart the failing command without end.
    """
    if not is_launchd_process(solet_name):
        return
    release = installed_release(solet_name)
    if release is None or not (release / CODE_DIRNAME / "plugins" / PLUGIN_NAME / "src" / PLUGIN_NAME / "stand_by.py").is_file():
        return
    replace_process([str(_release_python(release)), "-m", _MODULE, "--app-home", os.environ["APP_HOME"]])


def _installed_commit(release: Path) -> str:
    """The short ``git_sha`` of the release's ``VERSION``; ``""`` when unreadable."""
    try:
        record = json.loads((release / VERSION_FILENAME).read_text(encoding="utf-8"))
        return str(record["git_sha"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def _folder_commit(source_root: Path) -> str:
    """``git rev-parse HEAD`` of the working folder; ``""`` when git cannot say."""
    try:
        done = subprocess.run(
            ["git", "-C", str(source_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=_COMMAND_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip()


def run_installed_if_same_commit(solet_name: str, logger: logging.Logger) -> None:
    """At a start by launchd, run the installed release when the folder is at its commit.

    When they differ the folder's code goes on: after an update through the
    Manager the folder is newer than the release, and so is the database.
    """
    if os.environ.get(ENV_SOLET_RELEASE_ID) or not is_launchd_process(solet_name):
        return
    release = installed_release(solet_name)
    if release is None:
        return
    installed = _installed_commit(release)
    folder = _folder_commit(runtime_paths.resolve_project_root())
    if installed and folder.startswith(installed):
        _run_release(release, Path(os.environ["APP_HOME"]))
    logger.warning(
        "%s: the folder is at commit %r and the installed release %s at %r; starting the folder's code",
        _LOG_TAG,
        folder[:12],
        release.name,
        installed,
    )


def wait_until_no_color(
    *,
    status: Callable[[], dict[str, object] | None],
    draining: Callable[[], bool],
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> bool:
    """Wait while a colour serves. True: take over. False: stopped on purpose.

    A router that was itself restarted has no active colour until the next
    heartbeat, hence the two intervals.  No router at all is not evidence that
    the colour is gone.
    """
    absent_since: float | None = None
    while True:
        snapshot = status()
        if snapshot is not None and snapshot.get("active_color"):
            absent_since = None
        elif draining():
            return False
        elif snapshot is None:
            absent_since = None
        elif absent_since is None:
            absent_since = monotonic()
        elif monotonic() - absent_since > _NO_COLOR_LIMIT_SECONDS:
            return True
        sleep(DEFAULT_SUPERVISOR_POLL_INTERVAL_SECONDS)


def run_launchctl(command: list[str]) -> int:
    return subprocess.run(command, capture_output=True, check=False, timeout=_COMMAND_TIMEOUT_SECONDS).returncode


def start_job(
    solet_name: str,
    logger: logging.Logger,
    *,
    runner: Callable[[list[str]], int] | None = None,
) -> None:
    """Start the solet's launchd job if it is idle; a running job is left alone.

    A failure is one log line: the swap that asked has already happened.
    """
    if sys.platform != "darwin":
        return
    command = [_LAUNCHCTL, "kickstart", f"gui/{os.getuid()}/{launchd_label(solet_name)}"]
    try:
        code = (runner or run_launchctl)(command)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("%s: %s did not run: %s", _LOG_TAG, " ".join(command), exc)
        return
    if code != 0:
        logger.warning("%s: %s returned %d", _LOG_TAG, " ".join(command), code)


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(prog=_MODULE)
    parser.add_argument("--app-home", required=True, type=Path)
    app_home: Path = parser.parse_args(argv).app_home
    name = os.environ[ENV_SOLET_NAME]
    logger = logging.getLogger(_LOG_TAG)
    logger.info("%s: standing by for %s", _LOG_TAG, name)
    socket_path = runtime_paths.router_socket_path(name)
    take_over = wait_until_no_color(
        status=lambda: stale_runtime_cleanup.router_mgmt_status(socket_path),
        draining=lambda: is_draining(name),
        sleep=time.sleep,
        monotonic=time.monotonic,
    )
    if not take_over:
        logger.info("%s: %s was stopped on purpose; ending", _LOG_TAG, name)
        return 0
    release = installed_release(name)
    if release is None:
        logger.error("%s: no installed release for %s to take over from", _LOG_TAG, name)
        return 1
    logger.warning("%s: %s has no active colour; starting %s", _LOG_TAG, name, release.name)
    _run_release(release, app_home)


if __name__ == "__main__":
    sys.exit(main())
