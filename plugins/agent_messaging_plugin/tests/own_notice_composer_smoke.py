#!/usr/bin/env python3
"""Offline smoke: an idle Claude pane whose composer shows the system's own delivery notice as a ghost is woken.

Claude Code draws the last submitted notice back into an EMPTY composer (the buffer holds nothing: typing a
character makes the line vanish). ``_BoundarySendKeysDriverChannel`` read that row as occupied, waited its
10 s bound and sent nothing, so the recipient was never woken. The pre-send boundary now counts a composer row
that is exactly the notice, alone on the row, not bright-white stranded-input style, with no running turn on
screen and a bottom rule below it, as an empty composer; the existing paste and Enter then run unchanged.

The shipped channel is driven through a fake tmux runner that serves ``capture-pane`` (with and without ``-e``)
from a settable frame and records every argv; the clock and sleep are injected, so the 10 s wait costs no real
time. Every frame is built from ``delivery_notice`` and the measured layout (rule row, ``glyph NBSP text`` row,
rule row, footer; workbench/2026-08-06_leg_d_wake_proof_evidence/pane_capture_final.txt rows 46-50), never from
a second copy of the notice string. The real ghost capture is gone, so the ghost's colour (unstyled or faint) is
covered both ways; the ``esc to interrupt`` running-turn marker is provenance: unmeasured here for a Claude pane.

The claude_code_filesystem_session_source_plugin keeps its own copy of the notice shape. It is NOT pinned here:
a read of another plugin's source is an undeclared dependency the shipped-smoke contract refuses, so that plugin's
own smoke is the place to pin it against ``delivery_notice``.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/own_notice_composer_smoke.py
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

from agent_messaging_plugin import delivery_notice as notice_module  # noqa: E402
from agent_messaging_plugin import tmux_driver_channel as channel_module  # noqa: E402
from agent_messaging_plugin.delivery_notice import NOTICE_PREFIX, NOTICE_SUFFIX, delivery_notice  # noqa: E402
from agent_messaging_plugin.session_hosts import DriverChannelSendError  # noqa: E402

_SRC_DIR = REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src" / "agent_messaging_plugin"
_NO_EMPTY_COMPOSER = "showed no empty composer within 10.0s; nothing was sent."

_GLYPH, _NBSP, _RULE = "❯", "\xa0", "─" * 60
_FAINT, _BRIGHT, _RESET = "\x1b[2m", "\x1b[97m", "\x1b[0m"
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_FOOTER = ["  fleet-pane [Haiku 4.5] $ 30k ctx", "  ⏵⏵ bypass permissions on"]
_DRAFT = "my half-typed draft"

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


class _Runner:
    """Fake tmux runner: every argv is recorded, ``capture-pane`` serves the current frame.

    ``-e`` keeps the SGR escapes, a plain capture strips them, as tmux does. After a ``paste-buffer`` the frame
    becomes ``after_paste`` when one is given (the pasted text landing in the composer)."""

    def __init__(self, frame: str, *, after_paste: str | None = None, capture_fails: bool = False) -> None:
        self.frame = frame
        self.after_paste = after_paste
        self.capture_fails = capture_fails
        self.calls: list[list[str]] = []
        self.payloads: list[str] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> SimpleNamespace:
        self.calls.append(argv)
        if "capture-pane" in argv:
            if self.capture_fails:
                return SimpleNamespace(stdout="", returncode=1)
            return SimpleNamespace(stdout=self.frame if "-e" in argv else _SGR_RE.sub("", self.frame), returncode=0)
        if "load-buffer" in argv:
            self.payloads.append(str(kwargs.get("input", "")))
        if "paste-buffer" in argv and self.after_paste is not None:
            self.frame = self.after_paste
        return SimpleNamespace(stdout="", returncode=0)

    def sent(self) -> list[list[str]]:
        """Every argv that is not a read: what reached tmux as input."""
        return [argv for argv in self.calls if "capture-pane" not in argv]

    def verbs(self) -> list[str]:
        return [argv[1] if argv[1] != "send-keys" else " ".join(argv[1:2] + argv[-1:]) for argv in self.sent()]


class _Clock:
    def __init__(self, step: float = 1.0) -> None:
        self._now, self._step = 0.0, step

    def __call__(self) -> float:
        value = self._now
        self._now += self._step
        return value


def _channel(runner: _Runner, **kwargs: Any) -> Any:
    return channel_module._BoundarySendKeysDriverChannel(  # noqa: SLF001
        tmux_bin="tmux",
        session="s1",
        run_fn=runner,
        sleep_fn=lambda _seconds: None,
        now_fn=_Clock(step=1.0),
        **kwargs,
    )


def _composer(*rows: str, above: tuple[str, ...] = (), rules: bool = True) -> str:
    """A Claude-shaped pane: rule, composer rows, rule, footer (or no rules at all)."""
    top, bottom = ([_RULE], [_RULE]) if rules else ([], [])
    return "\n".join([*above, *top, *rows, *bottom, *_FOOTER]) + "\n"


def _row(text: str, *, style: str = "") -> str:
    return f"{_GLYPH}{_NBSP}{style}{text}{_RESET if style else ''}"


def _landed(text: str) -> str:
    """The composer once ``text`` was pasted: bright white, the measured stranded-input style."""
    return _composer(_row(text, style=_BRIGHT))


def _expect_woken(label: str, ghost_frame: str, driven: str) -> None:
    """The boundary accepts the ghost: exactly load-buffer, paste-buffer, Enter reach tmux, nothing else."""
    runner = _Runner(ghost_frame, after_paste=_landed(driven))
    raised: list[Exception] = []
    try:
        _channel(runner).send(driven)
    except DriverChannelSendError as exc:
        raised.append(exc)
    _check(not raised, f"{label}: send() raised no DriverChannelSendError ({raised})")
    _check(runner.verbs() == ["load-buffer", "paste-buffer", "send-keys Enter"], f"{label}: exactly load-buffer, paste-buffer, Enter and no other key ({runner.verbs()})")
    _check(runner.payloads == [driven], f"{label}: the driven notice is the pasted payload ({runner.payloads})")


def _expect_refused(label: str, frame: str, driven: str | None = None, *, capture_fails: bool = False) -> None:
    """Today's behaviour is kept: wait the bound, raise the existing error, no paste and no key."""
    runner = _Runner(frame, capture_fails=capture_fails)
    raised: list[DriverChannelSendError] = []
    try:
        _channel(runner).send(driven if driven is not None else delivery_notice("Coordinator"))
    except DriverChannelSendError as exc:
        raised.append(exc)
    _check(len(raised) == 1 and _NO_EMPTY_COMPOSER in str(raised[0]), f"{label}: raises today's DriverChannelSendError ({[str(e) for e in raised]})")
    _check(runner.sent() == [], f"{label}: no load-buffer, paste-buffer or send-keys reached tmux ({runner.sent()})")


