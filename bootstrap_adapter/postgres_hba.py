"""Read a pg_hba.conf and say whether password logins are already required."""

from __future__ import annotations

import ipaddress
import os
import stat
from collections.abc import Sequence
from pathlib import Path

_HOST_HBA_TYPES = frozenset(("host", "hostgssenc", "hostnogssenc", "hostnossl", "hostssl"))
type HbaRecord = tuple[str, str, str, str | None, str]


def safe_hba_content(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        info = path.lstat()
    except OSError:
        return None
    safe_mode = stat.S_IMODE(info.st_mode) & 0o133 == 0
    if not stat.S_ISREG(info.st_mode) or path.is_symlink() or info.st_uid != os.getuid() or not safe_mode:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def active_hba_records(content: str) -> tuple[HbaRecord, ...]:
    """Parse active simple pg_hba records, excluding comments and blanks."""

    records: list[HbaRecord] = []
    for raw_line in content.splitlines():
        parts = raw_line.split("#", 1)[0].split()
        if not parts:
            continue
        connection_type = parts[0].lower()
        if connection_type == "local" and len(parts) >= 4:
            records.append((connection_type, parts[1], parts[2], None, parts[3].lower()))
        elif connection_type in _HOST_HBA_TYPES and len(parts) >= 5:
            records.append((connection_type, parts[1], parts[2], parts[3], parts[4].lower()))
    return tuple(records)


def _recognized_trust_layout(records: Sequence[HbaRecord]) -> bool:
    blanket_auth = [record for record in records if record[1:3] == ("all", "all")]
    return bool(blanket_auth) and all(record[4] == "trust" for record in blanket_auth)


def _hba_address_matches(address: str | None, expected: str) -> bool:
    if address in {"samehost", "samenet"}:
        return True
    if address is None:
        return False
    try:
        return ipaddress.ip_address(expected) in ipaddress.ip_network(address, strict=False)
    except ValueError:
        # An unrecognized address syntax is not proof that it cannot preempt
        # the required localhost rule, so fail closed.
        return True


def _first_matching_hba_method(
    records: Sequence[HbaRecord],
    *,
    connection_type: str,
    address: str | None,
) -> str | None:
    for record_type, database, user, record_address, method in records:
        if database != "all" or user != "all":
            continue
        if connection_type == "local":
            if record_type == "local":
                return method
            continue
        if record_type in {"host", connection_type} and address is not None and _hba_address_matches(record_address, address):
            return method
    return None


def effective_default_scram(records: Sequence[HbaRecord]) -> bool:
    required_connections = (
        ("local", None),
        ("hostssl", "127.0.0.1"),
        ("hostnossl", "127.0.0.1"),
        ("hostgssenc", "127.0.0.1"),
        ("hostnogssenc", "127.0.0.1"),
        ("hostssl", "::1"),
        ("hostnossl", "::1"),
        ("hostgssenc", "::1"),
        ("hostnogssenc", "::1"),
    )
    return all(_first_matching_hba_method(records, connection_type=connection_type, address=address) == "scram-sha-256" for connection_type, address in required_connections)


def inspect_pg_hba(path: Path | None) -> tuple[bool, bool, bool]:
    """Return safe-file, recognized-layout, and complete-SCRAM facts."""

    content = safe_hba_content(path)
    if content is None:
        return False, False, False
    records = active_hba_records(content)
    if effective_default_scram(records):
        return True, True, True
    return True, _recognized_trust_layout(records), False
