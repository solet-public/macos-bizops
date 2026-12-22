"""Store provider observations for advisory readback."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE as NS
from ananta.llm.agent_messaging.state_results import require_records

from .model_capability_store import CatalogError
from .schema import TABLE_PROVIDER_WINDOW_READING as CURRENT
from .schema import TABLE_PROVIDER_WINDOW_READING_HISTORY as HISTORY

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ananta.interfaces.state_management_interface import StateManagementInterface, StateTransaction

_KEY = ("runtime", "provider", "window_name")
_TEXT_FIELDS = (*_KEY, "source_session_id", "source_event_key")
_STATUSES = {
    "window_status": ("remaining", "spent", "unknown"),
    "funding_status": ("credits_available", "credits_unavailable", "unknown"),
    "call_status": ("working", "refused", "unknown"),
}
_READING_FIELDS = (*_TEXT_FIELDS, *_STATUSES, "used_percent", "as_of", "resets_at", "expires_at", "recorded_at")
_CURRENT_UPDATED = "current_updated"
_HISTORY_ORDER = ["recorded_at", "id"]


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogError("parameter_invalid", f"{field} must be a non-blank string.")
    return value.strip()


def _stamp(value: object, field: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        if isinstance(stamp, datetime) and stamp.utcoffset() is not None:
            return stamp.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise CatalogError("parameter_invalid", f"{field} must be a timezone-aware ISO-8601 instant.") from exc
    raise CatalogError("parameter_invalid", f"{field} must be a timezone-aware ISO-8601 instant.")


def _iso(stamp: datetime) -> str:
    # All stored instants use the same UTC format so text sort and range filters
    # agree with temporal order, including instants within the same second.
    return stamp.isoformat(timespec="microseconds")


def _percent(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise CatalogError("parameter_invalid", "used_percent must be between 0 and 100.")
    return float(value)


def _status(value: object, field: str, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise CatalogError("parameter_invalid", f"{field} must be one of {', '.join(allowed)}.")
    return value


def _validate(reading: Mapping[str, object], event_key: str, now: datetime) -> dict[str, object]:
    as_of = _stamp(reading.get("as_of"), "as_of")
    expires_at = _stamp(reading.get("expires_at"), "expires_at")
    raw_reset = reading.get("resets_at")
    resets_at = None if raw_reset is None else _stamp(raw_reset, "resets_at")
    if not as_of <= now < expires_at:
        raise CatalogError("parameter_invalid", "as_of must be at or before now, and expires_at must be after now.")
    if resets_at is not None and resets_at <= as_of:
        raise CatalogError("parameter_invalid", "resets_at must be after as_of.")
    return {
        **{field: _text(reading.get(field), field) for field in (*_KEY, "source_session_id")},
        **{field: _status(reading.get(field), field, allowed) for field, allowed in _STATUSES.items()},
        "source_event_key": event_key,
        "used_percent": _percent(reading.get("used_percent")),
        "as_of": _iso(as_of),
        "resets_at": None if resets_at is None else _iso(resets_at),
        "expires_at": _iso(expires_at),
        "recorded_at": _iso(now),
    }


def _insert(txn: StateTransaction, table: str, prefix: str, record: dict[str, object], now: datetime) -> str:
    identifier = f"{prefix}-{uuid4().hex}"
    return txn.write_state(
        NS,
        {
            "table": table,
            "record": {
                "id": identifier,
                "name": identifier,
                "namespace": NS,
                "created_at": now,
                "updated_at": now,
                "created_by": "provider_window_readings",
                "updated_by": "provider_window_readings",
                **record,
            },
        },
    )


def _apply_current(txn: StateTransaction, record: dict[str, object], now: datetime) -> str:
    key = {field: record[field] for field in _KEY}
    query: dict[str, object] = {"table": CURRENT, "filters": key, "limit": 1}
    if not txn.query_state(NS, query):
        _insert(txn, CURRENT, "pwr", record, now)
        return _CURRENT_UPDATED

    # A competing update can change the row after the read. Re-evaluate the
    # inequality on the stored row while updating it, including after a wait.
    older: dict[str, object] = {"table": CURRENT, "filters": {**key, "as_of": {"op": "lt", "value": record["as_of"]}}}
    if txn.update_state(NS, older, {**record, "updated_at": now}) == 1:
        return _CURRENT_UPDATED
    [latest] = txn.query_state(NS, query)
    return "equal_to_current" if latest["as_of"] == record["as_of"] else "older_than_current"


def _result(event_key: str, history_id: object, outcome: object) -> dict[str, Any]:
    result = {"source_event_key": event_key, "history_id": history_id, "status": "current_unchanged"}
    if outcome == _CURRENT_UPDATED:
        result["status"] = _CURRENT_UPDATED
    else:
        result["reason"] = outcome
    return result


def _record_once(state: StateManagementInterface, reading: Mapping[str, object], event_key: str, now: datetime) -> dict[str, Any]:
    with state.transactional() as txn:
        existing = txn.query_state(NS, {"table": HISTORY, "filters": {"source_event_key": event_key}, "limit": 1})
        if existing:
            return _result(event_key, existing[0]["id"], existing[0]["current_result"])
        record = _validate(reading, event_key, now)
        outcome = _apply_current(txn, record, now)
        history_id = _insert(txn, HISTORY, "pwrh", {**record, "current_result": outcome}, now)
        return _result(event_key, history_id, outcome)


def record_provider_window_reading(state: StateManagementInterface, reading: Mapping[str, object], now: datetime) -> dict[str, Any]:
    """Record one event atomically, or return its original outcome on replay."""
    event_key = _text(reading.get("source_event_key"), "source_event_key")
    now = _stamp(now, "now")
    for _ in range(2):
        try:
            return _record_once(state, reading, event_key, now)
        except Exception as exc:
            # Transactions expose INSERT errors directly. A unique race on the
            # new current key or event key requires a fresh transaction to
            # see the winner. Each of those two races can happen once.
            if getattr(exc, "sqlstate", None) != "23505":
                raise
    return _record_once(state, reading, event_key, now)


def _payload(row: dict[str, Any], now: datetime) -> dict[str, Any]:
    refused = row["call_status"] == "refused"
    return {
        **{field: row[field] for field in _READING_FIELDS},
        "id": row["id"],
        "state": "current" if _stamp(row["as_of"], "as_of") <= now < _stamp(row["expires_at"], "expires_at") else "stale",
        "credits_in_use": row["window_status"] == "spent" and row["funding_status"] == "credits_available" and row["call_status"] == "working",
        "advisory": "The provider refused the call and supplied no reset time." if refused and row["resets_at"] is None else None,
    }


def _ordered_page(state: StateManagementInterface, table: str, order: list[str], limit: int, after_id: str | None) -> list[dict[str, Any]]:
    query: dict[str, Any] = {"table": table, "filters": {}, "order_by": [[field, "asc"] for field in order]}
    if after_id is not None:
        cursor = require_records(state.query_ordered(NS, {**query, "filters": {"id": _text(after_id, "after_id")}, "limit": 1}))
        if not cursor:
            raise CatalogError("parameter_invalid", "after_id must name a provider window history row.")
        query["after"] = [cursor[0][field] for field in order]
    rows: list[dict[str, Any]] = []
    while len(rows) < limit:
        size = min(100, limit - len(rows))
        page = require_records(state.query_ordered(NS, {**query, "limit": size}))
        rows.extend(page)
        if len(page) < size:
            break
        query["after"] = [page[-1][field] for field in order]
    return rows


def _page_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 200:
        raise CatalogError("parameter_invalid", "limit must be an integer from 1 through 200.")
    return value


def read_provider_window_readings(
    state: StateManagementInterface,
    now: datetime,
    history: bool = False,
    limit: int = 50,
    after_id: str | None = None,
) -> dict[str, Any]:
    """Read bounded current rows or immutable history with a keyset cursor."""
    now = _stamp(now, "now")
    limit = _page_limit(limit)
    if history:
        rows = _ordered_page(state, HISTORY, _HISTORY_ORDER, limit + 1, after_id)
        page = rows[:limit]
        return {
            "history": [{**_payload(row, now), "current_result": row["current_result"]} for row in page],
            "next_cursor": page[-1]["id"] if len(rows) > limit else None,
        }
    if after_id is not None:
        raise CatalogError("parameter_invalid", "after_id is available with history=true.")
    rows = _ordered_page(state, CURRENT, [*_KEY, "id"], limit, None)
    return {"readings": [_payload(row, now) for row in rows]}
