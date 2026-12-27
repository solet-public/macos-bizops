#!/usr/bin/env python3
"""Offline proof of delivery/session index declarations and pickup guard reads."""

from __future__ import annotations

import re
import sys
from collections import Counter
from collections.abc import Callable
from typing import Any, cast
from unittest.mock import patch

from _real_state_fake import RealShapeState
from ananta.interfaces.state_management_interface import StateManagementInterface
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE
from ananta.llm.agent_messaging.state_results import require_completed
from ananta.types.schema_types import IndexDefinition, TableSchema
from postgres_state_management_plugin.postgres_backend.ddl_renderer import emit_create_index_op

from agent_messaging_plugin.session_lifecycle_verbs import drive_on_delivery

# isort: split
# Load the public lifecycle entry point before its private control module.
from agent_messaging_plugin import session_lifecycle_control as control
from agent_messaging_plugin.delivery_drive import (
    PICKUP_PAGE_LIMIT,
    TABLE_DELIVERY_PICKUP,
    get_delivery_pickup_schema,
)
from agent_messaging_plugin.schema import (
    LIFECYCLE_LIVE,
    TABLE_MANAGED_SESSION,
    TABLE_SESSION_CONTEXT_STATUS_HISTORY,
    TABLE_SESSION_TRANSITION,
    get_managed_session_schema,
    get_session_context_status_history_schema,
    get_session_transition_schema,
)

_NAMESPACE = AGENT_ROLE_BINDING_NAMESPACE
_INSTANCE = "agi-pickup-fixture"
_SESSION = "session-pickup-fixture"

_PICKUP_INDEXES = (
    ("idx_delivery_pickup_pending_checked", ("pending", "checked_at", "id"), "agent_messaging_plugin__delivery_pickup__idx_delivery__f4866197"),
    ("idx_delivery_pickup_pending_created", ("pending", "created_at", "id"), "agent_messaging_plugin__delivery_pickup__idx_delivery__d9206dfd"),
    ("idx_delivery_pickup_checked", ("checked_at", "id"), "agent_messaging_plugin__delivery_pickup__idx_delivery__fdf51a60"),
    ("idx_delivery_pickup_instance_pending", ("recipient_instance", "pending"), "agent_messaging_plugin__delivery_pickup__idx_delivery__80ad3ed1"),
    ("idx_delivery_pickup_session_pending", ("recipient_session", "pending"), "agent_messaging_plugin__delivery_pickup__idx_delivery__2396ac4e"),
    ("idx_delivery_pickup_role_pending", ("role_name", "pending"), "agent_messaging_plugin__delivery_pickup__idx_delivery__4e91f767"),
)
_SESSION_INDEXES = (
    ("idx_managed_session_agent_session", ("agent_session_id",), "agent_messaging_plugin__managed_session__idx_managed_s_4f8ab677"),
    ("idx_managed_session_label_created", ("label", "created_at", "id"), "agent_messaging_plugin__managed_session__idx_managed_s_03250ea5"),
)
_RENDERED_INDEX = re.compile(r'^CREATE INDEX IF NOT EXISTS "([^"]+)" ON "public"\."([^"]+)" \((.+)\)$')

_QUERY_SHAPES = (
    ("CodexPickupStore.pending", TABLE_DELIVERY_PICKUP, ("pending",), "checked_at"),
    ("CodexPickupStore.sweep_page", TABLE_DELIVERY_PICKUP, ("pending",), "created_at"),
    ("CodexPickupStore.readback", TABLE_DELIVERY_PICKUP, (), "checked_at"),
    ("instance pickup", TABLE_DELIVERY_PICKUP, ("recipient_instance", "pending"), "created_at"),
    ("session pickup", TABLE_DELIVERY_PICKUP, ("recipient_session", "pending"), "created_at"),
    ("role pickup", TABLE_DELIVERY_PICKUP, ("role_name", "pending"), "created_at"),
    ("schedule target status", TABLE_MANAGED_SESSION, ("agent_session_id", "is_deleted"), "created_at"),
    ("managed session by label", TABLE_MANAGED_SESSION, ("label", "is_deleted"), "created_at"),
    ("session transition", TABLE_SESSION_TRANSITION, ("agent_instance_id",), "occurred_at"),
    ("session context history", TABLE_SESSION_CONTEXT_STATUS_HISTORY, ("agent_instance_id",), "recorded_at"),
)


