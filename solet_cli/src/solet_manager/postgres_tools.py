"""Find the PostgreSQL client tools of the server that is really running.

Candidates, in order: the ``psql`` beside the listening server, the one on ``PATH``, Postgres.app's, EDB's, and both
Homebrew roots'.  Where a package sits is only a hint: a client is selected for a server on this Mac only after the
server gave its ``server_version_num`` and the client its own major, and the two agree.  Every probe is read-only and
asks for no password.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

__all__ = ["LOCAL_HOSTS", "Serving", "ToolHost", "client_env", "find_serving_psql"]

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_TIMEOUT_SECONDS = 10
#: libpq variables that move a connection away from the endpoint the caller named.  Credentials are left in place.
_ENDPOINT_OVERRIDES = frozenset({"PGHOST", "PGHOSTADDR", "PGPORT", "PGSERVICE", "PGSERVICEFILE", "PGDATABASE", "PGOPTIONS"})
_LOGIN_REFUSED = ("password authentication failed", "no password supplied", "authentication failed", "no pg_hba.conf entry", "pg_hba.conf rejects", "is not permitted to log in")
_NO_SUCH_ROLE = re.compile(r'role "[^"]*" does not exist')


def _run(argv: tuple[str, ...], env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - closed vectors; the program is a discovered PostgreSQL tool, lsof or ps
        argv, capture_output=True, check=False, text=True, timeout=_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, env=dict(env)
    )


def _which(name: str) -> str | None:
    return shutil.which(name)


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


@dataclass(frozen=True, slots=True)
class ToolHost:
    """Injectable filesystem and command lookups; the defaults are this Mac's."""

    which: Callable[[str], str | None] = _which
    executable: Callable[[Path], bool] = _executable
    run: Callable[[tuple[str, ...], Mapping[str, str]], subprocess.CompletedProcess[str]] = _run
    app_root: Path = Path("/Applications/Postgres.app/Contents/Versions")
    edb_root: Path = Path("/Library/PostgreSQL")
    brew_prefixes: tuple[Path, ...] = (Path("/opt/homebrew"), Path("/usr/local"))


@dataclass(frozen=True, slots=True)
class Serving:
    """What discovery established.  ``client`` is set only when the tools are the right ones to use."""

    client: Path | None = None
    #: The client that got the server's answer; it differs from ``client`` when its major did not match.
    reader: Path | None = None
    version_num: int | None = None
    #: ``tools_unavailable``, ``login_failed``, ``unreachable``, ``major_mismatch`` or ``identity_changed``.
    problem: str | None = None
    #: One sentence with the way out.  It holds no secret and nothing a server printed.
    detail: str = ""
    user: str | None = None

    @property
    def major(self) -> int | None:
        return None if self.version_num is None else self.version_num // 10_000


def client_env() -> dict[str, str]:
    """This process's environment without the variables that redirect a connection."""
    return {key: value for key, value in os.environ.items() if key not in _ENDPOINT_OVERRIDES}


def find_serving_psql(
    host: str,
    port: int | str,
    *,
    env: Mapping[str, str] | None = None,
    users: Sequence[str | None] = (None,),
    database: str = "postgres",
    tools: ToolHost | None = None,
    authenticate: bool = True,
) -> Serving:
    """The ``psql`` to use for the server at ``host``:``port``.

    ``users`` are tried in order; ``None`` leaves the choice to libpq.  Without ``authenticate`` the first client found
    is returned and nothing is run, which answers only whether this Mac has one.
    """
    tools = tools or ToolHost()
    environment = dict(client_env() if env is None else env)
    local = host in LOCAL_HOSTS
    candidates = _candidates(tools, _listener_client(tools, str(port)) if local and authenticate else None)
    where = f"{host}:{port}"
    if not candidates:
        return Serving(problem="tools_unavailable", detail=f"No PostgreSQL client tools were found for the server at {where}. Install them, or add the server's bin folder to PATH.")
    if not authenticate:
        return Serving(client=candidates[0])
    answer = _first_answer(tools, candidates, _Endpoint(host, str(port), database, environment), users)
    if answer.reader is None or answer.version_num is None or not local:
        return answer
    return _matching_client(tools, candidates, _Endpoint(host, str(port), database, environment), answer)


@dataclass(frozen=True, slots=True)
class _Endpoint:
    host: str
    port: str
    database: str
    env: Mapping[str, str]


def _candidates(tools: ToolHost, listener: Path | None) -> list[Path]:
    found: list[Path | None] = [listener]
    on_path = tools.which("psql")
    found.append(Path(on_path) if on_path else None)
    found.extend(_newest_first(tools.app_root.glob("*/bin/psql")))
    found.extend(_newest_first(tools.edb_root.glob("*/bin/psql")))
    for prefix in tools.brew_prefixes:
        found.extend(_newest_first((prefix / "opt").glob("postgresql*/bin/psql")))
    unique: dict[str, Path] = {}
    for path in found:
        if path is not None and tools.executable(path):
            unique.setdefault(os.path.realpath(path), path)
    return list(unique.values())


