#!/usr/bin/env python3
"""The role-message poll sends one query shaped like its index.

Pins the query and index shapes that let the poll stop at its limit whatever plan
Postgres picks:

* The page query ``list_undelivered_for`` hands to ``query_ordered`` filters on
  exactly recipient_kind, recipient_key, important=True, consumed=False,
  escalated=False and ``emit_count < cap`` (the cap is in the query, not in
  Python), orders by ``(created_at, id)`` ascending and passes the caller's
  limit. A non-default cap reaches the query unchanged.
* The declared role-message schema has a plain (not partial, not unique) btree
  index whose columns begin recipient_key, important, consumed, escalated,
  created_at, id: the equality prefix of the query followed by its order.
* The fleet-status owed read filters on a subset of the poll's equality
  columns, with the same values and the same order, so it reads through the
  same index columns without a code change of its own.
* The newest-first role inbox has an index ordered across importance buckets.

Run:
    .venv/bin/python3 ananta/tests/llm/agent_messaging/role_drain_query_shape_smoke.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))

from ananta.interfaces.state_management_interface import StateManagementInterface  # noqa: E402
from ananta.llm.agent_messaging.role_binding import (  # noqa: E402
    AGENT_ROLE_BINDING_NAMESPACE,
    HOLDER_KIND_SESSION,
    TABLE_ROLE_BINDING,
    role_binding_external_id,
)
from ananta.llm.agent_messaging.role_delivery import (  # noqa: E402
    DEFAULT_RE_EMIT_CAP,
)
from ananta.llm.agent_messaging.schema import (  # noqa: E402
    TABLE_AGENT_ROLE_MESSAGE,
    get_agent_role_message_schema,
)
from ananta.llm.agent_messaging.service import (  # noqa: E402
    AgentMessagingConfig,
    AgentMessagingService,
)

from agent_messaging_plugin.fleet_status import _owed_role_messages  # noqa: E402  # pyright: ignore[reportPrivateUsage]

_FAILED: list[str] = []
_PASSED: list[str] = []
_INSTANCE = "agi-holder"
_ROLE = "R"
_LIMIT = 37
_OWED_INDEX_COLUMNS = ["recipient_key", "important", "consumed", "escalated", "created_at", "id"]
_OWED_INDEX_EQUALITY_COLUMNS = {"recipient_key", "important", "consumed", "escalated"}


def _check(condition: object, label: str) -> None:
    if condition:
        _PASSED.append(label)
        print(f"  PASS  {label}")
        return
    _FAILED.append(label)
    print(f"  FAIL  {label}")


class _RecordingState:
    """Returns one role binding and empty message pages; records each ordered query."""

    def __init__(self) -> None:
        self.ordered_queries: list[tuple[str, dict[str, object]]] = []

    def query_state(self, namespace: str, data: dict[str, object]) -> dict[str, Any]:
        records: list[dict[str, object]] = []
        if namespace == AGENT_ROLE_BINDING_NAMESPACE and data.get("table") == TABLE_ROLE_BINDING:
            records.append(
                {
                    "external_id": role_binding_external_id(_ROLE),
                    "role": _ROLE,
                    "holder_kind": HOLDER_KIND_SESSION,
                    "agent_instance_id": _INSTANCE,
                },
            )
        return {"action_status": "completed", "data": {"records": records}}

    def query_ordered(self, namespace: str, data: dict[str, object]) -> dict[str, Any]:
        self.ordered_queries.append((namespace, dict(data)))
        return {"action_status": "completed", "data": {"records": []}}


def _service(state: _RecordingState) -> AgentMessagingService:
    return AgentMessagingService(
        repository=cast(Any, None),
        state_service=cast(StateManagementInterface, state),
        config=AgentMessagingConfig(),
    )


def _poll_query(cap: int | None) -> dict[str, object]:
    state = _RecordingState()
    service = _service(state)
    if cap is None:
        service.role_delivery.list_undelivered_for_instance(agent_instance_id=_INSTANCE, limit=_LIMIT)
    else:
        service.role_delivery.list_undelivered_for_instance(agent_instance_id=_INSTANCE, limit=_LIMIT, cap=cap)
    if len(state.ordered_queries) != 1:
        raise AssertionError(f"expected one page query, got {len(state.ordered_queries)}")
    return state.ordered_queries[0][1]


def _normalized_order(order_by: object) -> list[tuple[str, str]]:
    if not isinstance(order_by, list | tuple):
        return []
    pairs: list[tuple[str, str]] = []
    for entry in cast(list[object], order_by):
        if isinstance(entry, list | tuple) and len(cast(list[object], entry)) == 2:
            column, direction = cast(list[object], entry)
            pairs.append((str(column), str(direction)))
    return pairs


def _expected_filters(cap: int) -> dict[str, object]:
    return {
        "recipient_kind": "role",
        "recipient_key": _ROLE,
        "important": True,
        "consumed": False,
        "escalated": False,
        "emit_count": {"op": "lt", "value": cap},
    }


def test_poll_query_carries_the_cap() -> None:
    query = _poll_query(None)
    print(f"        default-cap query filters: {query.get('filters')!r}")
    _check(query.get("table") == TABLE_AGENT_ROLE_MESSAGE, "poll reads the role message table")
    _check(
        query.get("filters") == _expected_filters(DEFAULT_RE_EMIT_CAP),
        f"poll filters are exactly the owed predicate with emit_count lt {DEFAULT_RE_EMIT_CAP}",
    )
    _check(
        _normalized_order(query.get("order_by")) == [("created_at", "asc"), ("id", "asc")],
        "poll orders by created_at, id ascending",
    )
    _check(query.get("limit") == _LIMIT, f"poll passes the caller's limit ({_LIMIT})")
    _check("after" not in query, "the first page carries no keyset cursor")
    custom = _poll_query(5)
    _check(
        cast(dict[str, object], custom.get("filters", {})).get("emit_count") == {"op": "lt", "value": 5},
        "a non-default cap reaches the query unchanged",
    )


def _owed_index_columns() -> list[str] | None:
    table = get_agent_role_message_schema().tables[TABLE_AGENT_ROLE_MESSAGE]
    for index in table.indexes:
        prefix = list(index.columns[: len(_OWED_INDEX_COLUMNS)])
        plain_btree = index.where is None and not index.unique and index.using in (None, "btree")
        if prefix == _OWED_INDEX_COLUMNS and plain_btree:
            print(f"        declared index {index.name}: {list(index.columns)}")
            return list(index.columns)
    return None


def test_schema_declares_the_owed_index() -> None:
    _check(
        _owed_index_columns() is not None,
        "schema declares a plain btree index beginning " + ", ".join(_OWED_INDEX_COLUMNS),
    )


def test_schema_declares_the_role_page_index() -> None:
    table = get_agent_role_message_schema().tables[TABLE_AGENT_ROLE_MESSAGE]
    index = next((index for index in table.indexes if index.name == "idx_agent_role_message_page"), None)
    _check(
        index is not None and list(index.columns) == ["recipient_kind", "recipient_key", "created_at", "id"] and index.where is None and not index.unique and index.using in (None, "btree"),
        "schema declares a plain btree index on exactly (recipient_kind, recipient_key, created_at, id)",
    )


def test_fleet_status_reads_through_the_same_columns() -> None:
    state = _RecordingState()
    _owed_role_messages(cast(StateManagementInterface, state))
    if len(state.ordered_queries) != 1:
        _check(False, f"fleet status issues one owed query (got {len(state.ordered_queries)})")
        return
    query = state.ordered_queries[0][1]
    filters = cast(dict[str, object], query.get("filters", {}))
    poll_filters = _expected_filters(DEFAULT_RE_EMIT_CAP)
    print(f"        fleet-status owed filters: {filters!r}")
    _check(
        set(filters) <= _OWED_INDEX_EQUALITY_COLUMNS,
        "fleet-status owed filters are a subset of the index's equality columns",
    )
    _check(
        all(poll_filters.get(key) == value for key, value in filters.items()),
        "fleet-status owed filter values equal the poll's",
    )
    _check(
        _normalized_order(query.get("order_by")) == [("created_at", "asc"), ("id", "asc")],
        "fleet-status owed read orders by created_at, id ascending",
    )


def main() -> int:
    print("=== role drain query shape smoke ===")
    for test in (
        test_poll_query_carries_the_cap,
        test_schema_declares_the_owed_index,
        test_schema_declares_the_role_page_index,
        test_fleet_status_reads_through_the_same_columns,
    ):
        try:
            test()
        except Exception as exc:  # noqa: BLE001 - a crash is reported as a failed check
            _check(False, f"{test.__name__} raised {exc!r}")
    print(f"\n{len(_PASSED)} passed, {len(_FAILED)} failed")
    if _FAILED:
        for label in _FAILED:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