def _tables() -> dict[str, TableSchema]:
    return {
        TABLE_DELIVERY_PICKUP: get_delivery_pickup_schema().tables[TABLE_DELIVERY_PICKUP],
        TABLE_MANAGED_SESSION: get_managed_session_schema(),
        TABLE_SESSION_TRANSITION: get_session_transition_schema(),
        TABLE_SESSION_CONTEXT_STATUS_HISTORY: get_session_context_status_history_schema(),
    }


def _check_rendered_index(table: TableSchema, index: IndexDefinition, physical: str, columns: tuple[str, ...]) -> None:
    rendered = emit_create_index_op(_NAMESPACE, table.table_name, index, "public").as_string()
    match = _RENDERED_INDEX.fullmatch(rendered)
    expected = (physical, f"{_NAMESPACE}__{table.table_name}", ", ".join(f'"{column}"' for column in columns))
    assert match and match.groups() == expected, f"{index.name}: expected {expected}, rendered {rendered!r}"


def _check_indexes(
    table: TableSchema,
    expected: tuple[tuple[str, tuple[str, ...], str], ...],
    existing: tuple[tuple[str, tuple[str, ...]], ...] = (),
) -> None:
    actual = Counter((index.name, tuple(index.columns)) for index in table.indexes)
    complete = Counter(existing + tuple((name, columns) for name, columns, _ in expected))
    assert actual == complete, f"{table.table_name}: missing {complete - actual}, extra {actual - complete}"
    by_name = {index.name: index for index in table.indexes}
    for name, columns, physical in expected:
        _check_rendered_index(table, by_name[name], physical, columns)


def test_t1() -> None:
    tables = _tables()
    _check_indexes(tables[TABLE_DELIVERY_PICKUP], _PICKUP_INDEXES)
    _check_indexes(
        tables[TABLE_MANAGED_SESSION],
        _SESSION_INDEXES,
        (("idx_managed_session_state", ("lifecycle_state",)), ("idx_managed_session_local_name", ("local_name",))),
    )


def _leading_columns(table: TableSchema) -> set[str]:
    implicit = {name for name, column in table.columns.items() if column.primary_key or column.unique}
    declared = {index.columns[0] for index in table.indexes if index.columns and index.where is None}
    return implicit | declared | {"id", "external_id"}


def test_t2() -> None:
    tables = _tables()
    leading = {name: _leading_columns(table) for name, table in tables.items()}
    misses = [label for label, table, filters, order in _QUERY_SHAPES if not leading[table].intersection(filters or (order,))]
    assert not misses, f"queries without a leading index column: {misses}"


class _PickupState(RealShapeState):
    def __init__(self) -> None:
        super().__init__()
        self.pickup_reads: list[dict[str, Any]] = []

    def query_state(self, namespace: str, query: dict[str, Any]) -> dict[str, Any]:
        if query["table"] == TABLE_DELIVERY_PICKUP:
            assert namespace == _NAMESPACE
            assert query["limit"] == 1
            self.pickup_reads.append(dict(query["filters"]))
        return super().query_state(namespace, query)

    @staticmethod
    def _match_one(cell: Any, want: Any) -> bool:
        if isinstance(want, list):
            return cell in want
        return RealShapeState._match_one(cell, want)  # noqa: SLF001 -- extend the fake with the production list grammar

    def seed(self, table: str, **record: object) -> None:
        result = self.write_state(_NAMESPACE, {"table": table, "record": record})
        require_completed(result, f"seed {table}")


def _role_probe(state: _PickupState) -> bool:
    return control._route_has_pending_role(  # noqa: SLF001 -- direct probe under test
        cast("StateManagementInterface", state), "agent_instance_id", _INSTANCE, PICKUP_PAGE_LIMIT
    )


