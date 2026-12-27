"""Whether setup can use the PostgreSQL it finds, and the steps on when it cannot."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .models import SUPPORTED_POSTGRES_MAJOR, AdapterRuntime, PostgresObservation, RolePolicyObservation
from .postgres_choice import NO_SECOND, UNCONFIRMED_MARK, agent_text, app_agent_text, is_question, no_vector_text, recorded_port, too_old_text
from .postgres_server_port import VECTOR_LIST_UNREAD, formula_major, other_makers_server, record_decides, second_record, unused_formula, vector_formulas
from .protocol import evidence, planned_action, resolve_brew_executable, run_public

#: Runs one statement as the administrator: whether the server answered, and its value.
type Query = Callable[[str], tuple[bool, str]]

#: How long one Postgres.app login waits for the person to click OK in its window.
APP_LOGIN_WAIT_SECONDS = 65
_POSTGRES_BINARIES = ("psql", "pg_isready", "createuser", "createdb")
_OTHER_POSTGRES_REPAIR = "Setup could not verify PostgreSQL on port 5432. Check that PostgreSQL accepts connections on localhost:5432. If psql is missing, install the PostgreSQL client tools and add their bin folder to PATH. Run the same setup command again."


def port_in_use_repair(port: int) -> str | None:
    """Name the recorded port; on 5432 the standing sentence already does."""
    return None if port == 5432 else _OTHER_POSTGRES_REPAIR.replace("5432", str(port))


def incompatibility_repair(error_kind: str, otherwise: str, repair: str | None = None) -> str:
    if repair:
        return repair
    if error_kind == "postgres_wrong_major":
        return "Carry the data to PostgreSQL 17 or newer. Installing a second server alongside it starts empty."
    return _OTHER_POSTGRES_REPAIR if error_kind == "postgres_port_in_use" else otherwise


def foreign_listener(runtime: AdapterRuntime, formula: str | None) -> bool:
    """Match every listening process to the selected launchd job or its descendants."""

    probe = run_public(runtime, ["/usr/bin/nc", "-z", "-G", "2", "localhost", str(recorded_port(runtime.name))])
    if probe is not None and probe.returncode == 1:
        return False
    if formula is None:
        return True
    owners = _listener_pids(runtime)
    return not owners or not _service_owns_port(runtime, formula, owners)


def _listener_pids(runtime: AdapterRuntime) -> set[str]:
    listeners = run_public(runtime, ["/usr/sbin/lsof", "-nP", f"-iTCP:{recorded_port(runtime.name)}", "-sTCP:LISTEN", "-Fp"])
    if listeners is None or listeners.returncode or listeners.stderr.strip():
        return set()
    owners = {line[1:] for line in listeners.stdout.splitlines() if line.startswith("p")}
    if not owners or not all(pid.isdecimal() for pid in owners):
        return set()
    return owners


def _service_owns_port(runtime: AdapterRuntime, formula: str, owners: set[str]) -> bool:
    for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}", "system"):
        for label in ("sh.brew", "homebrew.mxcl"):
            job = run_public(runtime, ["/bin/launchctl", "print", f"{domain}/{label}.{formula}"])
            if job is None or job.returncode:
                continue
            matches = re.findall(r"^\s*pid = ([1-9]\d*)$", job.stdout, re.MULTILINE)
            if len(matches) == 1 and all(_belongs_to_job(runtime, pid, matches[0]) for pid in owners):
                return True
    return False


def _belongs_to_job(runtime: AdapterRuntime, pid: str, service: str) -> bool:
    seen: set[str] = set()
    while pid.isdecimal() and pid not in seen and pid not in {"0", "1"}:
        if pid == service:
            return True
        seen.add(pid)
        parent = run_public(runtime, ["/bin/ps", "-o", "ppid=", "-p", pid])
        if parent is None or parent.returncode:
            return False
        pid = parent.stdout.strip()
    return False


def admin_connection_failed(observed: PostgresObservation) -> bool:
    """A ready server that psql could not query says nothing about which extensions it has."""

    return observed.ready and observed.psql_present and observed.pgvector_available is None


def _stop_error(observed: PostgresObservation) -> str | None:
    """What the server itself stops on, whatever Homebrew holds."""
    if observed.repair == VECTOR_LIST_UNREAD:
        return "postgres_binary_unavailable"
    if observed.repair and is_question(observed.repair):
        return "postgres_choice_required"
    if observed.port_taken:
        return "postgres_port_in_use"
    return "postgres_data_conflict" if observed.repair else None


def postgres_incompatibility(observed: PostgresObservation) -> str | None:
    stop = _stop_error(observed)
    if stop:
        return stop
    if not observed.brew_present:
        return "homebrew_missing"
    if not observed.homebrew_managed:
        return None
    if observed.major is not None and observed.major < SUPPORTED_POSTGRES_MAJOR:
        return "postgres_wrong_major"
    if observed.major is None:
        return "postgres_binary_unavailable"
    if admin_connection_failed(observed):
        return "postgres_admin_connection_failed"
    return None


def holds_databases(folder: Path) -> bool:
    """Template databases have fixed low OIDs. Inaccessible data calls for inspection."""
    try:
        return any(entry.name.isdecimal() and int(entry.name) >= 16384 for entry in (folder / "base").iterdir())
    except OSError:
        return True


def data_clusters(prefix: Path) -> dict[Path, int]:
    """Keep old clusters for prior installations, even without an OID inventory."""
    var = prefix / "var"
    clusters: dict[Path, int] = {}
    for folder in [var / "postgres", *var.glob("postgresql@*")]:
        try:
            major = int((folder / "PG_VERSION").read_text().strip())
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            suffix = folder.name.partition("@")[2]
            major = int(suffix) if suffix.isdecimal() else 0
        else:
            if major >= SUPPORTED_POSTGRES_MAJOR and not holds_databases(folder):
                continue
        clusters[folder] = major
    return clusters


def previous_install(runtime: AdapterRuntime) -> bool:
    """Query Keychain attributes without asking security to return password bytes."""
    key = run_public(runtime, ["/usr/bin/security", "find-generic-password", "-s", f"{runtime.name}.postgres_state_management_plugin", "-a", "db_password"])
    return key is not None and key.returncode == 0


def _database_query(name: str) -> str:
    quoted = name.replace("'", "''")
    return f"SELECT 1 FROM pg_database WHERE datname='{quoted}'"


def lost_data_repair(query: Query, name: str, previous: bool, port: int = 5432) -> str | None:
    """The stop for a solet set up before whose database this server does not hold.

    A server that does not answer leaves that unknown, and the policy probe reports it."""
    if not previous:
        return None
    answered, value = query(_database_query(name))
    if not answered or value == "1":
        return None
    return f"PostgreSQL on localhost:{port} has no database {name}, but the Keychain shows {name} was set up before. Start the server holding {name}'s existing data and run setup again. A solet that was already set up needs only that server started. If that data is gone for good, run security delete-generic-password -s {name}.postgres_state_management_plugin -a db_password, then run setup again."


def listener_formula(runtime: AdapterRuntime, installed: list[str], preferred: str | None) -> tuple[str | None, bool]:
    """The listening job wins over a stopped sibling, including a previous major."""
    if not foreign_listener(runtime, preferred):
        return preferred, False
    for other in installed:
        if other != preferred and not foreign_listener(runtime, other):
            return other, False
    return preferred, True


def cluster_repair(clusters: dict[Path, int], major: int | None, data: Path | None, formula: str, name: str, installed: list[str]) -> str:
    """Guide the owner to the populated cluster without selecting an obsolete copy."""
    folders = ", ".join(map(str, clusters))
    if len(clusters) > 1:
        return f"PostgreSQL {major} at {data} lacks {name}. Inspect {folders}. Start the server used last after checking which folder holds the current data."
    folder, version = next(iter(clusters.items()))
    if version < SUPPORTED_POSTGRES_MAJOR:
        return f"Carry the data from {folder} to PostgreSQL 17 or newer. Installing another server beside it starts empty."
    if f"postgresql@{version}" not in installed:
        return f"Verify the data in {folder}. Run brew install postgresql@{version} before switching from {formula} to the server holding {name}."
    return f"PostgreSQL {major} at {data} lacks {name}. Verify the data in {folder}. After confirming the data location, run brew services stop {formula} and brew services start postgresql@{version} for {folder}, then run setup again."


def running_repair(
    query: Query,
    name: str,
    formula: str,
    major: int | None,
    data: Path | None,
    clusters: dict[Path, int],
    previous: bool,
    installed: list[str],
    port: int = 5432,
) -> str | None:
    """A second populated directory might be the only copy of this solet.

    The catalog entry distinguishes a completed move from an empty new
    installation. For a fresh solet, another user database also establishes
    that the serving cluster is in use. For an existing solet, ask for its
    own database before planning writes to that cluster, also where no
    second directory is known: another maker's server can hold the data."""
    others = {folder: version for folder, version in clusters.items() if folder != data} if data else {}
    if not others:
        return lost_data_repair(query, name, previous, port)
    answered, present = query(_database_query(name))
    if not answered:
        return "Cannot read the PostgreSQL database catalog. Check administrator access before setup."
    if present == "1":
        return None
    if not previous and query("SELECT 1 FROM pg_database WHERE oid >= 16384 LIMIT 1")[1] == "1":
        return None
    return cluster_repair(others, major, data, formula, name, installed)


