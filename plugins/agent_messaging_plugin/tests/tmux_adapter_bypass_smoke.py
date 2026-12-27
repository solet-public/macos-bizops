#!/usr/bin/env python3
"""Claude startup confirmation regressions for the tmux host driver.

All panes and tmux commands in this module are fakes. Shared driver fixtures
remain in tmux_adapter_smoke, whose real-tmux tier is not invoked here.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))

import tmux_adapter_smoke as shared  # noqa: E402
from tmux_adapter_smoke import (  # noqa: E402
    _BEDROCK_MARKER,
    _check,
    _configured_driver,
    _confirm_flow_run_fn,
    _extract_claude_argv_from_pane_command,
    _FakeCompleted,
    _is_send_enter,
)

from agent_messaging_plugin.channel_support import THIRD_PARTY_PROVIDER_ENV_MARKERS, provider_ignores_dev_channels  # noqa: E402
from agent_messaging_plugin.session_hosts import DriverChannelSendError, HostCannotSpawnError  # noqa: E402
from agent_messaging_plugin.tmux_adapter import _effective_spawn_env, _needs_dev_channels_confirmation, _pane_shows_dev_channels_prompt  # noqa: E402
from agent_messaging_plugin.tmux_driver_channel import _TmuxSendKeysDriverChannel  # noqa: E402


@contextlib.contextmanager
def _effective_env_marker(value: str | None) -> Any:
    """Set (or SCRUB) the third-party-provider marker in this process's own
    environment for the duration of a leg, then restore it exactly.

    Scrubbing matters as much as setting: this smoke can run inside a spawned
    fleet worker, whose environment is whatever the daemon that spawned it
    carried. A leg asserting "no third-party behaviour" that merely INHERITED
    the ambient environment would be a negative control that never controlled
    anything -- it would pass on a clean box and silently invert on a
    Bedrock-configured one. ``value=None`` is the ``env -u`` equivalent.
    """
    previous = os.environ.get(_BEDROCK_MARKER)
    if value is None:
        os.environ.pop(_BEDROCK_MARKER, None)
    else:
        os.environ[_BEDROCK_MARKER] = value
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(_BEDROCK_MARKER, None)
        else:
            os.environ[_BEDROCK_MARKER] = previous


def _third_party_provider_run_fn(calls: list[list[str]]) -> Any:
    """A fake ``run_fn`` that plays what a third-party provider ACTUALLY does
    (adopter's live pane capture, §39.1): Claude Code reports the dev-channels
    flag as ignored and sits at a ready prompt -- the confirmation markers
    never appear, on any poll, ever. Under the pre-fix driver this is precisely
    the input that burned the full confirm timeout and then killed a
    fully-booted worker."""

    def _fake(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        if "capture-pane" in cmd:
            return _FakeCompleted(
                stdout=("--dangerously-load-development-channels ignored (server:testhom)\nChannels are not available on third-party providers\n> \n"),
            )
        return _FakeCompleted(returncode=0)

    return _fake


def test_spawn_confirms_bypass_then_dev_channels_prompt() -> None:
    """The first Enter must accept the selected Yes row, then confirm channels."""
    calls: list[list[str]] = []
    keys: list[str] = []

    def run_fn(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        if "send-keys" in cmd and "-l" not in cmd:
            keys.append(cmd[-1])
        if "capture-pane" in cmd:
            if keys == ["Down", "Enter", "Enter"]:
                return _FakeCompleted(stdout="TUI booted, channels active\n")
            if keys == ["Down", "Enter"]:
                return _FakeCompleted(stdout="WARNING: Loading development channels\nEnter to confirm\n")
            return _FakeCompleted(
                stdout="WARNING: Claude Code running in Bypass Permissions mode\n❯ No, exit\nYes, I accept\nEnter to confirm · Esc to cancel\n",
            )
        return _FakeCompleted()

    with tempfile.TemporaryDirectory() as tmp:
        driver = _configured_driver(Path(tmp), run_fn=run_fn, confirm_timeout_seconds=0.05)
        host_ref = driver.spawn({"agent_instance_id": "agi-bypass01", "label": "lane-bypass"})
        _check(host_ref == "fleet-testhom-lane-bypass-bypass01", "bypass then channels returns the expected host reference")
        _check(keys == ["Down", "Enter", "Enter"], "bypass then channels sends exactly Down, Enter, Enter")
        _check(sum(_is_send_enter(cmd) for cmd in calls) == 2, "each dialogue receives one literal Enter")
        _check(not any("kill-session" in cmd for cmd in calls), "both confirmed dialogues preserve the session")


def test_provider_spawn_confirms_bypass_without_dev_channels() -> None:
    """R1: omitting development channels must retain bypass confirmation."""
    calls: list[list[str]] = []
    keys: list[str] = []

    def run_fn(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        if "send-keys" in cmd and "-l" not in cmd:
            keys.append(cmd[-1])
        if "capture-pane" in cmd:
            if keys == ["Down", "Enter"]:
                return _FakeCompleted(stdout="TUI booted on provider\n")
            return _FakeCompleted(
                stdout="WARNING: Claude Code running in Bypass Permissions mode\nNo, exit\nYes, I accept\nEnter to confirm · Esc to cancel\n",
            )
        return _FakeCompleted()

    with tempfile.TemporaryDirectory() as tmp, _effective_env_marker("1"):
        driver = _configured_driver(Path(tmp), run_fn=run_fn, confirm_timeout_seconds=0.05)
        host_ref = driver.spawn({"agent_instance_id": "agi-provider-bypass", "transport": "watch"})
        launch = next(cmd for cmd in calls if "new-session" in cmd)
        argv = _extract_claude_argv_from_pane_command(launch[-1])
        _check("--dangerously-load-development-channels" not in argv, "R1 provider fixture omits development channels")
        _check(argv[argv.index("--permission-mode") + 1] == "bypassPermissions", "R1 provider fixture retains bypass mode")
        _check(bool(host_ref), "provider bypass confirmation returns a host reference without a dev dialogue")
        _check(keys == ["Down", "Enter"], "R1 provider bypass receives exactly Down, Enter without development channels")
        _check(not any("kill-session" in cmd for cmd in calls), "confirmed provider bypass preserves the session")


def test_provider_spawn_without_bypass_dialogue_returns_after_bounded_wait() -> None:
    """Already-accepted bypass mode need not display a dialogue at startup."""
    calls: list[list[str]] = []
    with tempfile.TemporaryDirectory() as tmp, _effective_env_marker("1"):
        driver = _configured_driver(
            Path(tmp),
            run_fn=_third_party_provider_run_fn(calls),
            confirm_timeout_seconds=0.05,
            confirm_poll_interval_seconds=0.01,
        )
        host_ref = driver.spawn({"agent_instance_id": "agi-accepted-bypass", "transport": "watch"})
        _check(bool(host_ref), "an absent optional bypass dialogue still returns the provider session")
        _check(any("capture-pane" in cmd for cmd in calls), "bypass mode is inspected even when no dialogue appears")
        _check(not any("send-keys" in cmd for cmd in calls), "no acceptance keys are sent when the optional dialogue is absent")
        _check(not any("kill-session" in cmd for cmd in calls), "absence of an optional bypass dialogue never kills the session")


def test_spawn_dev_channels_without_bypass_sends_only_enter() -> None:
    """A non-bypass argv retains the original single-Enter confirmation."""
    calls: list[list[str]] = []
    with tempfile.TemporaryDirectory() as tmp:
        driver = _configured_driver(Path(tmp), run_fn=_confirm_flow_run_fn(calls))
        host_ref = driver.spawn(
            {"agent_instance_id": "agi-devonly1", "permission_mode": "default"},
        )
        launch = next(cmd for cmd in calls if "new-session" in cmd)
        argv = _extract_claude_argv_from_pane_command(launch[-1])
        _check(argv[argv.index("--permission-mode") + 1] == "default", "the dev-only fixture has no bypass mode")
        sent = [cmd for cmd in calls if "send-keys" in cmd]
        _check(sent == [[driver._tmux_bin, "send-keys", "-t", f"={host_ref}:", "Enter"]], "dev-only path sends Enter to the exact pane and sends no Down")
        captures = [cmd for cmd in calls if "capture-pane" in cmd]
        _check(
            bool(captures) and all(cmd[cmd.index("-t") + 1] == f"={host_ref}:" for cmd in captures),
            "dev-only confirmation captures the exact pane",
        )
        _check(not any("kill-session" in cmd for cmd in calls), "dev-only confirmation returns without cleanup")


def test_spawn_refuses_when_bypass_prompt_never_clears() -> None:
    """A visible bypass dialogue that stays after confirmation is terminal."""
    calls: list[list[str]] = []

    def run_fn(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        if "capture-pane" in cmd:
            return _FakeCompleted(
                stdout="WARNING: Claude Code running in Bypass Permissions mode\nNo, exit\nYes, I accept\nEnter to confirm · Esc to cancel\n",
            )
        return _FakeCompleted()

    with tempfile.TemporaryDirectory() as tmp:
        driver = _configured_driver(
            Path(tmp),
            run_fn=run_fn,
            confirm_timeout_seconds=0.05,
            confirm_poll_interval_seconds=0.01,
        )
        refused = False
        try:
            driver.spawn({"agent_instance_id": "agi-bypass02"})
        except HostCannotSpawnError as exc:
            refused = True
            _check("still showed the Bypass Permissions dialogue" in str(exc), "the refusal identifies the stuck bypass dialogue")
        _check(refused, "a bypass dialogue that never clears cannot return a host reference")
        _check([cmd[-1] for cmd in calls if "send-keys" in cmd] == ["Down", "Enter"], "the stuck bypass receives Down and Enter without a dev-channels Enter")
        _check(sum("kill-session" in cmd for cmd in calls) == 1, "the stuck fake session is cleaned up exactly once")


_WORKSPACE_TRUST_SCREEN = "Trust this folder?\n❯ No, exit\n  Yes, I trust this folder\nenter to confirm · esc to cancel\n"
_WORKSPACE_TRUST_SELECTED = "Trust this folder?\n  No, exit\n❯ Yes, I trust this folder\nenter to confirm · esc to cancel\n"


def test_registered_workspace_trust_precedes_other_dialogues() -> None:
    screens = iter(
        (
            _WORKSPACE_TRUST_SCREEN,
            _WORKSPACE_TRUST_SELECTED,
            "Bypass Permissions mode\nYes, I accept\n",
            "WARNING: Loading development channels\nEnter to confirm\n",
            "❯\n",
        ),
    )
    screen = next(screens)
    keys: list[tuple[str, ...]] = []
    sleeps: list[float] = []

    def _fake(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        nonlocal screen
        if "capture-pane" in cmd:
            return _FakeCompleted(stdout=screen)
        if "send-keys" in cmd:
            keys.append(tuple(cmd[4:]))
            if _is_send_enter(cmd) or screen == _WORKSPACE_TRUST_SCREEN:
                screen = next(screens)
        return _FakeCompleted()

    with tempfile.TemporaryDirectory() as tmp, _effective_env_marker(None):
        root = Path(tmp).resolve()
        workspace = root / "approved"
        workspace.mkdir()
        alias = root / "alias"
        alias.symlink_to(workspace, target_is_directory=True)
        driver = _configured_driver(root, run_fn=_fake, confirm_timeout_seconds=1)
        driver._sleep_fn = sleeps.append
        driver.spawn({"agent_instance_id": "agi-approved", "workspace": str(alias), "supplier_workspace": workspace})
    _check(keys == [("Down",), ("Enter",), ("Down",), ("Enter",), ("Enter",)], "exact registered cwd clears trust before bypass and development channels")
    _check(sleeps == [0.4], "successful workspace trust waits once before the first Down")


def test_registered_workspace_trust_retries_once_after_reset() -> None:
    _check_workspace_trust_retry(reset_again=False)
    _check_workspace_trust_retry(reset_again=True)


def _check_workspace_trust_retry(*, reset_again: bool) -> None:
    screen = _WORKSPACE_TRUST_SCREEN
    events: list[str | float] = []

    def _fake(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        nonlocal screen
        if "capture-pane" in cmd:
            return _FakeCompleted(stdout=screen)
        if "send-keys" in cmd:
            key = cmd[-1]
            events.append(key)
            if key == "Down":
                screen = _WORKSPACE_TRUST_SELECTED
            else:
                screen = _WORKSPACE_TRUST_SCREEN if events.count("Enter") == 1 or reset_again else "❯\n"
        if "kill-session" in cmd:
            events.append("kill")
        return _FakeCompleted()

    with tempfile.TemporaryDirectory() as tmp, _effective_env_marker("1"):
        root = Path(tmp).resolve()
        driver = _configured_driver(root, run_fn=_fake, confirm_timeout_seconds=1)
        driver._sleep_fn = events.append
        try:
            driver.spawn({"agent_instance_id": "agi-trust-retry", "workspace": str(root), "supplier_workspace": root, "permission_mode": "default"})
        except HostCannotSpawnError as exc:
            _check(reset_again and "did not advance past workspace trust" in str(exc), "a second reset reports workspace trust failure")
        else:
            _check(not reset_again, "a settled retry can advance workspace trust")
    expected: list[str | float] = [0.4, "Down", "Enter", 0.4, "Down", "Enter"]
    if reset_again:
        expected.append("kill")
    _check(events == expected, f"workspace trust settles before each Down and at most one retry runs (got {events})")


def test_unapproved_workspace_trust_receives_no_keys() -> None:
    calls: list[list[str]] = []

    def _fake(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        return _FakeCompleted(stdout=_WORKSPACE_TRUST_SCREEN) if "capture-pane" in cmd else _FakeCompleted()

    with tempfile.TemporaryDirectory() as tmp, _effective_env_marker("1"):
        root = Path(tmp).resolve()
        driver = _configured_driver(root, run_fn=_fake, confirm_timeout_seconds=0.05)
        for supplier_workspace in (None, str(root), root.parent):
            driver.spawn(
                {
                    "agent_instance_id": "agi-unapproved",
                    "workspace": str(root),
                    "supplier_workspace": supplier_workspace,
                    "permission_mode": "default",
                },
            )
    _check(not any("capture-pane" in call or "send-keys" in call for call in calls), "ordinary, serialized and mismatched facts leave folder trust alone")


def test_registered_workspace_trust_timeout_kills_stalled_pane() -> None:
    calls: list[list[str]] = []

    def _fake(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        return _FakeCompleted(stdout=_WORKSPACE_TRUST_SCREEN) if "capture-pane" in cmd else _FakeCompleted()

    with tempfile.TemporaryDirectory() as tmp, _effective_env_marker("1"):
        root = Path(tmp).resolve()
        driver = _configured_driver(root, run_fn=_fake, confirm_timeout_seconds=0.45)
        try:
            driver.spawn({"agent_instance_id": "agi-trust-stuck", "workspace": str(root), "supplier_workspace": root})
        except HostCannotSpawnError as exc:
            _check("workspace trust" in str(exc), f"stalled trust refusal names the dialogue (got: {exc})")
        else:
            _check(False, "stalled workspace trust refuses the launch")
    _check(sum("kill-session" in call for call in calls) == 1, "workspace trust timeout kills its pane")
    _check(sum("send-keys" in call and call[-1] == "Down" for call in calls) == 1, "workspace trust selection is tried once")
    _check(not any(_is_send_enter(call) for call in calls), "workspace trust receives no Enter until the positive choice is visible")


def test_dev_channels_prompt_requires_its_warning_marker() -> None:
    """Shared confirmation instructions cannot identify development channels."""
    _check(not _pane_shows_dev_channels_prompt("Enter to confirm · Esc to cancel"), "shared Enter instructions alone do not match development channels")
    _check(
        not _pane_shows_dev_channels_prompt("WARNING: Claude Code running in Bypass Permissions mode\nYes, I accept\nEnter to confirm · Esc to cancel"),
        "the bypass dialogue does not match development channels",
    )
    _check(_pane_shows_dev_channels_prompt("WARNING: Loading development channels\nEnter to confirm"), "the actual development-channels warning still matches")


def test_driver_channel_uses_exact_pane_targets() -> None:
    calls: list[list[str]] = []

    def run_fn(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        return _FakeCompleted()

    channel = _TmuxSendKeysDriverChannel(
        tmux_bin="tmux",
        session="named-session",
        run_fn=run_fn,
        stable_timeout_seconds=0,
    )
    channel.send("message")
    channel._capture_pane_colored()
    targeted = [cmd for cmd in calls if "-t" in cmd]
    _check(
        {cmd[1] for cmd in targeted} == {"paste-buffer", "capture-pane", "send-keys"},
        "the channel exercised paste, capture and send",
    )
    _check(
        all(cmd[cmd.index("-t") + 1] == "=named-session:" for cmd in targeted),
        "the channel uses a colon-terminated exact pane target for every targeted command",
    )
    failing_channel = _TmuxSendKeysDriverChannel(
        tmux_bin="tmux",
        session="named-session",
        run_fn=lambda *_args, **_kw: _FakeCompleted(returncode=1),
    )
    failure = ""
    try:
        failing_channel.insert("message")
    except DriverChannelSendError as exc:
        failure = str(exc)
    _check(
        failure == "tmux pane 'named-session' did not accept the composer insert.",
        "channel failure identifies the raw session name",
    )


def test_driver_host_operations_use_exact_targets() -> None:
    calls: list[list[str]] = []

    def run_fn(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        return _FakeCompleted()

    with tempfile.TemporaryDirectory() as tmp:
        driver = _configured_driver(Path(tmp), run_fn=run_fn)
        driver.alive("named-session")
        driver._capture_pane_text("named-session")
        driver._pane_pid("named-session")
        driver._kill_session("named-session")
    targets = {cmd[1]: cmd[cmd.index("-t") + 1] for cmd in calls if "-t" in cmd}
    _check(
        targets
        == {
            "has-session": "=named-session",
            "capture-pane": "=named-session:",
            "list-panes": "=named-session:",
            "kill-session": "=named-session",
        },
        f"host operations use exact targets of the right kind (got {targets!r})",
    )


def test_invalid_session_reference_is_a_failed_probe() -> None:
    calls: list[list[str]] = []

    def run_fn(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        return _FakeCompleted()

    with tempfile.TemporaryDirectory() as tmp:
        driver = _configured_driver(Path(tmp), run_fn=run_fn)
        _check(not driver.alive("bad:ref"), "an invalid reference is not alive")
        _check(driver._capture_pane_text("bad:ref") == "", "capture of an invalid reference is empty")
        driver.terminate("bad:ref", grace_seconds=1)
        _check(not calls, "an invalid reference reaches no tmux command")


def test_needs_dev_channels_confirmation_guard() -> None:
    """The no-flag path: an argv that never carries
    --dangerously-load-development-channels must never trigger the confirm
    loop -- the pure gate function is the single place that decision is
    made, so proving it here proves every non-dev-channels spawn stays
    exactly as untouched as before this fix (zero capture-pane polls, zero
    extra send-keys)."""
    _check(
        _needs_dev_channels_confirmation(
            ["claude", "--dangerously-load-development-channels", "server:example"],
        )
        is True,
        "an argv carrying the flag needs confirmation",
    )
    _check(
        _needs_dev_channels_confirmation(["claude", "--model", "opus"]) is False,
        "an argv without the flag skips the confirm loop entirely (no-flag path untouched)",
    )


def test_dev_channels_provider_predicate() -> None:
    """The pure predicate, §39.1/§40.1 -- adopter's shape, keyed on OUR
    effective spawn environment. Only the literal ``"1"`` counts: Claude Code's
    own switch is a 1/unset flag, and treating any truthy-looking string as
    enabled would omit the flag (and silently drop dev channels) on an
    Anthropic spawn that merely had the variable set to ``0``.

    FAILING MUTATION: return a constant ``False`` -> the first leg reds.
    Return a constant ``True`` -> every remaining leg reds.
    """
    _check(
        provider_ignores_dev_channels({_BEDROCK_MARKER: "1"}) is True,
        "marker set to '1' -> the flag is inert, omit it",
    )
    _check(
        provider_ignores_dev_channels({_BEDROCK_MARKER: " 1 "}) is True,
        "surrounding whitespace is stripped before comparison",
    )
    _check(
        provider_ignores_dev_channels({}) is False,
        "no marker at all -> Anthropic path, keep the flag",
    )
    _check(
        provider_ignores_dev_channels({_BEDROCK_MARKER: "0"}) is False,
        "marker explicitly disabled ('0') -> keep the flag",
    )
    _check(
        provider_ignores_dev_channels({_BEDROCK_MARKER: ""}) is False,
        "empty marker -> keep the flag",
    )
    _check(
        provider_ignores_dev_channels({_BEDROCK_MARKER: "true"}) is False,
        "only the literal '1' counts -- 'true' is not the vendor's switch value",
    )
    _check(
        _BEDROCK_MARKER in THIRD_PARTY_PROVIDER_ENV_MARKERS,
        "the field-verified marker is the one the predicate actually reads",
    )


def test_effective_spawn_env_is_process_env_plus_optional_overlay() -> None:
    """The effective spawn environment is what the WORKER will receive, which
    today is this process's own environment (the driver injects only identity
    vars via ``new-session -e``). The ``provider_env`` overlay read is the seam
    the per-spawn provider-selection lane composes into -- inert until that
    lands, and asserted here so the seam cannot rot unnoticed."""
    with _effective_env_marker(None):
        _check(
            _effective_spawn_env({}).get(_BEDROCK_MARKER) is None,
            "with the marker scrubbed, the effective env carries no provider switch",
        )
        _check(
            _effective_spawn_env({"provider_env": {_BEDROCK_MARKER: "1"}}).get(
                _BEDROCK_MARKER,
            )
            == "1",
            "a per-spawn overlay reaches the effective env (forward-compat seam)",
        )
    with _effective_env_marker("1"):
        _check(
            _effective_spawn_env({"provider_env": {_BEDROCK_MARKER: "0"}}).get(
                _BEDROCK_MARKER,
            )
            == "0",
            "the per-spawn overlay WINS over the inherited daemon environment",
        )
    # Fast failure, not a silent fallback: a malformed overlay must never be
    # quietly ignored -- ignoring it would resolve to the daemon environment
    # and silently re-arm the confirm loop on a third-party spawn.
    raised = False
    try:
        _effective_spawn_env({"provider_env": "CLAUDE_CODE_USE_BEDROCK=1"})
    except TypeError:
        raised = True
    _check(raised, "a non-mapping provider_env fails loud rather than being ignored")


def test_third_party_provider_spawn_omits_flag_and_skips_confirm_loop() -> None:
    """RED-FIRST (§39.1/§40.1): with the marker set, the pre-fix driver appended
    the dev-channels flag unconditionally, entered the confirm loop, never saw a
    prompt the provider does not raise, and KILLED a fully-booted worker --
    ``spawn`` raised ``host_cannot_spawn`` every single time, making the
    swap-durable tmux fleet unspawnable on that provider. This asserts all three
    halves of the fix: flag omitted, loop never entered, spawn succeeds.

    FAILING MUTATION: revert ``provider_ignores_dev_channels`` to a constant
    ``False`` -> the flag returns, the loop runs against a pane that never shows
    the prompt, and this whole leg reds with the original kill.
    """
    calls: list[list[str]] = []
    with tempfile.TemporaryDirectory() as tmp, _effective_env_marker("1"):
        driver = _configured_driver(
            Path(tmp),
            run_fn=_third_party_provider_run_fn(calls),
        )
        session_name = driver.spawn(
            {"agent_instance_id": "agi-bedrock-1", "transport": "watch", "permission_mode": "default"},
        )
        _check(
            bool(session_name),
            "spawn RETURNS a session on a third-party provider (pre-fix: killed + raised)",
        )
        new_session_call = next(c for c in calls if "new-session" in c)
        claude_argv = _extract_claude_argv_from_pane_command(new_session_call[-1])
        _check(
            "--dangerously-load-development-channels" not in claude_argv,
            "the inert dev-channels flag is OMITTED when the provider ignores it",
        )
        _check(
            f"server:{'testhom'}" not in claude_argv,
            "the flag's server: argument goes with it -- no orphaned value left in argv",
        )
        _check(
            not any("capture-pane" in c for c in calls),
            "the expect loop is never ENTERED -- zero capture-pane polls, so zero chance of the assume-hung branch killing a ready worker",
        )
        _check(
            not any(_is_send_enter(c) for c in calls),
            "no confirmation Enter is sent for a prompt that never appears",
        )
        _check(
            not any("kill-session" in c for c in calls),
            "the booted worker is NOT killed",
        )


def test_anthropic_path_keeps_flag_and_confirm_loop_byte_for_byte() -> None:
    """The negative control for the leg above, with the marker explicitly
    SCRUBBED rather than merely assumed absent (this smoke may run inside a
    spawned worker whose environment is inherited, not clean).

    FAILING MUTATION: make ``provider_ignores_dev_channels`` return a constant
    ``True`` -> the flag disappears from the Anthropic path and this leg reds.
    """
    calls: list[list[str]] = []
    with tempfile.TemporaryDirectory() as tmp, _effective_env_marker(None):
        driver = _configured_driver(Path(tmp), run_fn=_confirm_flow_run_fn(calls))
        driver.spawn({"agent_instance_id": "agi-anthropic-1", "transport": "watch"})
        new_session_call = next(c for c in calls if "new-session" in c)
        claude_argv = _extract_claude_argv_from_pane_command(new_session_call[-1])
        idx = claude_argv.index("--dangerously-load-development-channels")
        _check(
            claude_argv[idx + 1] == "server:testhom",
            "with no third-party marker the flag AND its server: argument are unchanged",
        )
        _check(
            any("capture-pane" in c for c in calls),
            "the confirm loop still runs on the Anthropic path",
        )
        _check(
            any(_is_send_enter(c) for c in calls),
            "the confirmation Enter is still sent on the Anthropic path",
        )


def test_spawn_confirms_dev_channels_prompt_before_returning() -> None:
    """RED-FIRST: before this fix, spawn() returned immediately once ``tmux
    new-session`` exited zero -- it never looked at the pane again, so a
    real claude sitting at the --dangerously-load-development-channels
    confirmation (D2 live-acceptance evidence, 2026-08-04 13:0xZ: no CLI
    bypass flag exists, one send-keys Enter clears it) would be reported as
    a successfully spawned session while actually hung forever. This
    fixture's fake pane shows the prompt on every poll until it observes
    the driver's own literal Enter -- a spawn() that doesn't poll/confirm
    would either hang against this fixture or (the pre-fix code) return a
    host_ref without ever having sent Enter at all."""
    calls: list[list[str]] = []
    with tempfile.TemporaryDirectory() as tmp:
        driver = _configured_driver(Path(tmp), run_fn=_confirm_flow_run_fn(calls))
        host_ref = driver.spawn({"agent_instance_id": "agi-confirm01", "label": "lane-confirm"})
        _check(
            host_ref == "fleet-testhom-lane-confirm-onfirm01",
            f"spawn() returns the sanitized host_ref once the prompt is confirmed (got {host_ref!r})",
        )
        enter_indices = [i for i, c in enumerate(calls) if _is_send_enter(c)]
        _check(
            len(enter_indices) == 1,
            f"send-keys Enter is sent exactly once to clear the prompt (got {len(enter_indices)})",
        )
        enter_index = enter_indices[0]
        pre_enter_captures = sum(1 for i, c in enumerate(calls) if i < enter_index and "capture-pane" in c)
        post_enter_captures = sum(1 for i, c in enumerate(calls) if i > enter_index and "capture-pane" in c)
        _check(
            pre_enter_captures >= 1,
            f"capture-pane was polled to detect the prompt before Enter was sent (got {pre_enter_captures})",
        )
        _check(
            post_enter_captures >= 1,
            f"capture-pane was polled again after Enter, to verify the TUI actually arrived (got {post_enter_captures})",
        )


def test_spawn_kills_pane_and_fails_closed_when_prompt_never_appears() -> None:
    """RED-FIRST: a pane that never shows the confirmation prompt (e.g. a
    genuinely hung/crashed launch) must not be handed back as a live
    host_ref -- fail-closed means HostCannotSpawnError AND the half-alive
    tmux session gets killed, never left dangling for a caller to discover
    later via a silent hang."""
    calls: list[list[str]] = []

    def _fake(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        if "capture-pane" in cmd:
            return _FakeCompleted(stdout="")
        return _FakeCompleted(returncode=0)

    with tempfile.TemporaryDirectory() as tmp:
        driver = _configured_driver(
            Path(tmp),
            run_fn=_fake,
            confirm_timeout_seconds=0.05,
            confirm_poll_interval_seconds=0.01,
        )
        refused = False
        try:
            driver.spawn({"agent_instance_id": "agi-hang01", "label": "lane-hang"})
        except HostCannotSpawnError as exc:
            refused = True
            _check(
                "confirmation prompt" in str(exc),
                f"the refusal names the confirmation-prompt timeout (got: {exc})",
            )
        _check(
            refused,
            "a confirmation prompt that never appears fails closed -- never returns a host_ref",
        )
        kill_calls = [c for c in calls if "kill-session" in c]
        _check(len(kill_calls) == 1, "the half-alive pane is killed before the error is raised")
        enter_calls = [c for c in calls if _is_send_enter(c)]
        _check(len(enter_calls) == 0, "Enter is never sent when the prompt itself never appeared")


def test_spawn_kills_pane_and_fails_closed_when_prompt_never_clears() -> None:
    """RED-FIRST companion: the prompt DOES appear (so Enter gets sent) but
    never clears -- a stuck confirmation, distinct from one that never
    showed up at all. Same fail-closed contract: kill the pane, raise,
    never return a host_ref for a pane still sitting at the prompt."""
    calls: list[list[str]] = []

    def _fake(cmd: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(cmd)
        if "capture-pane" in cmd:
            return _FakeCompleted(
                stdout="WARNING: Loading development channels\nEnter to confirm\n",
            )
        return _FakeCompleted(returncode=0)

    with tempfile.TemporaryDirectory() as tmp:
        driver = _configured_driver(
            Path(tmp),
            run_fn=_fake,
            confirm_timeout_seconds=0.05,
            confirm_poll_interval_seconds=0.01,
        )
        refused = False
        try:
            driver.spawn({"agent_instance_id": "agi-stuck01", "label": "lane-stuck"})
        except HostCannotSpawnError as exc:
            refused = True
            _check(
                "confirmation prompt" in str(exc),
                f"the refusal names the still-showing confirmation prompt (got: {exc})",
            )
        _check(refused, "a prompt that never clears after Enter fails closed -- never returns a host_ref")
        kill_calls = [c for c in calls if "kill-session" in c]
        _check(len(kill_calls) == 1, "the half-alive pane is killed before the error is raised")
        enter_calls = [c for c in calls if _is_send_enter(c)]
        _check(
            len(enter_calls) == 1,
            "Enter WAS sent once (the prompt appeared) before the clear-check timed out",
        )


def main() -> int:
    for marker in THIRD_PARTY_PROVIDER_ENV_MARKERS:
        os.environ.pop(marker, None)
    test_spawn_confirms_bypass_then_dev_channels_prompt()
    test_provider_spawn_confirms_bypass_without_dev_channels()
    test_provider_spawn_without_bypass_dialogue_returns_after_bounded_wait()
    test_spawn_dev_channels_without_bypass_sends_only_enter()
    test_spawn_refuses_when_bypass_prompt_never_clears()
    test_registered_workspace_trust_precedes_other_dialogues()
    test_registered_workspace_trust_retries_once_after_reset()
    test_unapproved_workspace_trust_receives_no_keys()
    test_registered_workspace_trust_timeout_kills_stalled_pane()
    test_dev_channels_prompt_requires_its_warning_marker()
    test_driver_channel_uses_exact_pane_targets()
    test_driver_host_operations_use_exact_targets()
    test_invalid_session_reference_is_a_failed_probe()

    test_needs_dev_channels_confirmation_guard()
    test_dev_channels_provider_predicate()
    test_effective_spawn_env_is_process_env_plus_optional_overlay()
    test_third_party_provider_spawn_omits_flag_and_skips_confirm_loop()
    test_anthropic_path_keeps_flag_and_confirm_loop_byte_for_byte()
    test_spawn_confirms_dev_channels_prompt_before_returning()
    test_spawn_kills_pane_and_fails_closed_when_prompt_never_appears()
    test_spawn_kills_pane_and_fails_closed_when_prompt_never_clears()
    print(f"PASSED: {shared._passed}")
    print(f"FAILED: {len(shared._failed)}")
    return int(bool(shared._failed))


if __name__ == "__main__":
    raise SystemExit(main())
