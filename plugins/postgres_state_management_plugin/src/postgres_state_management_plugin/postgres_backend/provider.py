"""
PostgreSQL Provider

PostgreSQL database provider implementing state management operations with
connection pooling, schema management, and CRUD operations.
"""

import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, cast
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import PostgresConfig
from .connections import ConnectionSource
from .statement_builder import StatementBuilder
from .statement_filters import build_conflict_predicate
from .statement_values import serialize_for_json, serialize_value_for_sql
from .table_definitions import TableDefinitions
from .utils import build_table_name

logger = logging.getLogger(__name__)


class PostgresProvider:
    """
    PostgreSQL database provider with connection pooling.

    Features:
    - Connection pooling via psycopg ConnectionPool
    - Schema isolation (all tables in configured schema)
    - Parameterized queries for SQL injection prevention
    - Auto-ID generation with table prefixes
    - Auto-timestamp on create and update via triggers
    - Transaction management with context managers
    """

    def __init__(
        self,
        config: PostgresConfig,
        pool_builder: Callable[..., ConnectionPool[Any]] | None = None,
    ) -> None:
        """Initialize PostgreSQL provider.

        Args:
            config: PostgreSQL connection and pool configuration.
            pool_builder: Optional factory that receives *config* and returns a
                ready ``ConnectionPool``.  When provided, ``initialize()`` calls
                this factory instead of building a pool from the local conninfo
                string.  RDS plugins pass ``make_rds_state_pool`` here; local
                plugins leave this ``None``.
        """
        self.config = config
        self.connections = ConnectionSource(config, pool_builder)
        self.tables = TableDefinitions(config, self.connections)
        self.statements = StatementBuilder(config)

        logger.debug(f"PostgresProvider created (not yet initialized) with host={config.host}, port={config.port}, database={config.database}, pg_schema={config.pg_schema}, _initialized={self.connections.initialized}")

    def initialize(self) -> None:
        """
        Initialize connection pool and create schema.

        Raises:
            psycopg.OperationalError: If connection fails
        """
        with self.connections.initialize() as initialize_tables:
            if initialize_tables:
                # Create schema if not exists
                self.tables.create_schema()

                # Create updated_at trigger function
                self.tables.create_trigger_function()

    def get_connection(self) -> AbstractContextManager[psycopg.Connection[Any]]:
        return self.connections.get_connection()

    def get_transactional_connection(self) -> AbstractContextManager[psycopg.Connection[Any]]:
        return self.connections.get_transactional_connection()

    def close(self) -> None:
        self.connections.close()

    def generate_id(self, table_prefix: str) -> str:
        """
        Generate unique ID with table prefix.

        Pattern: {table_prefix}_{uuid4()}

        Args:
            table_prefix: Prefix for the ID

        Returns:
            Generated ID string
        """
        return f"{table_prefix}_{uuid4()}"

    def insert(
        self,
        namespace: str,
        table: str,
        data: dict[str, Any],
    ) -> str:
        """
        Insert row and return generated ID.

        Args:
            namespace: Namespace for table
            table: Table name
            data: Data to insert

        Returns:
            Generated ID of inserted row

        Raises:
            psycopg.Error: If insert fails
        """
        full_table_name = build_table_name(namespace, table)
        insert_sql, values = self.statements.build_insert_sql(namespace, table, data)

        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(insert_sql, values)
            result = cur.fetchone()
            # Autocommit enabled - no explicit commit needed

            if not result:
                raise RuntimeError(f"Insert failed for {self.config.schema_name}.{full_table_name}")

            return cast(str, result["id"])

    def select(
        self,
        namespace: str,
        table: str,
        conditions: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        Select rows with WHERE conditions.

        Args:
            namespace: Namespace for table
            table: Table name
            conditions: WHERE conditions (column -> value)
            limit: Maximum number of rows to return

        Returns:
            List of rows as dictionaries
        """
        select_sql, params = self.statements.build_select_sql(namespace, table, conditions, limit)

        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(select_sql, params)
            results: list[dict[str, Any]] = cur.fetchall()
            # Serialize datetime objects for JSON compatibility
            return [serialize_for_json(row) for row in results]

    def select_ordered(
        self,
        namespace: str,
        table: str,
        conditions: dict[str, Any],
        order_columns: tuple[str, ...],
        direction: str,
        limit: int,
        after: Sequence[object] | None = None,
        *,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        """Select rows ordered by a composite key with a tie-safe cursor.

        Backs the ``query_ordered`` state primitive. ``conditions`` is the
        equality filter; ``order_columns`` is the deterministic composite
        (validated + identifier-safe by ``parse_ordered_query`` upstream),
        applied in ``direction`` (``asc``/``desc``); ``after`` is a
        direction-matched row-value cursor over ``order_columns``;
        ``include_deleted=False`` (default) filters ``is_deleted = 0``.

        Every column name is rendered via ``sql.Identifier`` (never string
        interpolation); the comparison + direction keywords are
        compile-time SQL literals chosen by the validated ``direction`` —
        no caller-controlled SQL text.
        """
        select_sql, params = self.statements.build_select_ordered_sql(namespace, table, conditions, order_columns, direction, limit, after, include_deleted=include_deleted)

        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(select_sql, params)
            results: list[dict[str, Any]] = cur.fetchall()
            return [serialize_for_json(row) for row in results]

    def update(
        self,
        namespace: str,
        table: str,
        conditions: dict[str, Any],
        updates: dict[str, Any],
    ) -> int:
        """
        Update rows matching conditions.

        Args:
            namespace: Namespace for table
            table: Table name
            conditions: WHERE conditions
            updates: Column updates

        Returns:
            Number of rows updated
        """
        update_sql, params = self.statements.build_update_sql(namespace, table, conditions, updates)

        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(update_sql, params)
            # Autocommit enabled - no explicit commit needed
            row_count: int = cur.rowcount
            return row_count

    def acquire_lease(
        self,
        namespace: str,
        table: str,
        filters: dict[str, Any],
        lease_column: str,
        now: datetime,
        set_values: dict[str, Any],
    ) -> bool:
        """Execute the atomic expiry-fenced lease-acquire CAS (autocommit).

        Composes via ``build_acquire_lease_returning`` and runs the single
        ``UPDATE ... RETURNING id`` on a pooled autocommit connection. Returns
        ``True`` iff a row was claimed (the lease was free or expired), ``False``
        when a live owner still holds it. The single statement makes the row
        lock, the free-or-expired check, and the write atomic — no
        read-then-write TOCTOU.

        A lease is identity-targeted: ``filters`` MUST identify a SINGLE row by
        a scalar primary-key (``id``) equality predicate (additional equality
        guards like ``is_deleted=0`` may narrow it — the PK already bounds the
        match to <=1 row). A filter with no scalar ``id`` (broad / empty), a
        list-valued ``id`` (``= ANY``), or an op-valued ``id`` is REJECTED with
        ``ValueError`` BEFORE any UPDATE — otherwise a broad filter would
        silently acquire the same lease on every matched row. The builder stays
        generic; this exec-wrapper owns the single-row cardinality contract.
        """
        if not isinstance(filters.get("id"), str):
            raise ValueError(f"acquire_lease requires 'filters' to identify a single row by a scalar string 'id' (the primary key); a broad/empty filter, a list-valued id (= ANY), or an op-valued id is rejected (got id={filters.get('id')!r})")
        composed, params = self.statements.build_acquire_lease_returning(namespace, table, filters, lease_column, now, set_values)
        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(composed, params)
            return cur.fetchone() is not None

    def aggregate(
        self,
        namespace: str,
        table: str,
        op: str,
        column: str | None,
        filters: dict[str, Any],
    ) -> object:
        """Run a single-scalar aggregate (``count``/``max``/``min``) autocommit.

        Composes via ``build_aggregate_query`` and runs the one-row
        ``SELECT {AGG} AS value`` on a pooled autocommit connection. The result
        is serialized for JSON transport — the AUTOCOMMIT fidelity, matching
        ``select`` / ``query_state``: ``count`` → ``int`` (``>= 0``);
        ``max``/``min`` → the column value with a ``TIMESTAMP`` rendered as an
        ISO-8601 string (so the ActionResult envelope is JSON-safe at the bridge
        boundary), or ``None`` over an empty set (SQL ``NULL``). No rows are
        materialized.

        The TYPED-TXN surface does NOT call this method — it composes via
        ``build_aggregate_query`` directly and returns the RAW naive datetime
        (the F1 seam) for in-process consumers; only this autocommit exec method
        serializes, exactly as ``select`` serializes while txn ``query_state``
        keeps raw rows.
        """
        composed, params = self.statements.build_aggregate_query(namespace, table, op, column, filters)
        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(composed, params)
            row = cur.fetchone()
        if row is None:
            raise RuntimeError(f"aggregate {op!r} returned no row for {namespace}.{table}")
        return serialize_for_json(row["value"])

    def delete(
        self,
        namespace: str,
        table: str,
        conditions: dict[str, Any],
        soft_delete: bool = True,
    ) -> int:
        """
        Delete rows matching conditions.

        Args:
            namespace: Namespace for table
            table: Table name
            conditions: WHERE conditions
            soft_delete: If True, set is_deleted=1; if False, hard delete

        Returns:
            Number of rows affected
        """
        if soft_delete:
            # Soft delete: set is_deleted flag
            return self.update(namespace, table, conditions, {"is_deleted": 1})
        else:
            # Keep the autocommit hard-delete path's raw scalar binding.
            # The shared builder compiles dict/list predicates instead of
            # passing operator dictionaries through to the driver.
            delete_sql, params = self.statements.build_delete_sql(
                namespace,
                table,
                conditions,
                soft_delete=False,
                serialize=lambda value: value,
            )

            with self.get_connection() as conn, conn.cursor() as cur:
                cur.execute(delete_sql, params)
                # Autocommit enabled - no explicit commit needed
                row_count: int = cur.rowcount
                return row_count

    def execute_query(self, sql_query: str, params: tuple[object, ...] | None = None) -> list[list[object]]:
        """
        Execute arbitrary SQL query.

        CRITICAL: Required by ActionQueuePoller for queue management.

        Database Agnostic: Accepts SQLite-style ? placeholders and converts to
        PostgreSQL $1, $2 format.

        Args:
            sql_query: SQL query to execute (supports ? placeholders for database agnosticism)
            params: Optional query parameters for parameterized queries

        Returns:
            List of result rows as lists (for compatibility with SQLite plugin)

        Raises:
            RuntimeError: If provider not initialized
            psycopg.Error: If query execution fails
        """
        if not self.connections.is_ready:
            raise RuntimeError("PostgresProvider not initialized. Cannot execute query.")

        # Convert SQLite-style ? placeholders to psycopg %s format
        # This makes the interface database-agnostic
        if "?" in sql_query:
            sql_query = sql_query.replace("?", "%s")

        with self.get_connection() as conn:
            cursor = conn.cursor(row_factory=dict_row)

            try:
                if params:
                    cursor.execute(sql_query, params)  # type: ignore[arg-type]
                else:
                    cursor.execute(sql_query)  # type: ignore[arg-type]

                # For SELECT queries, fetch results
                if cursor.description:
                    # Convert dict rows to lists for compatibility with SQLite plugin
                    # ActionQueuePoller expects list/tuple format, not dict
                    rows = cursor.fetchall()
                    # Serialize datetime objects before converting to list
                    serialized_rows = [serialize_for_json(row) for row in rows]
                    return [list(row.values()) for row in serialized_rows]

                # For INSERT/UPDATE/DELETE, autocommit is enabled - return empty list
                return []

            except Exception as e:
                logger.error(f"Query execution failed: {sql_query[:100]}...")
                logger.error(f"Error: {e}")
                raise

    def upsert(
        self,
        namespace: str,
        table: str,
        data: dict[str, Any],
        conflict_columns: list[str],
    ) -> str:
        """Insert or update on conflict.

        ID generation rules (FAIL-FAST, no fallbacks):
        - If 'id' is NOT in data: Generate new ID using table's id_prefix
        - If 'id' IS in data: Record MUST exist (this is an update scenario)

        Args:
            namespace: Namespace for table
            table: Table name
            data: Record data to upsert
            conflict_columns: Columns to check for conflicts

        Returns:
            The record ID (generated or existing)

        Raises:
            ValueError: If id_prefix not found for table (schema not registered)
            RuntimeError: If id provided but record doesn't exist
        """
        full_table_name = build_table_name(namespace, table)

        # Determine if this is a new record or update
        if "id" not in data:
            # NEW RECORD: Generate ID using table's id_prefix
            id_prefix = self.tables.id_prefix(full_table_name)
            if not id_prefix:
                raise ValueError(f"Cannot generate ID for table '{full_table_name}': id_prefix not registered. Table must be created via create_table() first.")
            data = {**data, "id": self.generate_id(id_prefix)}
            logger.debug(f"Generated new ID for {full_table_name}: {data['id']}")

        columns = list(data.keys())
        values = [serialize_value_for_sql(data[col]) for col in columns]
        upsert_sql = self.statements.build_upsert_sql(full_table_name, columns, conflict_columns)

        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(upsert_sql, values)
            result = cur.fetchone()
            if not result:
                raise RuntimeError(f"Upsert failed for {self.config.schema_name}.{full_table_name}")

            return cast(str, result["id"])

    def upsert_conditional(
        self,
        namespace: str,
        table: str,
        data: dict[str, Any],
        conflict_columns: list[str],
        conflict_predicate: list[dict[str, Any]] | None = None,
    ) -> tuple[bool, str | None]:
        """Insert-or-skip with a partial ``ON CONFLICT`` predicate (DO NOTHING).

        Backs ``upsert_state``'s ``on_conflict="do_nothing"`` path. Emits
        ``INSERT ... ON CONFLICT (conflict_columns) [WHERE <predicate>] DO
        NOTHING RETURNING id``; with ``DO NOTHING`` the ``RETURNING`` clause
        yields a row ONLY when the row was actually inserted.

        Returns ``(inserted, id)``: ``(True, <id>)`` on insert, ``(False,
        None)`` when the conflict predicate matched an existing row and the
        insert was skipped. ID generation matches ``upsert`` (FAIL-FAST: a
        missing ``id`` requires a registered ``id_prefix``). SQL composition
        stays in ``build_upsert_sql`` / ``build_conflict_predicate``.
        """
        full_table_name = build_table_name(namespace, table)

        if "id" not in data:
            id_prefix = self.tables.id_prefix(full_table_name)
            if not id_prefix:
                raise ValueError(f"Cannot generate ID for table '{full_table_name}': id_prefix not registered. Table must be created via create_table() first.")
            data = {**data, "id": self.generate_id(id_prefix)}

        columns = list(data.keys())
        values = [serialize_value_for_sql(data[col]) for col in columns]

        predicate_sql: sql.Composed | None = None
        if conflict_predicate:
            predicate_sql = build_conflict_predicate(conflict_predicate)

        insert_sql = self.statements.build_upsert_sql(
            full_table_name,
            columns,
            conflict_columns,
            on_conflict_do_nothing=True,
            conflict_predicate_sql=predicate_sql,
        )

        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(insert_sql, values)
            result = cur.fetchone()

        if result is None:
            return (False, None)
        return (True, cast(str, result["id"]))
