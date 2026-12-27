"""The worker hooks' second way in: the coordination-hooks plugin.

A managed policy that allows only plugin hooks strips the hooks a host driver
injects through ``--settings``. The same hooks are registered by the
coordination-hooks plugin. A worker reads project settings only, so it does not
load a plugin the person installed for themselves unless its own settings
enable it.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from .coordination_receipt import receipt_finding

logger = logging.getLogger(__name__)

_PLUGIN: Final[str] = "coordination-hooks"
_GAUGE_HOOK: Final[str] = "rotation_due_watch.py"
# The two hooks a worker cannot do without; the plugin registers them since 0.8.0.
_WORKER_HOOKS: Final[tuple[str, ...]] = ("capture_session_mapping.py", "headless_tool_allowlist_gate.py")
_LIST_TIMEOUT_SECONDS: Final[int] = 20


@dataclass(frozen=True)
class WorkerHookPlugin:
    """One coordination-hooks copy that Claude loads, and the folder it runs from."""

    selector: str
    hooks_dir: Path


def worker_hook_paths(resolved: Mapping[str, Path], plugin: WorkerHookPlugin | None) -> Mapping[str, Path]:
    """``resolved``, or every hook at the plugin's copy, so the gauge names the copy that runs."""
    return resolved if plugin is None else {name: plugin.hooks_dir / name for name in resolved}


def worker_settings(settings_json: str, plugin: WorkerHookPlugin | None) -> str:
    """The worker's own settings, which enable the plugin when it carries the hooks."""
    return settings_json if plugin is None else json.dumps({**json.loads(settings_json), "enabledPlugins": {plugin.selector: True}})


def loaded_worker_hook_plugin(claude_bin: str, solet_name: str, *, run_fn: Callable[..., Any] = subprocess.run) -> WorkerHookPlugin | None:
    """This solet's own copy, else another copy its receipt records; ``None`` when Claude loads neither."""
    own = f"{_PLUGIN}@{solet_name.replace('_', '-')}"
    copies = [copy for row in _plugin_rows(claude_bin, run_fn) if (copy := _loaded_copy(row)) is not None]
    for copy in copies:
        if copy.selector == own:
            return copy
    return next((copy for copy in copies if receipt_finding(solet_name, copy.hooks_dir / _GAUGE_HOOK) is None), None)


def _plugin_rows(claude_bin: str, run_fn: Callable[..., Any]) -> list[dict[str, Any]]:
    try:
        listed = run_fn([claude_bin, "plugin", "list", "--json"], capture_output=True, text=True, timeout=_LIST_TIMEOUT_SECONDS, check=True)
        rows = json.loads(listed.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.warning("claude plugin list gave no answer (%s); no plugin is taken as loaded", type(exc).__name__)
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _loaded_copy(row: Mapping[str, Any]) -> WorkerHookPlugin | None:
    """The row's copy when Claude loaded it and it registers the worker hooks.

    Claude lists a copy it refused as ``enabled`` with ``errors``. It runs a
    plugin of a folder marketplace from ``readFromFolder``.
    """
    selector = str(row.get("id") or "")
    root = row.get("readFromFolder") or row.get("installPath")
    if not selector.startswith(f"{_PLUGIN}@") or row.get("enabled") is not True or row.get("errors") or not isinstance(root, str):
        return None
    hooks_dir = Path(root) / "hooks"
    try:
        manifest = (hooks_dir / "hooks.json").read_text(encoding="utf-8")
    except OSError:
        return None
    return WorkerHookPlugin(selector, hooks_dir) if all(name in manifest for name in _WORKER_HOOKS) else None
