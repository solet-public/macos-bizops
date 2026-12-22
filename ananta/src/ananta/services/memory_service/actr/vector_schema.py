"""Dimension-typed memory vector store with a partial HNSW index.

The memory vectors live today in the pgvector plugin's own table, whose ``embedding``
column is an untyped ``vector``. pgvector can build an HNSW index only on a
dimension-typed ``vector(N)`` column, and the declared-schema path cannot reshape an
existing column or declare an expression index, so every recall scans the whole table.
This module declares a fresh table, ``memory_vectors__embeddings``, with the same
columns, a ``vector(N)`` embedding and a partial HNSW index over the live rows. It
follows the session ledger's event vector store
(:func:`ananta.llm.session_ledger.schema.build_session_ledger_event_embeddings_schema`).

The physical name is the namespace plus the pgvector plugin's ``__embeddings`` table
suffix, so the pgvector service serves this namespace by name like any other.
"""

from __future__ import annotations

from typing import Final

from ananta.types.column_types import ColumnType
from ananta.types.schema_types import (
    ColumnDefinition,
    IndexDefinition,
    SchemaDefinition,
    TableSchema,
)

MEMORY_VECTOR_NAMESPACE: Final[str] = "memory_vectors"
TABLE_MEMORY_VECTORS: Final[str] = "embeddings"

# The exact soft-delete predicate the vector search applies, so the planner can
# use the partial index for it.
_LIVE_ROW_PREDICATE: Final[str] = "(is_deleted IS NULL OR is_deleted = 0)"


def _memory_vectors_table(dimension: int) -> TableSchema:
    """The memory vector table: the pgvector plugin's columns with ``embedding`` typed ``vector(dimension)``.

    Standard fields (``id``, ``namespace``, ``created_at``, ``updated_at``,
    ``external_id``, ``name``, ``is_deleted`` and the rest) are injected by
    ``SchemaStandardizer``.
    """
    return TableSchema(
        table_name=TABLE_MEMORY_VECTORS,
        id_prefix="emb",
        description="Memory vector storage with a fixed-dimension embedding and a partial HNSW index over the live rows.",
        columns={
            "embedding": ColumnDefinition(
                type=ColumnType.VECTOR,
                type_params={"dimension": dimension},
                not_null=True,
                description="Vector embedding (native pgvector type), fixed dimension so the HNSW index below can build.",
            ),
            "dimension": ColumnDefinition(
                type=ColumnType.INTEGER,
                not_null=True,
                description="Vector dimension for validation.",
            ),
            "metadata": ColumnDefinition(
                type=ColumnType.TEXT,
                description="JSON metadata associated with the vector.",
            ),
            "distance_metric": ColumnDefinition(
                type=ColumnType.TEXT,
                description="Distance metric (cosine / l2 / inner). Provider default applies when null.",
            ),
        },
        indexes=[
            IndexDefinition(
                name="idx_memory_vectors_hnsw",
                columns=["embedding"],
                using="hnsw",
                column_operator_classes={"embedding": "vector_cosine_ops"},
                index_with_options={"m": 16, "ef_construction": 64},
                where=_LIVE_ROW_PREDICATE,
            ),
        ],
    )


def build_memory_vectors_schema(dimension: int) -> SchemaDefinition:
    """Schema for the dimension-typed memory vector store.

    Appended at boot by ``startup_sequence._initialize_schemas`` with the same
    embedder-resolved dimension as the session ledger's event vector store; the
    dimension is never hardcoded. A dimension change across boots is an operator
    drop-and-recreate, because the diff engine refuses an in-place vector-column
    reshape.
    """
    return SchemaDefinition(
        namespace=MEMORY_VECTOR_NAMESPACE,
        version="1.0.0",
        description="Dimension-typed memory vector store (memory_vectors__embeddings) with a partial HNSW index.",
        tables={TABLE_MEMORY_VECTORS: _memory_vectors_table(dimension)},
    )


__all__ = [
    "MEMORY_VECTOR_NAMESPACE",
    "TABLE_MEMORY_VECTORS",
    "build_memory_vectors_schema",
]