def _newest_first(paths: Iterable[Path]) -> list[Path]:
    """By the version a folder name shows (``18``, ``postgresql@17``); only the order of the probes depends on it."""

    def version(path: Path) -> int:
        digits = re.search(r"\d+", path.parents[1].name)
        return int(digits.group()) if digits else 0

    return sorted(paths, key=lambda path: (version(path), str(path)), reverse=True)


def _listener_client(tools: ToolHost, port: str) -> Path | None:
    """The ``psql`` beside the listening ``postgres``, when this login can see which program that is."""
    try:
        listeners = tools.run(("/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"), client_env())
        owners = {line[1:] for line in listeners.stdout.splitlines() if line.startswith("p") and line[1:].isdecimal()}
        if not owners:
            return _installer_client(tools)
        if len(owners) != 1:
            return None
        process = tools.run(("/bin/ps", "-p", owners.pop(), "-o", "comm="), client_env())
    except (OSError, subprocess.SubprocessError):
        return None
    program = Path(process.stdout.strip())
    return program.parent / "psql" if not process.returncode and program.is_absolute() and program.name == "postgres" else None


def _installer_client(tools: ToolHost) -> Path | None:
    """EDB's server runs as another user, whose sockets ``lsof`` does not show; one running version is a hint."""
    processes = tools.run(("/bin/ps", "-axo", "comm="), client_env())
    if processes.returncode:
        return None
    programs = (Path(line.strip()) for line in processes.stdout.splitlines())
    folders = {program.parent for program in programs if program.name == "postgres" and program.is_relative_to(tools.edb_root)}
    return folders.pop() / "psql" if len(folders) == 1 else None


def _server_version(tools: ToolHost, client: Path, at: _Endpoint, user: str | None) -> tuple[int | None, str]:
    """``(server_version_num, "")``, or ``(None, problem)``; ``problem`` is empty when this client itself failed."""
    argv = (str(client), "-X", "-w", "-At", "-h", at.host, "-p", at.port, "-d", at.database, *(("-U", user) if user else ()), "-c", "SHOW server_version_num")
    try:
        completed = tools.run(argv, at.env)
    except subprocess.TimeoutExpired:
        return None, "unreachable"
    except (OSError, subprocess.SubprocessError):
        return None, ""
    text = completed.stdout.strip()
    if completed.returncode == 0 and text.isdecimal():
        return int(text), ""
    refused = any(mark in completed.stderr for mark in _LOGIN_REFUSED) or _NO_SUCH_ROLE.search(completed.stderr)
    return None, "login_failed" if refused else ""


def _first_answer(tools: ToolHost, candidates: list[Path], at: _Endpoint, users: Sequence[str | None]) -> Serving:
    for client in candidates:
        problems: list[str] = []
        for user in users:
            version, problem = _server_version(tools, client, at, user)
            if version is not None:
                return Serving(client=client, reader=client, version_num=version, user=user)
            problems.append(problem)
        if "login_failed" in problems:
            return Serving(problem="login_failed", detail=f"The server at {at.host}:{at.port} refused the login without a password prompt. Check this login's PostgreSQL access, then run the command again.")
        if "unreachable" in problems:
            break
    return Serving(problem="unreachable", detail=f"No client got an answer from a PostgreSQL server at {at.host}:{at.port}. Check that the server is running and accepts connections there.")


def _client_major(tools: ToolHost, client: Path) -> int | None:
    try:
        completed = tools.run((str(client), "--version"), client_env())
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\b(\d+)(?:\.\d+)*", completed.stdout)
    return int(match.group(1)) if match and not completed.returncode else None


def _matching_client(tools: ToolHost, candidates: list[Path], at: _Endpoint, answer: Serving) -> Serving:
    """On this Mac the serving major has its own tools; switching to them asks the server once more who it is."""
    client = next((item for item in candidates if _client_major(tools, item) == answer.major), None)
    facts = (answer.reader, answer.version_num)
    if client is None:
        detail = f"The server at {at.host}:{at.port} is PostgreSQL {answer.major}, and no client tools of that major were found. Add that server's bin folder to PATH, or install them."
        return Serving(None, *facts, "major_mismatch", detail, answer.user)
    if client != answer.reader and _server_version(tools, client, at, answer.user)[0] != answer.version_num:
        detail = f"The server at {at.host}:{at.port} changed while it was being looked at. Run the command again when it stays up."
        return Serving(None, *facts, "identity_changed", detail, answer.user)
    return Serving(client, *facts, None, "", answer.user)
