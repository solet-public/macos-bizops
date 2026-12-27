"""Read-only local PostgreSQL evidence shared by update preview and locked apply."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from dataclasses import replace
from pathlib import Path

from .errors import UpdateBlockedError
from .models import CommandResult, InstanceInventoryRecordV2
from .postgres_tools import ToolHost, find_serving_psql

_PREFIXES = (Path("/opt/homebrew"), Path("/usr/local"))
_TOOLS = ToolHost()
_QUERY = """
SELECT current_setting('server_version_num')::int / 10000,
       current_setting('data_directory'),
       EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname = :'instance');
"""


def _catalog(client: Path, host: str, port: int, name: str) -> tuple[int, Path, bool]:
    args = [str(client), "-X", "-w", "-At", "-h", host, "-p", str(port), "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-v", f"instance={name}"]
    result = subprocess.run(
        args,
        input=_QUERY,
        capture_output=True,
        text=True,
        timeout=4,
        check=True,
        env={**{key: value for key, value in os.environ.items() if not key.startswith("PG")}, "PGOPTIONS": "-c default_transaction_read_only=on"},
    )
    major, directory, present = result.stdout.rstrip("\n").split("|")
    if present not in ("t", "f") or not Path(directory).is_absolute() or not major.isdecimal():
        raise ValueError("invalid listener evidence")
    return int(major), Path(directory), present == "t"


class _ProbeFailedError(ValueError):
    """Discovery's own sentence, safe to show."""


def _listener(host: str, port: int, name: str) -> tuple[Path, bool]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    serving = find_serving_psql(host, port, env=env, tools=replace(_TOOLS, brew_prefixes=_PREFIXES))
    if serving.client is None or serving.reader is None:
        missing = serving.problem in ("tools_unavailable", "major_mismatch")
        raise FileNotFoundError(serving.detail) if missing else _ProbeFailedError(serving.detail)
    evidence = _catalog(serving.client, host, port, name)
    if evidence[0] != serving.major or (serving.reader != serving.client and _catalog(serving.reader, host, port, name) != evidence):
        raise ValueError("listener changed")
    return evidence[1].resolve(strict=True), evidence[2]


def _populated(real: Path) -> bool:
    version = (real / "PG_VERSION").read_text(encoding="ascii").strip()
    if not version.isdecimal() or int(version) < 1:
        raise ValueError("invalid version")
    return any(item.name.isdecimal() and int(item.name) >= 16384 and item.is_dir() for item in (real / "base").iterdir())


def _siblings(serving: Path) -> tuple[dict[Path, int], list[str]]:
    candidates: dict[Path, int] = {}
    warnings: list[str] = []
    try:
        folders = sorted(serving.parent.iterdir())
    except OSError:
        return {}, ["cannot list PostgreSQL data folders"]
    for folder in folders:
        if folder.name != "postgres" and not folder.name.startswith("postgresql@"):
            continue
        try:
            real = folder.resolve(strict=True)
            if real == serving:
                continue
            if _populated(real):
                candidates[folder] = int((real / "PG_VERSION").read_text(encoding="ascii").strip())
        except (OSError, ValueError, RuntimeError):
            warnings.append(f"cannot verify PostgreSQL folder {folder}")
    return candidates, warnings


def _repair(serving: Path, candidates: dict[Path, int], health: str) -> str:
    again = f'wait until `{health}` shows "status": "healthy", then run the same update again'
    if len(candidates) > 1:
        controls = " ".join(shlex.quote(str(folder / "global/pg_control")) for folder in candidates)
        return f"Run ls -lT {controls}; the newest time is the server that ran last. Start the server of the folder holding this solet's data in place of the one now running, then {again}."
    folder, major = next(iter(candidates.items()))
    if major < 17:
        return f"Carry the data from {folder} to PostgreSQL 17 or newer (installing another server beside it starts empty), then {again}."
    suffix = serving.name.removeprefix("postgresql@")
    if folder.name != f"postgresql@{major}" or not serving.name.startswith("postgresql@") or not suffix.isdecimal():
        return f"Stop the server now running, start the one that uses {folder}, then {again}."
    install = f"run brew install postgresql@{major}, then " if not (serving.parent.parent / f"opt/postgresql@{major}/bin/psql").is_file() else ""
    return f"If {folder} holds this solet's data: {install}run brew services stop postgresql@{suffix}, then brew services start postgresql@{major}, then {again}."


def _settings(config: Path) -> object:
    try:
        return json.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def check_postgres(record: InstanceInventoryRecordV2) -> str:
    """Only a negative catalog answer and a separate populated cluster justify refusal."""
    config = Path(record.target.canonical_path) / "profile/config/plugins/postgres_state_management_plugin.json"
    try:
        settings = _settings(config)
    except (OSError, ValueError):
        return "Cannot read PostgreSQL configuration."
    if not isinstance(settings, dict):
        return "Cannot identify PostgreSQL endpoint."
    host = settings.get("host", "localhost")
    port = settings.get("port", 5432)
    if host not in ("localhost", "127.0.0.1", "::1"):
        return ""
    if isinstance(port, str) and port.isdecimal():
        try:
            port = int(port)
        except ValueError:
            return "Cannot identify PostgreSQL port."
    if type(port) is not int or not 1 <= port <= 65535:
        return "Cannot identify PostgreSQL port."
    health = f"SOLET_NAME={shlex.quote(record.name)} {shlex.quote(record.service_identity.bridge_cli_path)} health"
    return _check_local(host, port, str(settings["database"]) if "database" in settings else record.name, health)


def _check_local(host: str, port: int, name: str, health: str) -> str:
    try:
        serving, present = _listener(host, port, name)
    except FileNotFoundError as exc:
        why = str(exc) if exc.errno is None else ""
        return f"Cannot verify PostgreSQL tools or serving directory. {why}".rstrip()
    except _ProbeFailedError as exc:
        return f"Cannot read PostgreSQL listener or database catalog. {exc}"
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        return "Cannot read PostgreSQL listener or database catalog."
    if present or serving.parent not in {prefix / "var" for prefix in _PREFIXES}:
        return ""
    candidates, warnings = _siblings(serving)
    if candidates:
        raise UpdateBlockedError(
            "postgres_data_elsewhere",
            f"PostgreSQL at {host}:{port} ({serving}) lacks database {name}. Possible other copies: {', '.join(map(str, candidates))}. " + " ".join(warnings),
            repair=_repair(serving, candidates, health),
        )
    return " ".join(warnings)


def disclose(result: CommandResult, warning: str) -> CommandResult:
    if not warning:
        return result
    return replace(result, message=f"{result.message}\n{warning}", data={**result.data, "postgres_advisory": warning})
