"""Approved PostgreSQL install actions and fresh service-readiness confirmation."""

from __future__ import annotations

import hashlib
import os
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .homebrew import CommandExecutionError, CommandOutcome, run_homebrew_install_required
from .models import INSTALL_TIMEOUT_SECONDS, SUPPORTED_POSTGRES_MAJOR, AdapterRuntime, PostgresObservation
from .postgres import admin_connection_failed, postgres_observation, run_required, wait_for_postgres_ready
from .postgres_choice import read_choice, save_second
from .postgres_compatibility import holds_databases
from .protocol import run_public

# Homebrew's pgvector formula stopped building for PostgreSQL 17 on 2026-11-19, so the seed builds the pgvector it needs.
# This is the one place that names the release: a pgvector security fix is a change to this line, and the sha256 equals
# Homebrew's own pin for the same tag.
PGVECTOR_VERSION, PGVECTOR_SHA256 = "0.8.7", "cac0b10c360f05b2d521200105ba3697e773d4cd3731f5a915a7e37ebe0bea85"
PGVECTOR_URL = f"https://github.com/pgvector/pgvector/archive/refs/tags/v{PGVECTOR_VERSION}.tar.gz"

_POSTGRES_FORMULA = f"postgresql@{SUPPORTED_POSTGRES_MAJOR}"
_CURL = "/usr/bin/curl"
_XCRUN = "/usr/bin/xcrun"
_MAKE = "/usr/bin/make"
_STDERR_LIMIT = 16_384  # the setup envelope's stderr cap
_COMMAND_LINE_TOOLS_REPAIR = "Install the Xcode Command Line Tools with `xcode-select --install`, wait for the installer to finish, then resume setup."


@dataclass(frozen=True)
class PostgresServiceStart:
    """The command receipt and fresh state observed after a service start attempt."""

    outcome: CommandOutcome
    ready: bool
    observation: PostgresObservation


def _start_service(runtime: AdapterRuntime, brew: str, formula: str) -> PostgresServiceStart:
    """Start the service, then prove readiness with a fresh full observation."""

    try:
        outcome = run_required(runtime, [brew, "services", "start", formula], "PostgreSQL service start")
    except CommandExecutionError as exc:
        outcome = exc.outcome
    polled_ready = wait_for_postgres_ready(runtime) if formula == _POSTGRES_FORMULA else wait_for_postgres_ready(runtime, formula)
    observation = postgres_observation(runtime)
    return PostgresServiceStart(outcome, polled_ready and observation.ready, observation)


def _refusal(message: str, *, returncode: int | None = None) -> CommandExecutionError:
    """Refuse with a reason that reaches the adopter.

    The install route reports a CommandExecutionError's outcome and never the text of a bare AdapterError, which would
    arrive as the route's generic 'Inspect the Homebrew package state'. Layer 0 reports `str(error)`.
    """

    return CommandExecutionError(message, outcome=CommandOutcome(returncode, False, 0, "", message[:_STDERR_LIMIT]))


def _curl_command(output: str) -> list[str]:
    return [_CURL, "--fail", "--silent", "--show-error", "--location", "--proto", "=https", "--tlsv1.2", "--max-time", str(INSTALL_TIMEOUT_SECONDS), "--output", output, PGVECTOR_URL]


def _make_command(source: str, pg_config: str, sdk: str, *targets: str) -> list[str]:
    """OPTFLAGS= is the portable build; PG_SYSROOT replaces the SDK path baked into the Homebrew bottle's pg_config."""

    return [_MAKE, "-C", source, f"PG_CONFIG={pg_config}", "OPTFLAGS=", f"PG_SYSROOT={sdk}", *targets]


def pgvector_build_commands(formula: str = _POSTGRES_FORMULA) -> tuple[str, ...]:
    """The commands install_pgvector_from_source runs, with placeholders for what only the host knows, for a confirm message."""

    source = f"<temp dir>/source/pgvector-{PGVECTOR_VERSION}"
    commands = (
        _curl_command("<temp dir>/pgvector.tar.gz"),
        _make_command(source, f"<{formula} pg_config>", "<macOS SDK path>"),
        _make_command(source, f"<{formula} pg_config>", "<macOS SDK path>", "install"),
    )
    return tuple(f"$ {' '.join(command)}" for command in commands)


