"""Shared stdlib-only types for the bootstrap operation adapter."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

Runner = Callable[..., subprocess.CompletedProcess[str]]
Which = Callable[[str], str | None]
Clock = Callable[[], datetime]
Sleep = Callable[[float], None]

SUPPORTED_POSTGRES_MAJOR = 17
PROBE_TIMEOUT_SECONDS = 10
INSTALL_TIMEOUT_SECONDS = 300
FORMULA_KEG_MARKER = "/Cellar/solet/"


class AdapterError(RuntimeError):
    """A host action or invariant could not complete safely."""


class AdapterRequestError(ValueError):
    """The caller supplied a request outside the frozen closed envelope."""


@dataclass(frozen=True)
class AdapterRuntime:
    """Injectable public host seams used by all hermetic route fixtures."""

    run: Runner
    which: Which
    now: Clock
    name: str
    target: Path
    base_python: str | None = None
    sleep: Sleep = time.sleep


@dataclass(frozen=True)
class PostgresObservation:
    """Public PostgreSQL installation and readiness facts."""

    brew_present: bool
    brew_path: str | None
    psql_present: bool
    homebrew_managed: bool
    major: int | None
    ready: bool
    pgvector_available: bool | None
    port_taken: bool = False
    formula: str = "postgresql@17"
    hba_path: Path | None = None
    repair: str | None = None
    """Something other than a Homebrew PostgreSQL answers on the port a solet uses."""
    port: int = 5432
    """The person chose this server beside one of their own."""
    beside: bool = False


@dataclass(frozen=True)
class RolePolicyObservation:
    """Public per-solet PostgreSQL policy facts."""

    role_exists: bool
    database_exists: bool
    role_safe: bool | None
    database_owner_matches: bool | None
    schema_exists: bool | None
    schema_owner_matches: bool | None
    public_connect_revoked: bool | None
    vector_installed: bool | None
    hba_path: Path | None
    hba_safe: bool
    hba_layout_recognized: bool
    scram_present: bool
    error_kind: str | None = None


class PostgresTarget(NamedTuple):
    host: str
    port: int
    database: str
    user: str

    def description(self) -> str:
        return f"This solet uses database {self.database} with login {self.user} at {self.host}:{self.port}. Setup leaves it alone."


def custom_target(runtime: AdapterRuntime) -> PostgresTarget | None:
    config = runtime.target / "profile/config/plugins/postgres_state_management_plugin.json"
    try:
        settings = json.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise AdapterError("Cannot read PostgreSQL configuration.") from None
    if not isinstance(settings, dict):
        raise AdapterError("Invalid PostgreSQL configuration.")
    return _validated_target(settings, runtime.name)


def _validated_target(settings: dict[str, Any], name: str) -> PostgresTarget | None:
    host = settings.get("host", "localhost")
    port = settings.get("port", 5432)
    database = settings.get("database", name)
    user = settings.get("user", "ananta_user")
    port = _profile_port(port)
    if not all(isinstance(item, str) and item.strip() and "\x00" not in item for item in (database, user, host)) or "=" in database or "://" in database:
        raise AdapterError("Invalid PostgreSQL identity.")
    target = PostgresTarget(host, port, database, user)
    from .postgres_choice import recorded_port

    return None if target == PostgresTarget("localhost", recorded_port(name), name, name) else target


def require_setup_target(runtime: AdapterRuntime) -> None:
    target = custom_target(runtime)
    if target:
        raise AdapterError(target.description())


def _profile_port(port: object) -> int:
    if isinstance(port, str) and port.isdecimal() and len(port) <= 5:
        port = int(port)
    if type(port) is not int or not 1 <= port <= 65535:
        raise AdapterError("Invalid PostgreSQL port.")
    return port