def _stopped_formula(client_major: Callable[[str | None], int | None], installed: list[str], major: int) -> str:
    """Match an unversioned Homebrew keg by its client version.

    An unqualified formula can change major at upgrade time. Its name
    alone gives no evidence that it can open a stopped cluster."""
    versioned = f"postgresql@{major}"
    if versioned in installed or "postgresql" not in installed:
        return versioned
    return "postgresql" if client_major("postgresql") == major else versioned


def stopped_selection(
    client_major: Callable[[str | None], int | None],
    installed: list[str],
    formula: str | None,
    clusters: dict[Path, int],
    previous: bool,
) -> tuple[str | None, int | None, Path | None, str | None]:
    """Choose the service whose major can read the existing data.

    One populated directory identifies a target even when its keg is gone.
    With two copies, the newer directory may be a stale migration attempt.
    Let the operator start the current copy to resolve that ambiguity.
    With no relevant data, a fresh install can use the default keg."""
    current = {folder: version for folder, version in clusters.items() if version >= SUPPORTED_POSTGRES_MAJOR}
    if len(current) > 1:
        return formula, None, None, f"Multiple data folders: {', '.join(map(str, current))}. Start the server this solet used last (the newer one after a move), then retry."
    if current:
        data, major = next(iter(current.items()))
        choice = _stopped_formula(client_major, installed, major)
        repair = None if choice in installed else f"Data in {data} needs brew install {choice} before setup."
        return choice, major, data / "pg_hba.conf", repair
    if previous and clusters:
        return formula, None, None, f"Carry the data from {', '.join(map(str, clusters))} to PostgreSQL 17 or newer. A parallel installation starts empty."
    major = client_major(formula)
    if major is not None and major < SUPPORTED_POSTGRES_MAJOR:
        return None, None, None, None
    return formula, major, None, None


