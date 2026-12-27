"""Where the deployment plugin's runtime files and project tree are."""

from __future__ import annotations

import os
from pathlib import Path

from macos_self_deployment_plugin.constants import ROUTER_SOCKET_SUFFIX


def runtime_dir() -> Path:
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        return Path(xdg_runtime) / "ananta"
    return Path.home() / ".ananta" / "runtime"


def router_socket_path(solet_name: str) -> Path:
    return runtime_dir() / f"{solet_name}{ROUTER_SOCKET_SUFFIX}"


def resolve_project_root() -> Path:
    """Resolve the live working-tree root from ``APP_HOME`` — NOT ``__file__``.

    A release-spawned colour runs ``<release>/code/.../plugin.py``, so the
    historical ``Path(__file__).parents[4]`` walk resolved to
    ``<release>/code`` — a directory with NO ``.venv`` (the venv is the
    *sibling* ``<release>/venv``). The ReleaseManager snapshots
    ``source_root/.venv`` to clone the next release, so a release-to-release
    cutover from there fails outright. ``APP_HOME`` is the SHARED profile
    (``<repo>/profile``) for every spawned colour regardless of which
    release's code is executing (cli.py bakes ``--app-home`` → the env var,
    child_spawn always passes the shared profile), so its parent is always
    the live ``.venv``-bearing working tree the ReleaseManager and the
    autostart plist must point at. Mirrors
    ``swap_orchestrator._resolve_project_root``; fast-fails by returning the
    profile itself if the parent lacks a project marker.
    """
    app_home = Path(os.environ["APP_HOME"]).resolve()
    candidate = app_home.parent
    if (candidate / "pyproject.toml").is_file() or (candidate / "ananta").is_dir():
        return candidate
    return app_home
