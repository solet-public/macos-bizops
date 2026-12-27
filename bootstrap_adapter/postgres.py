"""Homebrew PostgreSQL probes, plans, and approved host actions."""

from __future__ import annotations

import getpass
import os
import pwd
import stat
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from .homebrew import CommandExecutionError, CommandOutcome
from .models import (
    INSTALL_TIMEOUT_SECONDS,
    SUPPORTED_POSTGRES_MAJOR,
    AdapterError,
    AdapterRuntime,
    PostgresObservation,
    PostgresTarget,
    RolePolicyObservation,
    require_setup_target,
)
from .postgres_choice import agent_text, no_vector_text, read_choice, recorded_port, too_old_text
from .postgres_choice import client_env as client_env
from .postgres_compatibility import (
    Query,
    app_version,
    client_binary,
    foreign_listener,
    formula_binaries,
    host_inventory,
    listener_directory,
    listener_tools,
    lost_data_repair,
    other_server_stopped,
    path_postgres_binaries,
    port_in_use_repair,
    postgres_major,
    refused_second,
    running_repair,
    setup_blocked,
    stopped_selection,
    version_repair,
)
from .postgres_compatibility import admin_connection_failed as admin_connection_failed
from .postgres_compatibility import independent as independent
from .postgres_compatibility import independent_vector as independent_vector
from .postgres_compatibility import installed_postgres_formula as installed_postgres_formula
from .postgres_compatibility import pgvector_package_available as pgvector_package_available
from .postgres_compatibility import postgres_evidence as postgres_evidence
from .postgres_compatibility import postgres_install_actions as postgres_install_actions
from .postgres_compatibility import role_policy_evidence as role_policy_evidence
from .postgres_compatibility import vector_root as vector_root
from .postgres_hba import active_hba_records as _active_hba_records
from .postgres_hba import effective_default_scram as _effective_default_scram
from .postgres_hba import inspect_pg_hba as _inspect_pg_hba
from .postgres_hba import safe_hba_content as _safe_hba_content
from .postgres_server_port import beside_unrelated_listener, formula_major, fresh_formula, second_record, unrelated_listener
from .protocol import planned_action, resolve_brew_executable, run_public

_ADMIN_ROLE = getpass.getuser()
#: Prints ``t`` where the role that connected is a superuser; ``-w`` never asks for a password.
ADMIN_PROBE_ARGUMENTS = ("-d", "postgres", "-w", "-tAc", "SELECT rolsuper FROM pg_roles WHERE rolname=current_user")
_COMMAND_OUTPUT_LIMIT = 16_384


def _bounded_output(stream: str | bytes | None) -> str:
    """Bounded text of one captured stream; a timed-out child may leave bytes or nothing."""

    if stream is None:
        return ""
    text = stream.decode(errors="replace") if isinstance(stream, bytes) else stream
    return text[:_COMMAND_OUTPUT_LIMIT]


_POSTGRES_READY_TIMEOUT_SECONDS = 10
_POSTGRES_READY_POLL_SECONDS = 0.1


def resolve_admin_role(login: str, connects: Callable[[str], bool]) -> str:
    """The cluster's superuser role: the login name first, then the account name ``initdb`` uses.

    A managed Mac can report ``name@domain`` as the login name while the role is the short name.
    Where only one name exists to try, nothing is probed. Where none connects, the login name is
    returned so that the failure names it.
    """

    account = pwd.getpwuid(os.geteuid()).pw_name
    candidates = tuple(dict.fromkeys((login, account, login.partition("@")[0], account.partition("@")[0])))
    if len(candidates) == 1:
        return login
    return next((role for role in candidates if connects(role)), login)


def profile_probe(runtime: AdapterRuntime, target: PostgresTarget, operation: str) -> bool:
    """Ask the configured server as the administrator. The login is looked up in its catalog."""
    client = client_binary(runtime)
    if not client:
        return False
    endpoint = ("-X", "-h", target.host, "-p", str(target.port))
    # The saved administrator login goes only to the server it was saved for.
    choice = read_choice(runtime.name)
    own = (target.host, target.port) == ("localhost", int(choice["port"]) if choice else 5432)
    admin = _admin_role(runtime, client, endpoint, saved=own)
    login = target.user.replace("'", "''")
    queries = {
        "postgres_binary_version_valid": "SELECT current_setting('server_version_num')::int >= 170000",
        "pgvector_ready": "SELECT EXISTS (SELECT FROM pg_extension WHERE extname='vector')",
        "pgvector_package_available": "SELECT EXISTS (SELECT FROM pg_available_extensions WHERE name='vector')",
    }
    statement = queries.get(operation, f"SELECT EXISTS (SELECT FROM pg_roles WHERE rolname='{login}')")
    command = [client, *endpoint, "-w", "-U", admin, "-d", target.database, "-tAc", statement]
    completed = run_public(runtime, command, env=client_env(runtime.name if own else None))
    return completed is not None and completed.returncode == 0 and completed.stdout.strip() == "t"


