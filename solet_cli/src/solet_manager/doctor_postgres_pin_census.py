"""Report the serving PostgreSQL major, accepting every major from 17 onward.

The server version is a host fact. A missing client or failed connection leaves
the observation unknown and an older server needs a data migration.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from .abandon_host import Unreadable, postgres_admin_env, recorded_port
from .doctor_advisory_result import advisory_unknown, advisory_verified, advisory_warn
from .models import InstanceRecord, JsonValue
from .postgres_tools import ToolHost, client_env, find_serving_psql

# ``bootstrap._SUPPORTED_POSTGRES_MAJOR`` is the source of truth.  It is spelled
# here rather than imported because ``bootstrap.py`` is a root-level installer
# script, not a package the manager depends on; the smoke pins the value so a
# drift between the two is a red rather than a silent disagreement.
_REQUIRED_POSTGRES_MAJOR = 17

_PIN_CHECK_ID = "doctor::postgres_major_pin_v1"

_PROBE_TIMEOUT_S = 10
_TOOLS = ToolHost()
#: psql with no database connects to one named after the OS user, which a server need not have (iss_c04d8e99);
#: ``postgres`` is the administrative database the bootstrap adapter already probes.
_ADMIN_DATABASE = "postgres"

# Keep execution and advisory rendering tied to the same immutable argv.
_PSQL_SERVER_VERSION_ARGV = (
    "psql",
    "--no-psqlrc",
    "-h",
    "localhost",
    "-p",
    "5432",
    "--tuples-only",
    "--no-align",
    "--dbname",
    _ADMIN_DATABASE,
    "--command",
    "SHOW server_version_num",
)

ServerVersionReader = Callable[[], tuple[int, str, str]]


class PostgresTarget(NamedTuple):
    host: str
    port: int
    database: str
    user: str


def _own_target(name: str) -> PostgresTarget:
    """Where setup puts the solet `name`: its recorded server, or 5432."""
    try:
        port = int(recorded_port(Path.home(), name))
    except Unreadable as exc:
        raise ValueError(str(exc)) from exc
    return PostgresTarget("localhost", port, name, name)


def profile_target(root: Path, name: str) -> PostgresTarget:
    config = root / "profile/config/plugins/postgres_state_management_plugin.json"
    try:
        settings = json.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _own_target(name)
    if not isinstance(settings, dict):
        raise ValueError("Invalid PostgreSQL settings")
    return _validated_profile(settings, name)


def _validated_profile(settings: dict[str, object], name: str) -> PostgresTarget:
    host = settings.get("host", "localhost")
    port = settings.get("port", 5432)
    database = settings.get("database", name)
    user = settings.get("user", "ananta_user")
    if "=" in str(database) or "://" in str(database):
        raise ValueError("Invalid PostgreSQL database")
    if not all(isinstance(value, str) and value.strip() and "\x00" not in value for value in (host, database, user)):
        raise ValueError("Invalid PostgreSQL identity")
    return PostgresTarget(str(host), _profile_port(port), str(database), str(user))


def _profile_port(port: object) -> int:
    if isinstance(port, str) and port.isdecimal():
        port = int(port)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid PostgreSQL endpoint or database")
    return port


def collect_postgres_pin_advisories(
    record: InstanceRecord,
    *,
    version_reader: ServerVersionReader | None = None,
) -> list[JsonValue]:
    """Return the report-only check for the target's postgres major version."""

    reader = _run_psql_server_version if version_reader is None else version_reader
    return [_postgres_major_pin_advisory(record, reader)]


def _run_psql_server_version(command: list[str] | None = None, name: str = "", target: PostgresTarget | None = None) -> tuple[int, str, str]:
    """Return the connected server's ``server_version_num``, and put the serving instance's ``psql`` into ``command``."""

    argv: list[str] = list(_PSQL_SERVER_VERSION_ARGV) if command is None else command
    try:
        login = _saved_login(name, target) if target else None
    except Unreadable as exc:
        return 1, "", str(exc)
    if login:
        argv[argv.index("-p") + 1] = login["PGPORT"]
    env = login or client_env()
    host, port = argv[argv.index("-h") + 1], argv[argv.index("-p") + 1]
    serving = find_serving_psql(host, port, env=env, database=argv[argv.index("--dbname") + 1], tools=_TOOLS)
    if serving.client is None:
        return 1, "", serving.detail
    argv[0] = str(serving.client)
    try:
        completed = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=_PROBE_TIMEOUT_S, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    if not completed.returncode and completed.stdout.strip() != str(serving.version_num):
        return 1, "", f"The server at {host}:{port} changed while it was being looked at. Run the command again when it stays up."
    return completed.returncode, completed.stdout, completed.stderr


def _version_command(target: PostgresTarget, name: str) -> list[str]:
    argv: list[str] = list(_PSQL_SERVER_VERSION_ARGV)
    argv[3] = target.host
    argv[5] = str(target.port)
    if target != _own_target(name):
        argv[9] = target.database
    argv.append("-w")
    return argv