def _test_role_probe() -> None:
    state = _PickupState()
    assert not _role_probe(state) and not state.pickup_reads, "zero roles should skip the pickup query"
    for count in range(1, PICKUP_PAGE_LIMIT + 1):
        roles = [f"role-{index}" for index in range(count)]
        state = _PickupState()
        for role in roles:
            state.seed("role_binding", external_id=role, role=role, agent_instance_id=_INSTANCE)
        assert _role_probe(state) == (count == PICKUP_PAGE_LIMIT), f"{count} roles without a pickup"
        expected = [{"pending": True, "role_name": roles}]
        assert state.pickup_reads == expected, f"{count} roles should use one list-valued read: {state.pickup_reads}"
        state.pickup_reads.clear()
        state.seed(TABLE_DELIVERY_PICKUP, external_id="pickup:role", role_name=roles[-1], pending=True)
        assert _role_probe(state), f"pending pickup for the final role of {count}"
        assert state.pickup_reads == expected, f"{count} roles with pickup should use one list-valued read"


def _retained_probe(state: _PickupState, session: str) -> bool:
    return control._has_retained_claude_pickup(  # noqa: SLF001 -- direct probe under test
        cast("StateManagementInterface", state), {"agent_instance_id": _INSTANCE, "agent_session_id": session}
    )


def _test_direct_probes() -> None:
    instance_read = {"pending": True, "recipient_instance": _INSTANCE}
    session_read = {"pending": True, "recipient_session": _SESSION}
    state = _PickupState()
    assert not _retained_probe(state, _SESSION)
    assert state.pickup_reads == [instance_read, session_read]
    state.pickup_reads.clear()
    assert not _retained_probe(state, "")
    assert state.pickup_reads == [instance_read]
    state.pickup_reads.clear()
    state.seed(TABLE_DELIVERY_PICKUP, external_id="pickup:session", recipient_session=_SESSION, pending=True)
    assert _retained_probe(state, _SESSION)
    assert state.pickup_reads == [instance_read, session_read]
    state.pickup_reads.clear()
    state.seed(TABLE_DELIVERY_PICKUP, external_id="pickup:instance", recipient_instance=_INSTANCE, pending=True)
    assert _retained_probe(state, _SESSION)
    assert state.pickup_reads == [instance_read], "an instance hit should skip the session probe"


class _Channel:
    def __init__(self) -> None:
        self.notices: list[str] = []

    def send(self, text: str) -> None:
        self.notices.append(text)


def _test_delivery_callers() -> None:
    fixture = _PickupState()
    fixture.seed(
        TABLE_MANAGED_SESSION,
        external_id="managed:pickup-fixture",
        agent_instance_id=_INSTANCE,
        agent_session_id=_SESSION,
        agent_runtime="claude_code",
        lifecycle_state=LIFECYCLE_LIVE,
    )
    state = cast("StateManagementInterface", fixture)
    drive = control.DeliveryDrive(state, _INSTANCE, _SESSION, "fixture notice", initial_delivery=True)
    channel = _Channel()
    with patch.object(control, "_resolve_driver_channel", return_value=channel):
        assert drive._claim_first_claude_doorbell(), "clear managed row should permit an initial doorbell"  # noqa: SLF001
        assert drive_on_delivery(state, recipient_agent_instance_id=_INSTANCE, sender_label="fixture") == control.DRIVE_DRIVER_SENT
        assert len(channel.notices) == 1
        channel.notices.clear()
        fixture.seed(TABLE_DELIVERY_PICKUP, external_id="pickup:instance", recipient_instance=_INSTANCE, pending=True)
        assert not drive._claim_first_claude_doorbell(), "retained instance pickup should deny an initial doorbell"  # noqa: SLF001
        assert drive_on_delivery(state, recipient_agent_instance_id=_INSTANCE, sender_label="fixture") == control.DRIVE_DRIVER_PENDING
        assert not channel.notices, "durably retained pickup should suppress the ordinary notice"


def test_t3() -> None:
    _test_delivery_callers()
    _test_direct_probes()
    _test_role_probe()


def main() -> int:
    checks: tuple[tuple[str, Callable[[], None]], ...] = (
        ("T1 exact logical and physical indexes", test_t1),
        ("T2 indexed query shapes", test_t2),
        ("T3 pickup probes and real delivery guards", test_t3),
    )
    failed = 0
    for label, check in checks:
        try:
            check()
        except AssertionError as exc:
            print(f"FAIL {label}: {exc}")
            failed += 1
        else:
            print(f"PASS {label}")
    return int(failed != 0)


if __name__ == "__main__":
    sys.exit(main())