def _admin_role(runtime: AdapterRuntime, psql: str | None, endpoint: Sequence[str] = (), *, saved: bool = True) -> str:
    choice = read_choice(runtime.name) if saved else None
    if choice and choice["kind"] == "existing":
        return str(choice["admin"])

    def connects(role: str) -> bool:
        completed = run_public(runtime, [str(psql), *endpoint, "-U", role, *ADMIN_PROBE_ARGUMENTS], env=client_env(runtime.name if saved else None))
        return completed is not None and completed.returncode == 0 and completed.stdout.strip() == "t"

    return _ADMIN_ROLE if psql is None else resolve_admin_role(_ADMIN_ROLE, connects)


def scram_repair(runtime: AdapterRuntime, observed: PostgresObservation) -> str:
    """Use the same administrator and file as the configuration action."""
    admin = _admin_role(runtime, formula_binaries(runtime, observed.formula)["psql"])
    lines = "\n".join(scram_lines(admin))
    return f"Add these lines in {observed.hba_path or _resolve_pg_hba(runtime)} above the first all all trust line:\n{lines}\nThen run psql -d postgres -c 'SELECT pg_reload_conf();'"


def _default_scram_lines() -> tuple[str, ...]:
    return scram_lines(_ADMIN_ROLE)


def scram_lines(admin_role: str) -> tuple[str, ...]:
    return (
        f"local   all     {admin_role}                                 trust",
        f"host    all     {admin_role}         127.0.0.1/32            trust",
        f"host    all     {admin_role}         ::1/128                 trust",
        "local   all     all                                     scram-sha-256",
        "host    all     all             127.0.0.1/32            scram-sha-256",
        "host    all     all             ::1/128                 scram-sha-256",
    )


def _server_value(runtime: AdapterRuntime, binaries: dict[str, str | None], sql: str) -> str:
    """Read a single setting using the selected maintenance client.

    Failed queries return no evidence. Version selection and path
    selection each interpret that absence in their own context.
    """
    ok, value = psql_scalar(runtime, database="postgres", statement=sql, binaries=binaries)
    return value if ok else ""


def _serving_paths(runtime: AdapterRuntime, binaries: dict[str, str | None]) -> tuple[Path | None, Path | None]:
    """Resolve paths in the server's namespace.

    An administrator can place pg_hba.conf outside the data directory.
    Use the conventional location only when the server identifies its
    directory and supplies no absolute configuration path."""
    location = _server_value(runtime, binaries, "SHOW data_directory")
    config = _server_value(runtime, binaries, "SHOW hba_file")
    data = Path(location) if Path(location).is_absolute() else None
    hba = Path(config) if Path(config).is_absolute() else None
    if hba is None and data:
        hba = data / "pg_hba.conf"
    return data, hba


def _admin_query(runtime: AdapterRuntime, binaries: dict[str, str | None]) -> Query:
    return lambda statement: psql_scalar(runtime, database="postgres", statement=statement, binaries=binaries)


def _running_selection(
    runtime: AdapterRuntime,
    installed: list[str],
    formula: str,
    clusters: dict[Path, int],
    previous: bool,
) -> tuple[str, int | None, Path | None, str | None]:
    """Use the server to identify the major and the active access file.

    A client can query a different major over the PostgreSQL protocol.
    Switch to the matching keg for subsequent work, including pg_config.
    When login fails, the service version still identifies its package
    while the administrative probe supplies the connection repair."""
    binaries = formula_binaries(runtime, formula)
    version = _server_value(runtime, binaries, "SHOW server_version_num")
    major = int(version) // 10000 if version.isdecimal() else postgres_major(runtime, binaries["psql"])
    if f"postgresql@{major}" in installed:
        formula = f"postgresql@{major}"
        binaries = formula_binaries(runtime, formula)
    data, hba = _serving_paths(runtime, binaries)
    repair = running_repair(_admin_query(runtime, binaries), runtime.name, formula, major, data, clusters, previous, installed, recorded_port(runtime.name))
    return formula, major, hba, repair or _outdated_server(runtime, major, previous)


def _managed_ready(runtime: AdapterRuntime, formula: str | None, foreign: bool, client: str | None) -> bool:
    """Restrict launchd selection to the job that owns the port.

    A stopped formula can coexist with a ready application server.
    A successful probe in that situation belongs to the application
    and cannot justify a Homebrew service action.
    """
    return bool(formula and not foreign and _postgres_ready(runtime, client))


def _listener_version(runtime: AdapterRuntime, binaries: dict[str, str | None], directory: Path | None) -> tuple[int | None, str | None]:
    client = binaries["psql"]
    unconfirmed = False
    if client and directory and "Postgres.app" in directory.parts:
        version, unconfirmed = app_version(runtime, client, client_env(runtime.name))
    else:
        version = _server_value(runtime, binaries, "SHOW server_version_num")
    major = int(version) // 10000 if version.isdecimal() else None
    if major is None:
        return None, version_repair(runtime, directory, unconfirmed)
    return major, None