def _version_result(reader: ServerVersionReader, argv: list[str], name: str, target: PostgresTarget) -> tuple[int, str, str]:
    return _run_psql_server_version(argv, name, target) if reader is _run_psql_server_version else reader()


def _postgres_major_pin_advisory(record: InstanceRecord, reader: ServerVersionReader) -> dict[str, JsonValue]:
    expected: dict[str, JsonValue] = {
        "postgres_major": _REQUIRED_POSTGRES_MAJOR,
        "instance_name": record.name,
    }
    observed: dict[str, JsonValue] = {
        "postgres_major": None,
        "server_version_num": None,
    }
    try:
        target = profile_target(Path(record.target), record.name)
        argv = _version_command(target, record.name)
    except (OSError, ValueError) as exc:
        return advisory_unknown(
            _PIN_CHECK_ID,
            "Cannot read PostgreSQL configuration.",
            expected,
            observed,
            "postgres_state_management_plugin.json",
            "postgres_version_unreadable",
            f"Check the profile settings. {exc}",
        )
    code, stdout, stderr = _version_result(reader, argv, record.name, target)
    source = shlex.join(argv)
    if code != 0:
        return advisory_unknown(
            _PIN_CHECK_ID,
            "The running postgres server could not be queried, so its major version is unknown.",
            expected,
            observed,
            source,
            "postgres_version_unreadable",
            (stderr or stdout).strip() or f"postgres server version query exited {code}",
        )

    server_version_num = stdout.strip()
    if not server_version_num.isdecimal():
        return advisory_unknown(
            _PIN_CHECK_ID,
            "The running postgres server reported a version number this check cannot parse, so the major is unknown.",
            expected,
            observed,
            source,
            "postgres_version_unparseable",
            "An unparseable server version is not a passing version; the major could not be compared.",
        )

    version_num = int(server_version_num)
    major = version_num // 10_000
    observed["server_version_num"] = version_num
    observed["postgres_major"] = major
    if major < _REQUIRED_POSTGRES_MAJOR:
        return advisory_warn(
            _PIN_CHECK_ID,
            "The server is older than PostgreSQL 17.",
            expected,
            observed,
            source,
            "postgres_major_unpinned",
            "Carry the data to PostgreSQL 17 or newer. Installing a new major beside the old server starts empty.",
        )

    if major >= 18 and reader is _run_psql_server_version:
        repair = missing_vector_repair(record.name, Path(record.target))
        if repair:
            return advisory_warn(
                _PIN_CHECK_ID,
                repair,
                expected,
                observed,
                source,
                "pgvector_library_missing",
                repair,
            )
    return advisory_verified(
        _PIN_CHECK_ID,
        "The running server supports PostgreSQL 17 or newer features.",
        expected,
        observed,
        source,
    )


def missing_vector_repair(name: str, root: Path | None = None) -> str | None:
    """Inspect the database whose login receives the added search path."""
    try:
        target = profile_target(root, name) if root is not None else _own_target(name)
    except (OSError, ValueError):
        return "Cannot read PostgreSQL configuration. Check postgres_state_management_plugin.json."
    return _query_vector(name, target)


def _saved_login(name: str, target: PostgresTarget) -> dict[str, str] | None:
    """The saved administrator login, only for the server it was saved for."""
    if target.host != "localhost":
        return None
    login = postgres_admin_env(Path.home(), name)
    return login if login and login["PGPORT"] == str(target.port) else None


def _query_vector(name: str, target: PostgresTarget) -> str | None:
    try:
        env = _saved_login(name, target) or client_env()
        client = find_serving_psql(target.host, target.port, env=env, database=target.database, tools=_TOOLS).client
        if client is None:
            return None
        result = subprocess.run(
            [str(client), "-X", "-w", "-h", target.host, "-p", str(target.port), "-d", target.database, "-tAc", "SHOW dynamic_library_path"],
            env=env,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_S,
            check=False,
        )
        if result.returncode:
            return None
        for entry in result.stdout.strip().split(":"):
            folder = Path(entry)
            major = folder.name.removeprefix("postgresql@")
            if not all((folder.is_absolute(), folder.parent.name == "lib", folder.parent.parent.name == "pgvector", major.isdecimal())):
                continue
            if (folder / "vector.dylib").is_file():
                return None
            return _vector_hint(name, folder, major)
    except (OSError, subprocess.SubprocessError, Unreadable):
        return None
    return None


def _vector_hint(name: str, folder: Path, major: str) -> str:
    message = f"{name}'s database uses Homebrew's pgvector for PostgreSQL {major}, and it is not there any more. Nothing is lost. "
    brew = shutil.which("brew")
    if brew:
        deps = subprocess.run(
            [brew, "deps", "--include-build", "pgvector"],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_S,
            check=False,
        )
        if deps.returncode == 0 and folder.name not in deps.stdout.splitlines():
            return message + f"Homebrew's pgvector is no longer built for PostgreSQL {major}. Have an administrator install pgvector for PostgreSQL {major}."
    return message + f"Run: brew install pgvector, then start {name} again."
