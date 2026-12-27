"""End a process on SIGTERM. A C extension holding the GIL can delay the watchdog."""

import asyncio
import faulthandler
import logging
import os
import signal
import threading
import time
from types import FrameType
from typing import Protocol

from ananta.core.runtime import is_draining
from ananta.core.runtime.stack_dump import stack_dump_file

# Graceful-teardown budget on SIGTERM. Hard-bounded BELOW the swap finisher's
# SIGKILL grace (macos_self_deployment ``DEFAULT_PRIOR_TERM_GRACE_SECONDS`` =
# 10.0s): a drained color MUST reach a clean ``exit 0`` before that SIGKILL,
# because a SIGKILL'd process can't exit 0 → launchd ``KeepAlive{Crashed}``
# would ghost-respawn it. The runtime loop breaks within ~1s of the handler, so
# 6s of teardown headroom leaves a comfortable margin under 10s.
_GRACEFUL_TEARDOWN_TIMEOUT_SECONDS = 6.0

# Leave the six-second cleanup first, and margin before the finisher's ten-second
# SIGKILL and the eight-second end-to-end deadline (SIGKILL would cause respawn).
_END_LIMIT_SECONDS = 7.0

logger = logging.getLogger(__name__)


class EndingOrchestrator(Protocol):
    """What the end of the process needs from the orchestrator."""

    event: asyncio.Event
    shutdown_event: asyncio.Event

    async def shutdown(self) -> None: ...

    async def cleanup(self) -> None: ...


class ProcessEnd:
    """End the orchestrator's process, and say with which exit code."""

    def __init__(self, orchestrator: EndingOrchestrator) -> None:
        self._orchestrator = orchestrator
        # SIGTERM drain-exit bookkeeping (blue-green respawn suppression). Set by
        # the signal handler: whether a SIGTERM arrived and whether the drain
        # sentinel was present AT receipt. ``exit_code`` derives the process exit
        # code from these — an intentionally-drained color exits 0 (launchd must
        # NOT respawn it), a stray SIGTERM of a live launchd-managed color exits
        # non-zero (launchd respawns = supervision).
        self._sigterm_received: bool = False
        self._draining_at_sigterm: bool = False
        self._end_deadline = 0.0
        self._stop_asked = threading.Event()

    def install_sigterm_handler(self) -> None:
        """Capture disposition in the signal handler and schedule loop shutdown.

        A daemon watchdog starts at receipt even when the loop is blocked.
        Repeated signals leave the first disposition and deadline unchanged.
        """
        try:
            loop = asyncio.get_running_loop()

            def received(_signum: int, _frame: FrameType | None) -> None:
                if self._sigterm_received:
                    return
                self._sigterm_received = True
                self._end_deadline = time.monotonic() + _END_LIMIT_SECONDS
                self._draining_at_sigterm = is_draining()
                self._stop_asked.set()
                loop.call_soon_threadsafe(self._on_sigterm)

            signal.signal(signal.SIGTERM, received)
            threading.Thread(target=self._end_at_limit, name="end-limit", daemon=True).start()
        except (NotImplementedError, RuntimeError, ValueError) as exc:
            logger.warning("SIGTERM handler not installed (%s); default disposition", exc)

    def _end_at_limit(self) -> None:
        self._stop_asked.wait()
        time.sleep(max(0.0, self._end_deadline - time.monotonic()))
        try:
            dump = stack_dump_file()
            line = f"SIGTERM end limit reached; ending pid={os.getpid()}"
            os.write(dump.fileno(), f"{line}\n".encode())
            faulthandler.dump_traceback(file=dump, all_threads=True)
            reporter = threading.Thread(target=logger.critical, args=(line,), daemon=True)
            reporter.start()
            reporter.join(timeout=0.1)
        finally:
            os._exit(self.exit_code)

    def _on_sigterm(self) -> None:
        """Wake the runtime loop using the disposition captured at receipt."""
        logger.info(
            "SIGTERM received (draining=%s) — initiating graceful shutdown",
            self._draining_at_sigterm,
        )
        self._orchestrator.shutdown_event.set()
        self._orchestrator.event.set()

    async def graceful_teardown(self) -> None:
        """Bounded best-effort teardown so a drained color exits inside the grace.

        Hard-bounded by ``_GRACEFUL_TEARDOWN_TIMEOUT_SECONDS`` (< the swap
        finisher's SIGKILL grace): if ``shutdown``/``cleanup`` hang, the process
        still exits in time to be a clean ``exit 0`` (no SIGKILL → no ghost).
        """
        try:
            await asyncio.wait_for(self._run_teardown(), timeout=_GRACEFUL_TEARDOWN_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.warning("graceful teardown exceeded budget; exiting anyway")
        except Exception as exc:  # noqa: BLE001 — teardown is best-effort; exit regardless
            logger.warning("graceful teardown error (%s); exiting anyway", exc)

    async def _run_teardown(self) -> None:
        await self._orchestrator.shutdown()
        await self._orchestrator.cleanup()

    @property
    def exit_code(self) -> int:
        """Process exit code reflecting the SIGTERM disposition.

        ``0`` for normal completion or an INTENTIONAL drain (sentinel present →
        launchd must NOT respawn). Non-zero ONLY for a stray SIGTERM of a live
        color with no drain sentinel (→ launchd respawns = correct supervision).
        """
        if self._sigterm_received and not self._draining_at_sigterm:
            return 1
        return 0