def listener_directory(runtime: AdapterRuntime) -> Path | None:
    """Find the directory of the running server, even when PATH names another major.

    A listener can exit between the two snapshots. Only absolute executable
    names identify a directory. The command field excludes server arguments
    and keeps spaces in paths such as Application Support.
    """
    owners = _listener_pids(runtime)
    if not owners:
        return _installer_directory(runtime)
    if len(owners) != 1:
        return None
    for pid in owners:
        process = run_public(runtime, ["/bin/ps", "-p", pid, "-o", "comm="])
        if process and not process.returncode:
            program = Path(process.stdout.strip())
            if program.is_absolute() and program.name == "postgres":
                return program.parent
    return None


def _installer_directory(runtime: AdapterRuntime) -> Path | None:
    """Only a single visible installer version gives an unambiguous hint."""
    processes = run_public(runtime, ["/bin/ps", "-axo", "comm="])
    if processes and processes.returncode == 0:
        directories = {Path(line.strip()).parent for line in processes.stdout.splitlines() if line.strip().startswith("/Library/PostgreSQL/") and line.strip().endswith("/bin/postgres")}
        if len(directories) == 1:
            return directories.pop()
    return None


def app_version(runtime: AdapterRuntime, client: str, env: dict[str, str]) -> tuple[str, bool]:
    """A Postgres.app's version, and whether its window is still waiting for OK."""
    result = run_public(runtime, [client, "-w", "-d", "postgres", "-tAc", "SHOW server_version_num"], timeout=APP_LOGIN_WAIT_SECONDS, env=env)
    if result is None:
        # No answer within the wait means the window is still open.
        return "", True
    return ("" if result.returncode else result.stdout.strip()), UNCONFIRMED_MARK in result.stderr


