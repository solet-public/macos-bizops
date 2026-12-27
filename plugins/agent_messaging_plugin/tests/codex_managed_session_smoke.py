#!/usr/bin/env python3
"""Offline smoke for managed Codex runtime parity.

Named mutations this suite must catch:

* collapsing runtime into host (``codex-headless``) instead of preserving the
  ``(agent_runtime, host)`` tuple;
* restart defaulting a Codex row back to Claude;
* silently accepting a Claude provider/provider_env overlay on Codex;
* treating app-server ``/clear`` as a new managed-session identity;
* tmux sending text+Enter without styled-pane pickup verification;
* watch registration claiming the session label as a role;
* spawning a Codex lane whose ``codex-code-mode-host`` helper cannot exec --
  a code-mode model runs every tool call through that helper, so an
  un-exec-able one wedges the lane silently from birth.

All fakes are records-only and return the real envelope/result shapes consumed
by production code.  No Codex model turn, bridge, or database is used.  One
contained recovery proof uses a disposable real tmux session.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))

from agent_messaging_plugin.bridge_runtime_config import _SessionLifecyclePolicyConfig  # noqa: E402
from agent_messaging_plugin.codex_adapter import (  # noqa: E402
    CodexAppServerHostDriver,
    CodexTmuxHostDriver,
    _CodexAppServerClient,
    _CodexTmuxDriverChannel,
    _identity_env,
)
from agent_messaging_plugin.host_end_notice import session_closed_hook_command  # noqa: E402
from agent_messaging_plugin.local_cli.cli import (  # noqa: E402
    WatchIdentity,
    _register_without_claim,
)
from agent_messaging_plugin.schema import get_managed_session_schema  # noqa: E402
from agent_messaging_plugin.session_hosts import (  # noqa: E402
    AgentRuntimeMissingError,
    DriverChannelSendError,
    HostCannotSpawnError,
    resolve_host_driver,
    row_agent_runtime,
)
from agent_messaging_plugin.session_spawn_params import (  # noqa: E402
    _spawn_session_request_from_params,
)
from agent_messaging_plugin.solet_cli import postgres_bin_directories  # noqa: E402

# Hoisted out of codex_common to the runner-neutral solet_cli (2026-08-14):
# the Claude adapters need the identical resolution, and the asymmetry was the
# registration-loss root cause.
from agent_messaging_plugin.solet_cli import (  # noqa: E402
    resolve_solet_bin as _resolve_solet_bin,
)

_passed = 0
_failed: list[str] = []

# Set when the real-tmux tier disclosed a missing host binary instead of running.
_real_tmux_tier_skipped = False

# The born-clone gate's exit code for "environment-dependent, not broken", and the
# machine-readable cause it parses. The witness schema is CLOSED — the gate accepts
# exactly {"reason", "executable"} and rejects anything else, so the leg that did
# not run is named in the human SKIP line beside it rather than as a third JSON
# key, which would invalidate the witness and turn a tolerated row back into a
# BLOCKING one. Exactly one witness line may be printed; more than one also blocks.
_SKIP_EXIT_CODE = 77
_SKIP_WITNESS_PREFIX = "BORN_CLONE_SKIP_WITNESS="


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _executable(path: Path, name: str) -> str:
    path.mkdir(parents=True, exist_ok=True)
    target = path / name
    target.write_text("#!/bin/sh\nexit 0\n")
    target.chmod(0o755)
    return str(target)


_real_which = shutil.which


def _fixture_node_lookup(node: str, command: str, mode: int = os.F_OK | os.X_OK, path: str | None = None) -> str | None:
    if command != "node" or path is None:
        return _real_which(command, mode, path)
    approved_dirs = (
        "/usr/bin",
        "/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(Path.home() / ".local" / "bin"),
    )
    entries = path.split(os.pathsep)
    if entries == list(approved_dirs):
        return node if os.access(node, os.X_OK) else None
    return _real_which(command, mode, os.pathsep.join(entry for entry in entries if entry not in approved_dirs))


def _codex_home(path: Path, *, plugin_enabled: bool = True) -> Path:
    home = path / "codex-home"
    home.mkdir()
    enabled = "true" if plugin_enabled else "false"
    (home / "config.toml").write_text(
        f'[mcp_servers.testhom]\ncommand = "solet-bridge"\n[plugins."coordination-hooks@testhom-development"]\nenabled = {enabled}\n',
    )
    return home


class _FakeClient:
    instances: list[_FakeClient] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.pid = 4242
        self.started = False
        self.closed = False
        self.sent: list[str] = []
        self.__class__.instances.append(self)

    def start(self) -> None:
        self.started = True

    def alive(self) -> bool:
        return self.started and not self.closed

    def send(self, text: str) -> None:
        self.sent.append(text)

    def close(self, _grace_seconds: float) -> None:
        self.closed = True


def test_runtime_registry_is_orthogonal() -> None:
    headless, headless_name = resolve_host_driver("headless", "codex")
    tmux, tmux_name = resolve_host_driver("tmux", "codex")
    _check(
        isinstance(headless, CodexAppServerHostDriver) and headless_name == "headless",
        "agent_runtime=codex + host=headless resolves the app-server driver",
    )
    _check(
        isinstance(tmux, CodexTmuxHostDriver) and tmux_name == "tmux",
        "agent_runtime=codex + host=tmux resolves the interactive driver",
    )


def test_local_name_reaches_codex_registration_identity_on_both_hosts() -> None:
    """F8: local_name, not the spec label, is the registered/displayed identity."""
    spec = {
        "agent_instance_id": "agi-local-name",
        "label": "scheduler-action-definition-landing",
        "local_name": "Git-Controller",
    }
    headless = CodexAppServerHostDriver._spawn_identity(spec)  # noqa: SLF001
    tmux = CodexTmuxHostDriver._spawn_identity(spec)  # noqa: SLF001
    env = _identity_env(
        agent_instance_id=headless.agent_instance_id,
        agent_session_id=headless.agent_session_id,
        label=headless.label,
        solet_name="fixture-solet",
        solet_bin="/bin/true",
        worker_cli_path="/usr/bin:/bin",
        transport="watch",
    )
    _check(headless.label == "Git-Controller", "F8 Codex headless uses local_name")
    _check(tmux.label == "Git-Controller", "F8 Codex tmux uses local_name")
    _check(
        env["AGENT_SESSION_LABEL"] == "Git-Controller",
        "F8 watch registration environment advertises local_name",
    )


def test_runtime_is_schema_backed_and_carried_by_spawn() -> None:
    column = get_managed_session_schema().columns["agent_runtime"]
    _check(
        column.default == "claude_code" and column.not_null is not True,
        "managed_session.agent_runtime keeps the declared default the live table has, so the installer accepts it; the row builder, not the default, states the runtime",
    )
    try:
        row_agent_runtime({"agent_instance_id": "agi-no-runtime", "agent_runtime": None})
    except AgentRuntimeMissingError as exc:
        refused = str(exc)
    else:
        refused = ""
    _check(
        refused.startswith("agent_runtime_missing") and "agi-no-runtime" in refused,
        "a managed_session row with no agent_runtime is refused agent_runtime_missing, never read as claude_code",
    )
    generic = {
        "model": "fixture-model",
        "effort": "high",
        "workspace": "/",
        "first_message": "fixture first message",
    }
    request = _spawn_session_request_from_params(
        {**generic, "agent_runtime": "codex"},
        {"call_context": None},
        _SessionLifecyclePolicyConfig(),
    )
    _check(request.agent_runtime == "codex", "spawn transport preserves agent_runtime=codex")


def test_headless_spawn_uses_codex_native_config_and_identity() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _FakeClient.instances.clear()
        driver = CodexAppServerHostDriver(
            codex_bin=_executable(root, "codex"),
            solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
            solet_name="testhom",
            codex_home=_codex_home(root),
            cwd=root,
            python_executable=str(root / "venv" / "bin" / "python3"),
            client_factory=_FakeClient,  # pyright: ignore[reportArgumentType]
        )
        host_ref = driver.spawn(
            {
                "agent_instance_id": "agi-codex-1",
                "label": "cheap-review",
                "model": "gpt-5.6-luna",
                "effort": "low",
                "transport": "mcp",
                "spawned_by_role": "Coordinator-Main",
            },
        )
        client = _FakeClient.instances[-1]
        argv = client.kwargs["argv"]
        env = client.kwargs["env"]
        _check(host_ref == "4242" and client.started, "headless spawn starts one persistent client")
        _check(
            "app-server" in argv and "--dangerously-bypass-hook-trust" in argv,
            "headless Codex launches persistent app-server with managed hook trust",
        )
        _check(
            any(item == 'model_reasoning_effort="low"' for item in argv),
            "Codex effort is applied through Codex's own config surface",
        )
        _check(
            any(item == 'mcp_servers.testhom.env.AGENT_INSTANCE_ID="agi-codex-1"' for item in argv),
            "MCP bridge identity is overridden per managed spawn",
        )
        _check(
            any(item == 'mcp_servers.testhom.env.AGENT_ROLE_AUTOBIND="0"' for item in argv),
            "managed MCP registration preserves label without binding it as a role",
        )
        _check(
            env["AGENT_IDENTITY"] == "codex" and env["AGENT_SESSION_ID"] == "ases-agi-codex-1" and "AGENT_ROLE" not in env,
            "process env uses Codex identity and grants no role at launch",
        )
        _check(
            client.kwargs["model"] == "gpt-5.6-luna",
            "cheaper Codex model selection reaches thread/start",
        )


def test_codex_provider_overlay_is_refused_loud() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        driver = CodexAppServerHostDriver(
            codex_bin=_executable(root, "codex"),
            solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
            solet_name="testhom",
            codex_home=_codex_home(root),
            cwd=root,
            python_executable=str(root / "venv" / "bin" / "python3"),
            client_factory=_FakeClient,  # pyright: ignore[reportArgumentType]
        )
        raised = False
        try:
            driver.spawn(
                {
                    "agent_instance_id": "agi-provider-refuse",
                    "transport": "mcp",
                    "provider_env": {"CLAUDE_CODE_USE_BEDROCK": "1"},
                },
            )
        except HostCannotSpawnError as exc:
            raised = True
            _check(
                "provider_unsupported_for_runtime" in str(exc),
                "provider refusal exposes the stable error token",
            )
        _check(raised, "Codex never silently ignores a Claude provider overlay")


def test_codex_environment_does_not_adopt_parent_runtime_or_provider() -> None:
    with patch.dict(
        os.environ,
        {
            "CODEX_THREAD_ID": "parent-thread",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "ANTHROPIC_AUTH_TOKEN": "secret-never-forward",
            "OPENAI_API_KEY": "codex-auth-remains-available",
        },
        clear=True,
    ):
        env = _identity_env(
            agent_instance_id="agi-child",
            agent_session_id="ases-child",
            label="child",
            solet_name="testhom",
            solet_bin="/release/venv/bin/solet-bridge",
            worker_cli_path="/release/venv/bin:/usr/bin:/bin",
            transport="mcp",
        )
    _check(
        "CODEX_THREAD_ID" not in env,
        "managed Codex never adopts the operator's parent thread identity",
    )
    _check(
        "CLAUDE_CODE_USE_BEDROCK" not in env and "ANTHROPIC_AUTH_TOKEN" not in env,
        "managed Codex receives no inherited Claude provider overlay or secret",
    )
    _check(
        env["OPENAI_API_KEY"] == "codex-auth-remains-available",
        "Codex-native authentication remains available after provider isolation",
    )


def test_codex_environment_exposes_resolved_solet_cli() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        venv_bin = Path(tmp) / "release" / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        solet_bin = _executable(venv_bin, "solet-bridge")
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True):
            env = _identity_env(
                agent_instance_id="agi-release-worker",
                agent_session_id="ases-release-worker",
                label="release-worker",
                solet_name="testhom",
                solet_bin=solet_bin,
                worker_cli_path=f"{venv_bin}:/usr/bin:/bin",
                transport="watch",
            )
    _check(
        env["AGENT_WAKE_CLI"] == solet_bin,
        "managed Codex receives the resolved release CLI as AGENT_WAKE_CLI",
    )
    _check(
        env["PATH"].split(os.pathsep)[0] == str(venv_bin),
        "managed Codex can invoke bare solet-bridge from the release venv on a minimal PATH",
    )


def test_verify_config_fails_loud_without_coordination_plugin() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        driver = CodexAppServerHostDriver(
            codex_bin=_executable(root, "codex"),
            solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
            solet_name="testhom",
            codex_home=_codex_home(root, plugin_enabled=False),
            cwd=root,
            python_executable=str(root / "venv" / "bin" / "python3"),
        )
        remedies = driver.verify_config(transport="mcp")
        _check(
            any("coordination-hooks" in remedy for remedy in remedies),
            "missing/disabled Codex coordination hooks fail loud with a remedy",
        )


def _codex_tree(root: Path, *, helper: str | None) -> str:
    """A fake Codex install; ``helper`` is the code-mode host's shell body."""
    codex_bin = _executable(root / "cask" / "bin", "codex")
    if helper is not None:
        host = Path(codex_bin).parent / "codex-code-mode-host"
        host.write_text(helper)
        host.chmod(0o755)
    return codex_bin


