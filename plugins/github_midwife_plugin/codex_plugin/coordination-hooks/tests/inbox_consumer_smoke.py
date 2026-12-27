#!/usr/bin/env python3
"""Prove the stock-Codex Stop-hook inbox consumer (CDX-06 part A):
gates on the fleet precondition, checks already-present work via a zero-wait
`wake`, never drains the durable
inbox itself, and always exits 0 -- even when its bounded observer is unknown."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

from _harness import HOOKS_DIR, Results, preflight, run_hook

_NUDGE = "Your peer-message inbox has unread deliveries that arrived while this session was not looking. Call the registered peer_inbox process for your own agent_session_id (or run the coordination CLI's merged inbox read) before ending this turn, and act on what you find."


def _fake_cli(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

command_capture_path = Path(os.environ["COMMAND_CAPTURE_PATH"])
commands = json.loads(command_capture_path.read_text()) if command_capture_path.exists() else []
commands.append(sys.argv[1:])
command_capture_path.write_text(json.dumps(commands))

if sys.argv[1] == "wake":
    assert sys.argv[2] == "--max-wait"
    assert sys.argv[3] == "0"
    if os.environ.get("FAKE_WAKE_SLEEP"):
        time.sleep(float(os.environ["FAKE_WAKE_SLEEP"]))
    sys.stdout.write(os.environ.get("FAKE_WAKE_STDOUT", ""))
    raise SystemExit(int(os.environ.get("FAKE_WAKE_EXIT", "0")))

raise SystemExit(f"unexpected subcommand: {sys.argv[1:]}")
""",
        encoding="utf-8",
    )
    os.chmod(path, 0o700)


def _payload(*, event: str = "Stop") -> str:
    return json.dumps({"hook_event_name": event, "session_id": "thread-1"})


def _env(
    fake_cli: Path,
    capture: Path,
    *,
    wake_exit: int = 0,
    partial: bool = False,
    wake_stdout: str = "",
    wake_sleep: float = 0,
) -> dict[str, str]:
    env = {
        "AGENT_SESSION_ID": "ases-test",
        "AGENT_WAKE_CLI": str(fake_cli),
        "COMMAND_CAPTURE_PATH": str(capture.with_name(f"{capture.stem}-commands.json")),
        "FAKE_WAKE_EXIT": str(wake_exit),
        "FAKE_WAKE_STDOUT": wake_stdout,
    }
    if not partial:
        env["AGENT_INSTANCE_ID"] = "agi-test"
    if wake_sleep:
        env["FAKE_WAKE_SLEEP"] = str(wake_sleep)
    return env


def _commands(capture: Path) -> list[list[str]]:
    command_capture = capture.with_name(f"{capture.stem}-commands.json")
    if not command_capture.exists():
        return []
    value = json.loads(command_capture.read_text(encoding="utf-8"))
    assert isinstance(value, list)
    return value


