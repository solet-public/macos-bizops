"""The tmux send-keys driver channel: paste, composer reading and submit verification."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from collections.abc import Callable
from typing import Any

from .composer_faint import composer_row_index, faint_suggestion_row
from .delivery_notice import own_notice_row
from .submit_conventions import TMUX_CLAUDE_SUBMIT_CONVENTION
from .tmux_target import pane_target

logger = logging.getLogger(__name__)

DEFAULT_CLEARED_COMPOSER_SIGNATURE = "\u276f"
"""The rendered EMPTY-composer row of a Claude Code TUI, stripped.

INHERITED FROM A MEASUREMENT, NOT GUESSED HERE, and the provenance matters:
this exact value was measured against a real iTerm2-hosted Claude Code pane
during rotation-systematization P3 and was pinned in
``seat_rotation_helper_smoke.py`` -- the empty row renders as the prompt glyph
plus a trailing NBSP (``"\u276f\xa0"``), which strips to the bare glyph. The
TUI is the same program here; only the HOST terminal differs, which is why
this is carried over rather than re-derived.

★ A live tmux confirmation leg is OUTSTANDING and is deliberately not
claimed by the offline smoke that covers this file. That is also why the
signature is a constructor knob rather than a hardcode: if a tmux-hosted pane
ever renders its empty composer differently, the fix is a caller-supplied
signature, not an edit here (the same posture ``seat_rotation_helper`` took,
where the signature was a required CLI argument for exactly this reason).
"""

DEFAULT_CLEAR_VERIFY_POLL_INTERVAL_SECONDS = 0.5
DEFAULT_CLEAR_VERIFY_SAMPLES_REQUIRED = 3
DEFAULT_CLEAR_VERIFY_TIMEOUT_SECONDS = 120.0
"""Matched to the settle window ``seat_rotation_helper`` used, and long on purpose.

