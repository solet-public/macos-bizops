#!/usr/bin/env python3
"""A worker's hooks under a company policy that allows only plugin hooks.

The policy strips the hooks a host driver injects. With a coordination-hooks
copy that Claude loads, the worker starts with that plugin enabled in its own
settings, and its gauge path names the copy that runs. Without one the start is
refused and the refusal names the plugin to install.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import headless_adapter_smoke as headless  # noqa: E402
import tmux_adapter_smoke as tmux  # noqa: E402

from agent_messaging_plugin import headless_adapter  # noqa: E402
from agent_messaging_plugin.session_hosts import HostCannotSpawnError  # noqa: E402
from agent_messaging_plugin.worker_hook_plugin import loaded_worker_hook_plugin  # noqa: E402

_GAUGE = "AGENT_CONTEXT_GAUGE_REPORTER_PATH"
_OWN = "coordination-hooks@testhom"


def _check(condition: object, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    print(f"PASS {label}")


def _copy(root: Path, name: str, *, manifest: str = "capture_session_mapping.py headless_tool_allowlist_gate.py") -> Path:
    hooks = root / name / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "hooks.json").write_text(manifest, encoding="utf-8")
    return hooks


def _list_plugins(binary: Path, rows: object) -> None:
    """The stub ``claude``: answers ``plugin list --json`` with ``rows``."""
    answer = binary.with_name("plugins.json")
    answer.write_text(json.dumps(rows), encoding="utf-8")
    binary.write_text(f"#!/bin/sh\n[ \"$1 $2 $3\" = 'plugin list --json' ] || exit 9\nexec cat '{answer}'\n", encoding="utf-8")
    binary.chmod(0o755)


def _list_plugins_once(binary: Path, rows: object) -> None:
    """The stub ``claude``: lists ``rows`` the first time and exits 1 after that."""
    _list_plugins(binary, rows)
    answer = binary.with_name("plugins.json")
    used = binary.with_name("plugins.used")
    used.unlink(missing_ok=True)
    binary.write_text(f"#!/bin/sh\n[ -e '{used}' ] && exit 1\n: > '{used}'\nexec cat '{answer}'\n", encoding="utf-8")


def _selection_cases(root: Path) -> None:
    binary = root / "claude"
    clone, cache, other = _copy(root, "clone"), _copy(root, "cache"), _copy(root, "other")
    row = {"id": _OWN, "enabled": True, "installPath": str(cache.parent)}

    def chosen(*rows: object) -> object:
        _list_plugins(binary, list(rows))
        found = loaded_worker_hook_plugin(str(binary), "testhom")
        return None if found is None else (found.selector, found.hooks_dir)

    _check(chosen(row) == (_OWN, cache), "the solet's own copy is taken")
    _check(chosen({**row, "readFromFolder": str(clone.parent)}) == (_OWN, clone), "a plugin of a folder marketplace counts where Claude runs it")
    _check(chosen({**row, "enabled": False}) is None, "a disabled copy is none")
    _check(chosen({**row, "errors": ["Marketplace 'testhom' is not in the allowed marketplace list"]}) is None, "a copy that Claude refused is none")
    _check(chosen({**row, "installPath": str(_copy(root, "old", manifest="wake_waiter.py").parent)}) is None, "a copy without the worker hooks is none")
    rehosted = {"id": "coordination-hooks@allowed", "enabled": True, "installPath": str(other.parent)}
    with patch("agent_messaging_plugin.worker_hook_plugin.receipt_finding", lambda _name, reporter: None if reporter.parent == other else "refused"):
        _check(chosen({**row, "errors": ["blocked"]}, rehosted) == ("coordination-hooks@allowed", other), "a re-hosted copy that the receipt records is taken")
        _check(chosen({**rehosted, "installPath": str(cache.parent)}) is None, "a foreign copy that the receipt does not record is none")
    binary.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    _check(loaded_worker_hook_plugin(str(binary), "testhom") is None, "a list that cannot be read proves nothing")


def _spawn(kind: str, root: Path) -> tuple[Any, Path, list[Any]]:
    calls: list[Any] = []
    if kind == "tmux":
        return tmux._configured_driver(root, run_fn=tmux._confirm_flow_run_fn(calls)), root / "fake-claude", calls  # noqa: SLF001

    def popen(cmd: list[str], **kwargs: Any) -> Any:
        calls.append((cmd, kwargs))
        raise OSError("the start itself is not under test")

    driver = headless._configured_driver(root, popen_fn=popen)  # noqa: SLF001
    return driver, Path(driver._claude_bin), calls  # noqa: SLF001


def _started_with(kind: str, calls: list[Any]) -> tuple[dict[str, Any], str]:
    """The worker's settings and its gauge path, as the start hands them over."""
    if kind == "headless":
        cmd, kwargs = calls[-1]
        return json.loads(cmd[cmd.index("--settings") + 1]), kwargs["env"][_GAUGE]
    call = next(c for c in calls if "new-session" in c)
    argv = tmux._extract_claude_argv_from_pane_command(call[-1])  # noqa: SLF001
    return json.loads(argv[argv.index("--settings") + 1]), next(part.split("=", 1)[1] for part in call if part.startswith(f"{_GAUGE}="))