def _codex_driver_kwargs(root: Path, codex_bin: str) -> dict[str, Any]:
    return {
        "codex_bin": codex_bin,
        "solet_bin": _executable(root / "venv" / "bin", "solet-bridge"),
        "solet_name": "testhom",
        "codex_home": _codex_home(root),
        "cwd": root,
        "python_executable": str(root / "venv" / "bin" / "python3"),
        # The production default (5.0s). The probe's discriminator is whether
        # the helper RETURNS, so the "no remedy" direction needs headroom for a
        # loaded host: a healthy `sh` helper execs in ~0.03s solo but was
        # measured past 0.5s under a concurrent smoke battery
        # (lane-fable-parallelize-run-smokes, 2026-08-30). The wedged test
        # overrides this back down — its "remedy present" direction cannot be
        # flipped by load, only made slower.
        "code_mode_probe_seconds": 5.0,
    }


def test_wedged_code_mode_host_refuses_the_spawn_on_both_hosts() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        codex_bin = _codex_tree(root, helper="#!/bin/sh\nsleep 30\n")
        kwargs = _codex_driver_kwargs(root, codex_bin)
        # A sleeping helper exceeds ANY budget, so a short probe keeps the
        # wedged tier fast without weakening its discrimination.
        kwargs["code_mode_probe_seconds"] = 0.5
        remedies = CodexAppServerHostDriver(**kwargs).verify_config(transport="mcp")
        _check(
            any("did not return within" in remedy for remedy in remedies),
            "a code-mode host that never returns fails loud with a remedy",
        )
        _check(
            any("codex-code-mode-host" in remedy for remedy in remedies),
            "the remedy names the helper path an operator has to repair",
        )
        tmux_remedies = CodexTmuxHostDriver(**kwargs).verify_config(transport="mcp")
        _check(
            any("did not return within" in remedy for remedy in tmux_remedies),
            "the tmux host inherits the code-mode host preflight, not just headless",
        )
        raised = False
        try:
            CodexAppServerHostDriver(**kwargs, client_factory=_FakeClient).spawn(  # pyright: ignore[reportArgumentType]
                {"agent_instance_id": "agi-code-mode-wedge", "transport": "mcp"},
            )
        except HostCannotSpawnError:
            raised = True
        _check(raised, "a lane is never spawned into a silently wedged code-mode host")


def test_healthy_and_absent_code_mode_hosts_do_not_block_a_spawn() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        healthy = _codex_tree(
            root / "healthy",
            helper="#!/bin/sh\necho 'Usage: codex-code-mode-host'\n",
        )
        _check(
            not [
                remedy
                for remedy in CodexAppServerHostDriver(
                    **_codex_driver_kwargs(root / "healthy", healthy),
                ).verify_config(transport="mcp")
                if "code-mode-host" in remedy
            ],
            "a helper that returns promptly raises no code-mode remedy",
        )
        absent = _codex_tree(root / "absent", helper=None)
        _check(
            not [
                remedy
                for remedy in CodexAppServerHostDriver(
                    **_codex_driver_kwargs(root / "absent", absent),
                ).verify_config(transport="mcp")
                if "code-mode-host" in remedy
            ],
            "an install with no code-mode helper is not invented into a failure",
        )


def test_dangling_code_mode_host_symlink_fails_loud() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        codex_bin = _codex_tree(root, helper=None)
        host = Path(codex_bin).parent / "codex-code-mode-host"
        host.symlink_to(Path(codex_bin).parent / "codex-code-mode-host.real")
        remedies = CodexAppServerHostDriver(
            **_codex_driver_kwargs(root, codex_bin),
        ).verify_config(transport="mcp")
        _check(
            any("dangling symlink" in remedy for remedy in remedies),
            "a broken symlink repair is reported, not silently skipped as absent",
        )


def test_solet_cli_resolves_from_active_venv_when_path_is_minimal() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        venv_bin = Path(tmp) / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        sibling = _executable(venv_bin, "solet-bridge")
        # Patch target followed the function to solet_cli (2026-08-14 hoist).
        with patch("agent_messaging_plugin.solet_cli.shutil.which", return_value=None):
            resolved = _resolve_solet_bin(
                None,
                python_executable=str(venv_bin / "python3"),
            )
        _check(
            resolved == sibling,
            "managed Codex resolves solet beside the active venv Python when PATH omits venv/bin",
        )
        _check(
            _resolve_solet_bin(
                sibling,
                python_executable=str(venv_bin / "python3"),
            )
            == sibling,
            "an explicitly injected private solet path remains authoritative",
        )


