"""Detached-tmux host driver and verified TUI channel for managed Codex."""

from __future__ import annotations

import contextlib
import logging
import os
import shlex
import shutil
import subprocess
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .accepted_turn_record import launch_time, record_launch
from .codex_app_server import _CODE_MODE_HOST_PROBE_SECONDS, _codex_config_remedies
from .codex_common import (
    _ANSI_ESCAPE_RE,
    _CODEX_AGENT_ID,
    _CODEX_COMPOSER_PROMPT,
    _CODEX_IDLE_COMPOSER_PLACEHOLDER,
    _DEFAULT_TMUX_POLL_INTERVAL_SECONDS,
    _DEFAULT_TMUX_STABLE_SAMPLES,
    _DEFAULT_TMUX_VERIFY_TIMEOUT_SECONDS,
    _MIN_TMUX_VERSION,
    CodexRuntimeMixin,
    _codex_config_overrides,
    _codex_home,
    _command_succeeded,
    _identity_env,
    _managed_codex_path,
    _read_codex_config,
    _refuse_claude_provider_overlay,
    _toml_string,
    _without_parent_runtime_env,
    codex_busy_reason,
    codex_runtime_capabilities,
)
from .composer_preservation import (
    ComposerTransaction,
    DrainReceipt,
    TmuxComposerPort,
    exact_draft,
    pane_lock,
    placeholder_shown,
)
from .headless_adapter import (
    _pid_alive,
    _resolve_default_cwd,
    _sigterm_then_kill,
)
from .host_end_notice import arm_session_closed_notice
from .session_workspace import resolve_workspace
from .solet_cli import WakeCliResolver
from .submit_conventions import TMUX_CODEX_SUBMIT_CONVENTION
from .tmux_adapter import (
    DEFAULT_PANE_HEIGHT,
    DEFAULT_PANE_WIDTH,
    _emit_role_tag_path,
    _launch_prompt_args,
    _parse_tmux_version,
    _sanitize_session_name,
    _sigterm_then_kill_process_group,
)
from .tmux_launch_fault import fault_text
from .tmux_target import pane_target, session_target

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

logger = logging.getLogger(__name__)
_IDLE_ONLY_DELIVERY = ContextVar("codex_idle_only_delivery", default=False)
# Leave room for tmux's framing within its 16 KiB direct command message.
_TMUX_DIRECT_LAUNCH_LIMIT = 16_000
_TMUX_CONFIG_ESCAPES = str.maketrans(
    {"\\": r"\\", '"': r"\"", "$": r"\$", "~": r"\176", "\n": r"\n", "\r": r"\r", "\t": r"\t"},
)


@contextlib.contextmanager
def codex_idle_only_delivery(enabled: bool) -> Generator[None]:
    """Restrict one synchronous Codex delivery to a positively empty pane."""
    token = _IDLE_ONLY_DELIVERY.set(enabled)
    try:
        yield
    finally:
        _IDLE_ONLY_DELIVERY.reset(token)


def _resolve_host_binary(explicit: str | None, name: str) -> str:
    """Resolve a host binary without assuming launchd inherited a login PATH.

    The LaunchAgent's deterministic PATH includes both Homebrew prefixes but
    intentionally does not inherit the operator's shell configuration. Codex
    itself commonly lives in ``~/.local/bin``; retain an explicit injection as
    authoritative, then prefer PATH and finally that standard per-user location.
    ``verify_config`` remains the executable-presence authority for a missing
    fallback path.
    """
    if explicit is not None:
        return explicit
    return shutil.which(name) or str(Path.home() / ".local" / "bin" / name)


@dataclass(frozen=True, slots=True)
class _TmuxSpawnIdentity:
    agent_instance_id: str
    agent_session_id: str
    label: str


