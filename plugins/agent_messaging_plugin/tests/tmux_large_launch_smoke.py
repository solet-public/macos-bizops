#!/usr/bin/env python3
"""Prove large tmux launches select stdin and preserve arguments."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from tmux_adapter_private_server_smoke import _private_tmux_server
from tmux_adapter_smoke import _configured_driver, _FakeCompleted


def test_boundary() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        calls: list[tuple[list[str], dict[str, Any]]] = []
        driver = _configured_driver(Path(tmp), run_fn=lambda argv, **kw: calls.append((argv, kw)) or _FakeCompleted())
        for size in (15999, 16000):
            calls.clear()
            command = [driver._tmux_bin, "new-session", ""]
            command[-1] = "x" * (size - sum(len(os.fsencode(arg)) + 1 for arg in command[1:]))
            driver._launch_new_session(command)
            expected = command if size == 15999 else [driver._tmux_bin, "start-server", ";", "source-file", "-"]
            assert len(calls) == 1 and calls[0][0] == expected, f"{size}: wrong first route"


def _real_launch(size: int) -> None:
    with tempfile.TemporaryDirectory() as tmp, _private_tmux_server(Path(tmp)) as tmux_bin:
        calls: list[tuple[list[str], dict[str, Any]]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append((argv, kwargs))
            return subprocess.run(argv, **kwargs, check=False)

        driver = _configured_driver(Path(tmp), run_fn=run)
        driver._tmux_bin = tmux_bin
        session = f"large-{size}"
        value = "quotes ' \" $; spaces\nUnicode 雪"
        command = [
            tmux_bin,
            "new-session",
            "-d",
            "-s",
            session,
            "-e",
            f"VALUE={value}",
            "-e",
            "PAD=",
            "sleep 30",
        ]
        packed = sum(len(os.fsencode(arg)) + 1 for arg in command[1:])
        command[-2] += "x" * (size - packed)
        assert sum(len(os.fsencode(arg)) + 1 for arg in command[1:]) == size
        driver._launch_new_session(command)
        assert len(calls) == 1 and calls[0][0] == [
            tmux_bin,
            "start-server",
            ";",
            "source-file",
            "-",
        ], f"{size}: wrong first route"
        assert shlex.split(calls[0][1]["input"]) == command[1:]
        live = subprocess.run(
            [tmux_bin, "has-session", "-t", f"={session}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert live.returncode == 0, f"{size}: exact session missing: {live.stderr}"
        env = subprocess.run(
            [tmux_bin, "show-environment", "-t", f"={session}", "VALUE"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert env.stdout == f"VALUE={value}\n", f"{size}: environment changed"
    assert not (Path(tmp) / "tmux.sock").exists(), "fixture did not clean up"


def test_real_16394() -> None:
    _real_launch(16394)


def test_real_18000() -> None:
    _real_launch(18000)


def main() -> int:
    if shutil.which("tmux") is None:
        print("SKIP: tmux unavailable")
        return 77
    test_boundary()
    test_real_16394()
    test_real_18000()
    print("PASS: boundary and both real tmux launches")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
