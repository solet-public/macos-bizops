"""The record of the PostgreSQL server a solet uses.

Loads nothing of the vault: the setup adapter imports this without SOLET_NAME.
"""

from __future__ import annotations

import json
from pathlib import Path


class CredentialSeedError(RuntimeError):
    """Raised when the scram DB-password seed cannot complete safely."""


def _valid_port(port: object) -> bool:
    return type(port) is int and 1 <= port <= 65535


def server_record(name: str) -> dict[str, object] | None:
    """Mirror bootstrap_adapter.postgres_choice in the isolated genesis environment."""
    path = Path.home() / ".ananta" / "runtime" / f"{name}.postgres_server.json"
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise CredentialSeedError(f"Cannot read {path}") from exc
    if not isinstance(record, dict):
        raise CredentialSeedError(f"Invalid PostgreSQL choice in {path}")
    if record.get("host") != "localhost" or not _valid_port(record.get("port")) or record.get("kind") not in ("existing", "second"):
        raise CredentialSeedError(f"Invalid PostgreSQL choice in {path}")
    if record["kind"] == "existing" and (not isinstance(record.get("admin"), str) or not record["admin"]):
        raise CredentialSeedError(f"Invalid PostgreSQL choice in {path}")
    return record


def recorded_port(name: str) -> int | None:
    """The port the record of `name` gives its server; ``None`` without a record."""
    record = server_record(name)
    return int(str(record["port"])) if record else None
