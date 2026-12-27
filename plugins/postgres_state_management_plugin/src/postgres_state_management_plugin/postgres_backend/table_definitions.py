import logging
from collections.abc import Iterable
from typing import Any

import psycopg
from ananta.types.column_types import ColumnType
from ananta.types.schema_types import ColumnDefinition, SchemaDefinition
from psycopg import sql

from .config import PostgresConfig
from .connections import ConnectionSource
from .utils import build_table_name, get_postgres_type

logger = logging.getLogger(__name__.rpartition(".")[0] + ".provider")


# DDL for ``platform__plugin_schema_ownership`` — the lifecycle's own metadata
# table. Lives here (table_definitions) rather than in the plugin so the lifecycle
# substrate has a single owner. Caller is ``bootstrap_for_lifecycle``.
_OWNERSHIP_TABLE_DDL = """
    CREATE TABLE IF NOT EXISTS platform__plugin_schema_ownership (
        plugin_namespace TEXT NOT NULL,
        table_name TEXT NOT NULL,
        schema_snapshot_json JSONB NOT NULL,
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'inactive')),
        installed_at TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
        updated_at TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
        uninstalled_at TIMESTAMP,
        PRIMARY KEY (plugin_namespace, table_name)
    )
"""


class TableDefinitions:
    def __init__(self, config: PostgresConfig, connections: ConnectionSource) -> None:
        self.config = config
        self.connections = connections
        # Mapping of full_table_name -> id_prefix for ID generation
        self._table_id_prefixes: dict[str, str] = {}

    def id_prefix(self, full_table_name: str) -> str | None:
        return self._table_id_prefixes.get(full_table_name)

    def create_schema(self) -> None:
        """Create schema if not exists."""
        with self.connections.get_connection() as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self.config.schema_name)))
            # Autocommit enabled - no explicit commit needed
            logger.debug(f"Schema '{self.config.schema_name}' ensured")

    def create_trigger_function(self) -> None:
        """
        Create trigger function for auto-updating updated_at column.

        This function is applied to all tables with an updated_at column.
        """
        with self.connections.get_connection() as conn, conn.cursor() as cur:
            # Create trigger function
            cur.execute(
                sql.SQL("""
                        CREATE OR REPLACE FUNCTION {}.update_updated_at_column()
                        RETURNS TRIGGER AS $$
                        BEGIN
                            NEW.updated_at = (NOW() AT TIME ZONE 'UTC');
                            RETURN NEW;
                        END;
                        $$ LANGUAGE plpgsql;
                    """).format(sql.Identifier(self.config.schema_name))
            )
            # Autocommit enabled - no explicit commit needed
            logger.debug("Trigger function for updated_at created")

    def create_table(
        self,
        namespace: str,
        table: str,
        columns: dict[str, ColumnType | str | ColumnDefinition],
        table_prefix: str = "rec",
    ) -> None:
        """Create table with column definitions."""
        full_table_name = build_table_name(namespace, table)
        col_parts = self._build_column_definitions(columns, table)

        create_sql = sql.SQL("CREATE TABLE IF NOT EXISTS {} ({})").format(sql.Identifier(self.config.schema_name, full_table_name), sql.SQL(", ").join(col_parts))

        with self.connections.get_connection() as conn, conn.cursor() as cur:
            cur.execute(create_sql)
            if "updated_at" in columns:
                self.create_updated_at_trigger(cur, full_table_name)
            # Store id_prefix for this table for use in upsert operations
            self._table_id_prefixes[full_table_name] = table_prefix
            logger.debug(f"Table {self.config.schema_name}.{full_table_name} created successfully")

    def apply_schema_change_ops(
        self,
        cursor: psycopg.Cursor[Any],
        declared: SchemaDefinition,
        ops: Iterable[sql.Composed],
    ) -> None:
        """Single chokepoint for executing CREATE/ALTER-shape DDL.

        Any caller that wants to apply rendered DDL to the database goes
        through this method (or the purge sibling below). Executing
        ``sql.Composed`` ops directly via ``cursor.execute(op)`` outside the
        provider is an architectural violation: it bypasses the provider's
        bookkeeping (``_table_id_prefixes``) and produces caches that drift
        from on-disk reality. The 2026-05-31 incident traced to exactly that
        gap — the plugin-schema lifecycle was emitting ``CREATE TABLE`` for
        ``core__process_registry`` via the cursor, the prefix cache stayed
        empty, and the first registry upsert at boot fell over.

        Contract: caller owns the transactional connection and threads in
        its cursor; provider executes ops and updates the prefix cache.
        Bookkeeping happens AFTER all ops succeed, so a mid-op failure that
        rolls back the transaction never leaves the cache out of sync.

        ``declared`` carries the source of truth for ``id_prefix`` per
        table. Tables whose ``id_prefix`` is ``None`` are skipped —
        consistent with ``create_table()``'s explicit-prefix-required
        semantics.
        """
        for op in ops:
            cursor.execute(op)
        for table_name, table_schema in declared.tables.items():
            if table_schema.id_prefix is None:
                continue
            full_table_name = build_table_name(declared.namespace, table_name)
            self._table_id_prefixes[full_table_name] = table_schema.id_prefix

    def apply_schema_purge_ops(
        self,
        cursor: psycopg.Cursor[Any],
        namespace: str,
        table_names: Iterable[str],
        ops: Iterable[sql.Composed],
    ) -> None:
        """Sibling of ``apply_schema_change_ops`` for DROP-shape DDL.

        Executes the rendered DROP ops AND scrubs the corresponding
        ``_table_id_prefixes`` entries — closing the same provider/cache
        drift hole on the destructive side. Caller threads in the cursor;
        provider executes + bookkeeps atomically (cache scrub after ops
        succeed, never on partial rollback).
        """
        for op in ops:
            cursor.execute(op)
        for table_name in table_names:
            full_table_name = build_table_name(namespace, table_name)
            self._table_id_prefixes.pop(full_table_name, None)

    def bootstrap_for_lifecycle(self) -> None:
        """Idempotent lifecycle substrate: ownership table + id_prefix cache.

        Two responsibilities, intentionally fused on one provider verb so the
        plugin's ``start_services`` doesn't reach into the database directly:

        1. **Ownership table bootstrap.** ``platform__plugin_schema_ownership``
           is the lifecycle's own metadata — the chicken-and-egg of the
           plugin-schema lifecycle. ``CREATE TABLE IF NOT EXISTS`` here.
        2. **id_prefix cache hydrate.** ``_table_id_prefixes`` is per-instance
           in-memory state that starts empty on every restart. Every install
           path (``apply_schema_change_ops``, ``create_table``) populates the
           cache for tables it actively writes — but the lifecycle's no-op
           and reactivate branches don't run DDL, so previously-installed
           tables never get their prefix re-registered after a restart.
           Hydrating from ownership rows at bootstrap closes that gap: the
           prefix recorded in each ``schema_snapshot_json`` is the source of
           truth for ID generation on subsequent upserts.

        The 2026-05-31 incident traced to gap #2: ``core__process_registry``
        existed on disk from a previous boot, the lifecycle took the
        ``_touch_updated_at`` no-op path (identical-shape re-install), no
        DDL ran, the prefix cache stayed empty, and the registry-persist
        burst failed 1088 times with "id_prefix not registered".
        """
        with self.connections.get_connection() as conn, conn.cursor() as cur:
            cur.execute(_OWNERSHIP_TABLE_DDL)
            cur.execute("SELECT plugin_namespace, table_name, schema_snapshot_json FROM platform__plugin_schema_ownership WHERE status = 'active'")
            rows = cur.fetchall()

        for row in rows:
            namespace = row["plugin_namespace"]
            table_name = row["table_name"]
            snapshot = row["schema_snapshot_json"]
            if not isinstance(snapshot, dict):
                continue
            id_prefix = snapshot.get("id_prefix")
            if not isinstance(id_prefix, str) or not id_prefix:
                continue
            full_table_name = build_table_name(namespace, table_name)
            self._table_id_prefixes[full_table_name] = id_prefix
        logger.debug(
            "bootstrap_for_lifecycle: hydrated %d id_prefix entries from ownership",
            len(rows),
        )

    def _build_column_definitions(self, columns: dict[str, ColumnType | str | ColumnDefinition], table: str) -> list[sql.Composed]:
        """Build SQL column definitions from column specs."""
        col_parts = []
        for col_name, col_definition in columns.items():
            column_sql = self._resolve_column_sql(col_name, col_definition)
            if not column_sql:
                logger.error(f"Skipping empty column definition for {col_name} on table {table}")
                continue
            col_parts.append(sql.SQL("{} {}").format(sql.Identifier(col_name), sql.SQL(column_sql)))  # type: ignore[arg-type]
        return col_parts

    def _resolve_column_sql(self, col_name: str, col_definition: ColumnType | str | ColumnDefinition) -> str:
        """Resolve a column definition to SQL type string."""
        if isinstance(col_definition, ColumnType):
            return self._column_type_to_sql(col_name, col_definition)
        if isinstance(col_definition, ColumnDefinition):
            return self._column_definition_to_sql(col_name, col_definition)
        return str(col_definition).strip()

    def _column_type_to_sql(self, col_name: str, col_type: ColumnType) -> str:
        """Convert simple ColumnType to SQL.

        Per the 2026-06-12 Tier 1.A audit-timestamp design (Option B), the
        auto-default ``NOW() AT TIME ZONE 'UTC'`` applies ONLY to the
        canonical audit pair (``created_at`` / ``updated_at``). Other ``_at``
        columns keep NULL semantics so callers can use ``IS NULL`` guards.
        """
        pg_type = get_postgres_type(col_type)
        if col_type == ColumnType.DATETIME and col_name in {"created_at", "updated_at"}:
            return f"{pg_type} DEFAULT (NOW() AT TIME ZONE 'UTC')"
        return pg_type

    def _column_definition_to_sql(self, col_name: str, col_def: ColumnDefinition) -> str:
        """Convert ColumnDefinition to SQL.

        Per the 2026-06-12 Tier 1.A audit-timestamp design (Option B), the
        canonical audit pair (``created_at`` / ``updated_at``) with no
        declared default gets the auto-stamp; other ``_at`` columns keep
        NULL semantics.
        """
        column_sql = col_def.to_sql(col_name)
        parts = column_sql.split(None, 1)
        column_sql = parts[1] if len(parts) > 1 else self._fallback_type_sql(col_def)

        if col_def.type == ColumnType.DATETIME and col_name in {"created_at", "updated_at"} and col_def.default is None:
            return f"{get_postgres_type(col_def.type)} DEFAULT (NOW() AT TIME ZONE 'UTC')"
        return column_sql

    def _fallback_type_sql(self, col_def: ColumnDefinition) -> str:
        """Generate fallback type SQL for edge cases."""
        pg_type = get_postgres_type(col_def.type)
        if col_def.type == ColumnType.VECTOR and col_def.type_params:
            dimension = col_def.type_params.get("dimension")
            if dimension:
                return f"{pg_type}({dimension})"
        return pg_type

    def create_updated_at_trigger(self, cur: Any, full_table_name: str) -> None:
        """Create trigger for auto-updating updated_at column."""
        trigger_name = f"{full_table_name}_update_updated_at"
        cur.execute(
            sql.SQL("""
                DROP TRIGGER IF EXISTS {} ON {};
                CREATE TRIGGER {}
                BEFORE UPDATE ON {}
                FOR EACH ROW
                EXECUTE FUNCTION {}.update_updated_at_column();
            """).format(
                sql.Identifier(trigger_name),
                sql.Identifier(self.config.schema_name, full_table_name),
                sql.Identifier(trigger_name),
                sql.Identifier(self.config.schema_name, full_table_name),
                sql.Identifier(self.config.schema_name),
            )
        )
        logger.debug(f"Created updated_at trigger for {self.config.schema_name}.{full_table_name}")

    def table_exists(self, namespace: str, table: str) -> bool:
        """
        Check if table exists.

        Args:
            namespace: Namespace for table
            table: Table name

        Returns:
            True if table exists, False otherwise
        """
        full_table_name = build_table_name(namespace, table)

        with self.connections.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.tables
                        WHERE table_schema = %s AND table_name = %s
                    )
                    """,
                (self.config.schema_name, full_table_name),
            )
            result = cur.fetchone()
            return bool(result["exists"]) if result else False
