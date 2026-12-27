"""The calls ``solet abandon`` makes to launchd, PostgreSQL, Keychain and files.

Everything outside the Manager's own state goes through one :class:`AbandonHost`, which a test replaces.  A reading that
cannot be taken raises :class:`Unreadable`: "nothing there" is an answer, "no answer" is not.  PostgreSQL is only read.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import plistlib
import pwd
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from .colour_census import ProcessTableReader, read_colour_census
from .errors import StateConflictError
from .existing_install_adapters import run_ps
from .keychain_metadata_probe import delete_keychain_item, keychain_dates, read_keychain_metadata
from .launch_topology import PLIST_PARSE_ERRORS
from .models import JsonValue
from .postgres_tools import ToolHost, client_env, find_serving_psql

__all__ = [
    "AbandonHost",
    "Job",
    "Unreadable",
    "file_identity",
    "keychain_item",
    "loaded_job",
    "plist_points_into",
    "postgres_presence",
    "real_host",
    "running_reason",
]

_TIMEOUT_SECONDS = 30
_LAUNCHCTL_NOT_FOUND = frozenset({3, 113})
_KEYCHAIN_NOT_FOUND = 44
#: ``solet-bridge health``: 0 answered, 2 could not reach a bridge, 12 the bridge (or a router with no solet) errored.
_HEALTH_ANSWERED = 0
_HEALTH_SILENT = frozenset({2, 12})
_POSTGRES_HOST = "localhost"
_POSTGRES_PORT = "5432"


class Unreadable(StateConflictError):  # noqa: N818 - it names the answer, not the failure
    """A reading that gave no usable answer."""


@dataclass(frozen=True, slots=True)
class Job:
    """One launchd label as launchd reports it now."""

    loaded: bool
    pid: int | None = None
    definition: str = ""


def _run(argv: tuple[str, ...], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - closed vectors built from a validated solet name
        argv, capture_output=True, check=False, text=True, timeout=_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, env=env
    )


def _launchctl(arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    return _run(("/bin/launchctl", *arguments))


def _health(target: Path, name: str) -> subprocess.CompletedProcess[str] | None:
    """The solet's own health question, or ``None`` when that program was never made."""
    program = target / ".venv" / "bin" / "solet-bridge"
    if not program.exists():
        return None
    env = {key: value for key, value in os.environ.items() if key in {"HOME", "PATH", "LANG", "TMPDIR", "USER"}}
    return _run((str(program), "health"), {**env, "SOLET_NAME": name})