def version_repair(runtime: AdapterRuntime, directory: Path | None, unconfirmed: bool) -> str:
    """The next step for a server whose version no login could read."""
    if unconfirmed:
        return app_agent_text(runtime.target, runtime.name, second_server_choice(runtime)[1])
    return login_repair(runtime, directory)


def second_server_choice(runtime: AdapterRuntime, brew: str | None = None) -> tuple[str | None, str | None]:
    """The formula a second server would get, or why none is offered.

    ``(formula, None)`` offers it. ``(None, None)`` offers it too, with a list or a
    Homebrew that could not be read; choosing it then names the repair. A refusal
    of ``""`` is a solet that has its server, and nothing is said about a second."""
    if second_record(runtime.name) or previous_install(runtime):
        return None, ""
    brew = brew or resolve_brew_executable(runtime)
    eligible = vector_formulas(runtime, brew) if brew else None
    if not brew or not eligible:
        return None, None
    # A data folder with databases is as taken as an installed formula.
    taken = [*_homebrew_formulas(runtime, brew), *(folder.name for folder in _local_data(runtime, brew))]
    formula = unused_formula(eligible, taken)
    return formula, None if formula else NO_SECOND


def refused_second(runtime: AdapterRuntime) -> str | None:
    return second_server_choice(runtime)[1]


def login_repair(runtime: AdapterRuntime, directory: Path | None) -> str:
    if directory:
        major = postgres_major(runtime, str(directory / "postgres"))
        if major and major < 17:
            return too_old_text(runtime.target, runtime.name, major, refused_second(runtime))
        if major == 17:
            config = run_public(runtime, [str(directory / "pg_config"), "--sharedir"])
            shared = Path(config.stdout.strip()) if config and not config.returncode else directory.parent / "share/postgresql"
            if shared.is_absolute() and _missing_vector(shared):
                return no_vector_text(runtime.target, runtime.name, major, str(directory.parent), refused_second(runtime))
    return agent_text(runtime.target, runtime.name, refusal=refused_second(runtime))


def _missing_vector(shared: Path) -> bool:
    try:
        return "vector.control" not in {entry.name for entry in (shared / "extension").iterdir()}
    except OSError:
        return False


def postgres_major(runtime: AdapterRuntime, psql: str | None) -> int | None:
    if psql is None:
        return None
    completed = run_public(runtime, [psql, "--version"])
    if completed is None or completed.returncode != 0:
        return None
    match = re.search(r"(\d+)(?:\.\d+)*", completed.stdout)
    return int(match.group(1)) if match else None


def other_server_stopped(runtime: AdapterRuntime, foreign: bool, clusters: dict[Path, int], previous: bool, formula: str | None) -> bool:
    if foreign or clusters:
        return False
    if previous or formula:
        return previous
    return other_makers_server(runtime)


def _local_data(runtime: AdapterRuntime, brew: str | None) -> dict[Path, int]:
    """Inventory local Homebrew clusters independently of the active port.

    A prefix reported relative to the setup directory cannot identify
    the system data root. An empty inventory leaves the listener probe
    responsible for locating the active access file.
    """
    prefix = run_public(runtime, [brew, "--prefix"]) if brew else None
    if prefix is None or prefix.returncode:
        return {}
    root = Path(prefix.stdout.strip())
    return data_clusters(root) if root.is_absolute() else {}


def host_inventory(runtime: AdapterRuntime) -> tuple[str | None, list[str], str | None, bool, dict[Path, int], bool]:
    """Keep the evidence for a single selection together.

    A formula listing alone cannot distinguish a linked client from a service.
    Check ownership before selecting the tools used for the login probe.
    The data scan also covers kegs removed since the previous installation.
    An old data folder matters when the solet has already been provisioned.
    """
    brew = resolve_brew_executable(runtime)
    formulas = _homebrew_formulas(runtime, brew) if brew else []
    installed = [name for name in formulas if re.fullmatch(r"postgresql(?:@\d+)?", name)]
    clusters = _local_data(runtime, brew)
    installed, clusters = record_decides(runtime, installed, clusters)
    formula = installed_postgres_formula(installed)
    formula, foreign = listener_formula(runtime, installed, formula)
    previous = previous_install(runtime)
    if not previous:
        clusters = {folder: major for folder, major in clusters.items() if major >= SUPPORTED_POSTGRES_MAJOR}
    return brew, installed, formula, foreign, clusters, previous