def _command_line_tools_sdk(runtime: AdapterRuntime) -> str:
    """Return the macOS SDK path, or refuse naming the repair before anything is downloaded."""

    sdk = ""
    for command in ([_XCRUN, "--find", "clang"], [_XCRUN, "--find", "make"], [_XCRUN, "--sdk", "macosx", "--show-sdk-path"]):
        try:
            sdk = run_required(runtime, command, f"Command Line Tools check ({' '.join(command)})").stdout.strip()
        except CommandExecutionError as exc:
            raise _refusal(f"{exc} {_COMMAND_LINE_TOOLS_REPAIR}", returncode=exc.outcome.returncode) from exc
    if not sdk or not Path(sdk).is_dir():
        raise _refusal(f"xcrun reported no macOS SDK directory ({sdk!r}). {_COMMAND_LINE_TOOLS_REPAIR}")
    return sdk


def _selected_pg_config(runtime: AdapterRuntime, brew: str, formula: str) -> Path:
    """Resolve pg_config from the chosen server formula."""

    prefix = run_required(runtime, [brew, "--prefix", formula], f"{formula} prefix lookup").stdout.strip()
    pg_config = Path(prefix) / "bin" / "pg_config"
    if not prefix or not pg_config.is_file() or not os.access(pg_config, os.X_OK):
        raise _refusal(f"{formula} has no executable pg_config at {pg_config}; repair it with `brew reinstall {formula}` and resume setup.")
    return pg_config