def _vector_status(runtime: AdapterRuntime, binaries: dict[str, str | None], brew: str | None, major: int, available: bool | None, repair: str | None) -> tuple[bool | None, str | None]:
    if repair:
        return available, repair
    if major < 17:
        return available, too_old_text(runtime.target, runtime.name, major, refused_second(runtime))
    if available is not False:
        return available, None
    if major == 17:
        return False, _no_vector(runtime, major)
    if _pgvector_available(runtime, binaries["psql"], runtime.name):
        return True, None
    carried, why = independent_vector(runtime, binaries, brew, major)
    # An old pgvector of Homebrew's has its own repair; a major it is not built for has the second server.
    return carried, why if not why or "brew upgrade" in why else _no_vector(runtime, major)


def _no_vector(runtime: AdapterRuntime, major: int) -> str:
    directory = listener_directory(runtime)
    return no_vector_text(runtime.target, runtime.name, major, str(directory.parent) if directory else "", refused_second(runtime))


def _independent_server(
    runtime: AdapterRuntime,
    binaries: dict[str, str | None],
    brew: str | None,
    previous: bool,
) -> PostgresObservation:
    """Describe a reachable listener without granting service ownership.

    The server version is numeric even when the distribution appends
    a build label to its human-readable version. The supported releases
    reserve four decimal places for the minor version.

    The formula field doubles as the display name. Keep the endpoint
    there and the owner flag false: the package planner uses the latter
    to distinguish a reusable service from a keg it can manage.

    For an existing installation, require its own database here, so that
    setup never makes an empty one beside the data. A custom access file
    comes from the server.
    """
    # Readiness alone does not establish login. Keep the port occupied if
    # the version query fails so setup cannot start another service there.
    major, repair = _listener_version(runtime, binaries, listener_directory(runtime))
    if major is None:
        return PostgresObservation(bool(brew), brew, bool(binaries["psql"]), False, None, False, None, True, repair=repair)
    _, hba = _serving_paths(runtime, binaries)
    repair = lost_data_repair(_admin_query(runtime, binaries), runtime.name, previous, recorded_port(runtime.name))
    available = _pgvector_available(runtime, binaries["psql"])
    available, repair = _vector_status(runtime, binaries, brew, major, available, repair)
    return PostgresObservation(
        bool(brew),
        brew,
        bool(binaries["psql"]),
        False,
        major,
        True,
        available,
        False,
        f"PostgreSQL on localhost:{recorded_port(runtime.name)}",
        hba,
        repair,
        recorded_port(runtime.name),
    )


def _foreign_observation(runtime: AdapterRuntime, brew: str | None, installed: list[str], formula: str | None, clusters: dict[Path, int], previous: bool) -> PostgresObservation:
    binaries = formula_binaries(runtime, formula)
    if unrelated_listener(runtime, formula, clusters, previous, listener_tools(runtime, binaries)["pg_isready"]):
        return beside_unrelated_listener(runtime, brew, installed)
    return _external_observation(runtime, binaries, brew, previous)


def _named_formula(runtime: AdapterRuntime, brew: str | None, installed: list[str], formula: str | None, second: dict[str, str | int] | None, previous: bool, repair: str | None) -> tuple[str, str | None]:
    """The formula a plan names: the serving one, the recorded one, or the newest for a fresh Mac."""
    named = formula or (str(second["formula"]) if second else None)
    if not named and not repair and brew and not previous:
        named, repair = fresh_formula(runtime, brew, installed)
    # A solet set up before whose server is gone stays on the lowest major that works.
    return named or f"postgresql@{SUPPORTED_POSTGRES_MAJOR}", repair


def _chosen(second: dict[str, str | int] | None) -> bool:
    return bool(second and second.get("chosen"))


def _outdated_server(runtime: AdapterRuntime, major: int | None, previous: bool) -> str | None:
    """An old server of a fresh solet has the second one as its way on; without that way the old stop stands."""
    if previous or not major or major >= SUPPORTED_POSTGRES_MAJOR or refused_second(runtime) is not None:
        return None
    return too_old_text(runtime.target, runtime.name, major, None)


def postgres_observation(runtime: AdapterRuntime) -> PostgresObservation:
    """Select the launchd owner and reconcile its catalog with local data.

    The observation describes both the intended target and the authority
    for acting on it. A repair describes unresolved data ownership. Callers
    can display the evidence but cannot derive an install or role change
    from that observation. A missing extension and an inaccessible catalog
    have different outcomes, so retain the three states of the vector probe.
    """
    brew, installed, formula, foreign, clusters, previous = host_inventory(runtime)
    binaries = formula_binaries(runtime, formula)
    if foreign:
        return _foreign_observation(runtime, brew, installed, formula, clusters, previous)
    ready = _managed_ready(runtime, formula, foreign, binaries["pg_isready"])
    second = second_record(runtime.name)
    if not ready and not second and other_server_stopped(runtime, foreign, clusters, previous, formula):
        repair = "Start the existing PostgreSQL server for this solet and run setup again." if previous else agent_text(runtime.target, runtime.name, running=False, refusal=refused_second(runtime))
        return PostgresObservation(bool(brew), brew, bool(binaries["psql"]), False, None, False, None, False, repair=repair)
    if formula and ready:
        formula, major, hba, repair = _running_selection(runtime, installed, formula, clusters, previous)
    else:
        formula, major, hba, repair = stopped_selection(lambda keg: postgres_major(runtime, formula_binaries(runtime, keg)["psql"]), installed, formula, clusters, previous)
    binaries = formula_binaries(runtime, formula)
    available = _pgvector_available(runtime, binaries["psql"]) if ready and not repair else None
    named, repair = _named_formula(runtime, brew, installed, formula, second, previous, repair)
    return PostgresObservation(
        brew is not None,
        brew,
        binaries["psql"] is not None,
        bool(formula),
        major,
        ready,
        available,
        foreign,
        # A solet set up before whose server is gone stays on the lowest major that works.
        named,
        hba,
        repair,
        recorded_port(runtime.name),
        _chosen(second),
    )


