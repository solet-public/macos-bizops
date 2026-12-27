import re
from datetime import UTC, date, datetime
from typing import Any

from ananta.utils.postgres_text import sanitize_postgres_text

# Code points PostgreSQL ``jsonb`` cannot hold: U+0000 (22P05) and every
# surrogate U+D800-U+DFFF (22P02, or a pair decoded to one astral character).
# A ``json_array_contains`` value carrying one is refused before compiling, in
# lockstep with the rds twin and ``ordered_query``.
JSONB_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def serialize_for_json(value: Any) -> Any:
    """
    Convert datetime objects to ISO format strings for JSON serialization.

    Args:
        value: Value to serialize

    Returns:
        JSON-serializable value
    """
    if isinstance(value, datetime | date):
        return value.isoformat()
    elif isinstance(value, dict):
        return {k: serialize_for_json(v) for k, v in value.items()}
    elif isinstance(value, list | tuple):
        return [serialize_for_json(item) for item in value]
    else:
        return value


def _strip_nul_chars(value: Any) -> Any:
    """Recursively strip actual NUL (U+0000) chars from str keys/values.

    PostgreSQL TEXT/JSONB cannot store U+0000. The NUL CHARACTER is removed
    here, BEFORE json.dumps, so the serialized JSON never emits a U+0000
    escape (which JSONB rejects). This MUST NOT be done by textually
    mutating json.dumps' output: that cannot distinguish an embedded NUL
    byte from a legitimate string literally containing the six characters
    backslash-u-0-0-0-0, and would corrupt the latter into invalid JSON
    (Codex 2026-06-20 BLOCKER).
    """
    if isinstance(value, str):
        return sanitize_postgres_text(value)
    if isinstance(value, dict):
        return {_strip_nul_chars(k): _strip_nul_chars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_nul_chars(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_strip_nul_chars(item) for item in value)
    return value


def serialize_value_for_sql(value: Any) -> Any:
    """
    Serialize Python values for SQL insertion.

    Handles complex types (dict, list) by converting to JSON strings,
    ensuring database-agnostic callers don't need to pre-serialize.

    Args:
        value: Value to serialize for SQL

    Returns:
        SQL-compatible value (strings, numbers, None, or JSON string for complex types)
    """
    import json

    if value is None:
        return None
    elif isinstance(value, str):
        # PostgreSQL TEXT columns cannot contain NUL (0x00) bytes.
        # Parallel to the session_ledger repository-seam strip (merge 35bc88ac).
        return sanitize_postgres_text(value)
    elif isinstance(value, int | float | bool):
        return value
    elif isinstance(value, datetime | date):
        return value.isoformat()
    elif isinstance(value, dict | list):
        # Strip actual NUL (U+0000) chars from nested strings/keys BEFORE
        # json.dumps via _strip_nul_chars (JSONB rejects U+0000). NEVER
        # textually mutate json.dumps output: it cannot tell an embedded NUL
        # byte from a legitimate string literally containing the six chars
        # backslash-u-0-0-0-0, and corrupts the latter (Codex 2026-06-20).
        return json.dumps(serialize_for_json(_strip_nul_chars(value)))
    else:
        rendered = str(value)
        return sanitize_postgres_text(rendered)


def serialize_value_for_txn(value: Any) -> Any:
    """Serialize a value param for the typed ``StateTransaction`` ops.

    Mirrors ``serialize_value_for_sql`` for dict/list (JSON) and scalars, but a
    **tz-aware** ``datetime`` is normalized to naive UTC (the 2026-06-12 F1
    TZ-storage seam) rather than ISO-formatted to a string — so the stored
    wall-clock is UTC, matching the raw-SQL txn path's ``_strip_tz_from_params``
    and NOT the autocommit path's literal-wall-clock isoformat. Naive datetimes
    pass through unchanged.
    """
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(UTC).replace(tzinfo=None)
        return value
    return serialize_value_for_sql(value)
