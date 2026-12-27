#!/usr/bin/env python3
"""Smoke: an old wake line echoed above an empty Claude prompt no longer blocks the next identical wake.

A submitted prompt stays on screen as an echo row above the composer. The tmux channel used to judge
stranded and populated text over EVERY captured row, so an old echo of the same notice read as occupied
and stranded: the second wake was refused. Only the composer row (the LAST glyph row) now decides.

Two legs. Cases A-E and G drive the shipped channel against the real-tmux fixture, whose ``--claude-echo``
option draws echoes with the bytes measured on live panes. Cases F and I replay a live pane capture
(2026-12-22, Claude Code tmux pane: echo row, empty composer between two rules) through a fake runner,
because the fixture cannot drop or delay a paste; they go through ``driver_channel()``.

Live composer text, typed or pasted, was measured in SGR 39 (Claude Code 2.1.355). The SGR 97 composer
bytes used by case E's first half are CONSTRUCTED: they exercise the stranded signature, not a live pane.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/echo_boundary_smoke.py
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from composer_tmux_fixture import FixtureSession, report_tmux_unmeasured, tmux_missing  # noqa: E402

from agent_messaging_plugin import tmux_adapter as tmux_module  # noqa: E402
from agent_messaging_plugin import tmux_driver_channel as channel_module  # noqa: E402
from agent_messaging_plugin.delivery_notice import delivery_notice  # noqa: E402
from agent_messaging_plugin.session_hosts import DriverChannelSendError  # noqa: E402

_TEXT = delivery_notice("Disk-Main")
_DRAFT = "my half-typed draft"
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")

_ECHO = f"\x1b[37m\x1b[100m❯ \x1b[97m{_TEXT}\x1b[39m"
_RULE = "\x1b[37m" + "─" * 120
_EMPTY = "\x1b[39m❯\xa0"
_TYPED = f"\x1b[39m❯\xa0{_TEXT}"
_FOOTER = "  \x1b[91m⏵⏵ bypass permissions on \x1b[2m\x1b[37m(shift+tab to cycle) · ← 1 agent\x1b[0m"

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _channel(fixture: FixtureSession) -> Any:
    channel = channel_module._BoundarySendKeysDriverChannel(  # noqa: SLF001
        tmux_bin=fixture.tmux,
        session=fixture.name,
        run_fn=fixture.run,
        poll_interval_seconds=0.1,
        stable_timeout_seconds=3.0,
        drive_verify_poll_interval_seconds=0.1,
        drive_verify_timeout_seconds=4.0,
    )
    channel._send_boundary_timeout_seconds = 1.0  # noqa: SLF001
    return channel


def _fixture(*options: str, echo: bool = True, text_sgr: str = "39") -> FixtureSession:
    seeded = ("--history", _TEXT) if echo else ()
    return FixtureSession(options=("--claude-like", "--claude-echo", "--claude-text-sgr", text_sgr, "--busy-seconds", "0.5", *seeded, *options))


def _refusal(channel: Any) -> str:
    """Send the notice; return the refusal text, or the empty string when it was sent."""
    try:
        channel.send(_TEXT)
    except DriverChannelSendError as exc:
        return str(exc)
    return ""


def _pasted(fixture: FixtureSession) -> list[str]:
    return [str(event["pasted"]) for event in fixture.events() if event["kind"] == "paste"]


def case_a_old_echo_above_an_empty_prompt() -> None:
    fixture = _fixture()
    try:
        channel = _channel(fixture)
        refused = _refusal(channel)
        verdict = channel.verify_driven(_TEXT)
        _check(not refused, f"A: the wake is typed, not refused ({refused})")
        _check(verdict is True, f"A: verify_driven is True (verdict {verdict!r})")
        submissions = fixture.submissions()
        _check(submissions == [_TEXT], f"A: submitted exactly once ({submissions})")
    finally:
        fixture.close()


def case_b_same_text_in_the_composer() -> None:
    for sgr in ("39", "97"):
        fixture = _fixture(text_sgr=sgr)
        try:
            fixture.human(_TEXT)
            refused = _refusal(_channel(fixture))
            _check(refused and not _pasted(fixture), f"B (composer SGR {sgr}): refused, nothing pasted ({refused!r}, {_pasted(fixture)})")
        finally:
            fixture.close()


def case_c_human_draft_under_an_old_echo() -> None:
    fixture = _fixture()
    try:
        fixture.human(_DRAFT)
        channel = _channel(fixture)
        before = channel._capture_pane_colored()  # noqa: SLF001
        refused = _refusal(channel)
        _check(refused and not _pasted(fixture), f"C: refused, nothing pasted ({refused!r}, {_pasted(fixture)})")
        _check(channel._capture_pane_colored() == before, "C: the pane is unchanged")  # noqa: SLF001
    finally:
        fixture.close()


def case_d_second_identical_send_is_confirmed() -> None:
    fixture = _fixture()
    try:
        channel = _channel(fixture)
        refused = _refusal(channel)
        verdict = channel.verify_driven(_TEXT)
        _check(not refused and verdict is True, f"D: verify_driven is True (verdict {verdict!r}, refusal {refused!r})")
    finally:
        fixture.close()


def case_e_enter_lost_under_an_old_echo() -> None:
    for sgr, expected, provenance in (("97", False, "constructed bytes"), ("39", None, "measured live bytes")):
        fixture = _fixture("--lose-enters", "1", text_sgr=sgr)
        try:
            channel = _channel(fixture)
            if _refusal(channel):
                # A boundary refusal pastes nothing; paste past it so the verdict is still measured.
                channel._insert(_TEXT)  # noqa: SLF001
                channel.submit()
            verdict = channel.verify_driven(_TEXT)
            _check(fixture.submissions() == [] and verdict is expected, f"E (composer SGR {sgr}, {provenance}): verify_driven is {expected!r} (got {verdict!r})")
        finally:
            fixture.close()


def case_g_first_send_with_no_echo() -> None:
    fixture = _fixture(echo=False)
    try:
        channel = _channel(fixture)
        refused = _refusal(channel)
        verdict = channel.verify_driven(_TEXT)
        _check(not refused and fixture.submissions() == [_TEXT] and verdict is True, f"G: sent once and confirmed (verdict {verdict!r}, refusal {refused!r})")
    finally:
        fixture.close()


def _frame(composer: str) -> str:
    return "\n".join([_ECHO, "", "\x1b[39m⏺ done", "", _RULE, composer, _RULE, _FOOTER]) + "\n"


class _ReplayRunner:
    """Fake tmux runner serving the captured pane; the paste shows only ``render_after`` captures later, or never."""

    def __init__(self, *, render_after: int | None) -> None:
        self.render_after = render_after
        self.captures_since_paste: int | None = None
        self.frame = _frame(_EMPTY)
        self.composer_at_enter: list[str] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        if "capture-pane" in argv:
            if self.captures_since_paste is not None:
                self.captures_since_paste += 1
                if self.render_after is not None and self.captures_since_paste > self.render_after:
                    self.frame = _frame(_TYPED)
            return SimpleNamespace(stdout=self.frame if "-e" in argv else _SGR_RE.sub("", self.frame), returncode=0)
        if "paste-buffer" in argv:
            self.captures_since_paste = 0
        if "send-keys" in argv:
            self.composer_at_enter.append(self.frame.splitlines()[-3])
        return SimpleNamespace(stdout="", returncode=0)


class _Clock:
    """Time that moves only when the channel sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _shipped_channel(runner: _ReplayRunner) -> Any:
    channel = tmux_module.TmuxHostDriver(tmux_bin="tmux", run_fn=runner, cwd=REPO_ROOT).driver_channel("s1")
    assert channel is not None
    clock = _Clock()
    channel._now_fn, channel._sleep_fn = clock, clock.sleep  # noqa: SLF001
    return channel