def _fetch_pinned_source(runtime: AdapterRuntime, scratch: Path) -> Path:
    """Download the pinned tarball, check its sha256 BEFORE opening it, and extract it without leaving the directory."""

    archive = scratch / "pgvector.tar.gz"
    run_required(runtime, _curl_command(str(archive)), "pgvector source download")
    try:
        measured = hashlib.sha256(archive.read_bytes()).hexdigest()
    except OSError as exc:
        raise _refusal(f"pgvector source download left no readable archive: {exc}") from exc
    if measured != PGVECTOR_SHA256:
        raise _refusal(f"pgvector {PGVECTOR_VERSION} download is not the pinned bytes (expected sha256 {PGVECTOR_SHA256}, measured {measured}); nothing was built.")
    source = scratch / "source"
    try:
        with tarfile.open(archive) as bundle:
            bundle.extractall(source, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise _refusal(f"pgvector source archive could not be extracted safely: {exc}") from exc
    return source / f"pgvector-{PGVECTOR_VERSION}"


def _require_installed_module(runtime: AdapterRuntime, pg_config: Path) -> None:
    """A `make install` that exits 0 is not the module: an install that exits 0 and installs nothing is the defect this replaces."""

    pkglibdir = Path(run_required(runtime, [str(pg_config), "--pkglibdir"], "pg_config --pkglibdir").stdout.strip())
    sharedir = Path(run_required(runtime, [str(pg_config), "--sharedir"], "pg_config --sharedir").stdout.strip())
    absent = [path for path in (pkglibdir / "vector.dylib", sharedir / "extension" / "vector.control") if not path.is_file()]
    if absent:
        raise _refusal(f"pgvector make install exited 0 but the module is absent after install: {', '.join(str(path) for path in absent)}")


def homebrew_carries_vector(runtime: AdapterRuntime, brew: str, formula: str) -> bool:
    """Homebrew builds the module only for its declared PostgreSQL dependencies."""
    if formula == _POSTGRES_FORMULA:
        return False
    info = run_public(runtime, [brew, "deps", "--include-build", "pgvector"])
    return info is not None and info.returncode == 0 and formula in info.stdout.splitlines()


def install_pgvector_from_source(runtime: AdapterRuntime, brew: str, formula: str = _POSTGRES_FORMULA) -> None:
    """Build the pinned pgvector against the pinned PostgreSQL major, install it beside that PostgreSQL, and prove the module is there.

    Homebrew's pgvector no longer carries a PostgreSQL 17 module, so `brew install pgvector` exits 0 and installs none.
    Callers probe first and call this only when pgvector is not already available.
    """

    sdk = _command_line_tools_sdk(runtime)
    pg_config = _selected_pg_config(runtime, brew, formula)
    with tempfile.TemporaryDirectory(prefix="solet-pgvector-") as scratch:
        source = str(_fetch_pinned_source(runtime, Path(scratch)))
        run_required(runtime, _make_command(source, str(pg_config), sdk), "pgvector build")
        run_required(runtime, _make_command(source, str(pg_config), sdk, "install"), "pgvector install")
    _require_installed_module(runtime, pg_config)


@dataclass(frozen=True)
class PostgresInstallApply:
    """The failed service start, if any, and the dependencies Homebrew upgraded on the way."""

    failed_start: PostgresServiceStart | None
    upgraded_dependencies: tuple[str, ...]


def prepare_second_server(runtime: AdapterRuntime, observed: PostgresObservation | None) -> None:
    """Record a server that gets its own port, so that every later run looks at it and no other."""
    if observed is not None and observed.port != 5432 and read_choice(runtime.name) is None:
        save_second(runtime.name, observed.port, observed.formula)


def write_server_port(runtime: AdapterRuntime, brew: str, formula: str) -> None:
    """Give the new cluster of the recorded formula its port before the first start."""
    choice = read_choice(runtime.name)
    if not choice or choice["kind"] != "second" or choice["formula"] != formula:
        return
    prefix = run_required(runtime, [brew, "--prefix"], "Homebrew prefix lookup").stdout.strip()
    data = Path(prefix) / "var" / formula
    conf = data / "postgresql.conf"
    line = f"port = {choice['port']}"
    try:
        content = conf.read_text(encoding="utf-8")
        if line in (entry.strip() for entry in content.splitlines()):
            return
        if holds_databases(data):
            raise _refusal(f"{data} already holds databases, so setup does not change its port. Add '{line}' to {conf} yourself if it is {runtime.name}'s own server, or remove {formula}, and run setup again.")
        conf.write_text(content + ("" if content.endswith("\n") else "\n") + line + "\n", encoding="utf-8")
    except OSError as exc:
        raise _refusal(f"Could not set {line} in {conf}: {exc}. Run brew reinstall {formula}, then run setup again.") from exc


def _needs_vector(refreshed: PostgresObservation | None) -> bool:
    return refreshed is None or (refreshed.pgvector_available is not True and not admin_connection_failed(refreshed))


def _install_vector(runtime: AdapterRuntime, brew: str, item: dict[str, Any], upgraded: list[str]) -> None:
    target = str(item.get("target") or postgres_observation(runtime).formula)
    if target.endswith("homebrew:pgvector"):
        upgraded.extend(run_homebrew_install_required(runtime, brew, "pgvector", "pgvector install").upgraded_dependencies)
        refreshed = postgres_observation(runtime)
        if refreshed.repair:
            raise _refusal(refreshed.repair)
        if refreshed.pgvector_available:
            return
        if not refreshed.homebrew_managed:
            raise _refusal("Homebrew pgvector files missing after install.")
        if admin_connection_failed(refreshed):
            raise _refusal("Reconnect to the selected PostgreSQL server and retry.")
        formula = refreshed.formula
    else:
        formula = target.rsplit(":", 1)[-1]
    if formula == _POSTGRES_FORMULA:
        install_pgvector_from_source(runtime, brew)
    else:
        install_pgvector_from_source(runtime, brew, formula)


def apply_postgres_install_actions(
    runtime: AdapterRuntime,
    brew: str,
    actions: Sequence[dict[str, Any]],
    observed: PostgresObservation | None = None,
) -> PostgresInstallApply:
    """Apply the approved package/service plan without retaining stale readiness."""

    prepare_second_server(runtime, observed)
    refreshed: PostgresObservation | None = None
    upgraded: list[str] = []
    for item in actions:
        action_id = str(item["id"])
        if action_id == "postgres.start_homebrew_service":
            formula = str(item.get("target") or postgres_observation(runtime).formula).rsplit(":", 1)[-1]
            write_server_port(runtime, brew, formula)
            transition = _start_service(runtime, brew, formula)
            refreshed = transition.observation
            if not transition.ready or refreshed.repair or refreshed.formula != formula:
                return PostgresInstallApply(transition, tuple(upgraded))
            continue
        if action_id == "postgres.install_pgvector_formula":
            if _needs_vector(refreshed):
                _install_vector(runtime, brew, item, upgraded)
            continue
        label = {"postgres.install_homebrew_formula": "PostgreSQL install"}[action_id]
        upgraded.extend(run_homebrew_install_required(runtime, brew, str(item["target"]).rsplit(":", 1)[-1], label).upgraded_dependencies)
    return PostgresInstallApply(None, tuple(dict.fromkeys(upgraded)))