def postgres_binaries(
    runtime: AdapterRuntime,
    formulas: Sequence[str] | None = None,
    *,
    observed: PostgresObservation | None = None,
) -> dict[str, str | None]:
    """Resolve tools for an explicit inventory or the selected local service.

    Probes pass their own inventory to avoid re-entering discovery.
    Configuration callers need the result of the full ownership check."""
    if formulas is None:
        return selected_tools(runtime, observed or postgres_observation(runtime))
    return formula_binaries(runtime, installed_postgres_formula(formulas))


def selected_tools(runtime: AdapterRuntime, observed: PostgresObservation) -> dict[str, str | None]:
    if independent(observed):
        return listener_tools(runtime, path_postgres_binaries(runtime))
    return formula_binaries(runtime, observed.formula)


def _postgres_command(
    binaries: dict[str, str | None],
    binary: str,
    arguments: Sequence[str],
) -> list[str]:
    resolved = binaries[binary]
    if resolved is None:
        raise AdapterError(f"PostgreSQL binary {binary} is unavailable")
    return [resolved, *arguments]


def _postgres_ready(runtime: AdapterRuntime, pg_isready: str | None) -> bool:
    """Probe the setup endpoint without starting a service.

    pg_isready can report success even when the administrative role
    cannot authenticate. Callers that need catalog facts query them
    separately with the selected psql.
    """
    if pg_isready is None:
        return False
    completed = run_public(runtime, [pg_isready, "-h", "localhost", "-p", str(recorded_port(runtime.name))], env={**client_env(), "PGPORT": str(recorded_port(runtime.name))})
    return completed is not None and completed.returncode == 0


def wait_for_postgres_ready(runtime: AdapterRuntime, formula: str | None = None) -> bool:
    """Poll the existing readiness check for the bounded post-start window."""

    formula = formula or postgres_observation(runtime).formula
    pg_isready = formula_binaries(runtime, formula)["pg_isready"]
    deadline = time.monotonic() + _POSTGRES_READY_TIMEOUT_SECONDS
    while True:
        if foreign_listener(runtime, formula):
            return False
        if _postgres_ready(runtime, pg_isready):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POSTGRES_READY_POLL_SECONDS)


def _pgvector_available(runtime: AdapterRuntime, psql: str | None, database: str = "postgres") -> bool | None:
    """Look for the extension control file visible to the running server.

    The server can offer vector before the target database exists.
    Query the maintenance database so this check works before setup
    creates a database or runs CREATE EXTENSION. An unsuccessful
    query leaves availability unknown.
    """
    if psql is None:
        return None
    completed = run_public(
        runtime,
        [
            psql,
            "-U",
            _admin_role(runtime, psql),
            "-d",
            database,
            "-tAc",
            "SELECT 1 FROM pg_available_extensions WHERE name='vector'",
        ],
        env=client_env(runtime.name),
    )
    if completed is None or completed.returncode != 0:
        return None
    return completed.stdout.strip() == "1"


def psql_scalar(
    runtime: AdapterRuntime,
    *,
    database: str,
    statement: str,
    binaries: dict[str, str | None] | None = None,
) -> tuple[bool, str]:
    resolved_binaries = binaries if binaries is not None else postgres_binaries(runtime)
    psql = resolved_binaries["psql"]
    if psql is None:
        return False, ""
    completed = run_public(
        runtime,
        [psql, "-U", _admin_role(runtime, psql), "-d", database, "-tAc", statement],
        env=client_env(runtime.name),
    )
    if completed is None or completed.returncode != 0:
        return False, ""
    return True, completed.stdout.strip()


def _resolve_pg_hba(runtime: AdapterRuntime) -> Path | None:
    brew = resolve_brew_executable(runtime)
    if brew is None:
        return None
    completed = run_public(runtime, [brew, "--prefix"])
    if completed is None or completed.returncode != 0:
        return None
    prefix = completed.stdout.strip()
    if not prefix or not Path(prefix).is_absolute():
        return None
    selected = postgres_observation(runtime)
    if selected.hba_path or selected.repair:
        return selected.hba_path
    path = Path(prefix) / "var" / selected.formula / "pg_hba.conf"
    return path if path.exists() or path.is_symlink() else None