def _homebrew_formulas(runtime: AdapterRuntime, brew: str) -> list[str]:
    """Read installed package names without invoking a package change.

    The inventory includes client packages as well as servers. Filtering
    belongs to host selection because an installed client alone carries
    no evidence of who owns the running service.
    """
    completed = run_public(runtime, [brew, "list", "--formula"])
    if completed is None or completed.returncode != 0:
        return []
    return completed.stdout.splitlines()


def installed_postgres_formula(formulas: Sequence[str]) -> str | None:
    """Pick a probe client before the owner of the port is known.

    Prefer the default when installed, then the newest supported keg.
    An older keg is still evidence for diagnosing an unsupported service.
    The listening job and populated folders take priority at selection."""
    supported = f"postgresql@{SUPPORTED_POSTGRES_MAJOR}"
    if supported in formulas:
        return supported
    versioned = [(int(match.group(1)), formula) for formula in formulas if (match := re.fullmatch(r"postgresql@(\d+)", formula)) is not None]
    if versioned and max(versioned)[0] >= SUPPORTED_POSTGRES_MAJOR:
        return max(versioned)[1]
    if "postgresql" in formulas:
        return "postgresql"
    if versioned:
        return max(versioned)[1]
    return None


def setup_blocked(observed: PostgresObservation) -> bool:
    return observed.port_taken or bool(observed.repair)


def _independent_package(observed: PostgresObservation) -> list[dict[str, Any]]:
    if observed.pgvector_available is False and observed.brew_path and (observed.major or 0) >= 18:
        return [
            planned_action(
                "postgres.install_pgvector_formula",
                f"Keep {observed.formula} as it is. Run brew install pgvector for PostgreSQL {observed.major} and configure only the solet database.",
                "package_install",
                "homebrew:pgvector",
                "pgvector_not_available",
            )
        ]
    return []


def install_where(observed: PostgresObservation) -> str:
    """What the approval says about the port of a new server."""
    if observed.beside:
        return f", on port {observed.port}, just for this solet. The PostgreSQL already on this Mac is left alone"
    return "" if observed.port == 5432 else f", on port {observed.port}, because another program uses 5432"


def postgres_install_actions(observed: PostgresObservation) -> list[dict[str, Any]]:
    """Describe the dependency changes before asking for approval.

    Use the selected formula in service and source-build targets so apply
    can check that the same service came up. Fresh installations use the
    default package. An installed later keg needs only the missing steps.
    A data conflict has no automatic package or service remedy.
    """
    actions: list[dict[str, Any]] = []
    if setup_blocked(observed):
        return []
    if independent(observed):
        return _independent_package(observed)
    major = observed.major if observed.homebrew_managed and observed.major else formula_major(observed.formula)
    if not observed.homebrew_managed:
        where = install_where(observed)
        actions.append(
            planned_action(
                "postgres.install_homebrew_formula",
                f"Install PostgreSQL {major} with Homebrew{where}",
                "package_install",
                f"homebrew:{observed.formula}",
                "postgres_binary_absent",
            ),
        )
    if not observed.ready:
        actions.append(
            planned_action(
                "postgres.start_homebrew_service",
                f"Start the PostgreSQL {major} Homebrew service",
                "service_start",
                f"homebrew:{observed.formula}",
                "postgres_service_not_running",
            ),
        )
    # A stopped service leaves package discovery unknown.  The planned service
    # start can make that absence observable mid-apply, so unknown must still
    # schedule the package action before approval rather than expanding it
    # after the service comes up.
    if observed.pgvector_available is not True and not admin_connection_failed(observed):
        actions.append(_vector_action(observed, major))
    return actions


