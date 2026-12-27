#!/usr/bin/env python3
"""Smoke test: the session-ledger lookups have a declared index they can use.

Static query-shape check (no database, no statement counts). It reads the
DECLARED schema and asserts that hot lookups are backed by an index
whose leading columns match the lookup's equality filters:

* T1 — cursor lookup. ``read_cursor`` (polling_driver.py, filters on
  source_id, cursor_scope, scope_key, is_deleted) and ``write_cursor``'s
  existence check use the cursor table. The table's only indexes are the two
  PARTIAL unique indexes, which the planner cannot use while cursor_scope is a
  bound parameter. A non-partial index led by (source_id, cursor_scope,
  scope_key) must exist.
* T1 — last-poll maximum. ``usage_last_poll_at`` (read.py, max finished_at
  where source_id, status, is_deleted) reads import_batch. A non-partial index
  with exactly the columns (source_id, status, finished_at) must exist.
* T2 — guard. The two partial unique cursor indexes stay declared unchanged,
  so the one-cursor-per-scope integrity guard is not weakened.
* Session identity lookups use a plain external-ID/vendor index and a
  non-null vendor-label index.

Run:
    .venv/bin/python3 ananta/tests/llm/session_ledger/ledger_lookup_index_shape_smoke.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from ananta.llm.session_ledger.schema import (  # noqa: E402
    TABLE_IMPORT_BATCH,
    TABLE_SESSION,
    TABLE_SOURCE_CURSOR,
    get_session_ledger_schema,
)
from ananta.types.schema_types import IndexDefinition  # noqa: E402

_CURSOR_LOOKUP_COLUMNS = ["source_id", "cursor_scope", "scope_key"]
_LAST_POLL_COLUMNS = ["source_id", "status", "finished_at"]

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


def _index_named(indexes: list[IndexDefinition], name: str) -> IndexDefinition | None:
    return next((idx for idx in indexes if idx.name == name), None)


def _non_partial_led_by(indexes: list[IndexDefinition], leading: list[str]) -> list[IndexDefinition]:
    return [idx for idx in indexes if idx.where is None and list(idx.columns[: len(leading)]) == leading]


def test_cursor_lookup_has_non_partial_index() -> None:
    schema = get_session_ledger_schema()
    indexes = schema.tables[TABLE_SOURCE_CURSOR].indexes
    matches = _non_partial_led_by(indexes, _CURSOR_LOOKUP_COLUMNS)
    _check(
        bool(matches),
        "source_cursor has a non-partial index led by (source_id, cursor_scope, scope_key) for read_cursor and write_cursor",
    )


def test_last_poll_read_has_exact_index() -> None:
    schema = get_session_ledger_schema()
    indexes = schema.tables[TABLE_IMPORT_BATCH].indexes
    exact = [idx for idx in indexes if idx.where is None and list(idx.columns) == _LAST_POLL_COLUMNS]
    _check(
        bool(exact),
        "import_batch has a non-partial index on exactly (source_id, status, finished_at) for usage_last_poll_at",
    )


def test_partial_unique_cursor_indexes_unchanged() -> None:
    schema = get_session_ledger_schema()
    indexes = schema.tables[TABLE_SOURCE_CURSOR].indexes
    event_read = _index_named(indexes, "idx_cursor_event_read_unique")
    discovery = _index_named(indexes, "idx_cursor_discovery_unique")
    _check(
        event_read is not None and event_read.unique and list(event_read.columns) == ["source_id", "cursor_scope", "scope_key"] and event_read.where == "cursor_scope = 'event_read'",
        "idx_cursor_event_read_unique is still the partial unique index on event_read (integrity guard unchanged)",
    )
    _check(
        discovery is not None and discovery.unique and list(discovery.columns) == ["source_id", "cursor_scope"] and discovery.where == "cursor_scope = 'discovery'",
        "idx_cursor_discovery_unique is still the partial unique index on discovery (integrity guard unchanged)",
    )


def test_session_identity_lookup_indexes() -> None:
    indexes = get_session_ledger_schema().tables[TABLE_SESSION].indexes
    external = _index_named(indexes, "idx_session_external_id_vendor")
    label = _index_named(indexes, "idx_session_vendor_session_label")
    _check(
        external is not None and list(external.columns) == ["external_session_id", "vendor"] and external.where is None and not external.unique,
        "session has a plain index on exactly (external_session_id, vendor)",
    )
    _check(
        label is not None and list(label.columns) == ["vendor_session_label"] and label.where == "vendor_session_label IS NOT NULL" and not label.unique,
        "session has a non-null index on exactly (vendor_session_label)",
    )


def main() -> int:
    print("=== session_ledger ledger_lookup_index_shape_smoke ===")
    test_cursor_lookup_has_non_partial_index()
    test_last_poll_read_has_exact_index()
    test_partial_unique_cursor_indexes_unchanged()
    test_session_identity_lookup_indexes()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    if _failed:
        for label in _failed:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
