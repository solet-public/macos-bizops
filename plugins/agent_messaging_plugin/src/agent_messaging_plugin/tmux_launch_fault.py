"""The text a fault may store, reply or log."""

import subprocess
from pathlib import Path


def fault_text(exc: BaseException) -> str:
    """The fault's class name, and a number it carries: a timeout, an exit code or an errno.

    A host refusal the plugin words itself keeps its sentence. Otherwise never ``str(exc)``, ``exc.cmd``, ``exc.output``, ``exc.stderr`` or ``repr(exc)``: a fault's
    text can repeat a command line with its credentials and first turn, a local path or a
    process's own output.
    """
    # Imported here: session_hosts imports, through its drivers' modules, this one.
    from .session_hosts import AgentRuntimeMissingError, AgentRuntimeNotSupportedError, HostMechanismMissingError, HostNotDeclaredError  # noqa: PLC0415

    # The host refusals the plugin words itself, from fixed words and the caller's own names.
    if isinstance(exc, (AgentRuntimeMissingError, AgentRuntimeNotSupportedError, HostMechanismMissingError, HostNotDeclaredError)):
        return str(exc)
    name = type(exc).__name__
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"{name} after {exc.timeout}s"
    if isinstance(exc, subprocess.CalledProcessError):
        return f"{name} exit {exc.returncode}"
    if isinstance(exc, OSError) and exc.errno is not None:
        return f"{name} errno {exc.errno}"
    return name


def fault_site(exc: BaseException) -> str:
    """Where a fault was raised, for a log line: the file name without folders, and the line."""
    trace = exc.__traceback__
    if trace is None:
        return "unraised"
    while trace.tb_next is not None:
        trace = trace.tb_next
    return f"{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}"
