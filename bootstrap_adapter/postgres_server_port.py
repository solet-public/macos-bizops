"""The port of a solet's server, and which PostgreSQL a Mac without one gets."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from .homebrew import homebrew_guard_environment
from .models import PROBE_TIMEOUT_SECONDS, SUPPORTED_POSTGRES_MAJOR, AdapterRuntime, PostgresObservation
from .postgres_choice import read_choice
from .protocol import run_public

#: What the newest major comes from; a list nobody could read leaves it unknown, and setup installs no guess.
VECTOR_LIST_UNREAD = "Setup could not read which PostgreSQL versions Homebrew's pgvector is built for. Run HOMEBREW_NO_AUTO_UPDATE=1 brew deps --include-build pgvector, repair what it reports, and run setup again."


def other_makers_server(runtime: AdapterRuntime) -> bool:
    return Path(runtime.which("postgres") or "").is_absolute() or Path("/Applications/Postgres.app").is_dir() or Path("/Library/PostgreSQL").is_dir()


def _speaks_postgres(runtime: AdapterRuntime, port: int, pg_isready: str | None) -> bool:
    """Whether the listener is a PostgreSQL. Unknown counts as yes, so that nothing is installed beside it."""
    if pg_isready:
        completed = run_public(runtime, [pg_isready, "-h", "localhost", "-p", str(port)])
        return completed is None or completed.returncode != 2
    try:
        # An SSLRequest: a PostgreSQL answers N or S, and E where it refuses.
        reply = cast(object, runtime.run(["/usr/bin/nc", "-G", "2", "-w", "2", "localhost", str(port)], input=b"\x00\x00\x00\x08\x04\xd2\x16\x2f", capture_output=True, timeout=PROBE_TIMEOUT_SECONDS).stdout)
    except (OSError, subprocess.TimeoutExpired):
        return True
    return isinstance(reply, bytes) and reply[:1] in (b"N", b"S", b"E")


def unrelated_listener(runtime: AdapterRuntime, formula: str | None, clusters: dict[Path, int], previous: bool, pg_isready: str | None) -> bool:
    """A program that is no PostgreSQL holds the port of a Mac that has none."""
    if formula or clusters or previous or read_choice(runtime.name) or other_makers_server(runtime):
        return False
    return not _speaks_postgres(runtime, 5432, pg_isready)


def free_port(runtime: AdapterRuntime) -> int | None:
    """The first port from 5433 on which nothing listens."""
    for port in range(5433, 5533):
        probe = run_public(runtime, ["/usr/bin/nc", "-z", "-G", "2", "localhost", str(port)])
        if probe is not None and probe.returncode == 1:
            return port
    return None


def vector_formulas(runtime: AdapterRuntime, brew: str) -> tuple[str, ...] | None:
    """The usable formulas Homebrew's pgvector is built for, newest first; ``None`` when unread."""
    info = run_public(runtime, [brew, "deps", "--include-build", "pgvector"], env=homebrew_guard_environment())
    if info is None or info.returncode != 0:
        return None
    majors = {int(match.group(1)) for line in info.stdout.splitlines() if (match := re.fullmatch(r"postgresql@(\d+)", line.strip()))}
    usable = sorted((major for major in majors if major >= SUPPORTED_POSTGRES_MAJOR), reverse=True)
    return tuple(f"postgresql@{major}" for major in usable) or None


def unused_formula(eligible: Sequence[str], installed: Sequence[str]) -> str | None:
    """The newest eligible formula this Mac does not have yet."""
    return next((formula for formula in eligible if formula not in installed), None)


def formula_major(formula: str) -> int:
    suffix = formula.partition("@")[2]
    return int(suffix) if suffix.isdecimal() else SUPPORTED_POSTGRES_MAJOR


def second_record(name: str) -> dict[str, str | int] | None:
    """The record of a server setup installed on its own port."""
    choice = read_choice(name)
    return choice if choice and choice["kind"] == "second" else None


def record_decides(runtime: AdapterRuntime, installed: list[str], clusters: dict[Path, int]) -> tuple[list[str], dict[Path, int]]:
    """With such a record no other server or data folder of this Mac is looked at."""
    record = second_record(runtime.name)
    if record is None:
        return installed, clusters
    formula = str(record["formula"])
    return [name for name in installed if name == formula], {folder: major for folder, major in clusters.items() if folder.name == formula}


def fresh_formula(runtime: AdapterRuntime, brew: str, installed: list[str]) -> tuple[str | None, str | None]:
    eligible = vector_formulas(runtime, brew)
    formula = unused_formula(eligible, installed) if eligible else None
    return (formula, None) if formula else (None, VECTOR_LIST_UNREAD)


def beside_unrelated_listener(runtime: AdapterRuntime, brew: str | None, installed: list[str]) -> PostgresObservation:
    """No server to choose: the fresh install goes to the next free port."""
    port = free_port(runtime)
    if not brew or port is None:
        return PostgresObservation(bool(brew), brew, False, False, None, False, None, True)
    formula, repair = fresh_formula(runtime, brew, installed)
    return PostgresObservation(True, brew, False, False, None, False, None, False, formula or f"postgresql@{SUPPORTED_POSTGRES_MAJOR}", None, repair, port)