def _load_hook() -> Any:
    path = HOOKS_DIR / "inbox_consumer.py"
    spec = importlib.util.spec_from_file_location("inbox_consumer_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    preflight()
    res = Results("Codex peer-inbox consumer")
    with tempfile.TemporaryDirectory(prefix="codex-inbox-consumer-") as raw_tmp:
        tmp = Path(raw_tmp)
        fake_cli = tmp / "solet"
        _fake_cli(fake_cli)

        # 1. Unarmed: no fleet env at all -> inert.
        capture = tmp / "unarmed.json"
        proc = run_hook("inbox_consumer.py", env={}, stdin=_payload())
        res.check(proc.returncode == 0, "unarmed: exits 0", proc.stderr)
        res.check(proc.stdout.strip() == "{}", "unarmed: inert JSON output", proc.stdout)

        # 2. Partially armed (AGENT_INSTANCE_ID missing): inert, stderr note.
        capture = tmp / "partial.json"
        proc = run_hook(
            "inbox_consumer.py",
            env=_env(fake_cli, capture, partial=True),
            stdin=_payload(),
        )
        res.check(proc.returncode == 0, "partially armed: exits 0", proc.stderr)
        res.check(proc.stdout.strip() == "{}", "partially armed: inert JSON output", proc.stdout)
        res.check(
            "partially armed" in proc.stderr,
            "partially armed: stderr names the misconfiguration",
            proc.stderr,
        )

        # 3. Wrong hook event: inert.
        capture = tmp / "wrong_event.json"
        proc = run_hook(
            "inbox_consumer.py",
            env=_env(fake_cli, capture),
            stdin=_payload(event="PreToolUse"),
        )
        res.check(proc.returncode == 0, "wrong event: exits 0", proc.stderr)
        res.check(proc.stdout.strip() == "{}", "wrong event: inert JSON output", proc.stdout)

        # 4. Armed, nothing pending (wake exits 0): inert decision.
        capture = tmp / "nothing_pending.json"
        proc = run_hook(
            "inbox_consumer.py",
            env=_env(fake_cli, capture, wake_exit=0),
            stdin=_payload(),
        )
        res.check(proc.returncode == 0, "nothing pending: exits 0", proc.stderr)
        res.check(proc.stdout.strip() == "{}", "nothing pending: no decision emitted", proc.stdout)
        res.check(
            all(command[0] != "inbox" for command in _commands(capture)),
            "nothing pending: never drains a durable inbox",
            repr(_commands(capture)),
        )

        # 5. Armed, pending found (wake exits 2): decision:block.
        capture = tmp / "pending.json"
        proc = run_hook(
            "inbox_consumer.py",
            env=_env(fake_cli, capture, wake_exit=2),
            stdin=_payload(),
        )
        res.check(proc.returncode == 0, "pending found: exits 0", proc.stderr)
        decision = json.loads(proc.stdout)
        res.check(decision.get("decision") == "block", "pending found: decision is block", proc.stdout)
        res.check(decision.get("reason") == _NUDGE, "pending found: reason is the fixed nudge", proc.stdout)
        res.check(
            all(command[0] != "inbox" for command in _commands(capture)),
            "pending found: leaves durable inbox for the continued model turn",
            repr(_commands(capture)),
        )

        # 6. Unknown observer results emit no decision.
        capture = tmp / "wake_error.json"
        proc = run_hook(
            "inbox_consumer.py",
            env=_env(fake_cli, capture, wake_exit=1),
            stdin=_payload(),
        )
        res.check(proc.returncode == 0, "unknown exit: exits 0", proc.stderr)
        res.check(proc.stdout.strip() == "{}", "unknown exit: emits no decision", proc.stdout)
        res.check(
            "exited with status 1" in proc.stderr,
            "unknown exit: stderr names the exit status",
            proc.stderr,
        )

        # 7. Malformed output and timeout are also unknown.
        capture = tmp / "malformed.json"
        proc = run_hook(
            "inbox_consumer.py",
            env=_env(fake_cli, capture, wake_stdout="unexpected"),
            stdin=_payload(),
        )
        res.check(proc.returncode == 0, "malformed output: exits 0", proc.stderr)
        res.check("malformed stdout" in proc.stderr, "malformed output: stderr names the fault", proc.stderr)
        capture = tmp / "timeout.json"
        proc = run_hook(
            "inbox_consumer.py",
            env=_env(fake_cli, capture, wake_sleep=3),
            stdin=_payload(),
        )
        res.check(proc.returncode == 0, "timeout: exits 0", proc.stderr)
        res.check("could not run" in proc.stderr, "timeout: stderr names the fault", proc.stderr)

        # A future helper regression must fail closed: _run accepts only the
        # two contract outcomes.
        hook = _load_hook()
        with (
            patch.object(hook, "_fleet_environment", return_value=("agi-test", "ases-test", fake_cli)),
            patch.object(
                hook,
                "_check_pending",
                return_value="invalid-outcome",
            ),
            patch("sys.stdin", io.StringIO(_payload())),
        ):
            result = hook._run()
        res.check(result == {}, "invalid helper outcome: emits no decision", repr(result))

    return res.finish()


if __name__ == "__main__":
    raise SystemExit(main())