def _base_policy(
    runtime: AdapterRuntime,
    *,
    role_exists: bool,
    database_exists: bool,
    hba_path: Path | None,
    hba_facts: tuple[bool, bool, bool],
    error_kind: str | None = None,
) -> RolePolicyObservation:
    hba_safe, hba_recognized, scram_present = hba_facts
    return RolePolicyObservation(
        role_exists,
        database_exists,
        None,
        None,
        False if not role_exists else None,
        None,
        None,
        None,
        hba_path,
        hba_safe,
        hba_recognized,
        scram_present,
        error_kind,
    )


def role_lines(name: str) -> tuple[str, ...]:
    return (
        f"local all {name} scram-sha-256",
        f"host all {name} 127.0.0.1/32 scram-sha-256",
        f"host all {name} ::1/128 scram-sha-256",
    )


def reusable(observed: PostgresObservation) -> bool:
    return independent(observed) and not observed.repair and (observed.major or 0) >= SUPPORTED_POSTGRES_MAJOR


def role_policy_observation(runtime: AdapterRuntime, observed: PostgresObservation | None = None) -> RolePolicyObservation:
    """Read the role and database before interpreting authentication.

    An independent installation may keep its access file under a separate
    operating-system account. In that case the administrator can still
    create the database. Omit the edit and check the live login after
    creation. An inaccessible file alone says nothing about authentication.

    For a writable file only the leading records establish precedence over
    existing trust entries. A matching line below a trust entry would
    leave the role accessible without a password."""
    observed = observed or postgres_observation(runtime)
    hba_path = observed.hba_path if independent(observed) else _resolve_pg_hba(runtime)
    hba_facts = _inspect_pg_hba(hba_path)
    if independent(observed):
        content = _safe_hba_content(hba_path)
        hba_facts = (True, True, content is None or content.startswith("\n".join(role_lines(runtime.name)) + "\n"))
    binaries = postgres_binaries(runtime, observed=observed)
    ok_role, role_raw = psql_scalar(
        runtime,
        database="postgres",
        statement=f"SELECT 1 FROM pg_roles WHERE rolname='{runtime.name}'",
        binaries=binaries,
    )
    ok_db, db_raw = psql_scalar(
        runtime,
        database="postgres",
        statement="SELECT 1 FROM pg_database WHERE datname='" + runtime.name.replace("'", "''") + "'",
        binaries=binaries,
    )
    if not ok_role or not ok_db:
        return _base_policy(
            runtime,
            role_exists=False,
            database_exists=False,
            hba_path=hba_path,
            hba_facts=hba_facts,
            error_kind="postgres_catalog_probe_failed",
        )
    role_exists = role_raw == "1"
    database_exists = db_raw == "1"
    if role_exists != database_exists:
        return _base_policy(
            runtime,
            role_exists=role_exists,
            database_exists=database_exists,
            hba_path=hba_path,
            hba_facts=hba_facts,
            error_kind="postgres_role_database_inconsistent",
        )
    if not role_exists:
        return _base_policy(
            runtime,
            role_exists=False,
            database_exists=False,
            hba_path=hba_path,
            hba_facts=hba_facts,
        )
    policy = _existing_role_policy(runtime, hba_path, hba_facts, binaries)
    return checked_password_policy(runtime, observed, policy, binaries)


def checked_password_policy(runtime: AdapterRuntime, observed: PostgresObservation, policy: RolePolicyObservation, binaries: dict[str, str | None]) -> RolePolicyObservation:
    """Check a previously configured role during readback.

    When setup creates the role it can exercise the login after applying
    the plan. An existing database can have an empty plan, so the probe
    itself supplies that evidence. Catalog conflicts take precedence over
    a login attempt against an unknown owner."""
    hba_path = policy.hba_path
    if independent(observed) and not unsafe_policy_error(policy) and policy.scram_present:
        try:
            verify_role_password(runtime, binaries, hba_path)
        except AdapterError:
            return replace(policy, error_kind="postgres_password_rejection_unverified")
    return policy


def _existing_role_policy(
    runtime: AdapterRuntime,
    hba_path: Path | None,
    hba_facts: tuple[bool, bool, bool],
    binaries: dict[str, str | None],
) -> RolePolicyObservation:
    name = runtime.name
    probes = (
        psql_scalar(
            runtime,
            database="postgres",
            statement=(f"SELECT rolsuper,rolcreaterole,rolcreatedb,rolreplication,rolbypassrls FROM pg_roles WHERE rolname='{name}'"),
            binaries=binaries,
        ),
        psql_scalar(
            runtime,
            database="postgres",
            statement=f"SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='{name}'",
            binaries=binaries,
        ),
        psql_scalar(
            runtime,
            database=name,
            statement=f"SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='{name}'",
            binaries=binaries,
        ),
        psql_scalar(
            runtime,
            database="postgres",
            statement=f"SELECT COALESCE(datacl::text, '') FROM pg_database WHERE datname='{name}'",
            binaries=binaries,
        ),
        psql_scalar(
            runtime,
            database=name,
            statement="SELECT 1 FROM pg_extension WHERE extname='vector'",
            binaries=binaries,
        ),
    )
    if not all(ok for ok, _value in probes):
        return _base_policy(
            runtime,
            role_exists=True,
            database_exists=True,
            hba_path=hba_path,
            hba_facts=hba_facts,
            error_kind="postgres_policy_probe_failed",
        )
    role_flags, database_owner, schema_owner, acl_text, vector_raw = (value for _ok, value in probes)
    acl_entries = acl_text.strip("{}").split(",") if acl_text else []
    public_revoked = bool(acl_text) and all(not entry.lstrip('"').startswith("=") for entry in acl_entries if entry)
    hba_safe, hba_recognized, scram_present = hba_facts
    return RolePolicyObservation(
        True,
        True,
        role_flags == "f|f|f|f|f",
        database_owner == name,
        bool(schema_owner),
        schema_owner == name if schema_owner else None,
        public_revoked,
        vector_raw == "1",
        hba_path,
        hba_safe,
        hba_recognized,
        scram_present,
    )