That constant was RECALIBRATED after a live failure: the real post-``/clear``
settle floor is ~14-15s (SessionStart hooks, MCP bridge respawn, full TUI
redraw), which consumed a 15s budget entirely. The asymmetry is the whole
argument -- a long timeout costs nothing in the common case, because the poll
returns as soon as it sees its consecutive matches, while a short one reports
a real clear as unverified and sends a steward chasing a healthy session.
"""

DEFAULT_DRIVE_VERIFY_POLL_INTERVAL_SECONDS = 0.5
DEFAULT_DRIVE_VERIFY_SAMPLES_REQUIRED = 3
DEFAULT_DRIVE_VERIFY_TIMEOUT_SECONDS = 120.0
"""Same settle-window reasoning as ``DEFAULT_CLEAR_VERIFY_TIMEOUT_SECONDS`` --
a long timeout costs nothing in the common case (the poll returns as soon as
either signal is confirmed) while a short one reports a real submit as
unverified."""

_PASTE_PLACEHOLDER_RE = re.compile(
    r"^\[Pasted text #\d+ \+(?P<lines>\d+) lines?\]$",
)
"""The composer row a Claude Code TUI renders for a BRACKETED paste it has
collapsed rather than echoed inline — measured live 2026-09-07 against a real
pane (``[Pasted text #1 +141 lines]`` for a 142-line payload,
``[Pasted text #1 +8 lines]`` for a 9-line one).

The declared count is the payload's own ``text.count("\n")`` in BOTH
measurements, which is what makes this a legitimate POPULATION anchor rather
than a wildcard: the number is derived from the driven text, so another
writer's paste sitting in the composer does not match ours unless it happens
to have the identical line count. It is a weaker anchor than the inline
prefix check (a coincidental line-count collision is possible where a prefix
collision is not), and it is used ONLY as an alternative to that check, never
as a replacement for it."""

_STRANDED_INPUT_SGR = "\x1b[97m"
"""Bright-white SGR — the measured signature of REAL stranded input sitting
in a composer (public issue #9 / GAU-09 pane read, backlog.md GAU-09)."""

_ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
"""Matches an SGR escape sequence so it can be stripped for content
comparison, or walked to find the style in effect at a given position."""

DEFAULT_PASTE_STABLE_POLL_INTERVAL_SECONDS = 0.5
DEFAULT_PASTE_STABLE_SAMPLES_REQUIRED = 3
DEFAULT_PASTE_STABLE_TIMEOUT_SECONDS = 10.0
"""Same conservative constants the already-proven iTerm2 precedent used
(``seat_rotation_helper.py``'s ``wait_for_screen_stable``, rotation-
systematization fix loop #2) — inherited as a starting default, not
independently recalibrated for tmux's own render timing beyond the live
measurement in ``workbench/2026-08-08_spawn_registration_gaps_findings_
rotation-impl.md`` (a real brief-sized payload's stranding was visible
within ~2s and stayed stable, never resolving on its own — consistent with
tmux's local paste-chunking completing fast once ``send-keys -l`` returns).
Flagged as an open item if further tuning is ever warranted; not treated as
precisely measured for tmux specifically the way the iTerm2 defaults were."""

DEFAULT_SEND_BOUNDARY_TIMEOUT_SECONDS = 10.0
"""Upper bound on how long ONE ``send()`` waits to OBSERVE an empty composer
before it will insert anything (``driver_channel()`` returns a
:class:`_BoundarySendKeysDriverChannel` carrying it; the base channel, built
directly, keeps the legacy blind send).

Why 10s is safe on the delivery-drive executor (``delivery_drive.py``: 4
workers, 32-deep queue): the same worker already holds for up to
``DEFAULT_PASTE_STABLE_TIMEOUT_SECONDS`` (10s) after the insert, so a drive
that finds no boundary costs at most one extra such window (<= 20s worst case,
and ZERO extra when the composer is already empty, the common case). It is
also long enough to cover the occupant this exists for: a previous queued
notice for the same pane is submitted within that same 10s paste window."""


def _is_collapsed_paste_of(composer_content: str, probe_text: str) -> bool:
    """Whether the composer row is the TUI's collapsed stand-in for
    exactly ``probe_text``.

    ★ THE PREFIX CHECK ABOVE CANNOT SEE A REAL DISPATCH. Measured live
    2026-09-07: a Claude Code TUI does not echo a multi-line paste into
    the composer at all — it collapses it to ``[Pasted text #1 +141
    lines]``. That row is not a prefix of the driven text, so the
    population anchor never fired, ``verify_driven`` polled its full
    120s deadline observing nothing, and ``drive_session`` raised
    ``drive_unverified`` for a drive that had in fact been delivered —
    skipping the un-park and the ``report_by`` re-arm on the way out.
    The failure is a deterministic function of payload size, which is
    why it outlived every earlier fix to this channel: every regression
    in the suite drives ``"claim role and report"``, 21 characters on
    one composer row — the one payload shape the prefix check handles.

    The line count is what keeps this a POSITIVE anchor. It is read off
    the payload (``text.count("\n")``, matching both live measurements
    exactly), so a paste some other writer left in the composer only
    matches when its line count collides with ours. That is a genuinely
    weaker guarantee than the prefix check — hence an alternative to it,
    never a replacement — and a single-line payload, which the TUI
    echoes inline rather than collapsing, is still held to the prefix
    check alone.
    """
    match = _PASTE_PLACEHOLDER_RE.match(composer_content)
    if match is None:
        return False
    declared_lines = int(match.group("lines"))
    return declared_lines > 0 and declared_lines == probe_text.count("\n")


def _landed_composer_row(
    shows_probe: Callable[[str, str], bool],
    captured: str | None,
    probe_text: str | None,
    signature: str,
) -> str | None:
    """The composer row of ``captured`` when it shows ``probe_text``, else ``None``.

    iss_ab1f0a21 (measured): a BUSY Claude pane never satisfies whole-pane
    stability — its spinner glyph, token counter and elapsed timer change on
    every 0.5 s sample — so every drive into one burned the full 10 s paste
    timeout. The composer row is static once the paste has landed, so the
    paste wait also accepts that row, matched by the population anchor
    ``verify_driven`` already trusts (``shows_probe``: glyph-anchored prefix of
    the driven text, or the collapsed-paste stand-in), unchanged across two
    samples. Whole-pane stability and the fail-open timeout still apply to a
    pane that never shows the anchor.

    Only the composer row (the LAST row starting with ``signature``) counts: an
    old echo of the same text above it would otherwise end the wait before the
    new paste had landed.
    """
    if captured is None or probe_text is None:
        return None
    lines = captured.splitlines()
    index = composer_row_index(lines, signature)
    if index is None or not shows_probe(lines[index], probe_text):
        return None
    return lines[index]


def _echoes_above(shows_probe: Callable[[str, str], bool], captured: str, probe_text: str, signature: str) -> int:
    """How many rows ABOVE the composer row show ``probe_text``: earlier submissions of it."""
    lines = captured.splitlines()
    above = lines[: composer_row_index(lines, signature) or 0]
    return sum(shows_probe(line, probe_text) for line in above)


class _TmuxSendKeysDriverChannel:
    """Literal bracketed-paste driver with render-stability verification.

    Poll for a stable pane that differs from the pre-send baseline before
    submitting Enter. Identical pre-render frames do not prove paste arrival.
    The bounded fail-open timeout remains logged; see individual operations
    for clear/submit verification and transport failure behavior.
    """

    def __init__(
        self,
        *,
        tmux_bin: str,
        session: str,
        run_fn: Any,
        poll_interval_seconds: float = DEFAULT_PASTE_STABLE_POLL_INTERVAL_SECONDS,
        stable_samples_required: int = DEFAULT_PASTE_STABLE_SAMPLES_REQUIRED,
        stable_timeout_seconds: float = DEFAULT_PASTE_STABLE_TIMEOUT_SECONDS,
        cleared_signature: str = DEFAULT_CLEARED_COMPOSER_SIGNATURE,
        clear_verify_poll_interval_seconds: float = (DEFAULT_CLEAR_VERIFY_POLL_INTERVAL_SECONDS),
        clear_stable_samples_required: int = DEFAULT_CLEAR_VERIFY_SAMPLES_REQUIRED,
        clear_verify_timeout_seconds: float = DEFAULT_CLEAR_VERIFY_TIMEOUT_SECONDS,
        drive_verify_poll_interval_seconds: float = (DEFAULT_DRIVE_VERIFY_POLL_INTERVAL_SECONDS),
        drive_verify_samples_required: int = DEFAULT_DRIVE_VERIFY_SAMPLES_REQUIRED,
        drive_verify_timeout_seconds: float = DEFAULT_DRIVE_VERIFY_TIMEOUT_SECONDS,
        sleep_fn: Any = time.sleep,
        now_fn: Any = time.monotonic,
    ) -> None:
        self._tmux_bin = tmux_bin
        self._session = session
        self._run_fn = run_fn
        self._poll_interval_seconds = poll_interval_seconds
        self._stable_samples_required = stable_samples_required
        self._stable_timeout_seconds = stable_timeout_seconds
        self._cleared_signature = cleared_signature
        self._clear_verify_poll_interval_seconds = clear_verify_poll_interval_seconds
        self._clear_stable_samples_required = clear_stable_samples_required
        self._clear_verify_timeout_seconds = clear_verify_timeout_seconds
        self._drive_verify_poll_interval_seconds = drive_verify_poll_interval_seconds
        self._drive_verify_samples_required = drive_verify_samples_required
        self._drive_verify_timeout_seconds = drive_verify_timeout_seconds
        self._sleep_fn = sleep_fn
        self._now_fn = now_fn

    # Echoes above the composer at the send boundary; 0 where none runs.
    _echoes_at_boundary: int = 0

    convention = TMUX_CLAUDE_SUBMIT_CONVENTION

    def insert(self, text: str) -> None:
        """Put ``text`` in the pane's composer, raising if it did not land.

        The Codex twin (``codex_tmux._CodexTmuxDriverChannel.insert``) raises
        on a failed insert; this one used to CALL :meth:`_insert` and discard
        its boolean, so a caller using the declared insert/submit split
        (``session_hosts.DriverChannel``) got a silent no-op followed by a
        bare ``Enter`` into whatever the composer already held. Nothing in
        this build drives the split externally today — :meth:`send` is the
        only caller — so this is closing a latent protocol hazard, not a
        measured field failure, and :meth:`send` deliberately keeps using
        ``_insert``'s boolean so its established fire-and-forget contract is
        unchanged.
        """
        from .session_hosts import DriverChannelSendError  # noqa: PLC0415

        if not self._insert(text):
            raise DriverChannelSendError(
                f"tmux pane {self._session!r} did not accept the composer insert.",
            )

    def _insert(self, text: str) -> bool:
        """Load ``text`` into a private tmux buffer and BRACKETED-paste it.

        ★ THIS REPLACES ``send-keys -l``, WHICH SILENTLY TRUNCATED THE HEAD
        OF EVERY LARGE PAYLOAD. Measured live 2026-09-07 against a real
        Claude Code TUI pane: a 10.8KB / 142-line payload beginning
        ``HEADMARKERZZ1`` and ending ``TAILMARKERZZ2`` was sent with
        ``send-keys -l``; the receiving model, asked for the first and last
        25 characters of what it had actually received, answered with filler
        from the MIDDLE of the payload and the intact tail, and the head
        marker appeared zero times anywhere in the pane's full scrollback.
        The identical payload delivered through ``load-buffer`` +
        ``paste-buffer -p`` came back with the head marker intact. Same pane,
        same payload, only the mechanism differs. A dispatch brief driven
        through the old path arrived with its opening scope and authority
        sections missing, and nothing anywhere reported an error.

        Bracketed paste (``-p``) is also what makes the payload's own
        newlines literal. Under ``send-keys -l`` an embedded newline is a
        submission the pane may act on mid-payload; inside a bracketed paste
        it is just a character, so a multi-line brief becomes ONE turn rather
        than a race between its own lines and the submitting ``Enter``.

        The buffer name is per-call and ``paste-buffer -d`` deletes it on the
        way out, so two lanes driving different panes concurrently cannot
        read each other's payload out of a shared buffer name.

        Fire-and-forget by contract (``session_hosts.DriverChannel``), same
        as before: a pane that died between ``driver_channel()``'s liveness
        check and this write (TOCTOU) gets a swallowed, logged failure rather
        than an unmapped exception escaping through the verb layer, and
        :meth:`send` never attempts the ``Enter`` when this returns ``False``
        — nor does anything here touch ``capture-pane``
        (``tmux_driver_channel_smoke.py``'s own pre-existing invariant): a
        session we could not even write to gets zero further probing.
        """
        buffer_name = f"adadrv-{os.getpid()}-{time.monotonic_ns()}"
        try:
            loaded = self._run_fn(
                [self._tmux_bin, "load-buffer", "-b", buffer_name, "-"],
                input=text,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if getattr(loaded, "returncode", 1) != 0:
                logger.warning(
                    "tmux driver channel send() failed — session %r rejected the payload buffer load",
                    self._session,
                )
                return False
            self._run_fn(
                [
                    self._tmux_bin,
                    "paste-buffer",
                    "-b",
                    buffer_name,
                    "-t",
                    pane_target(self._session),
                    "-d",
                    "-p",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            logger.warning(
                "tmux driver channel send() failed — session %r is no longer reachable",
                self._session,
            )
            return False
        return True

    def submit(self) -> None:
        self._submit_after_paste(None)

    def _submit_after_paste(self, probe_text: str | None) -> None:
        self._wait_for_paste_stable(probe_text)
        try:
            self._run_fn(
                [self._tmux_bin, "send-keys", "-t", pane_target(self._session), self.convention.submit_value],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            logger.warning(
                "tmux driver channel send() failed sending Enter — session %r is no longer reachable",
                self._session,
            )

    def send(self, text: str) -> None:
        if self._insert(text):
            self._submit_after_paste(text)

    def _capture_pane(self) -> str | None:
        """The pane's own rendered content, or ``None`` on any capture
        failure — treated as "not stable yet" by the caller, never as a
        crash (fire-and-forget contract, same as :meth:`send` itself)."""
        try:
            result = self._run_fn(
                [self._tmux_bin, "capture-pane", "-t", pane_target(self._session), "-p"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if getattr(result, "returncode", 1) != 0:
            return None
        return str(getattr(result, "stdout", "") or "")

    def _is_cleared_screen(self, captured: str) -> bool:
        """POSITIVE cleared-state check by EXACT match after stripping,
        never by substring containment.

        ★ The containment version is UNSOUND here, and this is the single
        most important line in the whole GAU-09 fix. The empty composer row
        strips to the bare prompt glyph -- but so does the PREFIX of a
        still-populated row like ``"\u276f\xa0/clear"``, so ``glyph in row``
        is True for exactly the stranded-``/clear`` screen that the GAU-09
        measurement actually found on the lane's pane. A containment check
        would therefore certify the defect's own signature as a successful
        clear. Exact-match-after-strip rejects that row while still accepting
        the genuinely empty one. Both halves were measured directly against
        real captured screen lines by the iTerm2 precedent this mirrored
        (``seat_rotation_helper.is_cleared_state``), not reasoned about.
        """
        return any(line.replace("\x00", "").strip() == self._cleared_signature for line in captured.splitlines())

    def verify_cleared(self) -> bool:
        """Poll the pane until ``clear_stable_samples_required`` CONSECUTIVE
        samples positively show a cleared composer. Satisfies
        ``session_hosts.ClearVerifyingDriverChannel``.

        Three properties, each load-bearing and each pinned by
        ``clear_session_effect_verification_smoke.py``:

        * POSITIVE, not quiescent (ruling 4, carried over from the iTerm2
          helper): a screen that has merely stopped changing proves nothing
          -- a pane stranded mid-``/clear`` is perfectly quiet. Only a match
          against the cleared signature counts, and any non-matching sample
          resets the streak to ZERO rather than decaying it, so a transient
          mid-redraw frame cannot accumulate into a false confirmation.

        * FAIL-CLOSED on the deadline -- deliberately the OPPOSITE of
          :meth:`_wait_for_paste_stable`, a few lines below, which fails
          OPEN. The two are not inconsistent: a paste whose render is never
          observed should still submit, because the alternative is never
          submitting at all; but a clear whose effect is never observed must
          never be REPORTED as one, because the alternative is the exact lie
          GAU-09 filed. Opposite costs, opposite defaults.

        * SENDS NOTHING. This method only ever reads. Re-firing ``/clear``
          on a failed verification would deposit a second copy of real text
          into a live input buffer, which is why the no-retry rule is an
          invariant of the verification step itself and not merely of its
          caller.
        """
        deadline = self._now_fn() + self._clear_verify_timeout_seconds
        stable_count = 0
        while True:
            captured = self._capture_pane()
            if captured is not None and self._is_cleared_screen(captured):
                stable_count += 1
                if stable_count >= self._clear_stable_samples_required:
                    return True
            else:
                stable_count = 0
            if self._now_fn() > deadline:
                logger.warning(
                    "tmux driver channel: pane %r never showed a cleared composer within %.1fs -- reporting the clear as UNVERIFIED (fail-closed). No key is re-sent: the /clear text is already in that pane's input buffer and re-firing it would deposit a second copy.",
                    self._session,
                    self._clear_verify_timeout_seconds,
                )
                return False
            self._sleep_fn(self._clear_verify_poll_interval_seconds)

    def _capture_pane_colored(self) -> str | None:
        """Same contract as :meth:`_capture_pane` but with ``-e``, which
        preserves the ANSI SGR escape codes tmux otherwise strips on plain
        ``capture-pane -p``. Without ``-e`` every pane reads as colourless
        and the stranded-input probe below has nothing to detect, ever —
        the standing trap this guards against."""
        try:
            result = self._run_fn(
                [self._tmux_bin, "capture-pane", "-e", "-t", pane_target(self._session), "-p"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if getattr(result, "returncode", 1) != 0:
            return None
        return str(getattr(result, "stdout", "") or "")

    def _composer_content_matches(self, raw_line: str, probe_text: str) -> bool:
        """The POPULATION anchor: True if ``raw_line`` is the composer row
        AND its stripped content is a genuine PREFIX of the driven text,
        REGARDLESS of colour. This is proof the driven text actually
        reached the composer at all, independent of what happens to it
        next — used both to gate a confirmed submit (see
        :meth:`verify_driven`) and, paired with a colour check, to detect a
        stranded one.

        The glyph anchor (the same composer-row signature
        :meth:`_is_cleared_screen` uses) restricts the check to the
        COMPOSER row, not scrollback — a probe that scanned the whole pane
        would match unrelated content wherever it happens to look similar,
        the "pane detector matches the echo of its own probe" trap. The
        content anchor (a genuine prefix, not mere presence) guards the
        other direction: a composer row showing something else entirely is
        not evidence of THIS drive."""
        plain = raw_line.replace("\x00", "")
        stripped = _ANSI_SGR_RE.sub("", plain).strip()
        if not stripped.startswith(self._cleared_signature):
            return False
        composer_content = stripped[len(self._cleared_signature) :].strip()
        probe = probe_text.strip()
        if not (composer_content and probe):
            return False
        if probe.startswith(composer_content):
            return True
        return _is_collapsed_paste_of(composer_content, probe_text)

    def _composer_style_at_content(self, raw_line: str) -> str | None:
        """The SGR style in effect at the first content character after the
        composer glyph, or ``None`` if the row carries no style at that
        point. Walks past whitespace and escape codes to find the style
        that actually applies to the composer's TEXT, not merely the first
        code emitted anywhere on the line."""
        plain = raw_line.replace("\x00", "")
        glyph_pos = plain.find(self._cleared_signature)
        if glyph_pos < 0:
            return None
        after_glyph = plain[glyph_pos + len(self._cleared_signature) :]
        last_style: str | None = None
        i = 0
        n = len(after_glyph)
        while i < n:
            match = _ANSI_SGR_RE.match(after_glyph, i)
            if match:
                last_style = match.group(0)
                i = match.end()
                continue
            if after_glyph[i] in (" ", "\xa0", "\x00"):
                i += 1
                continue
            break
        return last_style

    def _is_stranded_drive_line(self, raw_line: str, probe_text: str) -> bool:
        """POSITIVE detection that ``probe_text`` is sitting in the composer
        as REAL stranded input, not a submitted-and-gone turn: the
        population anchor (:meth:`_composer_content_matches`) plus a colour
        check. SGR 97 (bright white) is the measured stranded-input
        signature (public issue #9 / GAU-09 pane read); anything else
        (SGR 2 dim ghost text, or no style at all) is not stranded."""
        if not self._composer_content_matches(raw_line, probe_text):
            return False
        return self._composer_style_at_content(raw_line) == _STRANDED_INPUT_SGR

    def _classify_drive_sample(self, captured: str, text: str, echoes_before: int | None = None) -> tuple[bool, bool, bool]:
        """Classify one polled sample as ``(stranded, populated, idle)`` —
        a pure reader, no state. Split out of :meth:`verify_driven` to keep
        that method's own branching under the CC gate; the state machine
        (the idle streak, the population gate) stays in the caller.

        ``stranded`` and ``populated`` read the composer (last signature) row;
        rows above are echoes. :meth:`verify_driven` alone passes
        ``echoes_before``: one MORE echo than that also counts as populated.

        ``idle`` is true for the bare cleared-signature row, and also for a
        composer showing Claude Code's prompt suggestion: the LAST row that
        starts with the signature (the composer sits below transcript echoes
        of earlier prompts) whose text is entirely SGR faint, provided that
        row does not show the driven ``text`` (a row showing it never reads
        idle, or :meth:`verify_driven` would confirm its own text as
        submitted). Claude Code drops a suggestion on the first key or paste,
        so typing over it replaces it. Consequently :meth:`verify_driven` now
        also confirms a submit when a fresh faint suggestion follows it; that
        is intended. Normal-colour, mixed and unknown shapes stay occupied."""
        lines = captured.splitlines()
        signature = self._cleared_signature
        index = composer_row_index(lines, signature)
        composer = "" if index is None else lines[index]
        stranded = self._is_stranded_drive_line(composer, text)
        populated = self._composer_content_matches(composer, text)
        if echoes_before is not None:
            populated = populated or _echoes_above(self._composer_content_matches, captured, text, signature) > echoes_before
        exact_idle = any(_ANSI_SGR_RE.sub("", line.replace("\x00", "")).strip() == signature for line in lines)
        faint_row = faint_suggestion_row(lines, signature)
        faint_idle = faint_row is not None and not self._composer_content_matches(faint_row, text)
        return stranded, populated, exact_idle or faint_idle

    def verify_driven(self, text: str) -> bool | None:
        """Poll the pane for evidence of what happened to a driven ``text``
        after :meth:`send` — POSITIVE evidence on EVERY side, two-phase.

        Composer-idle alone CANNOT serve as the success signal, and not
        only for the reason it looks like at first: it is the observation
        a genuine submit produces, but it is ALSO the observation of a
        ``send()`` that silently no-op'd (this channel's own ``send()``
        swallows a dead-pane failure into a logged warning and simply
        returns — a fire-and-forget contract by design) — in BOTH cases the
        composer reads "idle" for the entire poll, with no way to tell them
        apart from idle alone. The fix is a POPULATION anchor: this method
        does not accept "idle" as success until it has independently
        observed the driven text LAND — in the composer (any colour) or as a
        NEW echo above it — and only THEN treats a return to idle as a
        confirmed submit. An echo already there at the send boundary proves
        nothing.
        The stranded check is checked on every sample, independently and
        first, and is the load-bearing FAILURE signal; the population
        gate is the load-bearing SUCCESS-side signal. Idle observed before
        population is not evidence of anything and keeps polling.

        Returns ``True`` on a confirmed submit (text observed landing, then
        observed leaving without ever being seen stranded), ``False`` on a
        POSITIVE stranded-input observation, and ``None`` on a deadline
        passing with neither — could-not-determine, genuinely distinct from
        ``False`` (looked and found it stranded). Collapsing either pairing
        is the exact shape of the defect this closes.

        ``submitted=True`` here means the text was taken up as a turn by
        THIS pane, nothing more — it is not evidence the model acted on
        it, only that it left the composer. Sends nothing on any path,
        same no-retry invariant as :meth:`verify_cleared`.

        Claude Code 2.1.355 draws typed or pasted composer text in SGR 39, so
        text left unsubmitted there reads ``None``, not ``False``."""
        deadline = self._now_fn() + self._drive_verify_timeout_seconds
        idle_streak = 0
        observed_populated = False
        while True:
            captured = self._capture_pane_colored()
            if captured is not None:
                stranded, populated, is_idle = self._classify_drive_sample(captured, text, self._echoes_at_boundary)
                if stranded:
                    return False
                observed_populated = observed_populated or populated
                if is_idle and observed_populated:
                    idle_streak += 1
                    if idle_streak >= self._drive_verify_samples_required:
                        return True
                elif not is_idle:
                    idle_streak = 0
                # is_idle and not observed_populated: idle-by-never-arrived --
                # NOT evidence of a submit, the exact trap this method
                # exists to close. Keep polling toward the deadline rather
                # than resetting or accepting it.
            if self._now_fn() > deadline:
                logger.warning(
                    "tmux driver channel: pane %r showed neither a confirmed submit nor a positively stranded composer for the driven text within %.1fs -- reporting the drive as UNVERIFIED (could-not-determine). No key is re-sent.",
                    self._session,
                    self._drive_verify_timeout_seconds,
                )
                return None
            self._sleep_fn(self._drive_verify_poll_interval_seconds)

    def _wait_for_paste_stable(self, probe_text: str | None = None) -> None:
        """Poll until the pane's rendered content is IDENTICAL across
        ``stable_samples_required`` consecutive samples AND differs from the
        BASELINE — this function's own first sample, taken right after the
        text send succeeded — matching the "identical to the immediately
        preceding sample" semantics ``wait_for_screen_stable`` had, but
        gated on an actual change from that first look first. Captured here
        rather than before the text send (tmux_driver_channel_smoke.py's
        own pre-existing invariants: zero ``capture-pane`` calls when the
        literal send itself fails, and every capture-pane read happening
        strictly between the text send and the submitting Enter) — the
        brief's fix note explicitly allows either timing ("before, or
        immediately after, the text send").

        Without the baseline gate, a slow-rendering TUI can hold that same
        first-look screen across every remaining sample in the window, and N
        identical PRE-render samples satisfy "stable" exactly as well as N
        identical POST-render ones — the strand-fix defect this gate closes
        (hermetically reproduced, workbench/2026-08-14_driver_channel_
        strand_fix_report_lane_d.md). There is still no target signature to
        check the CHANGED content against (the payload's post-render form
        isn't known in advance, same reasoning as the iTerm2 precedent).
        Fails OPEN on timeout (logs loudly, still sends the Enter) rather
        than closed: this channel's own established contract is
        fire-and-forget best-effort, never silently doing nothing — a
        render that never visibly differs from that first look (e.g. output
        scrolled away, or a render so fast the very first sample already
        shows it) still submits via this same timeout path, exactly as
        before this fix.

        iss_ab1f0a21: given the driven ``probe_text`` (:meth:`send` passes
        it), the wait also ends once the composer row shows it unchanged
        across two samples — see :func:`_landed_composer_row`."""
        deadline = self._now_fn() + self._stable_timeout_seconds
        baseline: str | None = None
        have_baseline = False
        prev: str | None = None
        prev_landed: str | None = None
        stable_count = 0
        while True:
            if self._now_fn() > deadline:
                logger.warning(
                    "tmux driver channel: pane %r did not stabilize within %.1fs before the submitting Enter — sending it anyway (fail-open; the alternative is never submitting at all).",
                    self._session,
                    self._stable_timeout_seconds,
                )
                return
            current = self._capture_pane()
            if not have_baseline:
                baseline = current
                have_baseline = True
            landed = _landed_composer_row(
                self._composer_content_matches,
                current,
                probe_text,
                self._cleared_signature,
            )
            if landed is not None and landed == prev_landed:
                return
            prev_landed = landed
            if current is not None and current == prev and current != baseline:
                stable_count += 1
                if stable_count >= self._stable_samples_required:
                    return
            else:
                stable_count = 0
            prev = current
            self._sleep_fn(self._poll_interval_seconds)


class _BoundarySendKeysDriverChannel(_TmuxSendKeysDriverChannel):
    """The shipped channel: ``send()`` first waits to OBSERVE an empty composer.

    A subclass, not a flag on the base: the base channel's blind send is what
    the fake-runner pin tests and direct constructors rely on, and the wait is
    one concern with one extra (class-level, overridable) bound.
    """

    _send_boundary_timeout_seconds: float = DEFAULT_SEND_BOUNDARY_TIMEOUT_SECONDS

    def send(self, text: str) -> None:
        self._await_input_boundary(text)
        super().send(text)

    def _await_input_boundary(self, text: str) -> None:
        """Before ANY insert: poll until a sample shows an EMPTY composer, or
        raise ``DriverChannelSendError`` having sent nothing.

        Reuses :meth:`_classify_drive_sample` (no second classifier): the
        boundary is a sample that is idle (the empty-composer row), not
        stranded and not already holding ``text``. Pasting into an occupied
        composer is the strand this closes (iss_186ffa3c, iss_2dfe05f2).
        Echoes above the composer do not refuse; their count is remembered.

        Runs only BEFORE the insert, so the no-re-send invariant after a send
        is untouched; the deadline branch sends no paste and no key, so
        nothing can strand and the pane is left byte-for-byte as found. The
        error is the channel's existing "could not confirm acceptance"
        vocabulary: delivery notices report ``driver_error`` (durable mail
        retained, ``stored_no_wake``), explicit verbs ``driver_delivery_failed``.
        ``/clear`` and ``/compact`` share this insertion point, so
        :meth:`verify_cleared` needs no pre-send step of its own.

        A composer row that is exactly this system's own delivery notice,
        and not bright-white stranded input, also counts as empty: Claude Code
        draws the last notice back into an empty composer as a ghost that the
        classifier reads as occupied. Only this pre-send check accepts it; the
        classifier and :meth:`verify_driven` are untouched, so a repaint never
        confirms a read."""
        deadline = self._now_fn() + self._send_boundary_timeout_seconds
        while True:
            captured = self._capture_pane_colored()
            if captured is not None:
                stranded, populated, is_idle = self._classify_drive_sample(captured, text)
                ghost = own_notice_row(captured.splitlines(), self._cleared_signature)
                if (is_idle and not stranded and not populated) or (ghost is not None and self._composer_style_at_content(ghost) != _STRANDED_INPUT_SGR):
                    self._echoes_at_boundary = _echoes_above(self._composer_content_matches, captured, text, self._cleared_signature)
                    return
            if self._now_fn() > deadline:
                break
            self._sleep_fn(self._drive_verify_poll_interval_seconds)
        from .session_hosts import DriverChannelSendError  # noqa: PLC0415

        logger.warning(
            "tmux driver channel: pane %r showed no empty composer within %.1fs -- NOT sending (nothing pasted, no key sent); the message stays durable.",
            self._session,
            self._send_boundary_timeout_seconds,
        )
        raise DriverChannelSendError(
            f"tmux pane {self._session!r} showed no empty composer within {self._send_boundary_timeout_seconds:.1f}s; nothing was sent.",
        )


__all__ = [
    "DEFAULT_CLEARED_COMPOSER_SIGNATURE",
    "_BoundarySendKeysDriverChannel",
    "_TmuxSendKeysDriverChannel",
]
