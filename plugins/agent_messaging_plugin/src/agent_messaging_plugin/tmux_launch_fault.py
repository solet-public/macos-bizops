"""Safe fault text for tmux launch errors."""

import subprocess


def tmux_fault_text(exc: BaseException) -> str:
    """The text a fault from a tmux call may store or log: its type, and the timeout in seconds.

    Never ``str(exc)``, ``exc.cmd``, ``exc.output``, ``exc.stderr`` or ``repr(exc)``: a tmux
    argv carries the launch's provider environment, first turn, workspace path or a dispatched
    message, and the fault's own text repeats that argv. The detail is the value, so it is not
    logged either.
    """
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"{type(exc).__name__} after {exc.timeout}s"
    return type(exc).__name__