def test_ghost_notice_reads_as_an_empty_composer() -> None:
    sender = delivery_notice("Coordinator")
    _expect_woken("(a) unstyled ghost, same sender", _composer(_row(sender)), sender)
    _expect_woken("(b) faint ghost, same sender", _composer(_row(sender, style=_FAINT)), sender)
    odd = delivery_notice('Lead — "Main" 日本語 😀')
    _expect_woken("(c) a label with an inner em dash, quotes, CJK and an emoji", _composer(_row(odd)), odd)
    _expect_woken("(a2) a ghost with scrollback echoes of earlier prompts above", _composer(_row(sender), above=(_row(delivery_notice("Earlier")), "  ● Done.")), sender)


def test_a_faint_ghost_from_another_sender_was_already_accepted() -> None:
    """Characterisation, green before and after: the existing faint-suggestion rule already reads this row
    as idle (it is not a prefix of the driven text), so this change neither introduces nor needs it."""
    _expect_woken("(b2) faint ghost, a different sender (accepted today)", _composer(_row(delivery_notice("Operator"), style=_FAINT)), delivery_notice("Coordinator"))


def test_anything_else_keeps_today_behaviour() -> None:
    notice = delivery_notice("Coordinator")
    _expect_refused("(d) the notice plus extra trailing text", _composer(_row(notice + " please")))
    _expect_refused("(e) extra text before the notice", _composer(_row("please " + notice)))
    _expect_refused("(f) only the prefix", _composer(_row(NOTICE_PREFIX.strip())))
    _expect_refused("(g) an empty label", _composer(_row(delivery_notice(""))))
    _expect_refused("(h) a label with an inner double space (the producer never emits one)", _composer(_row(NOTICE_PREFIX + "A  B" + NOTICE_SUFFIX)))
    _expect_refused("(i) the notice in SGR 97 bright white (stranded input)", _composer(_row(notice, style=_BRIGHT)))
    _expect_refused("(j) a multi-line draft: a non-blank second row above the bottom rule", _composer(_row(notice), "  and a second line of the draft"))
    _expect_refused("(k) the notice only in scrollback while the composer holds a different draft", _composer(_row(_DRAFT, style=_BRIGHT), above=(_row(notice),)))
    _expect_refused("(l) a running turn on screen ('esc to interrupt')", _composer(_row(notice), above=("✻ Thinking… (esc to interrupt)",)))
    _expect_refused("(m) no recognizable box rule: an unknown layout", _composer(_row(notice), rules=False))
    _expect_refused("(n) capture-pane failing", _composer(_row(notice)), capture_fails=True)


