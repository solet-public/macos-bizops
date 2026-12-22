"""PGVector provider for vector storage and similarity search.

Pool creation is decoupled from this class via the ``pool_builder`` constructor
parameter.  The local plugin passes ``make_local_pool``; the RDS plugin passes
its own builder that wires in SSL and Secrets Manager credentials.  The provider never
branches on environment: it calls ``pool_builder(config)`` (plus search settings for its search pool).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any, Final, cast

import psycopg
from ananta.interfaces.state_service_protocol import StateServiceProtocol
from ananta.services.state_service.read_bounds import MAX_READ_ROWS
from psycopg import conninfo, sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import PGVectorConfig
from .constants import (
    COLUMN_CREATED_AT,
    COLUMN_CREATED_BY,
    COLUMN_DIMENSION,
    COLUMN_DISTANCE_METRIC,
    COLUMN_EMBEDDING,
    COLUMN_EXTERNAL_ID,
    COLUMN_ID,
    COLUMN_IS_DELETED,
    COLUMN_METADATA,
    COLUMN_NAME,
    COLUMN_NAMESPACE,
    COLUMN_UPDATED_AT,
    COLUMN_UPDATED_BY,
    DEFAULT_DISTANCE_METRIC,
    DELETED_FLAG_ACTIVE,
    KEY_ACTION_STATUS,
    KEY_COUNT,
    KEY_DATA,
    KEY_DELETED,
    KEY_DELETED_COUNT,
    KEY_DIMENSIONS,
    KEY_ERROR,
    KEY_FILTERS,
    KEY_GENERATED_IDS,
    KEY_INSERTED_IDS,
    KEY_LIMIT,
    KEY_MISSING,
    KEY_NAMESPACES,
    KEY_NEWEST_CREATED,
    KEY_OLDEST_CREATED,
    KEY_RECORDS,
    KEY_RESULT,
    KEY_SOFT_DELETE,
    KEY_TABLE,
    KEY_UPDATED,
    KEY_VECTOR,
    KEY_VECTOR_COUNT,
    STATUS_COMPLETED,
    TABLE_EMBEDDINGS,
    TABLE_SUFFIX,
    DistanceMetric,
)
from .search import run_similarity_search
from .utils import qualified_table

logger = logging.getLogger(__name__)

# Membership reads are chunked to this many candidate ids per query. DERIVED
# from the state service's own row cap rather than hard-coded, so the two can
# never drift apart: a chunk read filters on at most this many external_ids and
# therefore can never return more rows than the cap allows.
_EXTERNAL_ID_CHUNK: Final[int] = MAX_READ_ROWS

# get_namespace_stats' search_settings for a namespace the search pool does not serve.
_NO_SEARCH_SETTINGS: Final[dict[str, Any]] = {
    "hnsw_ef_search": None,
    "hnsw_iterative_scan": None,
    "in_force": False,
}
# hnsw.iterative_scan exists from pgvector 0.8.0.
_ITERATIVE_SCAN_SINCE: Final[tuple[int, ...]] = (0, 8, 0)


def _session_options(settings: dict[str, str]) -> str:
    """Render settings as ONE libpq ``options`` value of ``-c name=value`` words."""
    return " ".join(f"-c {name}={value}" for name, value in settings.items())


def make_local_pool(config: PGVectorConfig, search_settings: dict[str, str] | None = None) -> ConnectionPool:  # type: ignore[type-arg]
    """Build a plain local connection pool with pgvector type adapters registered.

    Pass this as the ``pool_builder`` argument when constructing
    :class:`PGVectorProvider` for a local (non-RDS) Postgres database. Given
    ``search_settings`` it builds the search pool instead: at most
    ``hnsw_search_pool_size`` connections that carry those settings as startup
    options, so a pooled connection keeps them for its whole life. Without it the
    pool is unchanged and sets nothing.
    """
    from pgvector.psycopg import register_vector  # type: ignore[import-not-found]

    params = f"host={config.host} port={config.port} dbname={config.database} user={config.user} password={config.password}"
    max_size = config.pool_size
    if search_settings is not None:
        # psycopg writes the string, quoting each value as libpq reads it: text appended after an
        # empty unquoted password would be read as that password.
        params = conninfo.make_conninfo(params, options=_session_options(search_settings))
        max_size = config.hnsw_search_pool_size
    return ConnectionPool(  # type: ignore[return-value]
        conninfo=params,
        min_size=1,
        max_size=max_size,
        timeout=30,
        configure=register_vector,
    )


def _version(text: str | None) -> tuple[int, ...]:
    """A dotted version as integers; () when absent or not numeric, below any minimum."""
    try:
        return tuple(int(part) for part in (text or "").split("."))
    except ValueError:
        return ()


def _read_search_settings(pool: ConnectionPool, config: PGVectorConfig) -> dict[str, Any]:  # type: ignore[type-arg]
    """Read the settings in force on one search-pool connection, once, at initialize.

    ADVISORY, never a refusal: when a value is not the config's, is NULL, or
    pgvector is older than 0.8.0, ONE error line names the wanted and effective
    values and the provider keeps running with what is in force. pgvector is
    loaded first, because a startup option for a setting it does not define is
    dropped (with a server warning) only when it loads. A changed server default
    is seen after a restart.
    """
    with pool.connection() as conn:
        conn.execute("SELECT '[1]'::vector")
        row = conn.execute("SELECT current_setting('hnsw.ef_search', true), current_setting('hnsw.iterative_scan', true), (SELECT extversion FROM pg_extension WHERE extname = 'vector')").fetchone()
    ef_search, iterative_scan, version = row if row is not None else (None, None, None)
    in_force = ef_search == str(config.hnsw_ef_search) and iterative_scan == config.hnsw_iterative_scan and _version(version) >= _ITERATIVE_SCAN_SINCE
    if not in_force:
        logger.error(
            "PGVector search settings not in force on the search pool of %s: wanted hnsw.ef_search=%s hnsw.iterative_scan=%s on pgvector 0.8.0 or later, effective hnsw.ef_search=%s hnsw.iterative_scan=%s on pgvector %s; searches run with the effective values",
            config.hnsw_search_namespaces,
            config.hnsw_ef_search,
            config.hnsw_iterative_scan,
            ef_search,
            iterative_scan,
            version,
        )
    return {
        "hnsw_ef_search": ef_search,
        "hnsw_iterative_scan": iterative_scan,
        "in_force": in_force,
    }


class PGVectorProvider:
    """pgvector CRUD and similarity-search provider; pool creation injected via pool_builder."""

    def __init__(
        self,
        config: PGVectorConfig,
        plugin_namespace: str,
        *,
        pool_builder: Callable[..., ConnectionPool],  # type: ignore[type-arg]
        state_service: StateServiceProtocol,
    ) -> None:
        self.config = config
        self._plugin_namespace = plugin_namespace
        self._pool_builder = pool_builder
        self._state_service = state_service
        self._pool: ConnectionPool | None = None  # type: ignore[type-arg]
        self._search_pool: ConnectionPool | None = None  # type: ignore[type-arg]
        self._search_settings: dict[str, Any] = _NO_SEARCH_SETTINGS
        self._initialized = False

    def initialize(self) -> None:
        """Initialize the default pool and, for a non-empty hnsw_search_namespaces, the search pool.

        Raises:
            RuntimeError: If initialization fails; both pools are closed first.
        """
        if self._initialized:
            return

        try:
            self._pool = self._pool_builder(self.config)

            with self._pool.connection() as conn:
                conn.execute("SELECT 1")

            if self.config.hnsw_search_namespaces:
                self._search_pool = self._pool_builder(self.config, self.config.hnsw_search_settings())
                self._search_settings = _read_search_settings(self._search_pool, self.config)

            self._initialized = True
            logger.debug(
                "PGVectorProvider initialized: %s:%s/%s",
                self.config.host,
                self.config.port,
                self.config.database,
            )

        except Exception as e:
            error_msg = f"Failed to initialize PGVectorProvider: {e}"
            logger.error(error_msg)
            self.close()
            raise RuntimeError(error_msg) from e

    @contextmanager
    def _get_connection(self) -> Generator[psycopg.Connection[Any]]:
        if not self._pool:
            raise RuntimeError("Provider not initialized")

        conn = self._pool.getconn()
        try:
            yield conn
        finally:
            self._pool.putconn(conn)

    def store_vectors(self, namespace: str, vectors: list[dict[str, Any]]) -> dict[str, Any]:
        """Store vectors with metadata using StateService."""
        if not vectors:
            raise ValueError("No vectors to store")

        try:
            new_dim = self._validate_batch_dimensions(vectors)
            self._check_dimension_compatibility(namespace, new_dim)
            records_to_insert = self._prepare_vector_records(vectors)
            return self._execute_vector_insert(namespace, records_to_insert)
        except Exception as e:
            logger.error("Failed to store vectors: %s", e)
            raise RuntimeError(f"Vector storage failed: {e}") from e

    def _validate_batch_dimensions(self, vectors: list[dict[str, Any]]) -> int:
        dimensions = {v[COLUMN_DIMENSION] for v in vectors}
        if len(dimensions) > 1:
            raise ValueError(f"Inconsistent dimensions in batch: {dimensions}")
        return int(list(dimensions)[0])

    def _check_dimension_compatibility(self, namespace: str, new_dim: int) -> None:
        existing_check_result = self._state_service.read_state(namespace=namespace, query={KEY_TABLE: TABLE_EMBEDDINGS, KEY_LIMIT: 1})
        if existing_check_result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
            return
        data = cast(dict[str, Any], existing_check_result.get(KEY_DATA, {}))
        records = cast(list[dict[str, Any]], data.get(KEY_RECORDS, []))
        if records:
            existing_dim = records[0].get(COLUMN_DIMENSION)
            if existing_dim != new_dim:
                raise ValueError(f"Dimension mismatch: namespace has {existing_dim}, trying to insert {new_dim}")

    def _prepare_vector_records(self, vectors: list[dict[str, Any]]) -> list[dict[str, Any]]:
        records_to_insert = []
        for vector_data in vectors:
            metadata_json = json.dumps(vector_data.get(COLUMN_METADATA, {}))
            distance_metric = vector_data.get(COLUMN_DISTANCE_METRIC, DEFAULT_DISTANCE_METRIC)
            record: dict[str, Any] = {
                COLUMN_EMBEDDING: vector_data[KEY_VECTOR],
                COLUMN_DIMENSION: vector_data[COLUMN_DIMENSION],
                COLUMN_METADATA: metadata_json,
                COLUMN_DISTANCE_METRIC: distance_metric,
            }
            if COLUMN_EXTERNAL_ID in vector_data:
                record[COLUMN_EXTERNAL_ID] = vector_data[COLUMN_EXTERNAL_ID]
            if COLUMN_ID in vector_data:
                record[COLUMN_ID] = vector_data[COLUMN_ID]
            records_to_insert.append(record)
        return records_to_insert

    def _execute_vector_insert(self, namespace: str, records: list[dict[str, Any]]) -> dict[str, Any]:
        write_result = self._state_service.write_state(
            namespace=namespace,
            data={KEY_TABLE: TABLE_EMBEDDINGS, KEY_RECORDS: records},
        )
        if write_result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
            error = write_result.get("error", "Unknown error")
            raise RuntimeError(f"StateService write failed: {error}")
        data = cast(dict[str, Any], write_result.get(KEY_DATA, {}))
        result_data = cast(dict[str, Any], data.get(KEY_RESULT, {}))
        inserted_ids = cast(list[str], result_data.get(KEY_GENERATED_IDS, []))
        return {KEY_INSERTED_IDS: inserted_ids, KEY_COUNT: len(inserted_ids)}

    def get_vector(self, namespace: str, vector_id: str) -> dict[str, Any]:
        """Retrieve a vector by ID using StateService."""
        try:
            read_result = self._state_service.read_state(
                namespace=namespace,
                query={
                    KEY_TABLE: TABLE_EMBEDDINGS,
                    KEY_FILTERS: {
                        COLUMN_ID: vector_id,
                        COLUMN_IS_DELETED: DELETED_FLAG_ACTIVE,
                    },
                    KEY_LIMIT: 1,
                },
            )

            if read_result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
                error = read_result.get("error", "Unknown error")
                raise RuntimeError(f"StateService read failed: {error}")

            data = cast(dict[str, Any], read_result.get(KEY_DATA, {}))
            records = cast(list[dict[str, Any]], data.get(KEY_RECORDS, []))
            if not records:
                raise ValueError(f"Vector not found: {vector_id} in namespace {namespace}")

            row = records[0]
            metadata = json.loads(row[COLUMN_METADATA]) if row.get(COLUMN_METADATA) else {}

            result: dict[str, Any] = {
                COLUMN_ID: row[COLUMN_ID],
                COLUMN_NAMESPACE: row[COLUMN_NAMESPACE],
                KEY_VECTOR: row[COLUMN_EMBEDDING],
                COLUMN_DIMENSION: row[COLUMN_DIMENSION],
                COLUMN_METADATA: metadata,
                COLUMN_DISTANCE_METRIC: row.get(COLUMN_DISTANCE_METRIC),
                COLUMN_CREATED_AT: row.get(COLUMN_CREATED_AT),
                COLUMN_UPDATED_AT: row.get(COLUMN_UPDATED_AT),
            }
            for key in [COLUMN_EXTERNAL_ID, COLUMN_CREATED_BY, COLUMN_UPDATED_BY, COLUMN_NAME]:
                if key in row:
                    result[key] = row[key]

            return result

        except ValueError:
            raise
        except Exception as e:
            logger.error("Failed to get vector: %s", e)
            raise RuntimeError(f"Vector retrieval failed: {e}") from e

    def delete_vectors(
        self,
        namespace: str,
        vector_ids: list[str] | None = None,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Delete vectors by IDs using StateService."""
        if vector_ids is None and filters is None:
            return {KEY_DELETED_COUNT: 0}

        if vector_ids is None:
            raise NotImplementedError("Deletion by filters not yet implemented")

        if not vector_ids:
            return {KEY_DELETED_COUNT: 0}

        try:
            deleted_count = 0
            for vector_id in vector_ids:
                delete_result = self._state_service.delete_records(
                    namespace=namespace,
                    query={
                        KEY_TABLE: TABLE_EMBEDDINGS,
                        KEY_FILTERS: {COLUMN_ID: vector_id},
                        KEY_SOFT_DELETE: True,
                    },
                )
                if delete_result.get(KEY_ACTION_STATUS) == STATUS_COMPLETED:
                    data = cast(dict[str, Any], delete_result.get(KEY_DATA, {}))
                    result_data = cast(dict[str, Any], data.get(KEY_RESULT, {}))
                    deleted_count += cast(int, result_data.get(KEY_DELETED, 0))

            return {KEY_DELETED_COUNT: deleted_count}

        except Exception as e:
            logger.error("Failed to delete vectors: %s", e)
            raise RuntimeError(f"Vector deletion failed: {e}") from e

    def delete_all_in_namespace(self, namespace: str) -> dict[str, Any]:
        """Hard-delete every row in {schema}.{namespace}{TABLE_SUFFIX}."""
        table_name = qualified_table(self.config.schema_name, f"{namespace}{TABLE_SUFFIX}")
        sql_result = self._state_service.execute_sql(
            sql_query=f"DELETE FROM {table_name}",
            sql_params=None,
        )
        if sql_result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
            raise RuntimeError(f"delete_all_in_namespace({namespace}) failed: {sql_result.get(KEY_ERROR)}")
        data = cast(dict[str, Any], sql_result.get(KEY_DATA, {}))
        deleted = cast(int, data.get("rowcount", data.get(KEY_DELETED_COUNT, 0)))
        return {KEY_DELETED_COUNT: deleted}

    def delete_by_external_ids(
        self,
        namespace: str,
        external_ids: list[str],
    ) -> dict[str, Any]:
        """HARD-delete every row (active or tombstoned) holding each external_id.

        The embeddings table carries a standalone ``UNIQUE(external_id)``, so a
        soft-deleted row (``is_deleted = 1``) would keep reserving its id and
        make the replacement ``store_vectors`` of that id fail with a unique
        violation -- a re-embed could never land (iss_6aa96266).  Removing the
        row outright frees the id and also clears tombstones a soft delete left
        behind.  No reader of the vector tables looks at ``is_deleted = 1``
        rows: every read filters to active rows, and
        ``find_missing_external_ids`` already counts a tombstone as missing.
        A failed delete raises -- never a partial count.
        """
        deleted = 0
        try:
            for external_id in external_ids:
                delete_result = self._state_service.delete_records(
                    namespace=namespace,
                    query={
                        KEY_TABLE: TABLE_EMBEDDINGS,
                        KEY_FILTERS: {COLUMN_EXTERNAL_ID: external_id},
                        KEY_SOFT_DELETE: False,
                    },
                )
                if delete_result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
                    raise RuntimeError(f"hard delete of {external_id!r} failed: {delete_result.get(KEY_ERROR)}")
                data = cast(dict[str, Any], delete_result.get(KEY_DATA, {}))
                result_data = cast(dict[str, Any], data.get(KEY_RESULT, {}))
                deleted += cast(int, result_data.get(KEY_DELETED, 0))
        except Exception as e:
            logger.error("Failed to delete by external_ids: %s", e)
            raise RuntimeError(f"Delete by external_ids failed: {e}") from e
        return {KEY_DELETED_COUNT: deleted}

    def find_missing_external_ids(
        self,
        namespace: str,
        candidate_external_ids: list[str],
    ) -> dict[str, Any]:
        """Return the subset of ``candidate_external_ids`` with no ACTIVE vector.

        A single ``external_id = ANY(candidates)`` read over the namespace's
        embeddings table (the ``is_deleted = 0`` active filter mirrors
        ``get_vector``), then a Python set-difference: every candidate whose
        ``external_id`` is absent from the present set is "missing". A
        soft-deleted row is excluded by the active filter, so it counts as
        missing — matching the orphan-reconcile intent (a soft-deleted vector
        is effectively gone).

        Uses the ``read_state`` primitive (no raw SQL). TRIPWIRE: the
        list-valued ``external_id`` filter relies on the Postgres ``= ANY``
        translation in the state provider's filter grammar; a future in-memory
        state backing (scalar ``==`` only) would silently break the membership
        set. ``is_deleted`` is a ``DEFAULT 0`` column the state write path never
        sets NULL, so the strict ``= 0`` match is faithful (the same invariant
        ``get_vector`` relies on). Not exposed as an AI-callable action.
        """
        if not candidate_external_ids:
            return {KEY_MISSING: []}

        # CHUNKED (D9, 2026-08-15): the membership read is bounded by the
        # CALLER's list length, and that caller is the orphan reconcile, which
        # passes every active memory id — 42,500 on this deployment. One read
        # of that shape exceeds the read_state row cap and is refused, which
        # killed a green boot at `reindex_orphaned_memories`. Chunking makes
        # each read bounded BY CONSTRUCTION (a chunk can match at most its own
        # length), so this needs no `unbounded` opt-in and never depends on how
        # large the caller's list happens to get.
        present: set[str] = set()
        for start in range(0, len(candidate_external_ids), _EXTERNAL_ID_CHUNK):
            chunk = candidate_external_ids[start : start + _EXTERNAL_ID_CHUNK]
            read_result = self._state_service.read_state(
                namespace=namespace,
                query={
                    KEY_TABLE: TABLE_EMBEDDINGS,
                    KEY_FILTERS: {
                        COLUMN_EXTERNAL_ID: chunk,
                        COLUMN_IS_DELETED: DELETED_FLAG_ACTIVE,
                    },
                    # Explicit and exact: the filter can match at most one row
                    # per candidate, so this states the true bound rather than
                    # relying on the provider's default.
                    KEY_LIMIT: len(chunk),
                },
            )
            if read_result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
                error = read_result.get(KEY_ERROR, "Unknown error")
                raise RuntimeError(f"StateService read failed: {error}")

            data = cast(dict[str, Any], read_result.get(KEY_DATA, {}))
            records = cast(list[dict[str, Any]], data.get(KEY_RECORDS, []))
            present.update(str(row.get(COLUMN_EXTERNAL_ID)) for row in records)

        return {KEY_MISSING: [eid for eid in dict.fromkeys(candidate_external_ids) if str(eid) not in present]}

    def update_metadata(self, namespace: str, vector_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
        """Update vector metadata using StateService."""
        try:
            metadata_json = json.dumps(metadata)
            update_result = self._state_service.update_state(
                namespace=namespace,
                query={
                    KEY_TABLE: TABLE_EMBEDDINGS,
                    KEY_FILTERS: {
                        COLUMN_ID: vector_id,
                        COLUMN_IS_DELETED: DELETED_FLAG_ACTIVE,
                    },
                },
                updates={COLUMN_METADATA: metadata_json},
            )

            if update_result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
                error = update_result.get("error", "Unknown error")
                raise RuntimeError(f"StateService update failed: {error}")

            data = cast(dict[str, Any], update_result.get(KEY_DATA, {}))
            result_data = cast(dict[str, Any], data.get(KEY_RESULT, {}))
            updated_count = cast(int, result_data.get(KEY_UPDATED, 0))

            if updated_count == 0:
                raise ValueError(f"Vector not found: {vector_id} in namespace {namespace}")

            return {KEY_UPDATED: True}

        except ValueError:
            raise
        except Exception as e:
            logger.error("Failed to update metadata: %s", e)
            raise RuntimeError(f"Metadata update failed: {e}") from e

    def search_similar(
        self,
        namespaces: list[str],
        query_vector: list[float],
        top_k: int,
        filters: dict[str, Any] | None = None,
        distance_metric: DistanceMetric = DEFAULT_DISTANCE_METRIC,
    ) -> dict[str, Any]:
        """Search for similar vectors (delegates to the extracted search module).

        A first namespace in hnsw_search_namespaces is searched on the search pool,
        with its settings; any other on the default pool, with pgvector's defaults.
        """
        on_search_pool = bool(namespaces) and namespaces[0] in self.config.hnsw_search_namespaces
        pool = self._search_pool if on_search_pool else self._pool
        if pool is None:
            raise RuntimeError("Provider not initialized")
        return run_similarity_search(
            pool.connection(),
            self.config.schema_name,
            namespaces,
            query_vector,
            top_k,
            filters,
            distance_metric,
        )

    def list_namespaces(self) -> dict[str, Any]:
        """Return the plugin namespace this provider serves."""
        return {KEY_NAMESPACES: [self._plugin_namespace]}

    def get_namespace_stats(self, namespace: str) -> dict[str, Any]:
        """Get statistics for a namespace via a direct pool connection."""
        try:
            with self._get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    sql.SQL("""
                        SELECT
                            COUNT(*) as vector_count,
                            ARRAY_AGG(DISTINCT dimension) as dimensions,
                            MIN(created_at) as oldest_created,
                            MAX(created_at) as newest_created
                        FROM {}
                        WHERE (is_deleted IS NULL OR is_deleted = %s)
                    """).format(sql.Identifier(self.config.schema_name, f"{namespace}{TABLE_SUFFIX}")),
                    (DELETED_FLAG_ACTIVE,),
                )
                row = cur.fetchone()

                if not row or row[KEY_VECTOR_COUNT] == 0:
                    raise ValueError(f"Namespace is empty: {namespace}")

                return {
                    KEY_VECTOR_COUNT: row[KEY_VECTOR_COUNT],
                    KEY_DIMENSIONS: row[KEY_DIMENSIONS],
                    KEY_OLDEST_CREATED: (row[KEY_OLDEST_CREATED].isoformat() if row[KEY_OLDEST_CREATED] else None),
                    KEY_NEWEST_CREATED: (row[KEY_NEWEST_CREATED].isoformat() if row[KEY_NEWEST_CREATED] else None),
                    "search_settings": dict(self._search_settings if namespace in self.config.hnsw_search_namespaces else _NO_SEARCH_SETTINGS),
                }

        except ValueError:
            raise
        except Exception as e:
            logger.error("Failed to get namespace stats: %s", e)
            raise RuntimeError(f"Namespace stats retrieval failed: {e}") from e

    def close(self) -> None:
        """Close the search pool and the default pool, and release resources."""
        search_pool, pool = self._search_pool, self._pool
        self._search_pool = self._pool = None
        self._search_settings = _NO_SEARCH_SETTINGS
        self._initialized = False
        try:
            if search_pool is not None:
                search_pool.close()
        finally:
            if pool is not None:
                pool.close()
                logger.debug("PGVectorProvider closed")
