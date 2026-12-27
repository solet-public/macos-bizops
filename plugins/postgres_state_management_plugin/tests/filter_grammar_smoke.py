#!/usr/bin/env python3
"""Live-Postgres behavioral smoke for the #4 ``= ANY`` + is_null filter grammar.

Pins the sanctioned per-value WHERE grammar that
``statement_filters.build_filter_clauses`` compiles and that ``select`` /
``select_ordered`` / ``update`` all share (capability-primitive UNIT A,
2026-06-20). For each ``col: val`` the grammar is:

* scalar value          -> ``col = %s``           (behavior-preserving)
* list / tuple value    -> ``col = ANY(%s)``      (IN-list; empty -> 0 rows)
* ``{"op": "is_null"}`` -> ``col IS NULL``
* ``{"op": "is_not_null"}`` -> ``col IS NOT NULL``
* ``{"op": "lt"|"lte"|"gt"|"gte", "value": X}`` -> ``col <op> %s`` (Gap-A
  AND-range; a missing ``value`` fails loud)
* ``{"op": "json_array_contains", "value": S}`` -> ``(col)::jsonb @> %s::jsonb``
  binding ``json.dumps([S])`` (JSON array membership; a missing, non-str or empty
  ``S``, or one holding U+0000 or a surrogate code point, fails loud before compiling)

Coverage model (surfaced, not silent):

* **Local postgres provider** gets FULL live behavioral coverage — a sandbox
  schema is created in a live local Postgres DB, fixture rows are seeded,
  and the grammar is exercised end-to-end through ``provider.select`` /
  ``select_ordered`` / ``update``.
* **RDS provider** grammar parity is proved here by rendering
  ``statement_filters.build_filter_clauses`` (a function, no DB) byte-identical
  to the postgres provider for every grammar case. Live RDS *behavioral*
  coverage — the RDS provider/txn classes run against LOCAL Postgres, no cloud
  IAM required — lives in ``consolidated_fix_regression_smoke.py``.

``json_array_contains`` cases (chg_20bdc6d2) run first and need no database: the
compiled SQL text and binding, RDS parity, the in-memory matcher over the design's
shape cases (``ordered_query``), and the malformed-value refusals on all three
backends, the in-memory one on an EMPTY table (``parse_ordered_query`` refuses before
any row is read). The live section then reads the same shape cases through
``provider.select`` / ``select_ordered`` and requires the in-memory ids.

Sandboxed via a temporary schema ``example_test_filter_grammar_<random>``; the
cleanup ``DROP SCHEMA CASCADE`` runs in a ``finally`` block so a crash never leaves
the schema behind. The live section runs on a private PostgreSQL when
``PRIVATE_TEST_PG_MANIFEST`` is set (``quality_gates/provision_test_pg.py --exec``),
else on the live DB behind ``FILTER_GRAMMAR_SMOKE=1``, else it is skipped and only
the offline cases count.

Run::

    FILTER_GRAMMAR_SMOKE=1 \\
      .venv/bin/python3 \\
      plugins/postgres_state_management_plugin/tests/filter_grammar_smoke.py
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any, LiteralString, cast

_REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO_ROOT / "ananta" / "src"))
sys.path.insert(
    0,
    str(_REPO_ROOT / "plugins" / "postgres_state_management_plugin" / "src"),
)
sys.path.insert(
    0,
    str(_REPO_ROOT / "plugins" / "rds_postgres_state_management_plugin" / "src"),
)
sys.path.insert(0, str(_REPO_ROOT))

from ananta.services.state_service.ordered_query import (  # noqa: E402
    OrderedQueryError,
    apply_ordered_query_in_memory,
    parse_ordered_query,
)
from ananta.types.column_types import ColumnType  # noqa: E402
from postgres_state_management_plugin.postgres_backend.config import (  # noqa: E402
    PostgresConfig,
)
from postgres_state_management_plugin.postgres_backend.provider import (  # noqa: E402
    PostgresProvider,
)
from postgres_state_management_plugin.postgres_backend.statement_filters import build_filter_clauses as pg_build_filter_clauses  # noqa: E402
from rds_postgres_state_management_plugin.postgres_backend.statement_filters import build_filter_clauses as rds_build_filter_clauses  # noqa: E402

from quality_gates.private_test_pg import MANIFEST_ENV, load_fixture  # noqa: E402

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


_PROFILE_PG_CONFIG = _REPO_ROOT / "profile" / "config" / "plugins" / "postgres_state_management_plugin.json"

_NS = "grammar"
_TABLE = "probe"
_PHYSICAL = f"{_NS}__{_TABLE}"


def _load_pg_config(schema_name: str) -> PostgresConfig:
    raw = json.loads(_PROFILE_PG_CONFIG.read_text(encoding="utf-8"))
    config = PostgresConfig(**raw)
    config.pg_schema = schema_name
    return config


def _create_probe_table(provider: PostgresProvider, schema_name: str) -> None:
    """Create a minimal probe table under the sandbox schema (raw DDL setup)."""
    with provider.get_transactional_connection() as conn, conn.cursor() as cur:
        cur.execute(
            cast(
                LiteralString,
                f'CREATE TABLE "{schema_name}"."{_PHYSICAL}" (id text PRIMARY KEY, grp text NOT NULL, tag text, marker text, is_deleted integer NOT NULL DEFAULT 0, created_at timestamptz NOT NULL, tags_json text)',
            )
        )


# (id, grp, tag, is_deleted, created_at) — created_at distinct so ordering is
# deterministic; tag NULL on r3/r4 exercises the is_null grammar; r5 is
# soft-deleted so select_ordered's is_deleted=0 filter excludes it.
_SEED: tuple[tuple[str, str, str | None, int, str], ...] = (
    ("r1", "A", "x", 0, "2026-01-01T00:00:00Z"),
    ("r2", "B", "y", 0, "2026-01-02T00:00:00Z"),
    ("r3", "C", None, 0, "2026-01-03T00:00:00Z"),
    ("r4", "A", None, 0, "2026-01-04T00:00:00Z"),
    ("r5", "B", "z", 1, "2026-01-05T00:00:00Z"),
)


def _seed_rows(provider: PostgresProvider, schema_name: str) -> None:
    with provider.get_transactional_connection() as conn, conn.cursor() as cur:
        for row_id, grp, tag, is_deleted, created_at in _SEED:
            cur.execute(
                cast(
                    LiteralString,
                    f'INSERT INTO "{schema_name}"."{_PHYSICAL}" (id, grp, tag, is_deleted, created_at) VALUES (%s, %s, %s, %s, %s)',
                ),
                (row_id, grp, tag, is_deleted, created_at),
            )


def _ids(rows: list[dict[str, Any]]) -> set[str]:
    return {str(r["id"]) for r in rows}


def case_scalar_equality(provider: PostgresProvider) -> None:
    rows = provider.select(_NS, _TABLE, conditions={"grp": "A"})
    _check(_ids(rows) == {"r1", "r4"}, f"scalar grp='A' -> {{r1,r4}} (got {_ids(rows)})")


def case_list_any(provider: PostgresProvider) -> None:
    rows = provider.select(_NS, _TABLE, conditions={"grp": ["A", "B"]})
    _check(
        _ids(rows) == {"r1", "r2", "r4", "r5"},
        f"list grp IN [A,B] -> ANY match {{r1,r2,r4,r5}} (got {_ids(rows)})",
    )


def case_empty_list(provider: PostgresProvider) -> None:
    rows = provider.select(_NS, _TABLE, conditions={"grp": []})
    _check(
        rows == [],
        f"empty list grp IN [] -> 0 rows, no SQL error (got {len(rows)} rows)",
    )


def case_is_null(provider: PostgresProvider) -> None:
    rows = provider.select(_NS, _TABLE, conditions={"tag": {"op": "is_null"}})
    _check(_ids(rows) == {"r3", "r4"}, f"tag IS NULL -> {{r3,r4}} (got {_ids(rows)})")


def case_is_not_null(provider: PostgresProvider) -> None:
    rows = provider.select(_NS, _TABLE, conditions={"tag": {"op": "is_not_null"}})
    _check(
        _ids(rows) == {"r1", "r2", "r5"},
        f"tag IS NOT NULL -> {{r1,r2,r5}} (got {_ids(rows)})",
    )


def case_unsupported_op_raises(provider: PostgresProvider) -> None:
    try:
        provider.select(_NS, _TABLE, conditions={"tag": {"op": "like"}})
    except ValueError:
        _check(True, "unsupported op 'like' raises ValueError (fast-fail)")
        return
    _check(False, "unsupported op 'like' did NOT raise (expected ValueError)")


def case_comparison_ops(provider: PostgresProvider) -> None:
    """Gap-A AND-range comparison ops on the timestamptz created_at column."""
    cutoff = "2026-01-03T00:00:00Z"
    rows = provider.select(_NS, _TABLE, conditions={"created_at": {"op": "gte", "value": cutoff}})
    _check(_ids(rows) == {"r3", "r4", "r5"}, f"created_at >= Jan3 -> {{r3,r4,r5}} (got {_ids(rows)})")
    rows = provider.select(_NS, _TABLE, conditions={"created_at": {"op": "gt", "value": cutoff}})
    _check(_ids(rows) == {"r4", "r5"}, f"created_at > Jan3 -> {{r4,r5}} (got {_ids(rows)})")
    rows = provider.select(_NS, _TABLE, conditions={"created_at": {"op": "lt", "value": "2026-01-02T00:00:00Z"}})
    _check(_ids(rows) == {"r1"}, f"created_at < Jan2 -> {{r1}} (got {_ids(rows)})")
    rows = provider.select(_NS, _TABLE, conditions={"created_at": {"op": "lte", "value": "2026-01-02T00:00:00Z"}})
    _check(_ids(rows) == {"r1", "r2"}, f"created_at <= Jan2 -> {{r1,r2}} (got {_ids(rows)})")
    # AND-range + scalar combine: created_at >= Jan2 AND grp = 'A' -> {r4}.
    rows = provider.select(
        _NS,
        _TABLE,
        conditions={"created_at": {"op": "gte", "value": "2026-01-02T00:00:00Z"}, "grp": "A"},
    )
    _check(_ids(rows) == {"r4"}, f"created_at>=Jan2 AND grp=A -> {{r4}} (got {_ids(rows)})")


def case_comparison_missing_value_raises(provider: PostgresProvider) -> None:
    try:
        provider.select(_NS, _TABLE, conditions={"created_at": {"op": "gt"}})
    except ValueError:
        _check(True, "comparison op with no 'value' raises ValueError (fast-fail)")
        return
    _check(False, "comparison op missing 'value' did NOT raise (expected ValueError)")


def case_ordered_comparison_range(provider: PostgresProvider) -> None:
    """select_ordered with an AND-range comparison + is_deleted=0 default."""
    rows = provider.select_ordered(
        _NS,
        _TABLE,
        conditions={"created_at": {"op": "gte", "value": "2026-01-02T00:00:00Z"}},
        order_columns=("created_at", "id"),
        direction="asc",
        limit=10,
    )
    ordered_ids = [str(r["id"]) for r in rows]
    _check(
        ordered_ids == ["r2", "r3", "r4"],
        f"select_ordered created_at>=Jan2 + is_deleted=0 asc -> [r2,r3,r4] (got {ordered_ids}; r5 excluded as soft-deleted)",
    )


def case_ordered_list_with_is_deleted(provider: PostgresProvider) -> None:
    """select_ordered: grp IN [A,B] AND is_deleted=0, ordered by (created_at,id)."""
    rows = provider.select_ordered(
        _NS,
        _TABLE,
        conditions={"grp": ["A", "B"]},
        order_columns=("created_at", "id"),
        direction="asc",
        limit=10,
    )
    ordered_ids = [str(r["id"]) for r in rows]
    _check(
        ordered_ids == ["r1", "r2", "r4"],
        f"select_ordered grp IN [A,B] + is_deleted=0 asc -> [r1,r2,r4] (got {ordered_ids}; r5 excluded as soft-deleted)",
    )


def case_ordered_ledger_shape(provider: PostgresProvider) -> None:
    """The ledger ``id IN (...) AND is_deleted=0`` consumer shape."""
    rows = provider.select_ordered(
        _NS,
        _TABLE,
        conditions={"id": ["r1", "r3", "r5"]},
        order_columns=("created_at", "id"),
        direction="asc",
        limit=10,
    )
    _check(
        _ids(rows) == {"r1", "r3"},
        f"select_ordered id IN [r1,r3,r5] + is_deleted=0 -> {{r1,r3}} (got {_ids(rows)}; r5 deleted)",
    )


def case_update_list_where(provider: PostgresProvider) -> None:
    """update WHERE grp = ANY([A,B]) — the W3 status-set CAS shape."""
    affected = provider.update(_NS, _TABLE, conditions={"grp": ["A", "B"]}, updates={"marker": "g"})
    _check(affected == 4, f"update grp IN [A,B] affects 4 rows (got {affected})")
    rows = provider.select(_NS, _TABLE, conditions={"marker": "g"})
    _check(
        _ids(rows) == {"r1", "r2", "r4", "r5"},
        f"marker='g' landed on {{r1,r2,r4,r5}} (got {_ids(rows)})",
    )


def case_update_is_null_where(provider: PostgresProvider) -> None:
    """update WHERE tag IS NULL — is_null grammar on the update path."""
    affected = provider.update(_NS, _TABLE, conditions={"tag": {"op": "is_null"}}, updates={"marker": "n"})
    _check(affected == 2, f"update tag IS NULL affects 2 rows (got {affected})")
    rows = provider.select(_NS, _TABLE, conditions={"marker": "n"})
    _check(_ids(rows) == {"r3", "r4"}, f"marker='n' landed on {{r3,r4}} (got {_ids(rows)})")


def case_update_scalar_where(provider: PostgresProvider) -> None:
    """update WHERE grp = 'C' — scalar equality unchanged on the update path."""
    affected = provider.update(_NS, _TABLE, conditions={"grp": "C"}, updates={"marker": "c"})
    _check(affected == 1, f"update grp='C' affects 1 row (got {affected})")


def case_update_comparison_where(provider: PostgresProvider) -> None:
    """update WHERE created_at >= X — Gap-A comparison grammar on the update path."""
    affected = provider.update(
        _NS,
        _TABLE,
        conditions={"created_at": {"op": "gte", "value": "2026-01-04T00:00:00Z"}},
        updates={"marker": "r"},
    )
    _check(affected == 2, f"update created_at>=Jan4 affects 2 rows (got {affected})")
    rows = provider.select(_NS, _TABLE, conditions={"marker": "r"})
    _check(_ids(rows) == {"r4", "r5"}, f"marker='r' landed on {{r4,r5}} (got {_ids(rows)})")


_PARITY_CASES: tuple[dict[str, Any], ...] = (
    {"grp": "A"},
    {"grp": ["A", "B"]},
    {"grp": []},
    {"tag": {"op": "is_null"}},
    {"tag": {"op": "is_not_null"}},
    {"id": ["r1", "r3"], "is_deleted": 0},
    {"a": "scalar", "b": ["x", "y", "z"], "c": {"op": "is_null"}},
    # Gap-A comparison ops — all four operators + a combined range/scalar mix.
    {"created_at": {"op": "lt", "value": "2026-01-02T00:00:00Z"}},
    {"created_at": {"op": "lte", "value": "2026-01-02T00:00:00Z"}},
    {"seq": {"op": "gt", "value": 5}},
    {"seq": {"op": "gte", "value": 5}},
    {"called_at": {"op": "gte", "value": "2026-01-01T00:00:00Z"}, "grp": "A", "is_deleted": 0},
)


def case_rds_grammar_parity(provider: PostgresProvider) -> None:
    """Prove RDS ``build_filter_clauses`` is byte-identical to postgres.

    Both helpers are staticmethods, so no DB is required to build the clauses;
    they are rendered to text via the live postgres connection (an AdaptContext)
    purely to compare SQL strings. Any drift between the two lockstep
    implementations fails here.
    """
    with provider.get_connection() as conn:
        for conditions in _PARITY_CASES:
            pg_clauses, pg_params = pg_build_filter_clauses(conditions)
            rds_clauses, rds_params = rds_build_filter_clauses(conditions)
            pg_rendered = [c.as_string(conn) for c in pg_clauses]
            rds_rendered = [c.as_string(conn) for c in rds_clauses]
            _check(
                pg_rendered == rds_rendered and pg_params == rds_params,
                f"RDS parity for {conditions!r}: SQL+params identical (pg={pg_rendered}/{pg_params} rds={rds_rendered}/{rds_params})",
            )


# json_array_contains shape cases (design rev 4 section 5, G5): (id, tags_json cell).
_JSON_TABLE = "json_probe"
_JSON_CELLS: tuple[tuple[str, str | None], ...] = (
    ("m01", '["kb:a", "x"]'),
    ("m02", '["kb:ab"]'),
    ("m03", '["kb:a", "kb:a"]'),
    ("m04", '["caf\\u00e9"]'),
    ("m05", '["café"]'),
    ("m06", "[]"),
    ("m07", '[["kb:a"]]'),
    ("m08", "[7]"),
    ("m09", '["7"]'),
    ("m10", None),
    ("m11", "null"),
    ("m12", '"kb:a"'),
    ("m13", '{"kb:a": 1}'),
    ("m14", '["\\\\u0000"]'),
    ("m15", '["😀"]'),
)
# (lookup value, ids that hold it) — the same answer on every backend.
_JSON_EXPECTED: tuple[tuple[str, frozenset[str]], ...] = (
    ("kb:a", frozenset({"m01", "m03"})),
    ("kb:ab", frozenset({"m02"})),
    ("café", frozenset({"m04", "m05"})),
    ("7", frozenset({"m09"})),
    ("\\u0000", frozenset({"m14"})),
    ("😀", frozenset({"m15"})),
    ("absent", frozenset()),
)
# Malformed lookup values: every backend refuses them before compiling or reading.
_JSON_MALFORMED: tuple[tuple[str, dict[str, Any]], ...] = (
    ("missing value", {"op": "json_array_contains"}),
    ("non-str value", {"op": "json_array_contains", "value": 7}),
    ("empty value", {"op": "json_array_contains", "value": ""}),
    ("U+0000", {"op": "json_array_contains", "value": "a\x00"}),
    ("lone surrogate", {"op": "json_array_contains", "value": "\ud800"}),
    ("surrogate pair", {"op": "json_array_contains", "value": "\ud83d\ude00"}),
)


def _json_records() -> list[dict[str, object]]:
    return [{"id": row_id, "tags_json": cell, "is_deleted": 0, "created_at": f"2026-01-01T00:00:{index:02d}Z"} for index, (row_id, cell) in enumerate(_JSON_CELLS)]


def _contains(value: object) -> dict[str, object]:
    return {"op": "json_array_contains", "value": value}


def _in_memory_ids(records: list[dict[str, object]], spec: dict[str, Any]) -> set[str]:
    query = parse_ordered_query(
        {
            "table": _JSON_TABLE,
            "filters": {"tags_json": spec},
            "order_by": [["created_at", "asc"], ["id", "asc"]],
            "limit": 100,
        },
    )
    return {str(row["id"]) for row in apply_ordered_query_in_memory(records, query)}


def _refusing_backends(spec: dict[str, Any]) -> list[str]:
    """The backends that refuse ``spec`` before compiling (postgres, RDS) or before reading (in-memory, empty table)."""
    refusals: list[str] = []
    for name, build_filter_clauses in (("postgres", pg_build_filter_clauses), ("rds", rds_build_filter_clauses)):
        try:
            build_filter_clauses({"tags": spec})
        except ValueError:
            refusals.append(name)
    try:
        _in_memory_ids([], spec)
    except OrderedQueryError:
        refusals.append("in-memory, empty table")
    return refusals


def case_json_array_contains_offline() -> None:
    """SQL text, RDS parity, in-memory shape cases and refusals on all three backends; no DB."""
    conditions = {"tags": {"op": "json_array_contains", "value": "kb:a"}}
    pg_clauses, pg_params = pg_build_filter_clauses(conditions)
    rds_clauses, rds_params = rds_build_filter_clauses(conditions)
    pg_text = [clause.as_string(None) for clause in pg_clauses]
    _check(
        pg_text == ['("tags")::jsonb @> %s::jsonb'] and pg_params == ['["kb:a"]'],
        f"json_array_contains compiles to (col)::jsonb @> %s::jsonb binding json.dumps([value]) (got {pg_text}/{pg_params})",
    )
    _check(
        [clause.as_string(None) for clause in rds_clauses] == pg_text and rds_params == pg_params,
        "RDS json_array_contains SQL+params identical to postgres",
    )
    records = _json_records()
    for value, expected in _JSON_EXPECTED:
        got = _in_memory_ids(records, _contains(value))
        _check(got == set(expected), f"in-memory json_array_contains {value!r} -> {sorted(expected)} (got {sorted(got)})")
    for label, spec in _JSON_MALFORMED:
        refusals = _refusing_backends(spec)
        _check(
            refusals == ["postgres", "rds", "in-memory, empty table"],
            f"json_array_contains {label} is refused by every backend before compiling or reading (got {refusals})",
        )
    for cell in ("", "not json"):
        try:
            _in_memory_ids([{"id": "bad", "tags_json": cell, "is_deleted": 0, "created_at": "2026-01-01T00:00:00Z"}], _contains("kb:a"))
        except ValueError:
            _check(True, f"in-memory json_array_contains raises on invalid JSON text {cell!r}, as 22P02 does")
            continue
        _check(False, f"in-memory json_array_contains did NOT raise on invalid JSON text {cell!r}")


def case_json_array_contains_live(provider: PostgresProvider) -> None:
    """The same shape cases through the real provider: ids equal the in-memory answer."""
    provider.tables.create_table(
        _NS,
        _JSON_TABLE,
        {"id": "TEXT PRIMARY KEY", "tags_json": ColumnType.TEXT, "is_deleted": ColumnType.INTEGER, "created_at": ColumnType.TEXT},
    )
    records = _json_records()
    for record in records:
        provider.insert(_NS, _JSON_TABLE, dict(record))
    for value, expected in _JSON_EXPECTED:
        conditions: dict[str, Any] = {"tags_json": _contains(value)}
        selected = _ids(provider.select(_NS, _JSON_TABLE, conditions=conditions))
        ordered = _ids(provider.select_ordered(_NS, _JSON_TABLE, conditions=conditions, order_columns=("created_at", "id"), direction="asc", limit=100))
        _check(
            selected == set(expected) == ordered == _in_memory_ids(records, _contains(value)),
            f"postgres json_array_contains {value!r} -> {sorted(expected)} on select and select_ordered, equal to in-memory (got {sorted(selected)}/{sorted(ordered)})",
        )
    provider.update(_NS, _TABLE, conditions={"id": "r1"}, updates={"tags_json": "not json"})
    try:
        provider.select(_NS, _TABLE, conditions={"tags_json": {"op": "json_array_contains", "value": "kb:a"}})
    except Exception as error:  # psycopg.errors.InvalidTextRepresentation; the smoke imports no driver
        _check(getattr(error, "sqlstate", None) == "22P02", f"postgres raises 22P02 scanning invalid JSON tags text (got {getattr(error, 'sqlstate', None)})")
    else:
        _check(False, "postgres did NOT raise scanning invalid JSON tags text")


def _private_pg_config(schema_name: str) -> PostgresConfig:
    connection = dict(load_fixture("ledger_ingest").connection_config(schema_name))
    return PostgresConfig(**connection)  # pyright: ignore[reportArgumentType]


def _drop_schema(provider: PostgresProvider, schema_name: str) -> None:
    with provider.get_transactional_connection() as conn, conn.cursor() as cur:
        cur.execute(cast(LiteralString, f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))


def _report() -> int:
    print()
    print(f"PASSED: {_passed}")
    print(f"FAILED: {len(_failed)}")
    for label in _failed:
        print(f"  - {label}")
    return 1 if _failed else 0


def main() -> int:
    case_json_array_contains_offline()
    schema_name = f"example_test_filter_grammar_{secrets.token_hex(4)}"
    if os.environ.get(MANIFEST_ENV):
        config = _private_pg_config(schema_name)
    elif os.environ.get("FILTER_GRAMMAR_SMOKE") == "1":
        config = _load_pg_config(schema_name)
    else:
        print(
            "  SKIP  live section: neither PRIVATE_TEST_PG_MANIFEST nor FILTER_GRAMMAR_SMOKE=1; it creates and drops a sandbox schema.",
        )
        return _report()
    provider = PostgresProvider(config)
    provider.initialize()  # creates the sandbox schema + trigger fn
    try:
        _create_probe_table(provider, schema_name)
        _seed_rows(provider, schema_name)
        # Read-only grammar cases first.
        case_scalar_equality(provider)
        case_list_any(provider)
        case_empty_list(provider)
        case_is_null(provider)
        case_is_not_null(provider)
        case_unsupported_op_raises(provider)
        case_comparison_ops(provider)
        case_comparison_missing_value_raises(provider)
        case_ordered_list_with_is_deleted(provider)
        case_ordered_ledger_shape(provider)
        case_ordered_comparison_range(provider)
        # RDS composition-parity (no mutation).
        case_rds_grammar_parity(provider)
        # Mutating update cases last.
        case_update_list_where(provider)
        case_update_is_null_where(provider)
        case_update_scalar_where(provider)
        case_update_comparison_where(provider)
        case_json_array_contains_live(provider)
    finally:
        _drop_schema(provider, schema_name)
    return _report()


if __name__ == "__main__":
    sys.exit(main())