def _attempt(kind: str, driver: Any, spec: dict[str, Any], calls: list[Any]) -> tuple[str, bool]:
    """The refusal or failure of one start, and whether it got as far as launching the worker."""
    before = len(calls)
    try:
        driver.spawn(spec)
        outcome = ""
    except (OSError, HostCannotSpawnError) as exc:
        outcome = str(exc)
    return outcome, any(kind == "headless" or "new-session" in call for call in calls[before:])


def _lost_plugin_cases(kind: str, driver: Any, binary: Path, calls: list[Any], hooks: Path) -> None:
    """The check before the start finds the plugin and the start's own look does not."""
    spec = {"agent_instance_id": "agi-policy", "brief": "b"}
    _list_plugins_once(binary, [{"id": _OWN, "enabled": True, "installPath": str(hooks.parent)}])
    refusal, launched = _attempt(kind, driver, spec, calls)
    _check(f"install and enable {_OWN}" in refusal and not launched, f"{kind}: a plugin that only the first look finds starts nothing: {refusal}")
    _list_plugins(binary, [])
    _, launched = _attempt(kind, driver, {**spec, "degraded_hooks_acknowledged": True}, calls)
    _check(launched and "enabledPlugins" not in _started_with(kind, calls[-1:] if kind == "headless" else [c for c in calls if "new-session" in c][-1:])[0], f"{kind}: the acknowledged degraded start launches without a plugin")


def _driver_cases(kind: str, root: Path) -> None:
    driver, binary, calls = _spawn(kind, root)
    hooks = _copy(root, "plugin")
    policy = headless._write_policy(root / "managed-settings.json", {"strictPluginOnlyCustomization": ["hooks"]})  # noqa: SLF001
    spec = {"agent_instance_id": "agi-policy", "brief": "b"}
    with patch.object(headless_adapter, "_MANAGED_SETTINGS_PATHS", (policy,)):
        _list_plugins(binary, [])
        try:
            driver.spawn(spec)
            refusal = ""
        except HostCannotSpawnError as exc:
            refusal = str(exc)
        _check(f"install and enable {_OWN}" in refusal and "not yet shipped" not in refusal and not any("new-session" in call for call in calls), f"{kind}: without the plugin the start is refused and names it: {refusal}")
        _list_plugins(binary, [{"id": _OWN, "enabled": True, "installPath": str(hooks.parent)}])
        _check(driver.verify_config(transport="watch") == [], f"{kind}: with the plugin the check before the start passes")
        try:
            driver.spawn(spec)
        except (OSError, HostCannotSpawnError) as exc:
            _check("subprocess.Popen raised" in str(exc), f"{kind}: the start reaches the program: {exc}")
        settings, gauge = _started_with(kind, calls)
        _check(settings["enabledPlugins"] == {_OWN: True}, f"{kind}: the worker's own settings enable the plugin")
        _check(gauge == str(hooks / "rotation_due_watch.py"), f"{kind}: the gauge path names the copy that runs")
        _lost_plugin_cases(kind, driver, binary, calls, hooks)
    free = root / "free"
    free.mkdir()
    driver, _, calls = _spawn(kind, free)
    with patch.object(headless_adapter, "_MANAGED_SETTINGS_PATHS", ()):
        try:
            driver.spawn(spec)
        except (OSError, HostCannotSpawnError) as exc:
            _check("subprocess.Popen raised" in str(exc), f"{kind}: the start reaches the program: {exc}")
        settings, gauge = _started_with(kind, calls)
        _check("enabledPlugins" not in settings and gauge != str(hooks / "rotation_due_watch.py"), f"{kind}: without such a policy nothing changes")


def main() -> int:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        _selection_cases(root)
        for kind in ("headless", "tmux"):
            (root / kind).mkdir()
            _driver_cases(kind, root / kind)
    print("worker_hook_plugin_smoke OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
