"""A time limit on each step of the start, in two stages.

A step that never returns leaves a solet that the service manager calls running
and therefore does not start again. Both stages are counted from the beginning
of each step, so a slow start that moves on is never ended.

After ``WARN_SECONDS`` one critical line names the step and every thread's stack
is written; the start goes on, because a new index or a changed column on a large
table runs inside a start step, and a solet ended in the middle of it rolls back
and begins again at every try. After ``STOP_SECONDS`` in the same step the
process exits non-zero, so that it is started again.

A thread stuck in C code that holds the interpreter lock stops the timer thread
too. ``faulthandler``'s watchdog runs without that lock and ends the process
``BACKSTOP_SECONDS`` after the second stage was due.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import sys
import threading
from typing import TextIO

WARN_SECONDS: float = 15 * 60.0
STOP_SECONDS: float = 60 * 60.0
BACKSTOP_SECONDS: float = 60.0
EXIT_CODE = 1

logger = logging.getLogger(__name__)


class _StepWatch(threading.Thread):
    """The two stages of one step; setting ``ended`` calls them off."""

    def __init__(self, step_name: str, dump_file: TextIO) -> None:
        super().__init__(name="start-limit", daemon=True)
        self.ended = threading.Event()
        self._step_name = step_name
        self._dump_file = dump_file

    def run(self) -> None:
        if self.ended.wait(WARN_SECONDS):
            return
        self._report(WARN_SECONDS, "The start goes on.")
        if self.ended.wait(STOP_SECONDS - WARN_SECONDS):
            return
        self._report(STOP_SECONDS, "The solet stops so that it is started again.")
        os._exit(EXIT_CODE)

    def _report(self, seconds: float, outcome: str) -> None:
        line = f"START STUCK: step {self._step_name} has not ended after {seconds / 60:g} minutes. {outcome} Every thread's stack is in {self._dump_file.name}"
        # The stacks first: writing the log can itself wait on the stuck thread.
        self._dump_file.write(f"=== {line} (pid={os.getpid()}) ===\n")
        self._dump_file.flush()
        faulthandler.dump_traceback(file=self._dump_file, all_threads=True)
        print(line, file=sys.stderr, flush=True)
        logger.critical(line)


_dump_file: TextIO | None = None
_watch: _StepWatch | None = None


def begin(dump_file: TextIO) -> None:
    """Put the start under the limit until ``done``; stacks go to ``dump_file``."""
    global _dump_file
    _dump_file = dump_file
    step("initialize_components")


def step(name: str) -> None:
    """Count anew under ``name``. Does nothing in a process that did not ``begin``."""
    global _watch
    if _dump_file is None:
        return
    if _watch is not None:
        _watch.ended.set()
    _watch = _StepWatch(name, _dump_file)
    _watch.start()
    faulthandler.dump_traceback_later(STOP_SECONDS + BACKSTOP_SECONDS, exit=True, file=_dump_file)


def done() -> None:
    """The start is complete: end the limit for the rest of the process."""
    global _dump_file, _watch
    _dump_file = None
    if _watch is not None:
        _watch.ended.set()
        _watch = None
    faulthandler.cancel_dump_traceback_later()


__all__ = ["begin", "done", "step"]