def _vector_action(observed: PostgresObservation, major: int) -> dict[str, Any]:
    if observed.homebrew_managed or major == SUPPORTED_POSTGRES_MAJOR:
        title, target = f"Build pgvector from its pinned, checksummed source for PostgreSQL {major}", f"pgvector-source-build:{observed.formula}"
    else:
        # A fresh server is a major Homebrew's pgvector was read to be built for.
        title, target = f"Install pgvector with Homebrew for {observed.formula}", "homebrew:pgvector"
    return planned_action("postgres.install_pgvector_formula", title, "package_install", target, "pgvector_not_available")


def pgvector_package_available(observed: PostgresObservation) -> bool:
    """Return only a positive package discovery result as available.

    A stopped service leaves discovery unknown; it must never satisfy the
    install operation's postcondition merely because no absence was observed.
    """

    return observed.pgvector_available is True


def independent(observed: PostgresObservation) -> bool:
    return observed.ready and not observed.homebrew_managed


def formula_binaries(runtime: AdapterRuntime, formula: str | None) -> dict[str, str | None]:
    """Resolve a probe inventory before querying any catalog.

    A missing formula is common when the only installation is an app.
    In that case the shell can still supply a working client. For a
    versioned keg, resolve its prefix first to avoid mixing versions
    merely because another client is linked globally.
    """
    bin_directory = _installed_postgres_keg_bin(runtime, [formula] if formula else [])
    if bin_directory is None:
        return path_postgres_binaries(runtime)
    return keg_postgres_binaries(runtime, bin_directory)


def _installed_postgres_keg_bin(runtime: AdapterRuntime, formulas: Sequence[str]) -> Path | None:
    formula = installed_postgres_formula(formulas)
    if formula is None:
        return None
    brew = resolve_brew_executable(runtime)
    if brew is None:
        return None
    completed = run_public(runtime, [brew, "--prefix", formula])
    if completed is None or completed.returncode != 0:
        return None
    prefix = Path(completed.stdout.strip())
    if not prefix.is_absolute():
        return None
    return prefix / "bin"


def path_postgres_binaries(runtime: AdapterRuntime) -> dict[str, str | None]:
    return {name: runtime.which(name) for name in _POSTGRES_BINARIES}


def keg_postgres_binaries(
    runtime: AdapterRuntime,
    bin_directory: Path,
) -> dict[str, str | None]:
    """Resolve each program separately within a known bin directory.

    A server distribution may omit some utilities. Keep the exact path
    for each available sibling and consult PATH for the remaining names.
    The injected lookup also keeps the host simulation independent of
    applications installed on the machine running the test.
    """
    return {name: str(bin_directory / name) if runtime.which(str(bin_directory / name)) is not None else runtime.which(name) for name in _POSTGRES_BINARIES}


def listener_tools(runtime: AdapterRuntime, fallback: dict[str, str | None]) -> dict[str, str | None]:
    """Select a client without attributing its package to the server.

    A running app can publish its own tools without modifying the shell.
    When process inspection gives no directory, keep a complete client
    pair from the inventory. Postgres.app also publishes a stable link
    to its current tools under the application bundle.
    """
    directory = listener_directory(runtime)
    if directory:
        return keg_postgres_binaries(runtime, directory)
    if fallback["psql"] and fallback["pg_isready"]:
        return fallback
    # A different account's listener can be invisible to lsof. Process
    # paths identify usable clients only. The login query identifies the server.
    running = _process_tools(runtime)
    if running:
        return running
    return _installed_tools(runtime, fallback)


def _process_tools(runtime: AdapterRuntime) -> dict[str, str | None] | None:
    processes = run_public(runtime, ["/bin/ps", "-axo", "comm="])
    if processes and processes.returncode == 0:
        for line in processes.stdout.splitlines():
            program = Path(line.strip())
            if program.is_absolute() and program.name == "postgres":
                tools = keg_postgres_binaries(runtime, program.parent)
                if tools["psql"] and tools["pg_isready"]:
                    return tools

    return None


def _installed_tools(runtime: AdapterRuntime, fallback: dict[str, str | None]) -> dict[str, str | None]:
    for root in (
        Path("/Library/PostgreSQL"),
        Path("/Applications/Postgres.app/Contents/Versions"),
        Path("/opt/homebrew/opt"),
        Path("/usr/local/opt"),
    ):
        versions = ("latest", *map(str, range(18, 13, -1)))
        if root.name == "opt":
            versions = ("libpq", "postgresql", *(f"postgresql@{major}" for major in range(18, 13, -1)))
        for version in versions:
            tools = keg_postgres_binaries(runtime, root / version / "bin")
            if tools["psql"] and tools["pg_isready"]:
                return tools
    return fallback


