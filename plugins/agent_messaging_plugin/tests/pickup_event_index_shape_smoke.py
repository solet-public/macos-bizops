#!/usr/bin/env python3
"""Smoke test: the pickup event history lookup has a declared index it can use.

Static query-shape check (no database, no statement counts). It reads the
DECLARED schema and the history method's filter keys, and asserts:

* T1 - the event table declares a non-unique, non-partial index named
  ``idx_msg_version`` whose columns are exactly ``["message_id", "version"]``,
  and the physical index name (plugin prefix, table, index name) is at most 63
  bytes, the Postgres identifier limit.
* T2 - the history lookup's keys are served by that index: the equality key
  ``message_id`` leads, and the range and order key ``version`` follows. The
  filter keys and order are read from the history method's source text; the
  method is not called.
* T3 - guards: the delivery_pickup table declares no indexes, the event
  table's columns and id prefix are unchanged, and the schema version string
  is unchanged.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/pickup_event_index_shape_smoke.py
"""

from __future__ import annotations

import inspect
import sys

from ananta.types.schema_types import IndexDefinition

from agent_messaging_plugin.delivery_drive import (
    TABLE_DELIVERY_PICKUP,
    TABLE_DELIVERY_PICKUP_EVENT,
    CodexPickupStore,
    get_delivery_pickup_schema,
)

_INDEX_NAME = "idx_msg_version"
_INDEX_COLUMNS = ["message_id", "version"]
_PHYSICAL_PREFIX = "agent_messaging_plugin__"
_IDENTIFIER_LIMIT = 63

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _event_indexes() -> list[IndexDefinition]:
    return list(get_delivery_pickup_schema().tables[TABLE_DELIVERY_PICKUP_EVENT].indexes)


def test_t1_event_index_declared() -> None:
    indexes = _event_indexes()
    match = [idx for idx in indexes if idx.name == _INDEX_NAME and not idx.unique and idx.where is None and list(idx.columns) == _INDEX_COLUMNS]
    _check(
        bool(match),
        f"event table declares non-unique non-partial index {_INDEX_NAME} on exactly (message_id, version)",
    )
    physical = f"{_PHYSICAL_PREFIX}{TABLE_DELIVERY_PICKUP_EVENT}__{_INDEX_NAME}"
    _check(
        len(physical.encode()) <= _IDENTIFIER_LIMIT,
        f"physical index name {physical!r} is {len(physical.encode())} bytes, at most {_IDENTIFIER_LIMIT}",
    )


def test_t2_history_lookup_served_by_index() -> None:
    source = inspect.getsource(CodexPickupStore.history)
    filters_equal_message = '"message_id": message_id' in source
    filters_version_gt = '"version": {"op": "gt"' in source
    ordered_version_id = '["version", "asc"], ["id", "asc"]' in source
    _check(
        filters_equal_message and filters_version_gt and ordered_version_id,
        "history filters message_id by equality, version by gt, and orders (version, id), as read from source",
    )
    indexes = _event_indexes()
    leads = [idx for idx in indexes if idx.where is None and len(idx.columns) >= 2 and idx.columns[0] == "message_id" and idx.columns[1] == "version"]
    _check(
        bool(leads),
        "a non-partial event index leads with message_id (equality) then version (range and order)",
    )


def test_t3_guards_unchanged() -> None:
    schema = get_delivery_pickup_schema()
    pickup = schema.tables[TABLE_DELIVERY_PICKUP]
    event = schema.tables[TABLE_DELIVERY_PICKUP_EVENT]
    _check(
        sorted((index.name, tuple(index.columns)) for index in pickup.indexes)
        == [
            ("idx_delivery_pickup_checked", ("checked_at", "id")),
            ("idx_delivery_pickup_instance_pending", ("recipient_instance", "pending")),
            ("idx_delivery_pickup_pending_checked", ("pending", "checked_at", "id")),
            ("idx_delivery_pickup_pending_created", ("pending", "created_at", "id")),
            ("idx_delivery_pickup_role_pending", ("role_name", "pending")),
            ("idx_delivery_pickup_session_pending", ("recipient_session", "pending")),
        ],
        "delivery_pickup table declares exactly the six pickup indexes",
    )
    _check(
        set(event.columns) == {"message_id", "version", "evidence"},
        "event table columns are unchanged: message_id, version, evidence",
    )
    _check(event.id_prefix == "dpe", "event table id_prefix is unchanged: dpe")
    _check(schema.version == "1.0.0", "schema version string is unchanged: 1.0.0")


def main() -> int:
    print("=== agent_messaging_plugin pickup_event_index_shape_smoke ===")
    test_t1_event_index_declared()
    test_t2_history_lookup_served_by_index()
    test_t3_guards_unchanged()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    if _failed:
        for label in _failed:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