def _query(argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    return _run(argv, client_env())


@dataclass(frozen=True, slots=True)
class AbandonHost:
    """Injectable host seams; production uses the real vectors."""

    home: Path = field(default_factory=Path.home)
    uid: int = field(default_factory=os.getuid)
    launchctl: Callable[[tuple[str, ...]], subprocess.CompletedProcess[str]] = _launchctl
    ps: ProcessTableReader = run_ps
    health: Callable[[Path, str], subprocess.CompletedProcess[str] | None] = _health
    #: ``None`` looks for the serving instance's tools through ``tools``; a test names the client instead.
    find_psql: Callable[[], str | None] | None = None
    tools: ToolHost = field(default_factory=ToolHost)
    psql: Callable[[tuple[str, ...]], subprocess.CompletedProcess[str]] = _query
    read_keychain: Callable[[str, str], subprocess.CompletedProcess[str]] = read_keychain_metadata
    delete_keychain: Callable[[str, str], subprocess.CompletedProcess[str]] = delete_keychain_item
    sleep: Callable[[float], None] = time.sleep


def real_host() -> AbandonHost:
    return AbandonHost()


def loaded_job(host: AbandonHost, label: str) -> Job:
    try:
        completed = host.launchctl(("print", f"gui/{host.uid}/{label}"))
    except (OSError, subprocess.SubprocessError) as exc:
        raise _unreadable_launchd(host, label, str(exc)) from exc
    if completed.returncode in _LAUNCHCTL_NOT_FOUND:
        return Job(False)
    if completed.returncode != 0:
        raise _unreadable_launchd(host, label, f"exit {completed.returncode}")
    lines = [line.strip() for line in completed.stdout.splitlines()]
    definition = "\n".join(line for line in lines if line.startswith(("path = ", "program = ", "/")))
    return Job(True, _printed_pid(host, label, lines), definition)


def _printed_pid(host: AbandonHost, label: str, lines: list[str]) -> int | None:
    text = next((line.removeprefix("pid = ") for line in lines if line.startswith("pid = ")), None)
    if text is None:
        return None
    if not text.isdigit():
        raise _unreadable_launchd(host, label, "unusable process number")
    return int(text)


def _unreadable_launchd(host: AbandonHost, label: str, why: str) -> Unreadable:
    return Unreadable(f"launchd could not be read for {label}: {why}", repair=f"Look with `launchctl print gui/{host.uid}/{label}`, then run the same command again.")


def running_reason(host: AbandonHost, name: str, target: Path) -> tuple[str, str] | None:
    """``(message, repair)`` when the solet runs, ``None`` when nothing runs; raises :class:`Unreadable` otherwise.

    A router that runs alone is not a running solet.
    """
    label = f"local.solet.{name}"
    job = loaded_job(host, label)
    pids = _solet_processes(host, target)
    answers = _health_answers(host, name, target)
    if job.pid is None and not pids and not answers:
        return None
    commands: list[str] = []
    if job.pid is not None or (answers and not pids):
        commands.append(f"launchctl bootout gui/{host.uid}/{label}")
    commands.extend(f"kill {pid}" for pid in pids if pid != job.pid)
    message = f"the solet {name!r} is running; nothing was changed"
    stop = " and ".join(f"`{command}`" for command in commands)
    return message, f"Stop it with {stop}, then run `solet abandon {name}` again."


def _solet_processes(host: AbandonHost, target: Path) -> tuple[int, ...]:
    found: set[int] = set()
    for folder in {target, target.resolve(strict=False)}:
        pids = read_colour_census(host.ps, folder)
        if pids is None:
            raise Unreadable("the process table could not be read", repair="Look with `ps -axo pid=,lstart=,command=`, then run the same command again.")
        found.update(pids)
    return tuple(sorted(found))


def _health_answers(host: AbandonHost, name: str, target: Path) -> bool:
    repair = f"Look with `{target / '.venv' / 'bin' / 'solet-bridge'} health`, then run the same command again."
    try:
        completed = host.health(target, name)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unreadable(f"the health question of {name!r} got no answer: {exc}", repair=repair) from exc
    if completed is None or completed.returncode in _HEALTH_SILENT:
        return False
    if completed.returncode != _HEALTH_ANSWERED:
        raise Unreadable(f"the health question of {name!r} could not be read: exit {completed.returncode}", repair=repair)
    return True


def keychain_item(host: AbandonHost, service: str, account: str) -> dict[str, JsonValue] | None:
    """The item's dates without its secret; ``None`` when there is no such item."""
    repair = f"Look with `security find-generic-password -s {service} -a {account}`, then run the same command again."
    try:
        completed = host.read_keychain(service, account)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unreadable(f"the Keychain could not be read for {service}: {exc}", repair=repair) from exc
    if completed.returncode == _KEYCHAIN_NOT_FOUND:
        return None
    if completed.returncode != 0:
        raise Unreadable(f"the Keychain could not be read for {service}: exit {completed.returncode}", repair=repair)
    return cast(dict[str, JsonValue], keychain_dates(completed))


def _server_record(home: Path, name: str) -> tuple[Path, dict[str, object]] | None:
    """The manager is installed separately from the target bootstrap adapter."""
    record = home / ".ananta" / "runtime" / f"{name}.postgres_server.json"
    try:
        choice = json.loads(record.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise Unreadable(f"Cannot read {record}", repair=f"Repair {record} before abandoning {name}.") from exc
    if not isinstance(choice, dict) or choice.get("host") != "localhost" or choice.get("kind") not in ("existing", "second"):
        raise Unreadable(f"Invalid {record}", repair=f"Repair {record} before abandoning {name}.")
    port = choice.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise Unreadable(f"Invalid {record}", repair=f"Repair {record} before abandoning {name}.")
    return record, choice


def recorded_port(home: Path, name: str) -> str:
    """The port of the solet's server: the record's, or 5432 without a record."""
    found = _server_record(home, name)
    return str(found[1]["port"]) if found else _POSTGRES_PORT


def postgres_admin_env(home: Path, name: str) -> dict[str, str] | None:
    """The saved administrator login; a server setup installed itself has none."""
    found = _server_record(home, name)
    if found is None or found[1]["kind"] != "existing":
        return None
    record, choice = found
    login = choice.get("admin")
    if not isinstance(login, str) or not login:
        raise Unreadable(f"Invalid {record}", repair=f"Repair {record} before abandoning {name}.")
    return _keychain_env(name, login, str(choice["port"]))


def _serving_client(host: AbandonHost, port: str, env: dict[str, str] | None, admins: tuple[str, ...]) -> tuple[str | None, str]:
    """``(the client to use, "")``, or ``(None, why there is none)``."""
    if host.find_psql is not None:
        named = host.find_psql()
        return named, "" if named else "No PostgreSQL client tools were found."
    serving = find_serving_psql(_POSTGRES_HOST, port, env=env, users=admins, tools=host.tools)
    return (str(serving.client), "") if serving.client else (None, serving.detail)


def postgres_presence(host: AbandonHost, name: str) -> dict[str, JsonValue]:
    """Whether the role and database of ``name`` exist on the server the tools reach.  Read-only.

    ``role`` and ``database`` are ``None`` when that could not be read, with the ``reason`` where one is known.
    ``client`` is the ``psql`` that read them.
    """
    login, account = getpass.getuser(), pwd.getpwuid(os.geteuid()).pw_name
    query = f"SELECT (SELECT count(*) FROM pg_roles WHERE rolname='{name}'), (SELECT count(*) FROM pg_database WHERE datname='{name}')"
    facts: dict[str, JsonValue] = {"host": _POSTGRES_HOST, "port": _POSTGRES_PORT, "admin": login, "role": None, "database": None}
    try:
        port = recorded_port(host.home, name)
        facts["port"] = port
        env = postgres_admin_env(host.home, name)
    except Unreadable as exc:
        facts.update(admin="not known", reason=str(exc))
        return facts
    if env:
        login = env["PGUSER"]
        facts.update(admin=login, port=env["PGPORT"])
    port = str(facts["port"])
    admins = (login,) if env else tuple(dict.fromkeys((login, account, login.partition("@")[0], account.partition("@")[0])))
    psql, reason = _serving_client(host, port, env, admins)
    if psql is None:
        facts["reason"] = reason
        return facts
    facts["client"] = psql
    base = (psql, "-h", _POSTGRES_HOST, "-p", port, "-d", "postgres", "-w", "-tA")
    for admin in admins:
        try:
            argv = (*base, "-U", admin, "-c", query)
            completed = _run(argv, env) if env else host.psql(argv)
        except (OSError, subprocess.SubprocessError):
            continue
        counts = completed.stdout.strip().split("|")
        if completed.returncode == 0 and len(counts) == 2:
            return {**facts, "admin": admin, "role": counts[0] != "0", "database": counts[1] != "0"}
    facts["reason"] = "The server gave no answer to the question."
    return facts


def file_identity(path: Path) -> dict[str, JsonValue] | None:
    """Inode, type and content or link target of ``path``; ``None`` when nothing is there.

    The device number is left out: macOS renumbers it across a reboot, and an interrupted abandon must survive one.
    """
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    identity: dict[str, JsonValue] = {"inode": info.st_ino, "type": stat.S_IFMT(info.st_mode)}
    if stat.S_ISLNK(info.st_mode):
        identity["link"] = str(path.readlink())
    elif stat.S_ISREG(info.st_mode):
        identity["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return identity


def plist_points_into(path: Path, target: Path) -> bool:
    """Whether the start file is a real file whose program or folder lies in ``target``."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        value: object = plistlib.loads(path.read_bytes())
    except PLIST_PARSE_ERRORS:
        return False
    if not isinstance(value, dict):
        return False
    document = cast(dict[str, object], value)
    arguments = document.get("ProgramArguments")
    named = [*cast(list[object], arguments)] if isinstance(arguments, list) else []
    named.append(document.get("WorkingDirectory"))
    return any(isinstance(item, str) and Path(item).is_relative_to(target) for item in named)


def _keychain_env(name: str, login: str, port: str) -> dict[str, str]:
    result = _run(("/usr/bin/security", "find-generic-password", "-s", f"{name}.postgres_server_login", "-a", "password", "-w"))
    if result.returncode:
        raise Unreadable(f"Cannot read the PostgreSQL login for {name}", repair=f"Run setup again for {name}.")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    try:
        env["PGPASSWORD"] = base64.b64decode(result.stdout.strip(), validate=True).decode()
    except ValueError as exc:
        raise Unreadable(f"Invalid Keychain login for {name}", repair=f"Run setup again for {name}.") from exc
    env.update(PGUSER=login, PGHOST="localhost", PGPORT=port)
    return env
