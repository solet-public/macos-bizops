#!/usr/bin/env python3
"""Exercise the managed Claude launch with a private tmux server and owned tools."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tmux_adapter_smoke import _stub_worker_hook_files

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))

from agent_messaging_plugin import solet_cli  # noqa: E402
from agent_messaging_plugin.session_hosts import HostCannotSpawnError  # noqa: E402
from agent_messaging_plugin.solet_cli import (  # noqa: E402
    managed_worker_path,
    postgres_bin_directories,  # noqa: E402
    resolve_solet_bin,
)
from agent_messaging_plugin.tmux_adapter import TmuxHostDriver  # noqa: E402

_AMBIENT_PATHS = (
    "/forbidden-one:/usr/bin:/bin:/forbidden-two",
    "/forbidden-two:/bin:/usr/bin:/forbidden-one",
)
_SHELL_ENTRY_PATH = "/shell-entry-sentinel:/usr/bin:/bin"
_TOOL_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/sbin",
    *postgres_bin_directories(),
)
_SOLET = "lanepathsmoke"
_LABEL = "lane-path-smoke"
_INSTANCE_ID = "agi-lane-path-smoke"
_SESSION_ID = f"ases-{_INSTANCE_ID}"
_IDENTITY = '"$PATH" "$SOLET_NAME" "$AGENT_IDENTITY" "$AGENT_INSTANCE_ID" "$AGENT_SESSION_ID" "$AGENT_SESSION_LABEL" "$AGENT_WAKE_CLI"'


def _executable(path: Path, script: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)
    return str(path)


def _owned_tools(root: Path) -> tuple[str, str, str]:
    release = root / "rel-20261129-fixture"
    bin_dir = release / "venv" / "bin"
    bridge = _executable(
        bin_dir / "solet-bridge",
        f"""if [ "$1" = watch ]; then
    printf '%s\\n' {_IDENTITY} "$@" end > {shlex.quote(str(root / "watch"))}
fi""",
    )
    (bin_dir / "python3").symlink_to(sys.executable)
    pointer = root / "current"
    pointer.symlink_to(release, target_is_directory=True)
    python = str(bin_dir / "python3")
    stable_bridge = str(pointer / "venv" / "bin" / "solet-bridge")
    assert resolve_solet_bin(bridge, python_executable=python) == stable_bridge
    return bridge, python, stable_bridge


def _wait_for_probe(path: Path) -> list[str]:
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        lines = path.read_text().splitlines() if path.exists() else []
        if lines and lines[-1] == "end":
            return lines[:-1]
        time.sleep(0.05)
    raise AssertionError(f"private tmux probe did not finish writing {path.name}")


def _probe_spawn(tmux: str, root: Path, ambient_path: str) -> tuple[str, str, list[str], list[str], str]:
    root.mkdir()
    socket = root / "sock"
    prefix = [tmux, "-S", str(socket), "-f", "/dev/null"]
    env = {key: value for key, value in os.environ.items() if key not in {"TMUX", "TMUX_PANE"}}
    env.update(PATH=ambient_path, SOLET_NAME=_SOLET)
    pairs: list[str] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "new-session":
            pairs.extend(value for value in argv if value.startswith("PATH="))
            entry = shlex.quote(str(root / "entry"))
            argv = [
                *argv[:-1],
                f'export PATH={_SHELL_ENTRY_PATH}; printf "%s\\n" "$PATH" > {entry}; {argv[-1]}',
            ]
        return subprocess.run([*prefix, *argv[1:]], env=env, check=False, **kwargs)  # noqa: S603

    bridge, python, stable_bridge = _owned_tools(root)
    runtime = _executable(
        root / "runtime" / "claude",
        f"""printf '%s\\n' {_IDENTITY} "$(command -v solet-bridge)" "$(command -v python3)" "$(python3 -c 'print(6 * 7)')" end > {shlex.quote(str(root / "child"))}