def test_tmux_driver_resolves_codex_and_tmux_from_local_bin_when_path_is_minimal() -> None:
    """LaunchAgent PATH omits ~/.local/bin even though Codex is installed there."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        local_bin = home / ".local" / "bin"
        codex = _executable(local_bin, "codex")
        tmux = _executable(local_bin, "tmux")
        with (
            patch("agent_messaging_plugin.codex_tmux.shutil.which", return_value=None),
            patch.dict(os.environ, {"HOME": str(home)}, clear=False),
        ):
            driver = CodexTmuxHostDriver()
        _check(
            driver._codex_bin == codex,  # noqa: SLF001
            "Codex tmux driver resolves codex from ~/.local/bin when PATH misses it",
        )
        _check(
            driver._tmux_bin == tmux,  # noqa: SLF001
            "Codex tmux driver resolves tmux from ~/.local/bin when PATH misses it",
        )


def test_app_server_channel_translates_clear_compact_and_active_turn() -> None:
    client = _CodexAppServerClient(
        argv=["codex"],
        cwd=Path("/tmp"),
        env={},
        developer_instructions="authority",
        model="gpt-5.6-luna",
    )
    calls: list[tuple[str, dict[str, object]]] = []
    next_thread = iter(("thread-after-clear",))

    def fake_request(method: str, params: Any) -> dict[str, Any]:
        calls.append((method, dict(params)))
        if method == "thread/start":
            return {"thread": {"id": next(next_thread)}}
        return {}

    client._request = fake_request  # type: ignore[method-assign]  # noqa: SLF001
    client._thread_id = "thread-original"  # noqa: SLF001
    client.send("/clear")
    _check(
        client._thread_id == "thread-after-clear",  # pyright: ignore[reportUnnecessaryComparison]  # noqa: SLF001
        "/clear rotates only the Codex backend thread inside the same channel object",
    )
    client.send("/compact")
    _check(
        calls[-1] == ("thread/compact/start", {"threadId": "thread-after-clear"}),
        "/compact maps to Codex thread/compact/start",
    )
    client._active_turn_id = "turn-active"  # noqa: SLF001
    client.send("follow-up")
    _check(
        calls[-1][0] == "turn/steer" and calls[-1][1]["expectedTurnId"] == "turn-active",
        "an active app-server Codex turn receives explicit work via turn/steer",
    )


class _PaneRun:
    def __init__(self, captures: list[str]) -> None:
        self.captures = captures
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> Any:
        self.calls.append(argv)
        if "display-message" in argv:
            return SimpleNamespace(returncode=0, stdout="123:$1:%1 10 0 80 0", stderr="")
        if "capture-pane" in argv:
            value = self.captures.pop(0) if len(self.captures) > 1 else self.captures[0]
            return SimpleNamespace(returncode=0, stdout=value, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class _Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def now(self) -> float:
        self.value += 0.1
        return self.value

    def sleep(self, _seconds: float) -> None:
        self.value += 0.1


def _check_channel_exact_targets(calls: list[list[str]]) -> None:
    targeted = [call for call in calls if "-t" in call]
    _check(
        bool(targeted) and all(call[call.index("-t") + 1] == "=codex-test:" for call in targeted),
        "all channel send and capture commands use the exact pane target",
    )


def _check_composer_exact_target(calls: list[list[str]]) -> None:
    _check(
        any(call[1] == "display-message" and call[call.index("-t") + 1] == "=codex-test:" for call in calls),
        "composer port resolves the exact pane target while retaining the session name",
    )


def test_tmux_channel_verifies_styled_pickup() -> None:
    """Updated for the baseline-gate fix (driver-channel strand fix,
    2026-08-14): the pre-send idle screen and the post-render composed
    screen must now be DISTINCT strings — under the fix, ``_wait_until_ready``'s
    return value becomes the baseline ``_wait_until_stable`` refuses to
    declare "stable" against, so a fixture that reused the same string for
    both (the pre-fix version of this test) would never see the composed
    text and only ever observe the fail-closed timeout, not a real pickup."""
    idle = "› Ask Codex to do anything"
    composed = "› review this"
    run = _PaneRun([idle, idle, composed, composed, "Working\n› \x1b[2mAsk Codex to do anything\x1b[0m"])
    clock = _Clock()
    channel = _CodexTmuxDriverChannel(
        tmux_bin="tmux",
        session="codex-test",
        run_fn=run,
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        stable_samples=1,
        verify_timeout_seconds=2.0,
    )
    channel.send("review this")
    literal_index = next(i for i, call in enumerate(run.calls) if "-l" in call)
    enter_index = next(i for i, call in enumerate(run.calls) if call[-1] == "Enter")
    _check(literal_index < enter_index, "tmux text and Enter are separate ordered operations")
    _check(
        any("capture-pane" in call and "-e" in call for call in run.calls),
        "tmux pickup verification uses styled capture-pane -e",
    )
    _check_channel_exact_targets(run.calls)
    before = len(run.calls)
    cleared = "› \x1b[2mAsk Codex to do anything\x1b[0m"
    run.captures = [cleared] * 4 + ["› notice"] * 3 + [cleared]
    channel.send_drain_notice("notice")
    _check_composer_exact_target(run.calls[before:])


def test_tmux_host_uses_exact_targets_and_rejects_invalid_refs() -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> Any:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="12345\n", stderr="")

    driver = CodexTmuxHostDriver(tmux_bin="tmux", solet_name="testhom", run_fn=fake_run)
    _check(driver.alive("codex-test"), "exact host reference remains alive")
    _check(
        calls[-1] == ["tmux", "has-session", "-t", "=codex-test"],
        "has-session uses the exact session target",
    )
    _check(driver._pane_pid("codex-test") == 12345, "pane lookup returns the named session PID")  # noqa: SLF001
    _check(
        calls[-1] == ["tmux", "list-panes", "-t", "=codex-test:", "-F", "#{pane_pid}"],
        "list-panes uses the exact pane target",
    )
    with patch("agent_messaging_plugin.codex_tmux._pid_alive", return_value=False):
        driver.terminate("codex-test", 1)
        _check(
            calls[-1] == ["tmux", "kill-session", "-t", "=codex-test"],
            "kill-session uses the exact session target",
        )
        for ref in ("", "bad:name", "bad.name", "=bad"):
            before = len(calls)
            try:
                is_alive = driver.alive(ref)
                pane_pid = driver._pane_pid(ref)  # noqa: SLF001
                channel = driver.driver_channel(ref)
                driver.terminate(ref, 1)
                absent = not is_alive and pane_pid is None and channel is None
            except ValueError:
                absent = False
            _check(
                absent and len(calls) == before,
                f"invalid reference {ref!r} reaches no tmux command",
            )


def test_tmux_channel_enter_waits_for_baseline_change() -> None:
    """RED-FIRST (driver-channel strand fix, 2026-08-14, hermetically
    reproduced against the unmodified class — workbench/2026-08-14_driver_
    channel_strand_fix_report_lane_d.md): capture-pane returns the pre-send
    idle screen until a TIME threshold (not gated on Enter, so neither the
    pre-fix nor the fixed algorithm's own control flow can move it), then
    the real composed text, then a third distinct screen confirming
    submission. Enter must only fire once the pane has actually shown the
    composed text — never while it still shows the idle screen the pre-fix
    code could mistake for "stable".

    FAILING MUTATION: drop the ``current != baseline`` conjunct from
    ``_wait_until_stable`` (i.e. revert to the pre-fix comparison) — the
    unfixed code declares stability against 3 identical idle-screen samples
    well before the render threshold, and the assertion below reds (the
    pane content observed immediately before Enter is the idle screen, not
    the composed one).
    """
    idle = "› Ask Codex to do anything"
    composed = "› a slow paste"
    submitted = "Working\n› \x1b[2mAsk Codex to do anything\x1b[0m"
    render_at_t = 1.0
    submit_confirm_at_t = 3.0
    clock = {"t": 0.0}
    last_capture: dict[str, str | None] = {"value": None}
    last_capture_before_enter: dict[str, str | None] = {"value": None}

    def now_fn() -> float:
        return clock["t"]

    def sleep_fn(seconds: float) -> None:
        clock["t"] += seconds

    def run_fn(cmd: list[str], **_kw: Any) -> Any:
        if "display-message" in cmd:
            return SimpleNamespace(returncode=0, stdout="123:$1:%1 10 0 80 0", stderr="")
        if "capture-pane" in cmd:
            if clock["t"] >= submit_confirm_at_t:
                content = submitted
            elif clock["t"] >= render_at_t:
                content = composed
            else:
                content = idle
            last_capture["value"] = content
            return SimpleNamespace(returncode=0, stdout=content, stderr="")
        if cmd[-1:] == ["Enter"]:
            last_capture_before_enter["value"] = last_capture["value"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    channel = _CodexTmuxDriverChannel(
        tmux_bin="tmux",
        session="codex-baseline-gate",
        run_fn=run_fn,
        sleep_fn=sleep_fn,
        now_fn=now_fn,
        stable_samples=3,
        verify_timeout_seconds=10.0,
    )
    channel.send("a slow paste")
    _check(
        last_capture_before_enter["value"] == composed,
        f"Enter is sent only once the pane shows the ACTUAL composed text, never the pre-send idle screen (observed: {last_capture_before_enter['value']!r})",
    )


def test_tmux_channel_refuses_two_enter_noops() -> None:
    """Updated for the baseline-gate fix (driver-channel strand fix,
    2026-08-14): a composer that NEVER visibly changes from the pre-send
    idle screen (the "dim ghost" case) is now refused inside
    ``_wait_until_stable`` itself — Enter is never sent at all, rather than
    the pre-fix behavior of blindly pressing Enter twice against unconfirmed
    content before giving up. Strictly safer: the class's own fail-closed
    contract ("never call ghost/composed text a delivered turn") now also
    covers the Enter keypress itself, not just the post-Enter confirmation."""
    run = _PaneRun(["› Ask Codex to do anything"])
    clock = _Clock()
    channel = _CodexTmuxDriverChannel(
        tmux_bin="tmux",
        session="codex-noop",
        run_fn=run,
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        stable_samples=1,
        verify_timeout_seconds=0.5,
    )
    raised = False
    try:
        channel.send("stranded")
    except DriverChannelSendError:
        raised = True
    enters = [call for call in run.calls if call[-1] == "Enter"]
    _check(
        len(enters) == 0,
        "a composer that never visibly differs from the pre-send baseline refuses BEFORE ever pressing Enter, not after two blind attempts",
    )
    _check(raised, "a pane that never stabilizes past its own baseline fails loud")


def test_tmux_submission_requires_cleared_composer_and_safe_retry() -> None:  # noqa: C901
    placeholder = "› \x1b[2mAsk Codex to do anything\x1b[0m"

    def case(text: str, staged: str, retry: bool, cleared: bool) -> None:
        calls: list[list[str]] = []
        state = {"inserted": False, "enters": 0}

        def run(argv: list[str], **_kwargs: Any) -> Any:
            calls.append(argv)
            if "display-message" in argv:
                return SimpleNamespace(returncode=0, stdout="123:$1:%1 10 0 80 0", stderr="")
            if "-l" in argv:
                state["inserted"] = True
            if argv[-1:] == ["Enter"]:
                state["enters"] += 1
            if "capture-pane" in argv:
                if not state["inserted"] or state["enters"] and cleared and (not retry or state["enters"] == 2):
                    output = placeholder
                elif state["enters"]:
                    output = staged + "\nfooter redrawn"
                else:
                    output = staged
                return SimpleNamespace(returncode=0, stdout=output, stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        clock = _Clock()
        channel = _CodexTmuxDriverChannel(
            tmux_bin="tmux",
            session="codex-test",
            run_fn=run,
            sleep_fn=clock.sleep,
            now_fn=clock.now,
            stable_samples=1,
            verify_timeout_seconds=0.5,
        )
        sent = True
        try:
            channel.send(text)
        except DriverChannelSendError:
            sent = False
        _check(sent == cleared, f"submission requires cleared composer for {text!r}, retry={retry}")
        _check(
            state["enters"] == (2 if retry else 1),
            f"bounded safe Enter count for {text!r}, retry={retry}",
        )
        _check(sum("-l" in call for call in calls) == 1, "submission inserts literal text once")

    for arguments in (
        ("first\nsecond", "› first\n  second", False, True),
        ("a wrapped prompt", "› a wrapped\n  prompt", False, True),
        ("first\nsecond", "› first\n  second", False, False),
        ("original", "› original", True, True),
        ("original", "› original", True, False),
        ("original", "› changed", False, False),
    ):
        case(*arguments)


LIVE_CODEX_BUSY_STATUS_LINE = "\u2022 Working (12m 07s \u00b7 esc to interrupt) \u00b7 Checking peer inbox before ending turn"
"""Verbatim from a real pane, ``tmux capture-pane -p`` on
``fleet-lane-cdx-fix-lm-studio-provisioning-2026-09-08-f0f3ca54`` (Codex
0.153.4) at 2026-09-09T04:0xZ, while that lane was 12 minutes into a turn."""


def _idle_pane(transcript: str) -> str:
    """An idle pane: some transcript, then Codex's empty-composer placeholder.

    The placeholder is NOT an idle signal by itself -- 0.153.4 renders it
    while working too (see :func:`test_ready_gate_reads_the_status_line_not_
    the_placeholder`), which is why these fixtures carry a transcript and a
    status line separately rather than toggling one string.
    """
    return f"{transcript}\n\n\u203a Ask Codex to do anything\n\n  gpt-5.6-terra high"


def test_idle_pane_is_driveable_though_its_transcript_says_working() -> None:
    """RED-FIRST (2026-09-09, iss_af7f6968): the permanent-wedge half.

    The readiness check used to reject a pane if the bare substring
    ``Working`` appeared ANYWHERE in the visible pane. That word is ordinary
    English and ordinary transcript text, so a genuinely idle, healthy pane
    became permanently undriveable the moment it happened to display it --
    silently, while the lane stayed registered, kept heartbeating, and read
    ``live``. The transcript line below is not invented: it is this lane's own
    dispatch brief, which every worker on this unit is told to read.

    FAILING MUTATION: put the bare substring back -- match ``"Working"``
    against the visible pane instead of :data:`_CODEX_BUSY_STATUS_RE`. The
    pane below never stops containing that word, so readiness can never be
    satisfied and ``insert`` raises instead of pasting.
    """
    idle = _idle_pane("**Working dir:** ~/Workspace/example")
    composed = _idle_pane("**Working dir:** ~/Workspace/example").replace(
        "\u203a Ask Codex to do anything",
        "\u203a dispatch text",
    )
    run = _PaneRun([idle, idle, composed, composed, "\u203a dispatch text submitted"])
    clock = _Clock()
    channel = _CodexTmuxDriverChannel(
        tmux_bin="tmux",
        session="codex-working-in-transcript",
        run_fn=run,
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        stable_samples=1,
        verify_timeout_seconds=2.0,
    )
    pasted = ""
    try:
        channel.insert("dispatch text")
        pasted = "ok"
    except DriverChannelSendError as exc:
        pasted = f"RAISED: {exc}"
    _check(
        pasted == "ok",
        "an idle pane whose transcript merely contains the word 'Working' is still driveable (no permanent wedge)",
    )
    literal = [c for c in run.calls if "send-keys" in c and "-l" in c]
    _check(
        [c[-1] for c in literal] == ["dispatch text"],
        "the wedge fix still actually pastes the text, rather than passing by never attempting the send",
    )


def test_ready_gate_reads_the_status_line_not_the_placeholder() -> None:
    """CONTROL for the test above -- the true-positive that must NOT be lost.

    Narrowing a busy check is the risky direction, so this pins the other
    side: a genuinely busy pane must still refuse the paste. It also pins the
    measurement that forced the redesign -- Codex 0.153.4 renders its idle
    composer placeholder AND its busy status line AT THE SAME TIME, so the
    placeholder alone can never decide readiness and the status line is
    load-bearing.

    FAILING MUTATION: drop the busy check from ``_wait_until_ready`` (return
    on the placeholder alone). The fixture below shows the placeholder on
    every capture, so readiness passes immediately and text is pasted into a
    pane that is 12 minutes into someone else's turn.
    """
    busy = _idle_pane(f"prior output\n{LIVE_CODEX_BUSY_STATUS_LINE}")
    _check(
        "\u203a Ask Codex to do anything" in busy,
        "the live busy fixture really does show the idle placeholder too (the measurement this redesign rests on)",
    )
    run = _PaneRun([busy])
    clock = _Clock()
    channel = _CodexTmuxDriverChannel(
        tmux_bin="tmux",
        session="codex-mid-turn",
        run_fn=run,
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        stable_samples=1,
        verify_timeout_seconds=2.0,
    )
    failure = ""
    try:
        channel.insert("must not paste")
    except DriverChannelSendError as exc:
        failure = str(exc)
    _check(bool(failure), "a genuinely mid-turn pane still refuses the paste")
    _check(
        [c for c in run.calls if "send-keys" in c] == [],
        "a mid-turn refusal sends no keystrokes at all",
    )


def test_busy_pane_failure_says_busy_not_broken() -> None:
    """RED-FIRST (2026-09-09): the half that blocked the dispatching session.

    ``spawn_session`` delivers the bootstrap first turn itself, so a
    ``drive_session`` issued straight afterwards races a pane that is busy BY
    CONSTRUCTION for as long as that turn runs -- minutes, against a 10s
    readiness budget. Every readiness timeout used to raise the same sentence
    whatever the cause, so a healthy lane working normally was reported to the
    caller as a delivery failure indistinguishable from a wedged or dead pane.
    PS-Main read that as 9/9 broken dispatch.

    FAILING MUTATION: collapse ``_not_ready_detail`` back to the single
    message ``"never reached an idle prompt; text was not pasted."`` -- the
    busy status line then appears nowhere in the error and the caller cannot
    tell a busy lane from a broken one.
    """
    busy = _idle_pane(f"prior output\n{LIVE_CODEX_BUSY_STATUS_LINE}")
    run = _PaneRun([busy])
    clock = _Clock()
    channel = _CodexTmuxDriverChannel(
        tmux_bin="tmux",
        session="codex-mid-turn",
        run_fn=run,
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        stable_samples=1,
        verify_timeout_seconds=2.0,
    )
    failure = ""
    try:
        channel.insert("must not paste")
    except DriverChannelSendError as exc:
        failure = str(exc)
    _check("still mid-turn" in failure, "a busy pane is reported as busy, not as unreachable")
    _check(
        "esc to interrupt" not in failure,
        "the busy report carries none of the pane's own status line, which is process output",
    )
    _check(
        "retry" in failure,
        "the busy report tells the caller the lane is healthy and the send is worth retrying",
    )


def test_tmux_channel_ready_check_survives_banner_scroll() -> None:
    """RED-FIRST (Lane M, 2026-08-23, workbench/2026-08-23_dispatch_lane_m_
    codex_drive_idle_detector.md): live-measured against a real running Codex
    tmux pane (``fleet-lane-c-inspect-target-3ab14add``, Codex v0.149.0)
    whose startup ``OpenAI Codex (v...)`` banner box had scrolled out of the
    visible pane after several turns of output, while the pane sat genuinely
    idle at ``› Ask Codex to do anything``. The pre-fix ``_wait_until_ready``
    required the literal banner text to be visible; once it scrolls off that
    condition can never be satisfied again, and a real idle pane is reported
    undriveable (``driver_delivery_failed``) forever.

    FAILING MUTATION: restore the old condition in ``_wait_until_ready``
    (``"OpenAI Codex" in visible and "›" in visible and not any busy
    marker``) — the fixture below never puts the banner text back on screen,
    so the unfixed code times out and raises here regardless of tuning.
    A fixture whose pane text still contained the banner would pass before
    and after the fix, proving nothing; this one only passes under the fix.
    """
    scrolled_idle = "some prior turn's output, several screens below the banner box\n• Ran 1 command\n\n› Ask Codex to do anything\n\n  gpt-5.6-terra high · ~/Workspace/example"
    composed = scrolled_idle.replace(
        "› Ask Codex to do anything",
        "› banner has scrolled off",
    )
    run = _PaneRun([scrolled_idle, scrolled_idle, composed, composed, "Working\n› \x1b[2mAsk Codex to do anything\x1b[0m"])
    clock = _Clock()
    channel = _CodexTmuxDriverChannel(
        tmux_bin="tmux",
        session="codex-banner-scrolled",
        run_fn=run,
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        stable_samples=1,
        verify_timeout_seconds=2.0,
    )
    channel.send("banner has scrolled off")
    enters = [call for call in run.calls if call[-1] == "Enter"]
    _check(len(enters) == 1, "a genuinely idle, banner-scrolled-off pane is driveable")


class _RegisterOnlyClient:
    def __init__(self) -> None:
        self.registered: list[dict[str, str]] = []

    def peer_register(self, **kwargs: str) -> dict[str, object]:
        self.registered.append(kwargs)
        return {"registered": True}

    def peer_claim_role(self, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("--no-claim must not call peer_claim_role")


class _FakeWatcherProcess:
    def __init__(self, pid: int = 5151) -> None:
        self.pid = pid
        self.stdout = None
        self.stderr = None


def test_headless_watch_transport_watcher_keeps_spool() -> None:
    """CDX-06 (2026-08-24): the watch-transport sidecar's own ``solet watch``
    invocation must NOT carry --no-spool. codex-0147-dead-spool-retirement
    (2026-08-13) disabled it because stock Codex then had no Stop-hook
    consumer at all; the plugin now ships ``inbox_consumer.py``, a
    SYNCHRONOUS Stop hook that observes this exact spool at every turn
    boundary, so an armed spool is no longer dead weight. Named failing
    mutation: re-adding ``--no-spool`` to ``_start_watcher``'s argv reds
    this leg."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _FakeClient.instances.clear()
        watcher_calls: list[list[str]] = []

        def fake_popen(argv: list[str], **_kwargs: Any) -> _FakeWatcherProcess:
            watcher_calls.append(argv)
            return _FakeWatcherProcess()

        driver = CodexAppServerHostDriver(
            codex_bin=_executable(root, "codex"),
            solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
            solet_name="testhom",
            codex_home=_codex_home(root),
            cwd=root,
            python_executable=str(root / "venv" / "bin" / "python3"),
            client_factory=_FakeClient,  # pyright: ignore[reportArgumentType]
            popen_fn=fake_popen,  # pyright: ignore[reportArgumentType]
        )
        driver.spawn(
            {
                "agent_instance_id": "agi-codex-watch-1",
                "label": "watch-lane",
                "transport": "watch",
                "spawned_by_role": "Coordinator-Main",
            },
        )
        _check(len(watcher_calls) == 1, "watch transport spawns exactly one watcher subprocess")
        argv = watcher_calls[0]
        _check(
            "--no-spool" not in argv,
            f"watcher argv does NOT arm --no-spool (got {argv!r})",
        )
        _check(
            argv.count("--no-claim") == 1,
            "watcher argv still arms --no-claim exactly once (unrelated flag left untouched)",
        )


def test_tmux_watch_transport_pane_command_keeps_spool() -> None:
    """codex_tmux.py's watch-transport counterpart (CDX-06, 2026-08-24): the
    backgrounded ``solet watch`` sidecar launched inside the pane command
    must NOT carry --no-spool. Named failing mutation: re-adding
    ``--no-spool`` to ``_pane_command``'s watch_cmd argv reds this leg."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: Any) -> Any:
            calls.append(argv)
            if argv[1:2] == ["-V"]:
                return SimpleNamespace(returncode=0, stdout="tmux 3.3a", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        driver = CodexTmuxHostDriver(
            codex_bin=_executable(root, "codex"),
            tmux_bin=_executable(root, "tmux"),
            solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
            solet_name="testhom",
            codex_home=_codex_home(root),
            cwd=root,
            python_executable=str(root / "venv" / "bin" / "python3"),
            run_fn=fake_run,
        )
        host_ref = driver.spawn(
            {
                "agent_instance_id": "agi-codex-tmux-watch-1",
                "label": "tmux-watch-lane",
                "transport": "watch",
                "spawned_by_role": "Coordinator-Main",
            },
        )
        new_session_call = next(call for call in calls if "new-session" in call)
        expected_ref = f"fleet-testhom-tmux-watch-lane-{'agi-codex-tmux-watch-1'[-8:]}"
        _check(host_ref == expected_ref, "spawned session name contains the solet name")
        _check(
            new_session_call[new_session_call.index("-s") + 1] == expected_ref,
            "new-session receives the recorded name",
        )
        pane_command = new_session_call[-1]
        pane_tokens = shlex.split(pane_command)
        release_cli = str(root / "venv" / "bin" / "solet-bridge")
        codex_path_override = next(value for value in pane_tokens if value.startswith("shell_environment_policy.set.PATH="))
        path_env = next(value for value in new_session_call if value.startswith("PATH="))
        wake_cli_env = next(value for value in new_session_call if value.startswith("AGENT_WAKE_CLI="))
        _check(
            path_env.removeprefix("PATH=").split(os.pathsep)[0] == str(root / "venv" / "bin"),
            "tmux receives the resolved CLI directory at the front of PATH",
        )
        _check(
            wake_cli_env == f"AGENT_WAKE_CLI={release_cli}",
            "tmux receives the resolved absolute AGENT_WAKE_CLI",
        )
        _check(
            str(root / "venv" / "bin") in codex_path_override,
            "Codex shell policy receives the release CLI directory",
        )
        _check(
            "--no-spool" not in pane_tokens,
            f"tmux pane command does NOT arm the watch sidecar with --no-spool (got {pane_command!r})",
        )
        _check(
            pane_tokens.count("--no-claim") == 1,
            "tmux pane command still arms --no-claim exactly once (unrelated flag left untouched)",
        )


def test_codex_tmux_spawn_arms_the_session_closed_notice() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: Any) -> Any:
            calls.append(argv)
            if argv[1:2] == ["-V"]:
                return SimpleNamespace(returncode=0, stdout="tmux 3.3a", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        driver = CodexTmuxHostDriver(
            codex_bin=_executable(root, "codex"),
            tmux_bin=_executable(root, "tmux"),
            solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
            solet_name="testhom",
            codex_home=_codex_home(root),
            cwd=root,
            python_executable=str(root / "venv" / "bin" / "python3"),
            run_fn=fake_run,
        )
        driver.spawn({"agent_instance_id": "agi-codex-arm1", "label": "codex-arm", "transport": "mcp"})
        _check(
            [driver._tmux_bin, "show-hooks", "-g", "session-closed"] in calls,
            "Codex tmux spawn checks the global session-closed hook",
        )
        hook_call = [
            driver._tmux_bin,
            "set-hook",
            "-ga",
            "session-closed",
            session_closed_hook_command("testhom", driver._solet_bin),
        ]
        _check(calls.count(hook_call) == 1, "Codex tmux spawn arms one session-closed notice")


def test_codex_tmux_spawn_forwards_the_native_launch_prompt() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        calls: list[list[str]] = []

        def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            version = "tmux 3.3a\n" if argv[1:] == ["-V"] else ""
            return subprocess.CompletedProcess(argv, 0, version, "")

        codex = _executable(root, "codex")
        driver = CodexTmuxHostDriver(
            **_codex_driver_kwargs(root, codex),
            tmux_bin=_executable(root, "tmux"),
            run_fn=run,
        )
        spec = {"agent_instance_id": "agi-codex-first-turn", "transport": "mcp"}
        prompt = "--literal café 雪 '$HOME' `echo inert` \\;\n\tsecond line \n\n"
        workspace = root.resolve() / "supplier.workspace"
        workspace.mkdir()
        with patch.dict(os.environ, {"APP_HOME": str(root)}):
            driver.spawn(spec)
            driver.spawn({**spec, "first_turn": prompt})
            driver.spawn({**spec, "first_turn": prompt, "workspace": str(workspace), "supplier_workspace": workspace})
            driver.spawn({**spec, "first_turn": prompt, "workspace": str(workspace), "supplier_workspace": workspace.parent})

        launch = [shlex.split(argv[-1]) for argv in calls if argv[1:2] == ["new-session"]]
        _check(
            driver.capability_report().get("first_turn_on_launch") is True,
            "Codex tmux advertises launch handoff",
        )
        _check(len(launch) == 4, "Codex tmux makes one direct launch per spec")
        if len(launch) == 4:
            without_prompt, with_prompt, supplier_launch, other_workspace = launch
            codex_args = without_prompt[without_prompt.index(codex) :]
            _check("--" not in codex_args, "Codex tmux still launches without a prompt tail")
            _check(
                with_prompt == [*without_prompt, "--", prompt],
                "Codex tmux forwards one opaque positional launch prompt",
            )
            project_overrides = [arg for arg in supplier_launch if arg.startswith("projects=")]
            _check(
                len(project_overrides) == 1 and tomllib.loads(project_overrides[0]) == {"projects": {str(workspace): {"trust_level": "trusted"}}},
                "Codex receives one launch override for the exact supplier workspace",
            )
            _check(
                all(not arg.startswith("projects=") for arg in with_prompt),
                "ordinary Codex starts omit the project trust override",
            )
            _check(all(not arg.startswith("projects=") for arg in other_workspace), "supplier provenance applies only to the launched workspace")
            _check(supplier_launch[-2:] == ["--", prompt], "supplier launch preserves the original positional prompt")
        _check(
            all(argv[1] in {"-V", "new-session", "set", "show-hooks", "set-hook"} for argv in calls),
            "Codex launch attempts zero terminal input",
        )


def test_real_tmux_large_native_launch_preserves_argv() -> None:
    tmux_bin = shutil.which("tmux")
    if tmux_bin is None:
        global _real_tmux_tier_skipped
        _real_tmux_tier_skipped = True
        print("  SKIP  real-tmux native launch argv proof: no tmux binary on this host")
        return

    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir="/tmp") as socket_dir:
        root = Path(tmp)
        recorded = root / "argv.json"
        codex = Path(_executable(root, "codex"))
        program = "import json, sys; print(json.dumps(sys.argv[1:]))"
        recorder = shlex.join([sys.executable, "-c", program])
        pending = shlex.quote(str(recorded.with_suffix(".tmp")))
        codex.write_text(
            f'#!/bin/sh\n{recorder} "$@" > {pending} && mv {pending} {shlex.quote(str(recorded))}\n',
        )
        private_tmux = [tmux_bin, "-S", str(Path(socket_dir) / "tmux.sock"), "-f", "/dev/null"]
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.run([*private_tmux, *argv[1:]], **kwargs)

        driver = CodexTmuxHostDriver(
            **_codex_driver_kwargs(root, str(codex)),
            tmux_bin=tmux_bin,
            run_fn=run,
        )
        prompt = " \t" + ("café 雪 '$HOME' \"#{}~\" `literal` \\\n%if ;\r\t" * 500) + "\n\n"
        try:
            driver.spawn(
                {"agent_instance_id": "agi-codex-large-turn", "transport": "mcp", "first_turn": prompt},
            )
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not recorded.is_file():
                time.sleep(0.02)
            observed = json.loads(recorded.read_text()) if recorded.is_file() else []
            _check(
                [tmux_bin, "start-server", ";", "source-file", "-"] in calls,
                "large Codex launch uses tmux source-file",
            )
            _check(
                not any(argv[1:2] == ["new-session"] for argv in calls),
                "large Codex launch avoids a direct attempt",
            )
            _check(
                observed[-2:] == ["--", prompt],
                "real tmux delivers the large opaque prompt and final LFs as one argv",
            )
        finally:
            subprocess.run([*private_tmux, "kill-server"], check=False, capture_output=True, timeout=5)


def test_codex_tmux_launch_failure_keeps_argv_private() -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", repr((argv, kwargs["input"])))

    driver = CodexTmuxHostDriver(tmux_bin="tmux-fixture", run_fn=run)
    for operation, size in (("new-session", 1), ("source-file", 17_000)):
        command = ["tmux-fixture", "new-session", "opaque-prompt-" + "x" * size]
        try:
            driver._launch_tmux(command)
        except HostCannotSpawnError as exc:
            _check(
                exc.remedy == f"tmux {operation} failed (exit 1)",
                f"Codex {operation} failure reports status without tmux echoing argv or source input",
            )
        else:
            _check(False, f"Codex {operation} failure is raised")


def test_codex_tmux_spawn_warns_when_solet_name_is_empty() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def fake_run(_argv: list[str], **_kwargs: Any) -> Any:
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        driver = CodexTmuxHostDriver(
            codex_bin=_executable(root, "codex"),
            tmux_bin="tmux",
            solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
            python_executable=str(root / "venv" / "bin" / "python3"),
            solet_name="",
            codex_home=_codex_home(root),
            cwd=root,
            run_fn=fake_run,
        )
        with (
            patch.object(driver, "_verify_config", return_value=[]),
            patch("logging.Logger.warning", autospec=True) as warning,
        ):
            host_ref = driver.spawn({"agent_instance_id": "agi-empty-12345678", "label": "empty", "transport": "mcp"})
        _check(host_ref == "fleet-empty-12345678", "empty solet name omits the segment")
        _check(
            any(args and args[0].name == "agent_messaging_plugin.codex_tmux" for args, _kwargs in warning.call_args_list),
            "empty solet name emits a driver warning",
        )


def test_watch_registration_does_not_claim_label() -> None:
    client = _RegisterOnlyClient()
    result = _register_without_claim(
        client,  # type: ignore[arg-type]
        WatchIdentity(
            role="lane-label-not-a-role",
            agent_id="codex",
            agent_session_id="ases-agi-codex-watch",
            agent_instance_id="agi-watch-codex",
        ),
    )
    _check(len(client.registered) == 1, "--no-claim still registers durable presence")
    _check(
        result == {"claimed": False, "reason": "managed_registration_only"},
        "--no-claim returns an explicit non-claim result",
    )


def test_managed_path_preflight_and_host_parity() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        runtime = _codex_tree(root, helper="#!/bin/sh\nexit 0\n")
        common = _codex_driver_kwargs(root, runtime)
        bridge = common["solet_bin"]
        node = _executable(root / "approved-node", "node")
        tmux = _executable(root, "tmux")
        expected_path = os.pathsep.join(
            (
                str(Path(bridge).parent),
                str(Path(runtime).parent),
                "/usr/bin",
                "/bin",
                str(Path(node).parent),
                "/opt/homebrew/bin",
                "/usr/local/bin",
                "/usr/sbin",
                *postgres_bin_directories(),
            )
        )
        calls: list[list[str]] = []
        watcher_envs: list[dict[str, str]] = []

        def fake_run(argv: list[str], **_kwargs: Any) -> Any:
            calls.append(argv)
            return SimpleNamespace(returncode=0, stdout="tmux 3.7" if argv[1:2] == ["-V"] else "", stderr="")

        def fake_popen(argv: list[str], **kwargs: Any) -> _FakeWatcherProcess:
            calls.append(argv)
            watcher_envs.append(kwargs["env"])
            return _FakeWatcherProcess()

        with (
            patch("shutil.which", side_effect=partial(_fixture_node_lookup, node)),
            patch("agent_messaging_plugin.codex_app_server._code_mode_host_remedies", return_value=[]) as probe,
        ):
            app = CodexAppServerHostDriver(
                **common,
                client_factory=_FakeClient,  # pyright: ignore[reportArgumentType]
                popen_fn=fake_popen,  # pyright: ignore[reportArgumentType]
            )
            interactive = CodexTmuxHostDriver(**common, tmux_bin=tmux, run_fn=fake_run)
            _check_positive_managed_path_cases(app, interactive, bridge, expected_path, calls, watcher_envs)
            _check_negative_managed_path_cases((app, interactive), runtime, node, bridge, calls, probe)


def _check_positive_managed_path_cases(
    app: CodexAppServerHostDriver,
    interactive: CodexTmuxHostDriver,
    bridge: str,
    expected_path: str,
    calls: list[list[str]],
    watcher_envs: list[dict[str, str]],
) -> None:
    for ambient in ("/ambient/a:/ambient/b", "/ambient/b:/ambient/a"):
        for transport in ("watch", "mcp"):
            spec = {
                "agent_instance_id": "agi-path-proof",
                "label": "path-proof",
                "transport": transport,
            }
            with patch.dict(
                os.environ,
                {"PATH": ambient, "AGENT_ROLE": "ambient", "ANTHROPIC_AUTH_TOKEN": "fixture"},
            ):
                calls.clear()
                watcher_envs.clear()
                app.spawn(spec)
                interactive.spawn(spec)
            client = _FakeClient.instances[-1]
            app_env = client.kwargs["env"]
            pane = next(call for call in calls if "new-session" in call)
            pane_env = {pane[index + 1].split("=", 1)[0]: pane[index + 1].split("=", 1)[1] for index, arg in enumerate(pane) if arg == "-e"}
            overrides = [client.kwargs["argv"], shlex.split(pane[-1])]
            identity = _check_managed_path_identity(app_env, pane_env, overrides, expected_path, bridge, ambient, transport)
            _check_managed_path_transport(transport, watcher_envs, app_env, expected_path, bridge, calls, identity, overrides)


def _check_managed_path_identity(
    app_env: dict[str, str],
    pane_env: dict[str, str],
    overrides: list[list[str]],
    expected_path: str,
    bridge: str,
    ambient: str,
    transport: str,
) -> dict[str, str]:
    toml_path = f"shell_environment_policy.set.PATH={json.dumps(expected_path)}"
    _check(
        app_env["PATH"] == pane_env.get("PATH") == expected_path and all(toml_path in args for args in overrides),
        f"{transport} process, pane launch, and both hook PATHs are exact with ambient {ambient}",
    )
    identity = {
        "SOLET_NAME": "testhom",
        "AGENT_IDENTITY": "codex",
        "AGENT_INSTANCE_ID": "agi-path-proof",
        "AGENT_SESSION_ID": "ases-agi-path-proof",
        "AGENT_SESSION_LABEL": "path-proof",
        "AGENT_WAKE_CLI": bridge,
        "FLEET_TRANSPORT": transport,
    }
    _check(
        all(app_env.get(key) == pane_env.get(key) == value for key, value in identity.items()) and all(key not in env for env in (app_env, pane_env) for key in ("AGENT_ROLE", "ANTHROPIC_AUTH_TOKEN")),
        f"{transport} preserves testhom fixture identity and filters provider and role env",
    )
    return identity


def _check_managed_path_transport(
    transport: str,
    watcher_envs: list[dict[str, str]],
    app_env: dict[str, str],
    expected_path: str,
    bridge: str,
    calls: list[list[str]],
    identity: dict[str, str],
    overrides: list[list[str]],
) -> None:
    if transport == "watch":
        _check(
            watcher_envs == [app_env] and app_env["PATH"] == expected_path and [bridge, "watch", "--agent-id", "codex", "--no-claim", "--exit-with-parent", "4242"] in calls,
            "app-server watch inherits the exact primary PATH and identity",
        )
    else:
        _check(
            not watcher_envs and all(all(f"mcp_servers.testhom.env.{key}={json.dumps(value)}" in args for key, value in identity.items()) for args in overrides),
            "both MCP configurations carry the testhom fixture identity",
        )


def _check_negative_managed_path_cases(
    drivers: tuple[CodexAppServerHostDriver, CodexTmuxHostDriver],
    runtime: str,
    node: str,
    bridge: str,
    calls: list[list[str]],
    probe: MagicMock,
) -> None:
    shadow = _executable(Path(runtime).parent, "node")
    valid_spec = {"agent_instance_id": "agi-preflight", "transport": "watch"}
    for expected, executable in (
        ("node_shadowed_by_earlier_sibling", shadow),
        ("node", node),
        ("bridge", bridge),
        ("runtime", runtime),
        ("agent_instance_id", None),
    ):
        if executable and executable != shadow:
            Path(executable).chmod(0o644)
        for driver in drivers:
            _check_managed_path_refusal(driver, executable, valid_spec, expected, calls, probe)
        if executable == shadow:
            Path(shadow).unlink()
        elif executable:
            Path(executable).chmod(0o755)


def _check_managed_path_refusal(
    driver: CodexAppServerHostDriver | CodexTmuxHostDriver,
    executable: str | None,
    valid_spec: dict[str, str],
    expected: str,
    calls: list[list[str]],
    probe: MagicMock,
) -> None:
    calls.clear()
    _FakeClient.instances.clear()
    probe.reset_mock()
    error = ""
    try:
        driver.spawn(valid_spec if executable else {})
    except HostCannotSpawnError as exc:
        error = str(exc)
    _check(
        expected in error and not calls and not _FakeClient.instances and not probe.called,
        f"{expected}: {type(driver).__name__} refuses before any host or code-mode call (error={error!r})",
    )


def test_real_tmux_worker_overrides_shell_entry_path() -> None:
    tmux_bin = shutil.which("tmux")
    if tmux_bin is None:
        global _real_tmux_tier_skipped
        _real_tmux_tier_skipped = True
        print("  SKIP  real-tmux worker PATH proof: no tmux binary on this host")
        return
    with (
        tempfile.TemporaryDirectory() as tmp,
        tempfile.TemporaryDirectory(dir="/tmp") as socket_dir,
    ):
        root = Path(tmp)
        shell_entry = root / "shell-entry"
        worker = root / "worker"
        watcher = root / "watcher"
        runtime = _executable(root / "runtime", "codex")
        common = _codex_driver_kwargs(root, runtime)
        bridge = common["solet_bin"]
        node = _executable(root / "node-tools", "node")
        marker = 'printf "%s\\n" "$PATH" "$SOLET_NAME" "$AGENT_INSTANCE_ID" "$AGENT_SESSION_ID" "$AGENT_SESSION_LABEL" "$AGENT_WAKE_CLI"'
        Path(runtime).write_text(f"#!/bin/sh\n{{ {marker}; printf 'bridge=%s\\n' \"$(command -v solet-bridge)\"; }} > {shlex.quote(str(worker))}\nexec /bin/sleep 20\n")
        Path(bridge).write_text(f"#!/bin/sh\n{marker} > {shlex.quote(str(watcher))}\n")
        expected_path = os.pathsep.join(
            (
                str(Path(bridge).parent),
                str(Path(runtime).parent),
                "/usr/bin",
                "/bin",
                str(Path(node).parent),
                "/opt/homebrew/bin",
                "/usr/local/bin",
                "/usr/sbin",
                *postgres_bin_directories(),
            )
        )
        sentinel = "/fixture-shell-entry:/usr/bin:/bin"
        expected_identity = ["testhom", "agi-real-path", "ases-agi-real-path", "real-path", bridge]
        private_tmux = [tmux_bin, "-S", str(Path(socket_dir) / "tmux.sock"), "-f", "/dev/null"]

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[1:2] == ["new-session"]:
                fixture_prefix = f"export PATH={shlex.quote(sentinel)}; printf '%s\\n' \"$PATH\" > {shlex.quote(str(shell_entry))}; "
                argv = [*argv[:-1], fixture_prefix + argv[-1]]
            return subprocess.run([*private_tmux, *argv[1:]], **kwargs)

        driver = CodexTmuxHostDriver(**common, tmux_bin=tmux_bin, run_fn=run)
        try:
            with patch("shutil.which", side_effect=partial(_fixture_node_lookup, node)):
                driver.spawn(
                    {
                        "agent_instance_id": "agi-real-path",
                        "label": "real-path",
                        "transport": "watch",
                    }
                )
            deadline = time.monotonic() + 10
            capture_sizes = ((shell_entry, 1), (worker, 7), (watcher, 6))
            while time.monotonic() < deadline and not all(path.is_file() and path.read_text().count("\n") == size for path, size in capture_sizes):
                time.sleep(0.02)
            _check(
                shell_entry.read_text().splitlines() == [sentinel],
                "real tmux shell-entry PATH equals the fixture sentinel",
            )
            child = worker.read_text().splitlines()
            watch = watcher.read_text().splitlines()
            _check(
                child[0] == expected_path,
                f"real tmux child PATH equals the bounded PATH (observed {child[0]!r})",
            )
            _check(
                watch[0] == expected_path,
                f"real tmux watcher PATH equals the bounded PATH (observed {watch[0]!r})",
            )
            _check(
                child[1:-1] == watch[1:] == expected_identity,
                "real tmux child and watcher preserve the testhom fixture identity",
            )
            _check(
                child[-1] == f"bridge={bridge}",
                "real tmux worker resolves bare solet-bridge to the owned executable",
            )
        finally:
            subprocess.run([*private_tmux, "kill-server"], check=False, capture_output=True, timeout=5)


def test_real_tmux_parked_composer_requires_interrupt_before_drive() -> None:
    """A parked Codex-like pane strands a drive until an Escape recovery.

    RED FIRST: current ``_CodexTmuxDriverChannel`` exposes no interruption
    seam.  The first send therefore leaves its text visibly composed and
    raises the established ``did not stabilize before Enter`` error.  The
    post-repair leg can issue exactly one Escape, wait for the real idle
    placeholder, and then prove the subsequent text is consumed.

    The refusal samples are scripted to be byte-distinct, so the assertion
    cannot depend on a Python spinner thread winning a scheduling race.  The
    stranded-composer and post-Escape recovery observations remain a real,
    uniquely named tmux session with a disposable raw-terminal stand-in; it
    never targets a fleet pane or starts a Codex model process.
    Failing mutation: remove ``interrupt_park`` or call it after ``send``.
    """
    tmux_bin = shutil.which("tmux")
    if tmux_bin is None:
        # AMBIENT DEPENDENCE, NOT A DEFECT. This leg needs a real tmux binary on
        # the host; every other leg here is hermetic. Failing hard made this smoke
        # 1 of the 14 BLOCKING rows in the r21 born-clone verdict (sealed
        # 254700866ab0…) with "real-tmux parked-composer proof requires a tmux
        # binary" — 66 legs passed, 1 failed, and the seed was refused for an
        # absent host tool rather than anything about the seed. The sibling
        # tmux_adapter_smoke.py has always handled the identical condition by
        # skipping, which is why it sits in that same verdict's TOLERATED
        # environment-dependent rows. Repaired to match it (Architect
        # arm-149e5889 A): the remaining legs still run and report their counts,
        # any real failure among them still exits 1, and only an otherwise-clean
        # run degrades to the gate's exit-77 skip.
        global _real_tmux_tier_skipped
        _real_tmux_tier_skipped = True
        print("  SKIP  real-tmux parked-composer proof: no tmux binary on this host")
        return
    with (
        tempfile.TemporaryDirectory() as raw,
        tempfile.TemporaryDirectory(dir="/tmp") as socket_dir,
    ):
        root = Path(raw)
        wrapper = root / "private-tmux"
        wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(tmux_bin)} -S {shlex.quote(str(Path(socket_dir) / "tmux.sock"))} "$@"\n')
        wrapper.chmod(0o755)
        tmux_bin = str(wrapper)
        parked_stub = root / "parked-codex-stub.py"
        parked_stub.write_text(
            "import os\n"
            "import sys\n"
            "import termios\n"
            "import threading\n"
            "import time\n"
            "import tty\n"
            "fd = sys.stdin.fileno()\n"
            "prior = termios.tcgetattr(fd)\n"
            "tty.setraw(fd)\n"
            "def emit(text):\n"
            "    os.write(sys.stdout.fileno(), text.encode())\n"
            "parked = True\n"
            "composer = ''\n"
            "emit('Checking peer inbox before ending turn\\r\\n› Ask Codex to do anything')\n"
            "def spin():\n"
            "    marker = 0\n"
            "    while parked:\n"
            "        emit('\\r\\nPark poll ' + str(marker % 2))\n"
            "        marker += 1\n"
            "        time.sleep(0.02)\n"
            "threading.Thread(target=spin, daemon=True).start()\n"
            "try:\n"
            "    while True:\n"
            "        key = os.read(fd, 1)\n"
            "        if key == b'\\x1b':\n"
            "            parked = False\n"
            "            composer = ''\n"
            "            emit('\\x1b[2J\\x1b[H› Ask Codex to do anything\\r\\n')\n"
            "        elif parked:\n"
            "            if key not in (b'\\r', b'\\n'):\n"
            "                composer += key.decode(errors='replace')\n"
            "                emit('\\x1b[2K\\r› ' + composer)\n"
            "        elif key == b'\\r':\n"
            "            emit('\\r\\nWorking\\r\\n› \\x1b[2mAsk Codex to do anything\\x1b[0m')\n"
            "        elif key != b'\\n':\n"
            "            composer += key.decode(errors='replace')\n"
            "            emit('\\x1b[2K\\r› ' + composer)\n"
            "finally:\n"
            "    termios.tcsetattr(fd, termios.TCSADRAIN, prior)\n",
            encoding="utf-8",
        )
        session = f"park-drive-red-{os.getpid()}-{time.monotonic_ns()}"
        subprocess.run(
            [tmux_bin, "new-session", "-d", "-s", session, sys.executable, str(parked_stub)],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        try:
            scripted_parked_captures = False
            refusal_scripted = False
            capture_marker = 0

            def run_fn(argv: list[str], **kwargs: Any) -> Any:
                """Make the refusal proof deterministic without faking recovery."""
                nonlocal capture_marker, refusal_scripted, scripted_parked_captures
                if "-l" in argv and not refusal_scripted:
                    scripted_parked_captures = True
                    refusal_scripted = True
                if scripted_parked_captures and "capture-pane" in argv:
                    capture_marker += 1
                    return SimpleNamespace(
                        returncode=0,
                        stdout=f"Park poll scripted-{capture_marker}",
                        stderr="",
                    )
                return subprocess.run(argv, **kwargs)

            channel = _CodexTmuxDriverChannel(
                tmux_bin=tmux_bin,
                session=session,
                run_fn=run_fn,
                verify_timeout_seconds=0.4,
                poll_interval_seconds=0.05,
                stable_samples=1,
            )
            stranded = False
            try:
                channel.send("parked composer proof")
            except DriverChannelSendError as exc:
                stranded = "did not stabilize before Enter" in str(exc)
            scripted_parked_captures = False
            capture = subprocess.run(
                [tmux_bin, "capture-pane", "-p", "-t", session],
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
            _check(stranded, "RED proof: parked pane refuses the pre-repair drive")
            _check(
                "parked composer proof" in capture.stdout,
                "RED proof: failed drive leaves its text visibly stranded in the composer",
            )
            interrupt_park = getattr(channel, "interrupt_park", None)
            if not callable(interrupt_park):
                _check(False, "RED proof: Codex tmux channel has no parked-pane interrupt seam")
                return
            # Only the refusal above needs the short budget. The recovery types into a real
            # terminal, which a busy host answers late: it gets the channel's own budget.
            recovery = _CodexTmuxDriverChannel(
                tmux_bin=tmux_bin,
                session=session,
                run_fn=run_fn,
                poll_interval_seconds=0.05,
                stable_samples=1,
            )
            recovery.interrupt_park()
            recovery.send("recovered parked drive")
            capture = subprocess.run(
                [tmux_bin, "capture-pane", "-p", "-t", session],
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
            _check(
                "Working" in capture.stdout,
                "Escape recovery reaches a consumed post-park drive",
            )
            _check(
                capture.stdout.rstrip().endswith("Ask Codex to do anything"),
                "the recovered drive leaves no active composer text after submission",
            )
        finally:
            subprocess.run(
                [tmux_bin, "kill-session", "-t", session],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
            subprocess.run([tmux_bin, "kill-server"], check=False, capture_output=True, text=True, timeout=5)


def main() -> int:
    tests = [
        test_runtime_registry_is_orthogonal,
        test_local_name_reaches_codex_registration_identity_on_both_hosts,
        test_runtime_is_schema_backed_and_carried_by_spawn,
        test_headless_spawn_uses_codex_native_config_and_identity,
        test_codex_provider_overlay_is_refused_loud,
        test_codex_environment_does_not_adopt_parent_runtime_or_provider,
        test_codex_environment_exposes_resolved_solet_cli,
        test_verify_config_fails_loud_without_coordination_plugin,
        test_wedged_code_mode_host_refuses_the_spawn_on_both_hosts,
        test_healthy_and_absent_code_mode_hosts_do_not_block_a_spawn,
        test_dangling_code_mode_host_symlink_fails_loud,
        test_solet_cli_resolves_from_active_venv_when_path_is_minimal,
        test_tmux_driver_resolves_codex_and_tmux_from_local_bin_when_path_is_minimal,
        test_app_server_channel_translates_clear_compact_and_active_turn,
        test_tmux_channel_verifies_styled_pickup,
        test_tmux_host_uses_exact_targets_and_rejects_invalid_refs,
        test_tmux_channel_enter_waits_for_baseline_change,
        test_tmux_channel_refuses_two_enter_noops,
        test_tmux_submission_requires_cleared_composer_and_safe_retry,
        test_tmux_channel_ready_check_survives_banner_scroll,
        test_idle_pane_is_driveable_though_its_transcript_says_working,
        test_ready_gate_reads_the_status_line_not_the_placeholder,
        test_busy_pane_failure_says_busy_not_broken,
        test_managed_path_preflight_and_host_parity,
        test_real_tmux_worker_overrides_shell_entry_path,
        test_real_tmux_parked_composer_requires_interrupt_before_drive,
        test_headless_watch_transport_watcher_keeps_spool,
        test_tmux_watch_transport_pane_command_keeps_spool,
        test_codex_tmux_spawn_arms_the_session_closed_notice,
        test_codex_tmux_spawn_forwards_the_native_launch_prompt,
        test_real_tmux_large_native_launch_preserves_argv,
        test_codex_tmux_launch_failure_keeps_argv_private,
        test_codex_tmux_spawn_warns_when_solet_name_is_empty,
        test_watch_registration_does_not_claim_label,
    ]
    for test in tests:
        test()
    print(f"\nPASSED: {_passed}")
    print(f"FAILED: {len(_failed)}")
    for label in _failed:
        print(f"  - {label}")
    # Counts are reported FIRST, and a real failure still exits 1: an absent host
    # binary must never mask a genuine regression in the hermetic legs.
    if _failed:
        return 1
    if _real_tmux_tier_skipped:
        print(f'{_SKIP_WITNESS_PREFIX}{{"reason": "ambient_executable_missing", "executable": "tmux"}}')
        print(f"SKIP: no tmux binary on this host -- the real-tmux parked-composer proof (_case_real_tmux_parked_composer) disclosed the gap rather than running; the {_passed} hermetic checks ran and passed.")
        return _SKIP_EXIT_CODE
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