def test_a_repaint_never_confirms_a_read() -> None:
    driven = delivery_notice("Coordinator")
    ghosts = {
        "unstyled ghost, same sender": _composer(_row(driven)),
        "faint ghost, same sender": _composer(_row(driven, style=_FAINT)),
        "faint ghost, a different sender": _composer(_row(delivery_notice("Operator"), style=_FAINT)),
    }
    for label, frame in ghosts.items():
        runner = _Runner(frame)
        channel = _channel(runner, drive_verify_timeout_seconds=5.0)
        pasted = channel._insert(driven)  # noqa: SLF001
        verdict = channel.verify_driven(driven)
        _check(pasted and verdict is not True, f"(o) {label}: the same ghost before and after the paste does not confirm a submit (verdict {verdict!r})")


def test_the_notice_shape_has_one_owner() -> None:
    elsewhere = sorted(path.name for path in _SRC_DIR.rglob("*.py") if path.name != "delivery_notice.py" and NOTICE_PREFIX.strip() in path.read_text(encoding="utf-8"))
    _check(elsewhere == [], f"(p) the notice shape is defined in no other agent_messaging_plugin source file ({elsewhere})")


def test_is_own_notice_table() -> None:
    accepted = [delivery_notice(label) for label in ("Coordinator", "a — b", "日本語", "Main-Seat")]
    refused = {
        "no label": delivery_notice(""),
        "a space label": NOTICE_PREFIX + " " + NOTICE_SUFFIX,
        "the prefix and suffix sharing their space": "delivery waiting from — drain peer_inbox",
        "leading space in the label": NOTICE_PREFIX + " A" + NOTICE_SUFFIX,
        "doubled space in the label": NOTICE_PREFIX + "A  B" + NOTICE_SUFFIX,
        "a line break in the label": NOTICE_PREFIX + "A\nB" + NOTICE_SUFFIX,
        "trailing text": delivery_notice("A") + " now",
        "leading text": "now " + delivery_notice("A"),
    }
    for text in accepted:
        _check(notice_module.is_own_notice(text), f"is_own_notice accepts {text!r}")
    for label, text in refused.items():
        _check(not notice_module.is_own_notice(text), f"is_own_notice refuses {label}")
    _check(notice_module.sanitize_notice_label("  a \n b\t c ") == "a b c", "sanitize_notice_label collapses all whitespace")


def test_own_notice_row_reads_only_the_composer_row() -> None:
    notice = delivery_notice("Coordinator")
    ghost = _row(notice, style=_FAINT)
    row = notice_module.own_notice_row(_composer(ghost, above=(_row(delivery_notice("Earlier")),)).splitlines(), _GLYPH)
    _check(row == ghost, "own_notice_row returns the composer row itself, SGR escapes kept")
    _check(notice_module.own_notice_row(_composer(_row("")).splitlines(), _GLYPH) is None, "an empty composer is not a ghost")
    _check(notice_module.own_notice_row(_composer(ghost, "", "").splitlines(), _GLYPH) == ghost, "blank rows between the composer row and the bottom rule are allowed")


_TESTS: list[Callable[[], None]] = [
    test_ghost_notice_reads_as_an_empty_composer,
    test_a_faint_ghost_from_another_sender_was_already_accepted,
    test_anything_else_keeps_today_behaviour,
    test_a_repaint_never_confirms_a_read,
    test_the_notice_shape_has_one_owner,
    test_is_own_notice_table,
    test_own_notice_row_reads_only_the_composer_row,
]


def main() -> int:
    print("=== own notice composer smoke ===")
    for test in _TESTS:
        try:
            test()
        except Exception as exc:  # noqa: BLE001 - a test that cannot run is a FAIL line, not a crash
            _check(False, f"{test.__name__} raised {type(exc).__name__}: {exc}")
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