class _CodexTmuxDriverChannel:
    """Verified send-keys channel for the interactive Codex TUI."""

    def __init__(
        self,
        *,
        tmux_bin: str,
        session: str,
        run_fn: Callable[..., Any],
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], float] = time.monotonic,
        poll_interval_seconds: float = _DEFAULT_TMUX_POLL_INTERVAL_SECONDS,
        stable_samples: int = _DEFAULT_TMUX_STABLE_SAMPLES,
        verify_timeout_seconds: float = _DEFAULT_TMUX_VERIFY_TIMEOUT_SECONDS,
    ) -> None:
        self._tmux_bin = tmux_bin
        self._session = session
        self._pane_target = pane_target(session)
        self._run_fn = run_fn
        self._sleep_fn = sleep_fn
        self._now_fn = now_fn
        self._poll_interval_seconds = poll_interval_seconds
        self._stable_samples = stable_samples
        self._verify_timeout_seconds = verify_timeout_seconds
        self._composed: str | None = None
        self._inserted: str | None = None

    convention = TMUX_CODEX_SUBMIT_CONVENTION

    def insert(self, text: str) -> None:
        from .session_hosts import DriverChannelSendError  # noqa: PLC0415

        # _wait_until_ready's return value is the idle prompt it observed
        # right before the literal send -- the genuine pre-send baseline,
        # reused rather than re-captured (driver-channel strand fix,
        # 2026-08-14, mirrored from the tmux twin's own fix: see
        # tmux_driver_channel.py's _TmuxSendKeysDriverChannel.send/
        # _wait_for_paste_stable docstrings for the shared defect and fix
        # shape, hermetically reproduced against each class independently).
        baseline = self._wait_until_ready()
        try:
            literal = self._run(
                [self._tmux_bin, "send-keys", "-t", self._pane_target, "-l", "--", text],
            )
            if not _command_succeeded(literal):
                raise DriverChannelSendError(
                    f"tmux literal send failed for Codex session {self._session!r}",
                )
            self._composed = self._wait_until_stable(baseline)
            self._inserted = text
        except DriverChannelSendError as exc:
            self._composed = None
            self._inserted = None
            rollback_detail = self._rollback_failed_insert(text)
            if rollback_detail is None:
                raise
            raise DriverChannelSendError(
                f"{exc} pending_partial:stranded_possible: {rollback_detail}",
            ) from exc

    def submit(self) -> None:
        from .session_hosts import DriverChannelSendError  # noqa: PLC0415

        if self._composed is None or self._inserted is None:
            raise DriverChannelSendError("Codex tmux submit called before a successful insert")
        if placeholder_shown(self._composed):
            self._composed = self._inserted = None
            raise DriverChannelSendError(f"Codex tmux session {self._session!r} submission unconfirmed; the staged composer was empty.")
        port = TmuxComposerPort(self._run_composer, self._tmux_bin, self._session)
        before = port.facts()
        if self._submit_and_observe_change(port, None if before is None else before.pane_key):
            self._composed = self._inserted = None
            return
        if before is not None and self._retry_owned_draft(port, before.pane_key, self._inserted):
            self._composed = self._inserted = None
            return
        self._composed = self._inserted = None
        raise DriverChannelSendError(
            f"Codex tmux session {self._session!r} submission unconfirmed; no positively cleared composer was observed.",
        )

    def _retry_owned_draft(self, port: TmuxComposerPort, pane_key: str, text: str) -> bool:
        view = port.observe()
        if view is None or pane_key != view.facts.pane_key or self._drain_busy(view.visible):
            return False
        if "\n" in text or view.facts.cursor_x >= view.facts.width or exact_draft(view) != text:
            return False
        return self._submit_and_observe_change(port, pane_key)

    def send(self, text: str) -> None:
        self.insert(text)
        self.submit()

    def idle_only_delivery(self) -> contextlib.AbstractContextManager[None]:
        return codex_idle_only_delivery(True)

    def send_drain_notice(self, text: str) -> DrainReceipt:
        """Ring an idle composer; observe a turn separately from Enter.

        This is the delivery-only doorbell, not the steward's interrupt verb.
        Doorbells on one actual pane are serialized across channel instances,
        and the pane is re-resolved once the lock is held. Unknown/busy panes
        are left untouched. A dim-placeholder (empty) composer takes the landed
        route; a stranded copy of this exact notice may receive a separately
        timed Enter, but never another paste or a blind clear. Any other
        composer goes to :class:`ComposerTransaction`, which preserves a fully
        visible single-line draft exactly and gives every other shape zero keys
        and a pending advisory. A redraw proves neither a turn nor an inbox
        read; only the live interrupt status proves a turn.
        """
        port = TmuxComposerPort(self._run_composer, self._tmux_bin, self._session)
        facts = port.facts()
        if facts is None:
            return DrainReceipt("pending_unknown_pane")
        lock = pane_lock(facts.pane_key)
        if not lock.acquire(timeout=self._verify_timeout_seconds * 3):
            return DrainReceipt("pending_pane_serialized")
        try:
            current = port.facts()
            if current is None or current.pane_key != facts.pane_key:
                return DrainReceipt("pending_retargeted")
            if _IDLE_ONLY_DELIVERY.get():
                return self._drain_idle_only(text)
            return self._drain_serialized(text, port)
        finally:
            lock.release()

    def _drain_serialized(self, text: str, port: TmuxComposerPort) -> DrainReceipt:
        current = self._capture_styled()
        if current is not None and self._drain_busy(current):
            return DrainReceipt("pending_busy")
        if current is not None and self._composer_is_exactly(current, text):
            self._composed = current
            return DrainReceipt(self._submit_drain_notice(text))
        if current is not None and not placeholder_shown(current):
            return ComposerTransaction(
                port,
                submit=lambda before_enter: self._submit_drain_notice(text, before_enter),
                sleep=self._sleep_fn,
                now=self._now_fn,
                poll_seconds=self._poll_interval_seconds,
                timeout_seconds=self._verify_timeout_seconds,
            ).run(text)
        return self._drain_empty_composer(text, current)

    def _drain_idle_only(self, text: str) -> DrainReceipt:
        current = self._capture_styled()
        pending = self._empty_drain_state(current)
        if pending == "pending_composer":
            return DrainReceipt("pending_composer_unknown", "unchanged")
        if pending is not None:
            return DrainReceipt(pending)
        return self._drain_empty_composer(text, current)

    def _drain_empty_composer(self, text: str, current: str | None) -> DrainReceipt:
        pending = self._prepare_empty_drain_composer(current) or self._paste_drain_notice(text)
        return DrainReceipt(pending or self._submit_drain_notice(text))

    def _paste_drain_notice(self, text: str) -> str | None:
        current = self._capture_styled()
        pending = self._empty_drain_state(current)
        if pending is not None:
            return pending
        from .session_hosts import DriverChannelSendError  # noqa: PLC0415

        try:
            literal = self._run([self._tmux_bin, "send-keys", "-t", self._pane_target, "-l", "--", text])
            if not _command_succeeded(literal):
                raise DriverChannelSendError(
                    f"tmux literal send failed for Codex session {self._session!r}",
                )
            self._composed = self._wait_until_stable(current)
        except DriverChannelSendError as exc:
            # This is still pre-submit: only clear a positively owned notice,
            # and distinguish confirmed local cleanup from possible residue.
            self._composed = None
            rollback_detail = self._rollback_failed_insert(text)
            receipt = "pending_partial:cleanup_verified" if rollback_detail is None else (f"pending_partial:stranded_possible: {rollback_detail}")
            raise DriverChannelSendError(f"{exc} {receipt}") from exc
        return None

    def _drain_busy(self, styled: str) -> bool:
        return codex_busy_reason(self._visible_text(styled)) is not None

    def _active_composer_text(self, styled: str) -> str | None:
        lines = self._visible_text(styled).splitlines()
        prompts = [index for index, line in enumerate(lines) if line.strip().startswith("› ")]
        if not prompts:
            return None
        index = prompts[-1]
        parts = [lines[index].strip()[2:]]
        # Codex wraps long composer notices at word boundaries. Only adjacent
        # indented continuation rows belong to this last active prompt.
        for line in lines[index + 1 :]:
            if not line.startswith("  ") or not line.strip():
                break
            parts.append(line.strip())
        return " ".join(" ".join(parts).split())

    def _empty_composer(self, styled: str) -> bool:
        return self._active_composer_text(styled) == _CODEX_IDLE_COMPOSER_PLACEHOLDER[2:]

    def _empty_drain_state(self, current: str | None) -> str | None:
        if current is None:
            return "pending_unknown_pane"
        if self._drain_busy(current):
            return "pending_busy"
        return None if placeholder_shown(current) else "pending_composer"

    def _prepare_empty_drain_composer(self, current: str | None) -> str | None:
        pending = self._empty_drain_state(current)
        if pending is not None:
            return pending
        self._sleep_fn(self._poll_interval_seconds)
        pending = self._empty_drain_state(self._capture_styled())
        if pending is not None:
            return pending
        escaped = self._run([self._tmux_bin, "send-keys", "-t", self._pane_target, "Escape"])
        if not _command_succeeded(escaped):
            return "pending_escape_failed"
        # Escape can change mode; the pane must still be idle and empty.
        return self._empty_drain_state(self._capture_styled())

    def _drain_submit_state(self, current: str | None, text: str) -> str | None:
        if current is None:
            return "pending_unknown_pane"
        if self._drain_busy(current):
            self._composed = None
            return "turn_observed"
        if self._composer_is_exactly(current, text):
            return None
        return "submitted" if placeholder_shown(current) else "pending_composer"

    def _observe_drain_submission(self) -> str | None:
        deadline = self._now_fn() + self._verify_timeout_seconds
        while self._now_fn() <= deadline:
            current = self._capture_styled()
            if current is not None and self._drain_busy(current):
                self._composed = None
                return "turn_observed"
            if current is not None and placeholder_shown(current):
                self._composed = None
                return "submitted"
            self._sleep_fn(self._poll_interval_seconds)
        return None

    def _submit_drain_notice(self, text: str, before_enter: Callable[[], str | None] | None = None) -> str:
        """Two separately timed Enters; re-read immediately before each key.

        ``before_enter`` replaces the landed check for a composer transaction,
        which owns its notice by exact bytes rather than normalized text.
        """
        for _attempt in range(2):
            self._sleep_fn(self._poll_interval_seconds)
            pending = before_enter() if before_enter is not None else self._drain_submit_state(self._capture_styled(), text)
            if pending is not None:
                return pending
            enter = self._run([self._tmux_bin, "send-keys", "-t", self._pane_target, "Enter"])
            if not _command_succeeded(enter):
                return "pending_enter_failed"
            observed = self._observe_drain_submission()
            if observed is not None:
                return observed
        return "submitted_no_turn"

    def interrupt_park(self) -> str:
        """Interrupt a Stop-hook park and prove the pane became idle again."""
        from .session_hosts import DriverChannelSendError  # noqa: PLC0415

        escaped = self._run(
            [self._tmux_bin, "send-keys", "-t", self._pane_target, "Escape"],
        )
        if not _command_succeeded(escaped):
            raise DriverChannelSendError(
                f"Codex tmux pane {self._session!r} rejected the parked-pane Escape interrupt.",
            )
        self._composed = None
        self._wait_until_ready()
        return "interrupted_park"

    def _run_composer(self, argv: list[str]) -> Any:
        if argv[1] in {"capture-pane", "display-message", "paste-buffer", "send-keys"}:
            target_index = argv.index("-t") + 1
            argv = [*argv[:target_index], self._pane_target, *argv[target_index + 1 :]]
        return self._run(argv)

    def _run(self, argv: list[str]) -> Any:
        try:
            return self._run_fn(
                argv,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            from .session_hosts import DriverChannelSendError  # noqa: PLC0415

            raise DriverChannelSendError(
                f"tmux command failed for Codex session {self._session!r}: {fault_text(exc)}",
            ) from None

    def _capture_styled(self) -> str | None:
        result = self._run(
            [self._tmux_bin, "capture-pane", "-e", "-p", "-t", self._pane_target],
        )
        return str(getattr(result, "stdout", "") or "") if _command_succeeded(result) else None

    @staticmethod
    def _visible_text(styled: str) -> str:
        return _ANSI_ESCAPE_RE.sub("", styled)

    def _wait_until_ready(self) -> str:
        """Wait for an idle Codex prompt before putting text in its composer.

        Keys on ``_CODEX_IDLE_COMPOSER_PLACEHOLDER``, the empty-composer
        placeholder line, not the ``OpenAI Codex`` startup banner the
        previous check required: that banner is a one-time box printed at
        session start which scrolls out of the visible pane as soon as a
        turn or two of output has pushed it off-screen, after which the old
        condition could never be satisfied again -- driver_delivery_failed
        against a pane sitting right at its idle prompt (measured live,
        2026-08-23, workbench/2026-08-23_dispatch_lane_m_codex_drive_idle_
        detector.md). The placeholder reappears every time the composer goes
        idle, independent of scroll position.

        The placeholder is necessary but NOT sufficient, which is the
        correction this method carries since 2026-09-09: Codex 0.153.4 renders
        the empty-composer placeholder WHILE A TURN IS RUNNING as well (live
        capture, a lane 12m into a turn showed the placeholder and its
        ``Working (...)`` status line on screen together). The placeholder
        tracks an empty composer, not an idle session, so readiness is the
        conjunction of the placeholder and the ABSENCE of a busy status line;
        see :func:`codex_busy_reason` for why that second half matches the
        status line's shape rather than any bare word it contains.
        """
        deadline = self._now_fn() + self._verify_timeout_seconds
        busy_reason: str | None = None
        saw_composer = False
        saw_prompt = False
        captured_any = False
        while self._now_fn() <= deadline:
            current = self._capture_styled()
            if current is not None:
                captured_any = True
                visible = self._visible_text(current)
                composer = _CODEX_IDLE_COMPOSER_PLACEHOLDER in visible
                saw_composer = saw_composer or composer
                saw_prompt = saw_prompt or _CODEX_COMPOSER_PROMPT in visible
                reason = codex_busy_reason(visible)
                if reason is not None:
                    busy_reason = reason
                if composer and reason is None:
                    return current
            self._sleep_fn(self._poll_interval_seconds)
        from .session_hosts import DriverChannelSendError  # noqa: PLC0415

        raise DriverChannelSendError(
            self._not_ready_detail(
                busy_reason=busy_reason,
                saw_composer=saw_composer,
                saw_prompt=saw_prompt,
                captured_any=captured_any,
            )
        )

    def _not_ready_detail(
        self,
        *,
        busy_reason: str | None,
        saw_composer: bool,
        saw_prompt: bool,
        captured_any: bool,
    ) -> str:
        """Say WHY the pane was not driveable, not merely that it was not.

        Every readiness timeout used to raise the same sentence -- "never
        reached an idle prompt" -- whether the pane was wedged, gone, or a
        perfectly healthy lane simply working on its previous turn. That
        conflation is what made a busy lane read as a broken one: a
        ``drive_session`` issued straight after ``spawn_session`` is racing the
        bootstrap turn that ``spawn_session`` itself just delivered, so the
        pane is busy BY CONSTRUCTION for as long as that turn runs (measured
        live 2026-09-09: a lane 12m into a turn, against this check's 10s
        budget) and the caller was told delivery had failed.
        """
        budget = f"{self._verify_timeout_seconds:g}s"
        if busy_reason is not None:
            return f"Codex tmux pane {self._session!r} was still mid-turn after {budget}; text was not pasted. The pane is healthy and busy, not wedged -- retry once the turn ends, or queue the text instead of driving it."
        if not captured_any:
            return f"Codex tmux pane {self._session!r} could not be captured within {budget}; text was not pasted."
        if not saw_composer and saw_prompt:
            return f"Codex tmux pane {self._session!r} never reached an idle prompt within {budget}: its composer already holds other text; text was not pasted. Driving would have appended to someone else's draft, so nothing was sent."
        if not saw_composer:
            return f"Codex tmux pane {self._session!r} never reached an idle prompt within {budget}: no Codex composer was on screen at all (is this pane running Codex?); text was not pasted."
        return f"Codex tmux pane {self._session!r} never reached an idle prompt within {budget}; text was not pasted."

    def _wait_until_stable(self, baseline: str | None) -> str:
        """Poll until the styled pane is IDENTICAL across ``stable_samples``
        consecutive captures AND differs from ``baseline`` (the idle prompt
        :meth:`_wait_until_ready` observed right before the literal send).
        Without the baseline gate, a slow-rendering composer can hold that
        same idle screen across every sample in the window, and N identical
        PRE-paste samples satisfy "stable" exactly as well as N identical
        POST-render ones -- Enter then fires against a composer that still
        visibly shows nothing but the idle prompt, and
        :meth:`_submit_and_observe_change`'s own post-Enter check can be
        fooled into a false "delivered" signal by that same paste finally
        rendering on its own schedule (driver-channel strand fix, 2026-08-14,
        hermetically reproduced -- workbench/2026-08-14_driver_channel_
        strand_fix_report_lane_d.md). Still fails CLOSED on timeout (raises,
        never sends Enter for un-confirmed composed text) -- this class's own
        established contract, unchanged by this fix; a composer whose full
        render genuinely never differs from the pre-send idle screen raises
        here exactly as before, rather than silently proceeding with a stale
        ``composed`` value."""
        deadline = self._now_fn() + self._verify_timeout_seconds
        previous: str | None = None
        count = 0
        while self._now_fn() <= deadline:
            current = self._capture_styled()
            if current is not None and current == previous and current != baseline:
                count += 1
                if count >= self._stable_samples:
                    return current
            else:
                count = 0
            previous = current
            self._sleep_fn(self._poll_interval_seconds)
        from .session_hosts import DriverChannelSendError  # noqa: PLC0415

        raise DriverChannelSendError(
            f"Codex tmux pane {self._session!r} did not stabilize before Enter; submission was not attempted.",
        )

    def _rollback_failed_insert(self, text: str) -> str | None:
        """Clear a failed literal send only after proving this call owns it.

        A stable-gate miss happens after ``send-keys -l`` has already put text
        in the composer but before any Enter.  Clearing blindly would be worse
        than leaving the failure visible: another writer may have taken the
        composer in that interval.  Require an exact active-composer match to
        this call's text, use ``C-u`` (never Enter), then positively re-read
        the idle placeholder.  Any uncertainty leaves the pane untouched and
        is carried beside the original failure for a steward to diagnose.
        """
        from .session_hosts import DriverChannelSendError  # noqa: PLC0415

        try:
            captured = self._capture_styled()
        except DriverChannelSendError as exc:
            return f"Rollback could not inspect pane {self._session!r}: {exc}"
        if captured is None:
            return f"Rollback could not inspect pane {self._session!r}; text may be stranded."
        if not self._composer_is_exactly(captured, text):
            return f"Rollback refused for pane {self._session!r}: it did not positively show only this call's inserted text; text may be stranded."
        try:
            cleared = self._run(
                [self._tmux_bin, "send-keys", "-t", self._pane_target, "C-u"],
            )
        except DriverChannelSendError as exc:
            return f"Rollback clear failed for pane {self._session!r}: {exc}"
        if not _command_succeeded(cleared):
            return f"Rollback clear failed for pane {self._session!r}; text may be stranded."
        try:
            ready = self._wait_until_ready()
        except DriverChannelSendError as exc:
            return f"Rollback could not verify idle composer for pane {self._session!r}: {exc}"
        if not self._empty_composer(ready):
            return f"Rollback could not verify an empty active composer for pane {self._session!r}; text may be stranded."
        return None

    def _composer_is_exactly(self, styled: str, text: str) -> bool:
        """Whether the visible active-composer row contains only ``text``."""
        if not text or "\n" in text:
            return False
        return self._active_composer_text(styled) == text

    def _submit_and_observe_change(self, port: TmuxComposerPort, pane_key: str | None) -> bool:
        submit_value = self.convention.submit_value
        if submit_value is None:
            raise RuntimeError("Codex tmux convention has no terminal submit value")
        enter = self._run(
            [self._tmux_bin, "send-keys", "-t", self._pane_target, submit_value],
        )
        if not _command_succeeded(enter):
            return False
        deadline = self._now_fn() + self._verify_timeout_seconds
        while self._now_fn() <= deadline:
            current = self._capture_styled()
            if current is not None and placeholder_shown(current) and pane_key is not None:
                facts = port.facts()
                if facts is not None and facts.pane_key == pane_key:
                    return True
            self._sleep_fn(self._poll_interval_seconds)
        return False


class CodexTmuxHostDriver(CodexRuntimeMixin):
    """The ``("codex", "tmux")`` swap-durable interactive driver."""

    def __init__(
        self,
        *,
        codex_bin: str | None = None,
        tmux_bin: str | None = None,
        solet_bin: str | None = None,
        solet_name: str | None = None,
        codex_home: Path | None = None,
        cwd: Path | None = None,
        python_executable: str | None = None,
        transport: str | None = None,
        run_fn: Callable[..., Any] = subprocess.run,
        pane_width: int = DEFAULT_PANE_WIDTH,
        pane_height: int = DEFAULT_PANE_HEIGHT,
        grace_seconds: float = 10.0,
        code_mode_probe_seconds: float = _CODE_MODE_HOST_PROBE_SECONDS,
    ) -> None:
        self._codex_bin = _resolve_host_binary(codex_bin, "codex")
        self._tmux_bin = _resolve_host_binary(tmux_bin, "tmux")
        # R11 (2026-08-17): UNRESOLVED override; resolved per read by the
        # `_solet_bin` property. See resolve_solet_bin's own note.
        self._cli_resolver = WakeCliResolver(
            solet_bin,
            python_executable=python_executable,
        )
        self._solet_name = solet_name if solet_name is not None else os.environ.get("SOLET_NAME", "")
        self._codex_home = _codex_home(codex_home)
        self._cwd = cwd if cwd is not None else _resolve_default_cwd()
        self._transport = transport if transport is not None else ""
        self._run_fn = run_fn
        self._pane_width = pane_width
        self._pane_height = pane_height
        self._grace_seconds = grace_seconds
        self._code_mode_probe_seconds = code_mode_probe_seconds

    @property
    def _solet_bin(self) -> str:
        """The wake CLI, resolved FRESH on every read (R11, 2026-08-17).

        Was resolved once in ``__init__``, caching a snapshot of the ``current``
        symlink's target — mutable state that cutover moves under a long-lived
        process — and thereby pinning every later spawn into a reapable versioned
        release directory. Full account in :func:`resolve_solet_bin`.

        Per READ rather than per spawn; the bounded residual is documented on
        ``TmuxHostDriver._solet_bin`` and applies identically here.
        """
        return self._cli_resolver.resolve()

    @property
    def _config_path(self) -> Path:
        return self._codex_home / "config.toml"

    def _resolve_transport(self, spec: Mapping[str, object]) -> str:
        return str(spec.get("transport") or "") or self._transport or "watch"

    def verify_config(self, *, transport: str | None = None) -> list[str]:
        return self._verify_config(transport if transport is not None else (self._transport or "watch"), self._solet_bin)

    def _verify_config(self, transport: str, solet_bin: str) -> list[str]:
        base = _codex_config_remedies(
            codex_bin=self._codex_bin,
            config_path=self._config_path,
            solet_name=self._solet_name,
            solet_bin=solet_bin,
            transport=transport,
            code_mode_probe_seconds=self._code_mode_probe_seconds,
        )
        if not (self._tmux_bin and os.access(self._tmux_bin, os.X_OK)):
            base.append("no executable tmux binary found — install tmux>=3.3.")
            return base
        try:
            result = self._run_fn(
                [self._tmux_bin, "-V"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            base.append(f"tmux -V failed: {fault_text(exc)}")
            return base
        version = _parse_tmux_version(str(getattr(result, "stdout", "") or ""))
        if not _command_succeeded(result) or version is None or version < _MIN_TMUX_VERSION:
            base.append(
                f"tmux>=3.3 is required; observed {'no readable version' if version is None else 'version ' + '.'.join(map(str, version))}.",
            )
        return base

    def capability_report(self) -> dict[str, object]:
        return {
            "host": "tmux",
            "agent_runtime": _CODEX_AGENT_ID,
            "topology": "detached-pty",
            "inspectable_via": ["tmux", "codex_thread", "transcript"],
            "driver_channel": "verified-send-keys",
            "first_turn_on_launch": True,
            **codex_runtime_capabilities(),
        }

    def spawn(self, spec: Mapping[str, object]) -> str:
        from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

        _refuse_claude_provider_overlay(spec)
        identity = self._spawn_identity(spec)
        solet_bin = self._solet_bin
        worker_cli_path = _managed_codex_path(solet_bin, self._codex_bin)
        transport = self._resolve_transport(spec)
        remedies = self._verify_config(transport, solet_bin)
        if remedies:
            raise HostCannotSpawnError("; ".join(remedies))
        cwd = resolve_workspace(spec.get("workspace"), self._cwd)
        env = _identity_env(
            agent_instance_id=identity.agent_instance_id,
            agent_session_id=identity.agent_session_id,
            label=identity.label,
            solet_name=self._solet_name,
            solet_bin=solet_bin,
            worker_cli_path=worker_cli_path,
            transport=transport,
        )
        codex_cmd = self._codex_command(spec, identity, transport, cwd, solet_bin=solet_bin, worker_cli_path=worker_cli_path)
        if self._solet_name:
            solet_segment = f"{self._solet_name}-"
        else:
            logger.warning("Cannot include an empty solet name in the tmux session name")
            solet_segment = ""
        session_name = _sanitize_session_name(f"fleet-{solet_segment}{identity.label}-{identity.agent_instance_id[-8:]}")
        command = self._new_session_command(
            session_name=session_name,
            pane_command=self._pane_command(
                codex_cmd,
                label=identity.label,
                transport=transport,
                solet_bin=solet_bin,
                worker_cli_path=worker_cli_path,
            ),
            env=env,
            cwd=cwd,
        )
        launched_at = launch_time()
        self._launch_tmux(command)
        record_launch(identity.agent_instance_id, session_name, cwd, launched_at)
        self._run_fn(
            [self._tmux_bin, "set", "-g", "allow-passthrough", "on"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        arm_session_closed_notice(
            tmux=[self._tmux_bin],
            run_fn=self._run_fn,
            solet_name=self._solet_name,
            solet_bin=solet_bin,
        )
        return session_name

    @staticmethod
    def _spawn_identity(spec: Mapping[str, object]) -> _TmuxSpawnIdentity:
        from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

        agent_instance_id = str(spec.get("agent_instance_id") or "")
        if not agent_instance_id.strip():
            raise HostCannotSpawnError("spawn spec is missing agent_instance_id for Codex tmux.")
        return _TmuxSpawnIdentity(
            agent_instance_id=agent_instance_id,
            agent_session_id=f"ases-{agent_instance_id}",
            label=(str(spec.get("local_name") or "") or str(spec.get("label") or "") or agent_instance_id),
        )

    def _codex_command(
        self,
        spec: Mapping[str, object],
        identity: _TmuxSpawnIdentity,
        transport: str,
        cwd: Path | None = None,
        *,
        solet_bin: str,
        worker_cli_path: str,
    ) -> list[str]:
        config = _read_codex_config(self._config_path)
        overrides = _codex_config_overrides(
            config=config,
            solet_name=self._solet_name,
            transport=transport,
            agent_instance_id=identity.agent_instance_id,
            agent_session_id=identity.agent_session_id,
            label=identity.label,
            solet_bin=solet_bin,
            worker_cli_path=worker_cli_path,
        )
        effort = str(spec.get("effort") or "")
        if effort:
            overrides.append(f"model_reasoning_effort={_toml_string(effort)}")
        if cwd is not None and spec.get("supplier_workspace") == cwd:
            # The inline table keeps dots in the absolute path literal to Codex.
            overrides.append(f'projects={{{_toml_string(str(cwd))}={{trust_level="trusted"}}}}')
        codex_cmd = [
            self._codex_bin,
            "--dangerously-bypass-approvals-and-sandbox",
            "--dangerously-bypass-hook-trust",
            "-C",
            str(cwd or self._cwd),
        ]
        model = str(spec.get("model") or "")
        if model:
            codex_cmd += ["-m", model]
        for override in overrides:
            codex_cmd += ["-c", override]
        return [*codex_cmd, *_launch_prompt_args(spec)]

    def _new_session_command(
        self,
        *,
        session_name: str,
        pane_command: str,
        env: Mapping[str, str],
        cwd: Path | None = None,
    ) -> list[str]:
        new_session_cmd = [
            self._tmux_bin,
            "new-session",
            "-d",
            "-s",
            session_name,
            "-x",
            str(self._pane_width),
            "-y",
            str(self._pane_height),
        ]
        for key, value in env.items():
            if key in {
                "SOLET_NAME",
                "AGENT_IDENTITY",
                "AGENT_INSTANCE_ID",
                "AGENT_SESSION_ID",
                "AGENT_SESSION_LABEL",
                "AGENT_WAKE_CLI",
                "FLEET_TRANSPORT",
                "PATH",
                "PYTHONPATH",
            }:
                new_session_cmd += ["-e", f"{key}={value}"]
        new_session_cmd += ["-c", str(cwd or self._cwd), "/bin/sh", "-c", pane_command]
        return new_session_cmd

    def _launch_tmux(self, new_session_cmd: list[str]) -> None:
        from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

        if any("\0" in arg for arg in new_session_cmd):
            raise HostCannotSpawnError("tmux launch arguments cannot contain NUL")
        packed_bytes = sum(len(os.fsencode(arg)) + 1 for arg in new_session_cmd[1:])
        operation = "new-session"
        command = new_session_cmd
        source_input = None
        if packed_bytes >= _TMUX_DIRECT_LAUNCH_LIMIT:
            # tmux config consumes literal line breaks and expands variables.
            # Encode that layer separately from the pane command's shell quoting.
            operation = "source-file"
            command = [self._tmux_bin, "start-server", ";", "source-file", "-"]
            source_args = (f'"{arg.translate(_TMUX_CONFIG_ESCAPES)}"' for arg in new_session_cmd[1:])
            source_input = " ".join(source_args) + "\n"
            logger.info("Codex tmux launch uses source-file stdin for %d packed bytes", packed_bytes)
        try:
            result = self._run_fn(
                command,
                input=source_input,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HostCannotSpawnError(f"tmux {operation} raised: {fault_text(exc)}") from None
        if not _command_succeeded(result):
            raise HostCannotSpawnError(f"tmux {operation} failed (exit {result.returncode})")

    def _pane_command(
        self,
        codex_cmd: list[str],
        *,
        label: str,
        transport: str,
        solet_bin: str,
        worker_cli_path: str,
    ) -> str:
        emit = _emit_role_tag_path()
        parts = [
            f"/bin/sh {shlex.quote(str(emit))} {shlex.quote(label)}; " if emit.exists() else "",
            f"export PATH={shlex.quote(worker_cli_path)}; ",
        ]
        if transport == "watch":
            # CDX-06 (2026-08-24): the spool is RE-ARMED. It was disabled by
            # codex-0147-dead-spool-retirement (2026-08-13) because stock
            # Codex had no consumer for it at all -- an armed spool would
            # just accumulate an unread file for the pane's lifetime. That
            # premise no longer holds: `inbox_consumer.py`
            # (plugins/github_midwife_plugin/codex_plugin/coordination-hooks/
            # hooks/inbox_consumer.py), a SYNCHRONOUS Stop hook, now calls
            # `solet-bridge wake --max-wait <a few seconds>` on every turn boundary
            # specifically to read this spool -- an armed-but-unread spool is
            # exactly the CDX-06 defect this consumer exists to fix, not a
            # reason to leave the spool disabled.
            watch_cmd = shlex.join(
                _without_parent_runtime_env(
                    [
                        solet_bin,
                        "watch",
                        "--agent-id",
                        _CODEX_AGENT_ID,
                        "--no-claim",
                    ],
                ),
            )
            # $$ is deliberately shell-expanded before exec; the shell pid is
            # retained by the exec'd Codex process, giving the watcher a true
            # parent-liveness target without adding a second identity mint.
            parts.append(
                f"{watch_cmd} --exit-with-parent $$ >/dev/null 2>&1 & ",
            )
        # The sidecar still targets the hosting server. Codex keeps TMUX_PANE.
        parts.append(f"unset TMUX; exec {shlex.join(_without_parent_runtime_env(codex_cmd))}")
        return "".join(parts)

    def alive(self, host_ref: str) -> bool:
        try:
            target = session_target(host_ref)
        except ValueError:
            return False
        try:
            result = self._run_fn(
                [self._tmux_bin, "has-session", "-t", target],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return _command_succeeded(result)

    def _pane_pid(self, host_ref: str) -> int | None:
        try:
            target = pane_target(host_ref)
        except ValueError:
            return None
        try:
            result = self._run_fn(
                [self._tmux_bin, "list-panes", "-t", target, "-F", "#{pane_pid}"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if not _command_succeeded(result):
            return None
        try:
            return int(str(getattr(result, "stdout", "") or "").strip().splitlines()[0])
        except (IndexError, ValueError):
            return None

    def terminate(self, host_ref: str, grace_seconds: int) -> None:
        try:
            target = session_target(host_ref)
        except ValueError:
            return
        pane_pid = self._pane_pid(host_ref)
        grace = grace_seconds if grace_seconds > 0 else self._grace_seconds
        if pane_pid is not None and _pid_alive(pane_pid):
            try:
                pgid = os.getpgid(pane_pid)
            except ProcessLookupError:
                pgid = None
            if pgid is not None:
                _sigterm_then_kill_process_group(pgid, grace)
            else:
                _sigterm_then_kill(pane_pid, None, grace)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            self._run_fn(
                [self._tmux_bin, "kill-session", "-t", target],
                capture_output=True,
                text=True,
                timeout=5,
            )

    def driver_channel(self, host_ref: str) -> _CodexTmuxDriverChannel | None:
        if not self.alive(host_ref):
            return None
        return _CodexTmuxDriverChannel(
            tmux_bin=self._tmux_bin,
            session=host_ref,
            run_fn=self._run_fn,
        )
