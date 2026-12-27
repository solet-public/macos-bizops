#!/usr/bin/env python3
"""Offline smoke for the dimension-typed memory vector table and its partial HNSW index.

Problem prb_dc3ccd84: every memory recall reads the whole untyped-``vector`` embeddings table,
which pgvector cannot index. Lane 1 declares a fresh table, ``memory_vectors__embeddings``,
whose ``embedding`` column is ``vector(N)`` (N from the embedder at boot) with a partial HNSW
index on the live rows. Nothing reads or writes it yet.

T1 the declaration's namespace, table and four columns, for two dimensions.
T2 its single index, field by field, including the exact partial predicate text.
T3 the DDL the platform renderer's public entry (``emit_create_table_ops``) produces from the
   standardized declaration: ``vector(768)``, ``USING hnsw``, the operator class, the build
   options and the predicate.
T4 ``diff_schema`` from an empty snapshot yields the create-table and create-index ops.
T5 ``startup_sequence._initialize_schemas`` hands the schema manager the new namespace once,
   at the embedder-resolved dimension.
T6 the columns equal the ones the pgvector plugin declares for the table it writes, apart from
   the embedding dimension.

Run from the repository root: ``.venv/bin/python3 plugins/actr_memory_plugin/tests/memory_vectors_schema_smoke.py``.
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
for source in (
    "ananta/src",
    "plugins/postgres_state_management_plugin/src",
    "plugins/pgvector_service_plugin/src",
):
    sys.path.insert(0, str(ROOT / source))

from ananta.core.orchestration import startup_sequence  # noqa: E402
from ananta.services.memory_service.actr.vector_schema import (  # noqa: E402
    MEMORY_VECTOR_NAMESPACE,
    TABLE_MEMORY_VECTORS,
    build_memory_vectors_schema,
)
from ananta.types.column_types import ColumnType  # noqa: E402
from ananta.types.schema_standardizer import SchemaStandardizer  # noqa: E402
from ananta.types.schema_types import ColumnDefinition, SchemaDefinition  # noqa: E402
from pgvector_service_plugin.plugin import PGVectorServicePlugin  # noqa: E402
from postgres_state_management_plugin.postgres_backend.ddl_renderer import emit_create_table_ops  # noqa: E402
from postgres_state_management_plugin.postgres_backend.schema_diff import diff_schema  # noqa: E402

LIVE_ROW_PREDICATE = "(is_deleted IS NULL OR is_deleted = 0)"
INDEX_NAME = "idx_memory_vectors_hnsw"
PG_SCHEMA = "example"
DIMENSION = 768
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


def _standardized(dimension: int) -> SchemaDefinition:
    return SchemaStandardizer().standardize_schema(build_memory_vectors_schema(dimension))


def test_t1_table_and_columns() -> None:
    print("T1 namespace, table and columns")
    for dimension in (768, 1024):
        schema = build_memory_vectors_schema(dimension)
        _check(schema.namespace == "memory_vectors" == MEMORY_VECTOR_NAMESPACE, f"[{dimension}] namespace is memory_vectors")
        _check(list(schema.tables) == ["embeddings"] and TABLE_MEMORY_VECTORS == "embeddings", f"[{dimension}] exactly one table, 'embeddings'")
        table = schema.tables[TABLE_MEMORY_VECTORS]
        _check(table.table_name == "embeddings" and table.id_prefix == "emb", f"[{dimension}] table_name embeddings, id_prefix emb")
        _check(set(table.columns) == {"embedding", "dimension", "metadata", "distance_metric"}, f"[{dimension}] the four declared columns; got {sorted(table.columns)}")
        embedding = table.columns["embedding"]
        _check(
            embedding.type == ColumnType.VECTOR and embedding.type_params == {"dimension": dimension} and embedding.not_null,
            f"[{dimension}] embedding is VECTOR, type_params {{'dimension': {dimension}}}, not_null",
        )
        _check(table.columns["dimension"].type == ColumnType.INTEGER and table.columns["dimension"].not_null, f"[{dimension}] dimension is INTEGER not_null")
        for name in ("metadata", "distance_metric"):
            column = table.columns[name]
            _check(column.type == ColumnType.TEXT and not column.not_null, f"[{dimension}] {name} is nullable TEXT")


def test_t2_partial_hnsw_index() -> None:
    print("T2 the partial HNSW index")
    indexes = build_memory_vectors_schema(DIMENSION).tables[TABLE_MEMORY_VECTORS].indexes
    _check(len(indexes) == 1, f"exactly one index; got {len(indexes)}")
    if not indexes:
        return
    index = indexes[0]
    _check(index.name == INDEX_NAME, f"name {INDEX_NAME}; got {index.name!r}")
    _check(index.columns == ["embedding"], f"columns ['embedding']; got {index.columns!r}")
    _check(index.using == "hnsw", f"using hnsw; got {index.using!r}")
    _check(index.column_operator_classes == {"embedding": "vector_cosine_ops"}, f"operator class vector_cosine_ops; got {index.column_operator_classes!r}")
    _check(index.index_with_options == {"m": 16, "ef_construction": 64}, f"with m 16, ef_construction 64; got {index.index_with_options!r}")
    _check(index.where == LIVE_ROW_PREDICATE, f"where is exactly {LIVE_ROW_PREDICATE!r}; got {index.where!r}")
    _check(not index.unique, "not unique")


def _check_table_statement(rendered: list[str]) -> None:
    tables = [s for s in rendered if s.startswith("CREATE TABLE")]
    _check(len(tables) == 1, f"one table statement; got {len(tables)}")
    statement = tables[0] if tables else ""
    _check(f'"{PG_SCHEMA}"."memory_vectors__embeddings"' in statement, "the table statement names memory_vectors__embeddings")
    _check('"embedding" vector(768)' in statement, "the table statement types embedding as vector(768)")
    _check('"is_deleted"' in statement, "the table statement carries the standard is_deleted column the predicate reads")


def _check_index_statement(rendered: list[str]) -> None:
    indexes = [s for s in rendered if s.startswith("CREATE INDEX")]
    _check(len(indexes) == 1, f"one index statement; got {len(indexes)}")
    statement = indexes[0] if indexes else ""
    _check(f'"memory_vectors__embeddings__{INDEX_NAME}"' in statement, "physical index name memory_vectors__embeddings__idx_memory_vectors_hnsw")
    _check(" USING hnsw " in statement, "the index statement uses the hnsw method")
    _check('("embedding" vector_cosine_ops)' in statement, "the index statement applies vector_cosine_ops to embedding")
    _check("WITH (m = 16, ef_construction = 64)" in statement, "the index statement sets m 16 and ef_construction 64")
    _check(statement.endswith(f" WHERE {LIVE_ROW_PREDICATE}"), f"the index statement ends with the predicate {LIVE_ROW_PREDICATE}")


def test_t3_rendered_ddl() -> None:
    print("T3 the platform renderer's DDL (emit_create_table_ops)")
    table = _standardized(DIMENSION).tables[TABLE_MEMORY_VECTORS]
    rendered = [op.as_string() for op in emit_create_table_ops(MEMORY_VECTOR_NAMESPACE, table, PG_SCHEMA)]
    for statement in rendered:
        print(f"    {statement}")
    _check_table_statement(rendered)
    _check_index_statement(rendered)


def test_t4_diff_from_empty() -> None:
    print("T4 diff_schema from an empty snapshot")
    declared = _standardized(DIMENSION)
    empty = SchemaDefinition(namespace=MEMORY_VECTOR_NAMESPACE, tables={})
    try:
        ops = [op.as_string() for op in diff_schema(namespace=MEMORY_VECTOR_NAMESPACE, current=empty, declared=declared, mode="update", schema_name=PG_SCHEMA)]
    except Exception as exc:  # noqa: BLE001 -- a raise is the failure this test reports
        _check(False, f"diff_schema does not raise; raised {type(exc).__name__}: {exc}")
        return
    _check(any(op.startswith("CREATE TABLE") and "memory_vectors__embeddings" in op for op in ops), "diff emits CREATE TABLE memory_vectors__embeddings")
    _check(
        any(op.startswith("CREATE INDEX") and "USING hnsw" in op and op.endswith(f"WHERE {LIVE_ROW_PREDICATE}") for op in ops),
        "diff emits the partial HNSW CREATE INDEX",
    )


def _shape(column: ColumnDefinition) -> ColumnDefinition:
    """The column with its free-text description cleared, for a shape comparison."""
    return replace(column, description=None)


class _RecordingSchemaManager:
    """Stands in for SchemaManager: records the schema list startup hands it."""

    received: list[list[SchemaDefinition]] = []

    def __init__(self, state_service: object, plugin_schema_service: object) -> None:
        del state_service, plugin_schema_service

    def initialize_schemas(self, schemas: list[SchemaDefinition]) -> None:
        _RecordingSchemaManager.received.append(list(schemas))


def test_t5_startup_appends_once() -> None:
    print("T5 startup_sequence._initialize_schemas")
    orch: Any = SimpleNamespace(
        plugin_manager=SimpleNamespace(plugins={}),
        get_service=lambda name: object(),
        state_service=SimpleNamespace(fields=SimpleNamespace(set_schema_manager=lambda manager: None)),
    )
    _RecordingSchemaManager.received.clear()
    with (
        patch.object(startup_sequence, "_resolve_embedding_dimensions", return_value=DIMENSION),
        patch("ananta.services.schema_manager.SchemaManager", _RecordingSchemaManager),
    ):
        startup_sequence._initialize_schemas(orch)  # noqa: SLF001 -- the boot step under test
    _check(len(_RecordingSchemaManager.received) == 1, "schema manager initialised once")
    schemas = _RecordingSchemaManager.received[0] if _RecordingSchemaManager.received else []
    memory = [s for s in schemas if s.namespace == MEMORY_VECTOR_NAMESPACE]
    _check(len(memory) == 1, f"namespace memory_vectors appears exactly once; got {len(memory)}")
    if memory:
        embedding = memory[0].tables[TABLE_MEMORY_VECTORS].columns["embedding"]
        _check(embedding.type_params == {"dimension": DIMENSION}, "it carries the embedder-resolved dimension")
    ledger = [s for s in schemas if s.namespace == "session_ledger_event"]
    _check(len(ledger) == 1, "the event-embeddings schema is still appended once beside it")


def test_t6_columns_match_pgvector_plugin() -> None:
    print("T6 columns equal the pgvector plugin's table")
    plugin_schemas = PGVectorServicePlugin().get_schema_definitions()
    plugin_table = SchemaStandardizer().standardize_schema(plugin_schemas[0]).tables["embeddings"]
    memory_table = _standardized(DIMENSION).tables[TABLE_MEMORY_VECTORS]
    _check(set(plugin_table.columns) == set(memory_table.columns), f"same column names; symmetric difference {sorted(set(plugin_table.columns) ^ set(memory_table.columns))}")
    shared = plugin_table.columns.keys() & memory_table.columns.keys()
    differing = sorted(name for name in shared if _shape(plugin_table.columns[name]) != _shape(memory_table.columns[name]))
    _check(differing == ["embedding"], f"apart from descriptions, only the embedding column differs; got {differing}")
    if "embedding" in shared:
        plugin_embedding = replace(plugin_table.columns["embedding"], description=None, type_params={})
        memory_embedding = replace(memory_table.columns["embedding"], description=None, type_params={})
        _check(
            plugin_embedding == memory_embedding and memory_table.columns["embedding"].type_params == {"dimension": DIMENSION},
            "the embedding difference is only its type_params dimension",
        )


def main() -> int:
    test_t1_table_and_columns()
    test_t2_partial_hnsw_index()
    test_t3_rendered_ddl()
    test_t4_diff_from_empty()
    test_t5_startup_appends_once()
    test_t6_columns_match_pgvector_plugin()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
