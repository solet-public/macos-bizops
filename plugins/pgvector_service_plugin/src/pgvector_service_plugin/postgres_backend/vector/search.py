"""Similarity-search machinery for the pgvector provider.

Extracted from ``PGVectorProvider`` — which had grown to the coherence-bounded
god-class LOC limit — into pure module functions over
``(connection, schema_name, query params)``. The provider's
``search_similar`` is now a thin delegator over :func:`run_similarity_search`.
Keeping these as free functions (rather than a mixin) makes the query
composition + row parsing directly unit-testable without constructing a
provider. Identical in both pgvector twins.

NOTE: :func:`run_similarity_search` runs its one raw statement on a connection
from the provider's own pool (the search pool, whose session settings it needs,
or the default pool) — pre-existing search-path debt, moved off the state
service's ``execute_sql``, NOT migrated onto a state-interface primitive.
"""

from __future__ import annotations

import json
import logging
from contextlib import AbstractContextManager
from datetime import date
from typing import Any, Protocol, cast

from .constants import (
    COLUMN_CREATED_AT,
    COLUMN_DIMENSION,
    COLUMN_DISTANCE,
    COLUMN_DISTANCE_METRIC,
    COLUMN_EMBEDDING,
    COLUMN_EXTERNAL_ID,
    COLUMN_ID,
    COLUMN_IS_DELETED,
    COLUMN_METADATA,
    COLUMN_NAMESPACE,
    COLUMN_UPDATED_AT,
    DELETED_FLAG_ACTIVE,
    KEY_COUNT,
    KEY_NAMESPACES_SEARCHED,
    KEY_RESULTS,
    TABLE_SUFFIX,
    DistanceMetric,
)
from .utils import format_vector_literal, get_distance_operator, qualified_table

logger = logging.getLogger(__name__)


class _Rows(Protocol):
    def fetchall(self) -> list[Any]: ...


class SearchConnection(Protocol):
    """The one call the search makes on a psycopg connection."""

    def execute(self, query: Any, params: Any, /) -> _Rows: ...


def validate_search_params(
    namespaces: list[str],
    query_vector: list[float],
    top_k: int,
    distance_metric: DistanceMetric,
) -> None:
    if not namespaces:
        raise ValueError("namespaces list cannot be empty")

    if not isinstance(namespaces, list):  # type: ignore[reportUnnecessaryIsInstance]
        raise TypeError(f"namespaces must be a list, got {type(namespaces).__name__}")

    if not all(isinstance(ns, str) for ns in namespaces):  # type: ignore[reportUnnecessaryIsInstance]
        raise TypeError("All namespaces must be strings")

    if not isinstance(distance_metric, DistanceMetric):  # type: ignore[reportUnnecessaryIsInstance]
        raise TypeError(f"distance_metric must be DistanceMetric enum, got {type(distance_metric).__name__}")

    if not query_vector:
        raise ValueError("query_vector cannot be empty")

    if top_k <= 0:
        raise ValueError(f"top_k must be positive, got {top_k}")


def build_search_query(
    schema_name: str,
    namespaces: list[str],
    query_vector: list[float],
    top_k: int,
    filters: dict[str, Any] | None,
    distance_metric: DistanceMetric,
) -> tuple[str, list[Any]]:
    operator = get_distance_operator(distance_metric)
    vector_literal = format_vector_literal(query_vector)
    table_name = qualified_table(schema_name, f"{namespaces[0]}{TABLE_SUFFIX}")

    query = (
        f"SELECT {COLUMN_ID}, {COLUMN_NAMESPACE}, {COLUMN_DIMENSION}, "
        f"{COLUMN_METADATA}, {COLUMN_DISTANCE_METRIC}, {COLUMN_CREATED_AT}, "
        f"{COLUMN_UPDATED_AT}, {COLUMN_EXTERNAL_ID}, "
        f"({COLUMN_EMBEDDING} {operator} %s::vector) AS {COLUMN_DISTANCE} "
        f"FROM {table_name} "
        f"WHERE ({COLUMN_IS_DELETED} IS NULL OR {COLUMN_IS_DELETED} = {DELETED_FLAG_ACTIVE})"
    )
    params: list[Any] = [vector_literal]

    if filters:
        query += f" AND {COLUMN_METADATA}::jsonb @> %s::jsonb"
        params.append(json.dumps(filters))

    query += f" ORDER BY {COLUMN_DISTANCE} LIMIT %s"
    params.append(top_k)

    return query, params


def parse_search_row(row: list[Any] | tuple[Any, ...]) -> dict[str, Any] | None:
    if len(row) < 9:
        logger.error("Skipping malformed row: %s", row)
        return None

    metadata_str = row[3]
    metadata = json.loads(metadata_str) if metadata_str and isinstance(metadata_str, str) else {}

    result: dict[str, Any] = {
        COLUMN_ID: row[0],
        COLUMN_NAMESPACE: row[1],
        COLUMN_DIMENSION: row[2],
        COLUMN_METADATA: metadata,
        COLUMN_DISTANCE_METRIC: row[4],
        COLUMN_CREATED_AT: row[5],
        COLUMN_UPDATED_AT: row[6],
        COLUMN_DISTANCE: float(row[8]) if row[8] is not None else 0.0,
    }

    if row[7]:
        result[COLUMN_EXTERNAL_ID] = row[7]

    return result


def _isoformat_dates(row: tuple[Any, ...]) -> list[Any]:
    """The row with each date or datetime as ISO text, as the state service's execute_sql returned it."""
    return [value.isoformat() if isinstance(value, date) else value for value in row]


def run_similarity_search(
    connection: AbstractContextManager[SearchConnection],
    schema_name: str,
    namespaces: list[str],
    query_vector: list[float],
    top_k: int,
    filters: dict[str, Any] | None,
    distance_metric: DistanceMetric,
) -> dict[str, Any]:
    """Search for similar vectors using pgvector distance operators, on ``connection``."""
    validate_search_params(namespaces, query_vector, top_k, distance_metric)

    try:
        filters_summary = json.dumps(filters, sort_keys=True) if filters else "{}"
        logger.debug(
            "PGVECTOR_SEARCH namespaces=%s metric=%s top_k=%d filters=%s",
            namespaces,
            distance_metric.value,
            top_k,
            filters_summary,
        )

        query, params = build_search_query(schema_name, namespaces, query_vector, top_k, filters, distance_metric)
        with connection as conn:
            rows = cast(list[tuple[Any, ...]], conn.execute(query, params).fetchall())

        results: list[dict[str, Any]] = []
        for row in rows:
            parsed = parse_search_row(_isoformat_dates(row))
            if parsed:
                results.append(parsed)

        return {
            KEY_RESULTS: results,
            KEY_COUNT: len(results),
            KEY_NAMESPACES_SEARCHED: namespaces,
        }

    except (ValueError, TypeError):
        raise
    except Exception as e:
        logger.error("Failed to search similar vectors: %s", e)
        raise RuntimeError(f"Similarity search failed: {e}") from e