def client_binary(runtime: AdapterRuntime) -> str | None:
    """A psql for a look at a configured server, also where PATH has none."""
    brew = resolve_brew_executable(runtime)
    formulas = _homebrew_formulas(runtime, brew) if brew else []
    return listener_tools(runtime, formula_binaries(runtime, installed_postgres_formula(formulas)))["psql"]


_ADMIN_CONNECTION_FAILED_SUMMARY = "The PostgreSQL connection as the admin role failed, so pgvector was not probed. Connect as the cluster's superuser and create a superuser role named like the login name."


def postgres_evidence(
    runtime: AdapterRuntime,
    observed: PostgresObservation,
) -> list[dict[str, Any]]:
    facts: tuple[tuple[str, bool | int | None, bool | int], ...] = (
        ("homebrew_present", observed.brew_present, True),
        ("homebrew_managed", observed.homebrew_managed, True),
        ("postgres_major", observed.major, max(observed.major or 0, SUPPORTED_POSTGRES_MAJOR)),
        ("postgres_ready", observed.ready, True),
        ("pgvector_available", observed.pgvector_available, True),
    )
    if observed.port != 5432:
        facts += (("port", observed.port, observed.port),)
    return [
        evidence(
            runtime,
            evidence_id=f"postgres.{name}",
            kind="postgres_probe",
            status="verified" if value == expected else "pending",
            summary=(_ADMIN_CONNECTION_FAILED_SUMMARY if name == "pgvector_available" and admin_connection_failed(observed) else f"PostgreSQL host fact {name} was probed without mutation."),
            observed=value,
            expected=expected,
            source="localhost-postgresql",
        )
        for name, value, expected in facts
    ] + [
        evidence(
            runtime,
            evidence_id="postgres.homebrew_executable",
            kind="executable_resolution",
            status="verified" if observed.brew_path is not None else "pending",
            summary="Homebrew was resolved before PostgreSQL actions were planned.",
            observed=observed.brew_path,
            expected="absolute executable path",
            source=observed.brew_path or "unresolved",
        )
    ]


def role_policy_evidence(
    runtime: AdapterRuntime,
    policy: RolePolicyObservation,
) -> list[dict[str, Any]]:
    facts = (
        ("role_exists", policy.role_exists),
        ("database_exists", policy.database_exists),
        ("role_safe", policy.role_safe),
        ("database_owner_matches", policy.database_owner_matches),
        ("schema_exists", policy.schema_exists),
        ("schema_owner_matches", policy.schema_owner_matches),
        ("public_connect_revoked", policy.public_connect_revoked),
        ("vector_installed", policy.vector_installed),
        ("hba_safe", policy.hba_safe),
        ("hba_layout_recognized", policy.hba_layout_recognized),
        ("scram_present", policy.scram_present),
    )
    return [
        evidence(
            runtime,
            evidence_id=f"postgres_policy.{name}",
            kind="postgres_policy",
            status="verified" if value is True else "pending",
            summary=f"Per-solet PostgreSQL policy fact {name} was checked.",
            observed=value,
            expected=True,
            source="localhost-postgresql",
        )
        for name, value in facts
    ]


def vector_root(brew: str) -> Path:
    return Path(brew).parent.parent / "opt" / "pgvector"


def independent_vector(runtime: AdapterRuntime, binaries: dict[str, str | None], brew: str | None, major: int) -> tuple[bool, str | None]:
    from .postgres_install import homebrew_carries_vector

    formula = f"postgresql@{major}"
    if brew:
        root = vector_root(brew)
        if root.is_dir():
            if (root / "lib" / formula / "vector.dylib").is_file() and (root / "share" / formula / "extension/vector.control").is_file():
                return True, None
            return False, f"Homebrew's pgvector is too old for PostgreSQL {major}. Run brew upgrade pgvector and retry. PostgreSQL 17 may lose pgvector."
        if homebrew_carries_vector(runtime, brew, formula):
            return False, None
    return False, f"PostgreSQL {major} has no pgvector, which {runtime.name} needs. Install pgvector into it and run setup again."
