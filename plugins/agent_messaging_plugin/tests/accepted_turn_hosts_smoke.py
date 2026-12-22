#!/usr/bin/env python3
"""Exercise durable first-turn evidence on the four shipped hosts."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from codex_managed_session_smoke import _codex_home, _executable, _FakeClient
from generic_spawn_smoke import _install_driver
from headless_adapter_smoke import _configured_driver as _headless
from headless_adapter_smoke import _FakeProc
from native_session_supply_smoke import _instance, _read, _reply
from session_start_supply_smoke import _supply_fixture
from session_supply_start_smoke import _data, _ensure
from tmux_adapter_smoke import _configured_driver as _tmux
from tmux_adapter_smoke import _confirm_flow_run_fn

from agent_messaging_plugin.codex_app_server import CodexAppServerHostDriver
from agent_messaging_plugin.codex_tmux import CodexTmuxHostDriver
from agent_messaging_plugin.session_hosts import AcceptedTurnRecordingHost


class _ExitProc(_FakeProc):
    def __init__(self, pid: int) -> None:
        super().__init__(pid)
        self.exited = False

    def poll(self) -> int | None:
        return 0 if self.exited else None


def _tmux_runner(delegate: Any) -> Any:
    state = {"alive": True}

    def run(argv: list[str], **kwargs: Any) -> Any:
        if "kill-session" in argv:
            state["alive"] = False
        if "has-session" in argv:
            return SimpleNamespace(returncode=0 if state["alive"] else 1, stdout="", stderr="")
        return delegate(argv, **kwargs)

    return run


def _drivers(root: Path) -> list[Any]:
    root.mkdir(parents=True, exist_ok=True)
    claude_tmux = root / "ct"
    claude_tmux.mkdir()
    claude_headless = root / "ch"
    claude_headless.mkdir()
    codex = root / "cx"
    codex.mkdir()
    home = _codex_home(codex)
    common: dict[str, Any] = {
        "codex_bin": _executable(codex, "codex"),
        "solet_bin": _executable(codex / "venv" / "bin", "solet-bridge"),
        "solet_name": "testhom",
        "codex_home": home,
        "cwd": codex,
        "python_executable": str(codex / "venv/bin/python3"),
    }

    def run(argv: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=0, stdout="tmux 3.3a" if argv[1:2] == ["-V"] else "", stderr="")

    return [
        _tmux(claude_tmux, run_fn=_tmux_runner(_confirm_flow_run_fn([]))),
        _headless(claude_headless, popen_fn=lambda *a, **kw: _ExitProc(4241)),
        CodexTmuxHostDriver(**common, tmux_bin=_executable(codex, "tmux"), run_fn=_tmux_runner(run)),
        CodexAppServerHostDriver(**common, client_factory=_FakeClient),  # pyright: ignore[reportArgumentType]
    ]


def _transcript(home: Path, workspace: Path, codex: bool, text: str, *, user: bool = True, suffix: str = "1") -> Path:
    now = datetime.now(UTC) + timedelta(seconds=1)
    stamp = now.isoformat()
    if codex:
        folder = home / ".codex/sessions" / now.astimezone().strftime("%Y/%m/%d")
        rows = [
            {"type": "session_meta", "payload": {"cwd": str(workspace), "timestamp": stamp}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "id": "injected",
                    "content": [{"type": "input_text", "text": "injected"}],
                },
            },
            {"type": "turn_context"},
        ]
        if user:
            rows.append(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "id": "turn-1",
                        "content": [{"type": "input_text", "text": text}],
                    },
                }
            )
        filename = f"rollout-{suffix}.jsonl"
    else:
        folder = home / ".claude/projects" / "".join(c if c.isascii() and c.isalnum() else "-" for c in str(workspace))
        rows = [
            {
                "type": "user",
                "cwd": str(workspace),
                "timestamp": stamp,
                "isMeta": True,
                "uuid": "meta",
                "message": {"content": "injected"},
            },
            {
                "type": "user",
                "uuid": "tool",
                "message": {"content": [{"type": "tool_result", "content": "ignored"}]},
            },
        ]
        if user:
            rows.append({"type": "user", "uuid": "turn-1", "message": {"content": text}})
        filename = f"{suffix}.jsonl"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / filename
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path


def _without_home(driver: Any, home: Path, root: Path) -> None:
    with patch.dict(os.environ, {"HOME": str(home)}):
        os.environ.pop("APP_HOME", None)
        ref = driver.spawn({"agent_instance_id": "agi-no-home", "label": "lane", "workspace": str(root), "transport": "mcp"})
        assert ref and driver.recorded_host_ref("agi-no-home") is None


def _assert_ambiguous(fx: Any, instance: str, text: str) -> None:
    refusal = _read(fx, agent_instance_id=instance)
    assert refusal.get("action_status") != "completed", refusal
    assert json.dumps(text)[1:-1] not in json.dumps(refusal), refusal


def _exit(driver: Any, ref: str, index: int) -> None:
    def stop(_pid: int, proc: _ExitProc, _grace: float) -> None:
        proc.exited = True

    assert driver.alive(ref)
    with patch("agent_messaging_plugin.headless_adapter._sigterm_then_kill", side_effect=stop), patch("agent_messaging_plugin.headless_adapter._pid_alive", return_value=False), patch("agent_messaging_plugin.codex_app_server._pid_alive", return_value=False):
        driver.terminate(ref, 1)
        assert not driver.alive(ref), index


def _case(index: int, text: str) -> None:
    with tempfile.TemporaryDirectory() as tmp, _supply_fixture() as fx:
        root = Path(tmp).resolve()
        home, app, workspace = root / "home", root / "app", root / "workspace"
        home.mkdir()
        app.mkdir()
        workspace.mkdir()
        with patch.dict(os.environ, {"HOME": str(home), "APP_HOME": str(app)}):
            drivers = _drivers(root / "drivers")
            driver = drivers[index]
            assert isinstance(driver, AcceptedTurnRecordingHost)
            _data(_ensure(fx), "acknowledged")
            instance = _instance(fx)
            ref = driver.spawn(
                {
                    "agent_instance_id": instance,
                    "label": "lane",
                    "workspace": str(workspace),
                    "transport": "mcp",
                }
            )
            _install_driver(fx, driver)
            assert driver.recorded_host_ref(instance) == ref
            assert driver.recorded_host_ref("agi-unknown") is None
            assert _reply(_read(fx, agent_instance_id=instance)) == {"state": "pending"}
            transcript = _transcript(home, workspace, index >= 2, text, user=False)
            assert _reply(_read(fx, agent_instance_id=instance)) == {"state": "pending"}
            transcript.unlink()
            transcript = _transcript(home, workspace, index >= 2, text)
            other = _transcript(home, workspace, index >= 2, text, suffix="2")
            _assert_ambiguous(fx, instance, text)
            other.unlink()
            fresh = _drivers(root / "restart")[index]
            _install_driver(fx, fresh)
            reply = _reply(_read(fx, agent_instance_id=instance))
            assert reply == {
                "state": "accepted",
                "turn_id": "turn-1",
                "sequence": 4 if index >= 2 else 3,
                "byte_count": len(text.encode()),
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
            }
            _exit(driver, ref, index)
            transcript.unlink()
            shutil.rmtree(workspace)
            after_exit = _drivers(root / "after-exit")[index]
            _install_driver(fx, after_exit)
            assert _reply(_read(fx, agent_instance_id=instance)) == reply
            with patch.dict(os.environ, {}, clear=True):
                assert _reply(_read(fx, agent_instance_id=instance)) == {"state": "unavailable"}
        _without_home(_drivers(root / "without-home")[index], home, root)


def main() -> None:
    for index in range(4):
        _case(index, "你好\r\nline\n")
    print("accepted turn hosts: PASS")


if __name__ == "__main__":
    main()