/bin/sleep 30""",
    )
    _stub_worker_hook_files(root)
    try:
        with patch.dict(os.environ, {"PATH": ambient_path, "SOLET_NAME": _SOLET}):
            driver = TmuxHostDriver(
                tmux_bin=tmux,
                claude_bin=runtime,
                solet_bin=bridge,
                python_executable=python,
                cwd=root,
                permission_mode="default",
                run_fn=run,
            )
            driver.spawn(
                {
                    "agent_instance_id": _INSTANCE_ID,
                    "label": _LABEL,
                    "provider_env": {"CLAUDE_CODE_USE_BEDROCK": "1"},
                }
            )
        (session_path,) = pairs
        child = _wait_for_probe(root / "child")
        expected_path = os.pathsep.join(
            (
                str(Path(stable_bridge).parent),
                str(Path(runtime).parent),
                "/usr/bin",
                "/bin",
                *_TOOL_DIRS,
            )
        )
        assert child[0] == expected_path, f"bounded child PATH: got {child[0]!r}, want {expected_path!r}"
        watch = _wait_for_probe(root / "watch")
        entry_path = (root / "entry").read_text().strip()
        identity = [_SOLET, "claude_code", _INSTANCE_ID, _SESSION_ID, _LABEL, stable_bridge]
        assert entry_path == _SHELL_ENTRY_PATH
        assert child[1:7] == watch[1:7] == identity
        assert child[7:] == [stable_bridge, str(Path(stable_bridge).with_name("python3")), "42"]
        assert watch[7:11] == ["watch", "--agent-id", "claude_code", "--no-claim"]
        return expected_path, session_path.removeprefix("PATH="), child, watch, entry_path
    finally:
        subprocess.run([*prefix, "kill-server"], env=env, capture_output=True, timeout=10, check=False)  # noqa: S603


def test_bounded_path_at_real_pane_exec() -> None:
    tmux = shutil.which("tmux")
    if tmux is None:
        print("SKIP: private tmux proof requires an installed tmux binary")
        return
    with tempfile.TemporaryDirectory(prefix="lp-", dir="/tmp") as tmp:  # noqa: S108 -- short AF_UNIX socket path
        results = [_probe_spawn(tmux, Path(tmp) / str(index), ambient) for index, ambient in enumerate(_AMBIENT_PATHS)]
    for ambient, (expected, session, child, watch, entry_path) in zip(_AMBIENT_PATHS, results, strict=True):
        assert session == watch[0] == expected
        print(
            f"T1_OK ambient={ambient} shell_entry={entry_path} path={child[0]} identity={'|'.join(child[1:7])} bridge={child[7]} python={child[8]} probe={child[9]}",
            flush=True,
        )


def test_path_separator_in_directory() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bridge, python, stable_bridge = _owned_tools(root)
        runtime = _executable(root / f"bad{os.pathsep}runtime" / "claude", "exit 0")
        assert Path(runtime).is_file() and os.access(runtime, os.X_OK)
        try:
            managed_worker_path(stable_bridge, runtime)
        except ValueError as exc:
            assert runtime not in str(exc) and "directory contains PATH separator" in str(exc)
        else:
            raise AssertionError("path_separator_in_directory: helper accepted a PATH separator")

        calls: list[list[str]] = []

        def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "tmux 3.7b", "")

        driver = TmuxHostDriver(
            tmux_bin="/bin/sh",
            claude_bin=runtime,
            solet_bin=bridge,
            python_executable=python,
            cwd=root,
            solet_name=_SOLET,
            permission_mode="default",
            run_fn=run,
        )
        try:
            driver.spawn({"agent_instance_id": _INSTANCE_ID})
        except HostCannotSpawnError as exc:
            assert runtime not in str(exc) and "directory contains PATH separator" in str(exc) and not calls, (exc, calls)
        else:
            raise AssertionError("path_separator_in_directory: spawn accepted a PATH separator")


def test_path_precedence_and_deduplication() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _, _, stable_bridge = _owned_tools(root)
        runtime = _executable(root / "runtime" / "claude", "exit 0")
        node = _executable(root / "runtime" / "node", "exit 0")
        path = managed_worker_path(stable_bridge, runtime, platform_tools=(node, stable_bridge))
        entries = path.split(os.pathsep)
        assert entries == [
            str(Path(stable_bridge).parent),
            str(Path(runtime).parent),
            "/usr/bin",
            "/bin",
            *_TOOL_DIRS,
        ]
        assert shutil.which("node", path=path) == node
        assert len(entries) == len(set(entries)) and all(entries)


def test_serving_port_is_the_solets_recorded_one() -> None:
    with tempfile.TemporaryDirectory() as folder:
        record = Path(folder) / ".ananta" / "runtime" / "orchid.postgres_server.json"
        record.parent.mkdir(parents=True)
        with patch.object(Path, "home", return_value=Path(folder)), patch.dict(os.environ, {"SOLET_NAME": "orchid"}):
            assert solet_cli._solet_postgres_port() == "5432"
            record.write_text('{"port": 5433}')
            assert solet_cli._solet_postgres_port() == "5433"


def main() -> int:
    test_serving_port_is_the_solets_recorded_one()
    test_bounded_path_at_real_pane_exec()
    test_path_separator_in_directory()
    test_path_precedence_and_deduplication()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
