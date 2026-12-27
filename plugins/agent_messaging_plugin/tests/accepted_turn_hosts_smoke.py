#!/usr/bin/env python3
"""Exercise durable first-turn evidence on the four shipped hosts."""

from __future__ import annotations

import hashlib
import json
import logging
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


def _transcript(home: Path, workspace: Path, codex: bool, text: str, *, user: bool = True, suffix: str = "1", copies: int = 1) -> Path:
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
            rows.extend(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "id": f"turn-{number}",
                        "content": [{"type": "input_text", "text": text}],
                    },
                }
                for number in range(1, copies + 1)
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
            rows.extend({"type": "user", "uuid": f"turn-{number}", "message": {"content": text}} for number in range(1, copies + 1))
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


def _assert_old_record(fx: Any, driver: Any, instance: str, ref: str, path: Path) -> None:
    """A record in the shape from before it named its instance, with a cached turn."""
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record.pop("agent_instance_id") == instance and "turn" in record, record
    old = json.dumps(record)
    path.write_text(old, encoding="utf-8")
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append
    logging.getLogger().addHandler(handler)
    try:
        reply = _reply(_read(fx, agent_instance_id=instance))
    finally:
        logging.getLogger().removeHandler(handler)
    assert reply == {"state": "unavailable"}, reply
    warnings = [entry.getMessage() for entry in records if entry.levelno == logging.WARNING]
    assert len(warnings) == 1 and instance in warnings[0], warnings
    assert driver.recorded_host_ref(instance) == ref
    assert path.read_text(encoding="utf-8") == old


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
            record_path = app / "data" / "accepted_turn_record" / f"{instance}.json"
            assert json.loads(record_path.read_text(encoding="utf-8"))["agent_instance_id"] == instance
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
                "accepted_start_turns": 1,
            }
            _exit(driver, ref, index)
            transcript.unlink()
            shutil.rmtree(workspace)
            after_exit = _drivers(root / "after-exit")[index]
            _install_driver(fx, after_exit)
            assert _reply(_read(fx, agent_instance_id=instance)) == reply
            with patch.dict(os.environ, {}, clear=True):
                assert _reply(_read(fx, agent_instance_id=instance)) == {"state": "unavailable"}
            _assert_old_record(fx, after_exit, instance, ref, record_path)
        _without_home(_drivers(root / "without-home")[index], home, root)


def _count_case(index: int, text: str) -> None:
    """The start turn is counted while its transcript can be read, and the last number is kept."""
    codex = index >= 2
    with tempfile.TemporaryDirectory() as tmp, _supply_fixture() as fx:
        root = Path(tmp).resolve()
        home, app, workspace = root / "home", root / "app", root / "workspace"
        home.mkdir()
        app.mkdir()
        workspace.mkdir()
        with patch.dict(os.environ, {"HOME": str(home), "APP_HOME": str(app)}):
            driver = _drivers(root / "drivers")[index]
            _data(_ensure(fx), "acknowledged")
            instance = _instance(fx)
            driver.spawn({"agent_instance_id": instance, "label": "lane", "workspace": str(workspace), "transport": "mcp"})
            _install_driver(fx, driver)
            transcript = _transcript(home, workspace, codex, text)
            once = _reply(_read(fx, agent_instance_id=instance))
            assert (once["state"], once["sha256"], once["accepted_start_turns"]) == ("accepted", hashlib.sha256(text.encode()).hexdigest(), 1), once
            twice = {**once, "accepted_start_turns": 2}
            _transcript(home, workspace, codex, text, copies=2)
            assert _reply(_read(fx, agent_instance_id=instance)) == twice
            _assert_kept_count(fx, instance, app, home, workspace, codex, text, once, transcript)


def _assert_kept_count(fx: Any, instance: str, app: Path, home: Path, workspace: Path, codex: bool, text: str, once: dict[str, Any], transcript: Path) -> None:
    """From a kept 2: every way of not counting answers it, or leaves the field out when none is kept."""
    twice = {**once, "accepted_start_turns": 2}
    other = _transcript(home, workspace, codex, text, suffix="2")
    assert _reply(_read(fx, agent_instance_id=instance)) == twice
    record_path = app / "data" / "accepted_turn_record" / f"{instance}.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record.pop("accepted_start_turns") == 2, record
    record_path.write_text(json.dumps(record), encoding="utf-8")
    assert _reply(_read(fx, agent_instance_id=instance)) == {key: value for key, value in once.items() if key != "accepted_start_turns"}
    other.unlink()
    assert _reply(_read(fx, agent_instance_id=instance)) == twice
    _transcript(home, workspace, codex, "another turn")
    assert _reply(_read(fx, agent_instance_id=instance)) == twice
    transcript.write_text("not a transcript row\n", encoding="utf-8")
    assert _reply(_read(fx, agent_instance_id=instance)) == twice
    transcript.unlink()
    assert _reply(_read(fx, agent_instance_id=instance)) == twice
    assert [path.name for path in record_path.parent.iterdir()] == [record_path.name]


def main() -> None:
    for index in range(4):
        _case(index, "你好\r\nline\n")
        _count_case(index, "你好\r\nline\n")
    print("accepted turn hosts: PASS")


if __name__ == "__main__":
    main()