def case_f_second_paste_never_lands() -> None:
    runner = _ReplayRunner(render_after=None)
    channel = _shipped_channel(runner)
    refused = _refusal(channel)
    verdict = channel.verify_driven(_TEXT)
    _check(not refused and verdict is None, f"F: a swallowed paste is UNVERIFIED (verdict {verdict!r}, refusal {refused!r})")


def case_i_paste_renders_late() -> None:
    runner = _ReplayRunner(render_after=6)
    refused = _refusal(_shipped_channel(runner))
    _check(not refused and runner.composer_at_enter == [_TYPED], f"I: Enter waits for the composer row to show the text (composer at Enter {runner.composer_at_enter!r}, refusal {refused!r})")


_REPLAY_CASES: tuple[Callable[[], None], ...] = (case_f_second_paste_never_lands, case_i_paste_renders_late)
_TMUX_CASES: tuple[Callable[[], None], ...] = (
    case_a_old_echo_above_an_empty_prompt,
    case_b_same_text_in_the_composer,
    case_c_human_draft_under_an_old_echo,
    case_d_second_identical_send_is_confirmed,
    case_e_enter_lost_under_an_old_echo,
    case_g_first_send_with_no_echo,
)


def main() -> int:
    print("=== echo boundary smoke ===")
    cases = _REPLAY_CASES if tmux_missing() else (*_TMUX_CASES, *_REPLAY_CASES)
    for case in cases:
        try:
            case()
        except Exception as exc:  # noqa: BLE001 - a case that cannot run is a FAIL line, not a crash
            _check(False, f"{case.__name__} raised {type(exc).__name__}: {exc}")
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    if _failed:
        return 1
    if tmux_missing():
        return report_tmux_unmeasured("cases A-E and G need a real tmux pane")
    return 0


if __name__ == "__main__":
    sys.exit(main())