def postgres_configure_actions(
    observed: PostgresObservation,
    policy: RolePolicyObservation | None,
    name: str,
) -> list[dict[str, Any]]:
    if setup_blocked(observed):
        return []
    if not observed.ready or policy is None:
        major = observed.major or formula_major(observed.formula)
        return [
            planned_action(
                "postgres.start_homebrew_service",
                f"Start the PostgreSQL {major} Homebrew service",
                "service_start",
                f"homebrew:{observed.formula}",
                "postgres_service_not_running",
            ),
        ]
    actions: list[dict[str, Any]] = []
    if not policy.role_exists:
        actions.extend(
            (
                planned_action(
                    "postgres.create_role",
                    "Create the non-superuser per-solet PostgreSQL role",
                    "database_role_create",
                    f"postgres-role:{name}",
                    "postgres_role_absent",
                ),
                planned_action(
                    "postgres.create_database",
                    "Create the per-solet PostgreSQL database",
                    "database_create",
                    f"postgres-database:{name}",
                    "postgres_database_absent",
                ),
            ),
        )
    conditional = (
        (
            policy.schema_exists is not True,
            ("postgres.create_schema", "Create the per-solet owned PostgreSQL schema", "database_schema_create", f"postgres-schema:{name}", "postgres_schema_absent"),
        ),
        (
            policy.vector_installed is not True,
            ("postgres.activate_pgvector", "Activate pgvector in the per-solet database", "database_extension_create", f"postgres-database:{name}", "pgvector_not_active"),
        ),
        (
            policy.public_connect_revoked is not True,
            ("postgres.revoke_public_connect", "Revoke PUBLIC connect and temporary privileges", "database_acl_change", f"postgres-database:{name}", "postgres_public_connect_open"),
        ),
    )
    actions.extend(planned_action(*spec) for needed, spec in conditional if needed)
    if not policy.scram_present:
        actions.extend(
            (
                planned_action(
                    "postgres.edit_pg_hba_scram",
                    "Require SCRAM authentication in pg_hba.conf",
                    "file_edit",
                    "$POSTGRES_DATA/pg_hba.conf",
                    "postgres_hba_scram_invalid",
                ),
                planned_action(
                    "postgres.reload_configuration",
                    "Reload PostgreSQL authentication configuration",
                    "service_reload",
                    "postgresql:configuration",
                    "postgres_hba_changed",
                ),
            ),
        )
    if independent(observed):
        describe_server(actions, observed, name)
    return actions


def describe_server(actions: list[dict[str, Any]], observed: PostgresObservation, name: str) -> None:
    for action in actions:
        if action["id"] == "postgres.activate_pgvector" and observed.brew_path and (observed.major or 0) >= 18:
            action["title"] += f" (Homebrew pgvector uses extension_control_path and dynamic_library_path only on {name} when needed)"
        action["target"] = f"{observed.formula} {action['target']}"
        if action["id"] == "postgres.edit_pg_hba_scram":
            action["title"] = "Prepend " + ", ".join(role_lines(name)) + ". Put these lines above the other lines, then reload PostgreSQL. If postgres owns the file, use sudo to edit and reload it."


def unsafe_policy_error(policy: RolePolicyObservation) -> str | None:
    checks = (
        (policy.error_kind is not None, policy.error_kind),
        (not policy.hba_safe, "postgres_hba_unsafe_file"),
        (not policy.hba_layout_recognized, "postgres_hba_unrecognized_layout"),
        (policy.role_exists and policy.role_safe is not True, "postgres_role_privilege_mismatch"),
        (policy.database_exists and policy.database_owner_matches is not True, "postgres_database_owner_mismatch"),
        (policy.schema_exists and policy.schema_owner_matches is not True, "postgres_schema_owner_mismatch"),
    )
    return next((error for failed, error in checks if failed), None)


