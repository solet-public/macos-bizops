"""Compare statement text and bound values against the unsplit provider."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from postgres_state_management_plugin.postgres_backend.config import PostgresConfig
from postgres_state_management_plugin.postgres_backend.provider import PostgresProvider

BASELINE = Path(__file__).with_name("provider_statements_expected.json")


def rendered(statement: Any, params: list[Any]) -> list[str]:
    return [statement.as_string(None), repr(params)]


def case_statements(provider: PostgresProvider, index: int, filters: dict[str, Any]) -> dict[str, list[str]]:
    namespace, table = "fixture", "leases"
    scope = (namespace, table)
    row = {"id": f"lease-{index}", "payload": [index, {"name": "fixture"}]}
    now = datetime(2026, 12, 23, 6, index, tzinfo=UTC)
    op, column = (("count", None), ("max", "sequence"), ("min", "lease_until"))[index]
    statements = provider.statements
    result = {
        "insert": rendered(*statements.build_insert_sql(*scope, row)),
        "update": rendered(*statements.build_update_sql(*scope, filters, {"payload": row["payload"]})),
        "select": rendered(*statements.build_select_sql(*scope, filters, 7 if index else None)),
        "increment": rendered(*statements.build_increment_returning(*scope, filters, "sequence", index + 1)),
        "lease": rendered(*statements.build_acquire_lease_returning(*scope, filters, "lease_until", now, {"lease_until": now, "payload": row["payload"]})),
        "aggregate": rendered(*statements.build_aggregate_query(*scope, op, column, filters)),
        "delete": rendered(*statements.build_delete_sql(*scope, filters, soft_delete=index != 1)),
    }
    cursor = MagicMock()
    cursor.fetchone.return_value = {"id": row["id"]}
    cursor.fetchall.return_value = []
    with patch.object(provider, "get_connection") as get_connection:
        get_connection.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cursor
        order = ("sequence", "id")
        direction = "desc" if index == 1 else "asc"
        after = (index, row["id"]) if index else None
        result["select_ordered"] = rendered(*statements.build_select_ordered_sql(*scope, filters, order, direction, 7, after, include_deleted=index == 2))

        conflict = ["id", "payload"] if index else ["id"]
        provider.upsert(*scope, row, conflict)
        cursor.execute.assert_called_once()
        result["upsert"] = rendered(*cursor.execute.call_args.args)
        cursor.execute.reset_mock()

        predicate = (None, [{"column": "is_deleted", "op": "eq", "value": 0}], [{"column": "lease_until", "op": "is_not_null"}])[index]
        provider.upsert_conditional(*scope, row, conflict, predicate)
        cursor.execute.assert_called_once()
        result["upsert_conditional"] = rendered(*cursor.execute.call_args.args)
    return result


def snapshot() -> list[dict[str, list[str]]]:
    provider = PostgresProvider(PostgresConfig(database="fixture", schema="statement fixture"))
    filters = (
        {"id": "lease-0"},
        {"sequence": [1, 2], "lease_until": None},
        {"sequence": {"op": "gte", "value": 2}, "lease_until": {"op": "is_not_null"}},
    )
    return [case_statements(provider, index, condition) for index, condition in enumerate(filters)]


if __name__ == "__main__":
    expected = json.loads(BASELINE.read_text())
    actual = snapshot()
    assert len(expected) == len(actual)
    for index, case in enumerate(actual):
        assert case.keys() == expected[index].keys()
        for operation, statement in case.items():
            assert statement == expected[index][operation], (index, operation, statement, expected[index][operation])
    print(f"PASS {len(actual)} cases across {len(actual[0])} statement paths")