def run_required(
    runtime: AdapterRuntime,
    command: list[str],
    label: str,
) -> CommandOutcome:
    started = time.monotonic()
    try:
        completed = runtime.run(
            command,
            capture_output=True,
            text=True,
            timeout=INSTALL_TIMEOUT_SECONDS,
            env=client_env(runtime.name) if Path(command[0]).name in ("psql", "createdb", "createuser") else client_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandExecutionError(
            f"{label} timed out",
            outcome=CommandOutcome(
                None,
                True,
                max(0, int((time.monotonic() - started) * 1000)),
                _bounded_output(exc.stdout),
                _bounded_output(exc.stderr),
            ),
        ) from exc
    except OSError as exc:
        raise CommandExecutionError(
            f"{label} could not execute",
            outcome=CommandOutcome(
                None,
                False,
                max(0, int((time.monotonic() - started) * 1000)),
                "",
                "",
            ),
        ) from exc
    outcome = CommandOutcome(
        completed.returncode,
        False,
        max(0, int((time.monotonic() - started) * 1000)),
        completed.stdout[:_COMMAND_OUTPUT_LIMIT],
        completed.stderr[:_COMMAND_OUTPUT_LIMIT],
    )
    if completed.returncode != 0:
        diagnostics = completed.stderr.strip() or completed.stdout.strip()
        detail = f": {diagnostics}" if diagnostics else ""
        raise CommandExecutionError(f"{label} failed (exit {completed.returncode}){detail}", outcome=outcome)
    return outcome


def prepare_vector_paths(runtime: AdapterRuntime, binaries: dict[str, str | None], observed: PostgresObservation, admin: str) -> list[str]:
    if not observed.brew_path or not observed.major:
        raise AdapterError("Homebrew pgvector location is unknown.")
    root = vector_root(observed.brew_path)
    formula = f"postgresql@{observed.major}"
    library = str(root / "lib" / formula / "vector").replace("'", "''")
    advice = f"PostgreSQL {observed.major} cannot load pgvector. Install pgvector into it and run setup again, or leave it alone and install a second PostgreSQL: python3.13 -m bootstrap_adapter.postgres_choice {runtime.name} --second-server"
    run_required(runtime, _postgres_command(binaries, "psql", ["-U", admin, "-d", "postgres", "-c", f"LOAD '{library}'"]), advice)
    statements = []
    for setting, folder in (("extension_control_path", "share"), ("dynamic_library_path", "lib")):
        current = _server_value(runtime, binaries, f"SHOW {setting}")
        if not current:
            raise AdapterError(f"Could not read {setting}")
        value = (current + ":" + str(root / folder / formula)).replace("'", "''")
        statements.append(f"""ALTER DATABASE "{runtime.name}" SET {setting} = '{value}'""")
    return statements


def _vector_settings(runtime: AdapterRuntime, binaries: dict[str, str | None], observed: PostgresObservation, admin: str, action_ids: set[str]) -> list[str]:
    settings: list[str] = []
    if "postgres.activate_pgvector" in action_ids and independent(observed) and observed.brew_path and (observed.major or 0) >= 18:
        if _pgvector_available(runtime, binaries["psql"]) is False:
            settings = prepare_vector_paths(runtime, binaries, observed, admin)
    return settings


def apply_postgres_configuration(
    runtime: AdapterRuntime,
    policy: RolePolicyObservation,
    actions: Sequence[dict[str, Any]],
    observed: PostgresObservation | None = None,
) -> None:
    require_setup_target(runtime)
    observed = observed or postgres_observation(runtime)
    name = runtime.name
    action_ids = {str(item["id"]) for item in actions}
    binaries = postgres_binaries(runtime, observed=observed)
    admin = _admin_role(runtime, binaries["psql"])
    settings = _vector_settings(runtime, binaries, observed, admin, action_ids)
    if "postgres.create_role" in action_ids:
        run_required(
            runtime,
            _postgres_command(binaries, "createuser", ["-U", admin, name]),
            "PostgreSQL role creation",
        )
        run_required(
            runtime,
            _postgres_command(binaries, "createdb", ["-U", admin, "-O", name, name]),
            "PostgreSQL database creation",
        )
    if "postgres.create_schema" in action_ids:
        run_required(
            runtime,
            _postgres_command(binaries, "psql", ["-U", admin, "-d", name, "-v", "ON_ERROR_STOP=1", "-c", f'CREATE SCHEMA IF NOT EXISTS "{name}" AUTHORIZATION "{name}";']),
            "PostgreSQL schema creation",
        )
    for statement in settings:
        run_required(runtime, _postgres_command(binaries, "psql", ["-U", admin, "-d", "postgres", "-c", statement]), "Database pgvector path")
    if "postgres.activate_pgvector" in action_ids:
        run_required(
            runtime,
            _postgres_command(binaries, "psql", ["-U", admin, "-d", name, "-v", "ON_ERROR_STOP=1", "-c", "CREATE EXTENSION IF NOT EXISTS vector;"]),
            "pgvector activation",
        )
    if "postgres.revoke_public_connect" in action_ids:
        run_required(
            runtime,
            _postgres_command(binaries, "psql", ["-U", admin, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c", f'REVOKE CONNECT, TEMP ON DATABASE "{name}" FROM PUBLIC;']),
            "PostgreSQL PUBLIC privilege revoke",
        )
    apply_authentication(runtime, policy, observed, action_ids, binaries, admin)


def apply_authentication(
    runtime: AdapterRuntime,
    policy: RolePolicyObservation,
    observed: PostgresObservation,
    action_ids: set[str],
    binaries: dict[str, str | None],
    admin: str,
) -> None:
    """Apply the approved access change after the role and database exist.

    A service managed by setup has a known administrator exemption and
    default policy. On an independent service preserve the administrator's
    records byte for byte and put the solet's lines ahead of them. Reload
    only after the write succeeds. The subsequent connection tests what
    the daemon actually enforces, including when its file is inaccessible."""
    name = runtime.name
    if "postgres.edit_pg_hba_scram" in action_ids:
        if policy.hba_path is None:
            raise AdapterError("pg_hba.conf path disappeared before apply")
        if independent(observed):
            atomic_write_scram_hba(policy.hba_path, role=name)
        else:
            atomic_write_scram_hba(policy.hba_path, admin)
            if not _inspect_pg_hba(policy.hba_path)[2]:
                raise AdapterError("pg_hba.conf SCRAM policy verification failed after apply")
    if "postgres.reload_configuration" in action_ids:
        run_required(
            runtime,
            _postgres_command(binaries, "psql", ["-U", admin, "-d", "postgres", "-c", "SELECT pg_reload_conf();"]),
            "PostgreSQL configuration reload",
        )
    if independent(observed):
        verify_role_password(runtime, binaries, policy.hba_path)


def verify_role_password(runtime: AdapterRuntime, binaries: dict[str, str | None], path: Path | None) -> None:
    """Test the login through the same TCP endpoint the solet uses.

    A failed connection by itself is ambiguous. For example, the server
    can be restarting or the database can be absent. Only an explicit
    password rejection supplies the evidence needed here. Keep the probe
    independent of a saved password and suppress interactive prompting.
    The server can localize its diagnostics, so an unfamiliar response
    needs inspection before claiming the login was challenged."""
    args = ["-X", "-w", "-U", runtime.name, "-d", runtime.name, "-tAc", "SELECT 1"]
    result = run_public(runtime, _postgres_command(binaries, "psql", args), env={**client_env(runtime.name), "PGPASSWORD": "deliberately-invalid", "LC_ALL": "C"})
    if result is not None and result.returncode and "password authentication failed" in result.stderr:
        return
    raise AdapterError(password_repair(runtime.name, path))


def password_repair(name: str, path: Path | None) -> str:
    return f"Could not verify password rejection. Check {path or 'SHOW hba_file'} for " + ", ".join(role_lines(name)) + ". Put these lines above the other lines, then reload PostgreSQL. If postgres owns the file, use sudo to edit and reload it."


def _hba_with_default_scram(content: str, admin_role: str | None = None) -> str:
    lines_required = scram_lines(admin_role) if admin_role else _default_scram_lines()
    if _effective_default_scram(_active_hba_records(content)):
        return content
    block = "\n".join(lines_required) + "\n"
    lines = content.splitlines(keepends=True)
    for index, line in enumerate(lines):
        parts = line.split()
        if len(parts) >= 4 and parts[1:3] == ["all", "all"] and parts[-1] == "trust":
            lines.insert(index, block)
            return "".join(lines)
    return block + content


def atomic_write_scram_hba(path: Path, admin_role: str | None = None, *, role: str | None = None) -> None:
    content = _safe_hba_content(path)
    if content is None or (role is None and not _inspect_pg_hba(path)[1]):
        raise AdapterError("pg_hba.conf safety or layout changed before apply")
    if role is None:
        replacement = _hba_with_default_scram(content, admin_role)
    else:
        block = "\n".join(role_lines(role)) + "\n"
        replacement = content if content.startswith(block) else block + content
    if replacement == content:
        return
    temporary = path.with_name(f".{path.name}.solet-{os.getpid()}")
    if temporary.exists():
        raise AdapterError("pg_hba.conf atomic-write sibling already exists")
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        stat.S_IMODE(path.stat().st_mode),
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(replacement)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise


def _external_observation(runtime: AdapterRuntime, binaries: dict[str, str | None], brew: str | None, previous: bool) -> PostgresObservation:
    binaries = listener_tools(runtime, binaries)
    if binaries["psql"] and (not binaries["pg_isready"] or _postgres_ready(runtime, binaries["pg_isready"])):
        return _independent_server(runtime, binaries, brew, previous)
    port = recorded_port(runtime.name)
    repair = port_in_use_repair(port)
    directory = listener_directory(runtime)
    # Postgres.app can leave pg_isready unanswered while its window waits, so only a login tells.
    if binaries["psql"] and directory and "Postgres.app" in directory.parts:
        version, unconfirmed = app_version(runtime, binaries["psql"], client_env(runtime.name))
        if version:
            # A login that returns a version proves the server is ready, whatever pg_isready said.
            return _independent_server(runtime, binaries, brew, previous)
        if unconfirmed:
            repair = version_repair(runtime, directory, True)
    return PostgresObservation(bool(brew), brew, bool(binaries["psql"]), False, None, False, None, True, repair=repair, port=port)
