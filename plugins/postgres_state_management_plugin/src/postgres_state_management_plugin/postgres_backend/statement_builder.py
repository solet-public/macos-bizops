from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from psycopg import sql

from .config import PostgresConfig
from .statement_filters import build_aggregate_expr, build_cursor_clause, build_filter_clauses
from .statement_values import serialize_value_for_sql, serialize_value_for_txn
from .utils import build_table_name


class StatementBuilder:
    def __init__(self, config: PostgresConfig) -> None:
        self.config = config

    def build_insert_sql(
        self,
        namespace: str,
        table: str,
        data: dict[str, Any],
        *,
        serialize: Callable[[Any], Any] = serialize_value_for_sql,
    ) -> tuple[sql.Composed, list[Any]]:
        """Compose ``INSERT ... RETURNING id`` (no id generation; matches insert)."""
        full_table_name = build_table_name(namespace, table)
        columns = list(data.keys())
        params = [serialize(data[col]) for col in columns]
        composed = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING id").format(
            sql.Identifier(self.config.schema_name, full_table_name),
            sql.SQL(", ").join(sql.Identifier(col) for col in columns),
            sql.SQL(", ").join(sql.Placeholder() for _ in columns),
        )
        return composed, params

    def build_update_sql(
        self,
        namespace: str,
        table: str,
        conditions: dict[str, Any],
        updates: dict[str, Any],
        *,
        serialize: Callable[[Any], Any] = serialize_value_for_sql,
    ) -> tuple[sql.Composed, list[Any]]:
        """Compose ``UPDATE ... SET ... WHERE ...``; WHERE via the shared grammar."""
        full_table_name = build_table_name(namespace, table)
        set_clauses: list[sql.Composable] = []
        params: list[Any] = []
        for col, val in updates.items():
            set_clauses.append(sql.SQL("{} = {}").format(sql.Identifier(col), sql.Placeholder()))
            params.append(serialize(val))
        where_clauses, where_params = build_filter_clauses(conditions, serialize=serialize)
        params.extend(where_params)
        composed = sql.SQL("UPDATE {} SET {} WHERE {}").format(
            sql.Identifier(self.config.schema_name, full_table_name),
            sql.SQL(", ").join(set_clauses),
            sql.SQL(" AND ").join(where_clauses),
        )
        return composed, params

    def build_select_sql(
        self,
        namespace: str,
        table: str,
        conditions: dict[str, Any] | None = None,
        limit: int | None = None,
        *,
        serialize: Callable[[Any], Any] | None = None,
    ) -> tuple[sql.Composed, list[Any]]:
        """Compose ``SELECT * ... [WHERE ...] [LIMIT ...]``; WHERE via the grammar.

        ``serialize`` defaults to None (raw scalar filters — the autocommit
        ``select`` behavior); the typed txn ``query_state`` passes
        ``serialize_value_for_txn`` so its WHERE honors the F1 seam.
        """
        full_table_name = build_table_name(namespace, table)
        select_parts: list[sql.Composable] = [sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.config.schema_name, full_table_name))]
        params: list[Any] = []
        if conditions:
            where_clauses, where_params = build_filter_clauses(conditions, serialize=serialize)
            params.extend(where_params)
            select_parts.append(sql.SQL(" WHERE "))
            select_parts.append(sql.SQL(" AND ").join(where_clauses))
        if limit:
            select_parts.append(sql.SQL(" LIMIT {}").format(sql.Literal(limit)))
        return sql.SQL("").join(select_parts), params

    def build_increment_returning(
        self,
        namespace: str,
        table: str,
        filters: dict[str, Any],
        column: str,
        by: int,
        *,
        serialize: Callable[[Any], Any] = serialize_value_for_txn,
    ) -> tuple[sql.Composed, list[Any]]:
        """Compose ``UPDATE {t} SET {c}={c}+%s WHERE {filters} RETURNING {c}``.

        Backs the atomic self-referential cursor allocator (txn-only): ``column``
        via ``sql.Identifier``; ``by`` + every filter value via
        ``sql.Placeholder``; ``+`` / ``RETURNING`` compile-time literals; WHERE
        via the shared ``= ANY``/null grammar (so a list filter fuses the
        Mapping-A status gate). ``serialize`` defaults to
        ``serialize_value_for_txn`` (its only caller is the typed txn path, so
        scalar WHERE filters honor the F1 seam). Does NOT touch ``updated_at`` —
        the BEFORE-UPDATE trigger maintains it.
        """
        full_table_name = build_table_name(namespace, table)
        where_clauses, where_params = build_filter_clauses(filters, serialize=serialize)
        column_ident = sql.Identifier(column)
        composed = sql.SQL("UPDATE {} SET {} = {} + {} WHERE {} RETURNING {}").format(
            sql.Identifier(self.config.schema_name, full_table_name),
            column_ident,
            column_ident,
            sql.Placeholder(),
            sql.SQL(" AND ").join(where_clauses),
            column_ident,
        )
        return composed, [by, *where_params]

    def build_acquire_lease_returning(
        self,
        namespace: str,
        table: str,
        filters: dict[str, Any],
        lease_column: str,
        now: datetime,
        set_values: dict[str, Any],
        *,
        serialize: Callable[[Any], Any] = serialize_value_for_txn,
    ) -> tuple[sql.Composed, list[Any]]:
        """Compose the atomic expiry-fenced lease-acquire CAS.

        ``UPDATE {t} SET {set} WHERE {filters} AND ({lease} IS NULL OR {lease}
        < %s) RETURNING id`` — the disjunctive availability predicate the flat
        equality / ``= ANY`` / null grammar cannot express. ONE statement, so
        the row lock, the "free OR expired" check, and the write are atomic (no
        read-then-write TOCTOU that a token-fenced lease would re-open).

        ``filters`` is the row-identity equality match (the shared
        ``build_filter_clauses`` grammar); ``lease_column`` is the expiry
        column, claimed iff it ``IS NULL`` or is strictly older than ``now``;
        ``set_values`` are the columns written on a successful claim (e.g. the
        new expiry window + a fresh fence token). Every column via
        ``sql.Identifier``; every value via ``sql.Placeholder``; the
        ``IS NULL OR <`` keywords are compile-time literals — no
        caller-controlled SQL text.

        ``serialize`` defaults to ``serialize_value_for_txn`` (the F1 naive-UTC
        seam) and is applied to the ``set`` values, the scalar ``filters``, AND
        the ``now`` threshold. This is REQUIRED, not cosmetic: the ``< now``
        comparison must bind the threshold the same way the stored expiry was
        written (naive UTC); the autocommit ``isoformat``-with-offset serializer
        would skew a tz-aware threshold and silently break the CAS (the
        2026-06-20 datetime-CAS class of defect). Param order is
        ``[set..., filters..., now]``.

        Does NOT touch ``updated_at`` — the BEFORE-UPDATE trigger maintains it
        (the caller confirms per-table trigger coverage; if a table lacks the
        trigger it adds ``updated_at`` to ``set_values``).
        """
        full_table_name = build_table_name(namespace, table)
        set_clauses: list[sql.Composable] = []
        params: list[Any] = []
        for col, val in set_values.items():
            set_clauses.append(sql.SQL("{} = {}").format(sql.Identifier(col), sql.Placeholder()))
            params.append(serialize(val))
        where_clauses, where_params = build_filter_clauses(filters, serialize=serialize)
        params.extend(where_params)
        lease_ident = sql.Identifier(lease_column)
        where_clauses.append(sql.SQL("({} IS NULL OR {} < {})").format(lease_ident, lease_ident, sql.Placeholder()))
        params.append(serialize(now))
        composed = sql.SQL("UPDATE {} SET {} WHERE {} RETURNING id").format(
            sql.Identifier(self.config.schema_name, full_table_name),
            sql.SQL(", ").join(set_clauses),
            sql.SQL(" AND ").join(where_clauses),
        )
        return composed, params

    def build_aggregate_query(
        self,
        namespace: str,
        table: str,
        op: str,
        column: str | None,
        filters: dict[str, Any],
        *,
        serialize: Callable[[Any], Any] | None = None,
    ) -> tuple[sql.Composed, list[Any]]:
        """Compose ``SELECT {AGG} AS value FROM {t} [WHERE {filters}]``.

        ``AGG`` is chosen by ``build_aggregate_expr`` from the closed op-map
        (``COUNT(*)`` / ``MAX({col})`` / ``MIN({col})``; column via
        ``sql.Identifier``, keyword a compile-time literal — no caller SQL).
        ``filters`` uses the shared ``build_filter_clauses`` grammar (equality
        / ``= ANY`` / ``is_null`` / ``is_not_null`` / Gap-A range); empty
        filters → no ``WHERE``. Returns exactly one row, one column ``value``.

        NO auto ``is_deleted`` exclusion (mirrors ``query_state``, NOT
        ``query_ordered``) — the caller passes ``is_deleted`` in ``filters`` if
        wanted. ``serialize`` defaults to ``None`` (raw scalar filters, the
        autocommit behavior); the typed-txn path passes ``serialize_value_for_txn``
        so its WHERE honors the F1 seam.
        """
        expr = build_aggregate_expr(op, column)
        full_table_name = build_table_name(namespace, table)
        select_parts: list[sql.Composable] = [sql.SQL("SELECT {} AS value FROM {}").format(expr, sql.Identifier(self.config.schema_name, full_table_name))]
        params: list[Any] = []
        if filters:
            where_clauses, where_params = build_filter_clauses(filters, serialize=serialize)
            params.extend(where_params)
            select_parts.append(sql.SQL(" WHERE "))
            select_parts.append(sql.SQL(" AND ").join(where_clauses))
        return sql.SQL("").join(select_parts), params

    def build_delete_sql(
        self,
        namespace: str,
        table: str,
        conditions: dict[str, Any],
        *,
        soft_delete: bool = True,
        serialize: Callable[[Any], Any] = serialize_value_for_txn,
    ) -> tuple[sql.Composed, list[Any]]:
        """Compose a delete; WHERE via the shared grammar (the typed-txn path).

        ``soft_delete=True`` (default) → ``UPDATE ... SET is_deleted = 1 WHERE
        ...`` (reuses ``build_update_sql``, mirroring the autocommit
        ``delete``'s soft path). ``soft_delete=False`` → ``DELETE FROM ... WHERE
        ...``. ``serialize`` defaults to ``serialize_value_for_txn`` (its
        transaction callers use it to honor the F1 seam). Autocommit hard
        delete passes an identity serializer to retain its raw scalar binding.
        """
        if soft_delete:
            return self.build_update_sql(namespace, table, conditions, {"is_deleted": 1}, serialize=serialize)
        full_table_name = build_table_name(namespace, table)
        where_clauses, where_params = build_filter_clauses(conditions, serialize=serialize)
        composed = sql.SQL("DELETE FROM {} WHERE {}").format(
            sql.Identifier(self.config.schema_name, full_table_name),
            sql.SQL(" AND ").join(where_clauses),
        )
        return composed, where_params

    def build_upsert_sql(
        self,
        full_table_name: str,
        columns: list[str],
        conflict_columns: list[str],
        *,
        on_conflict_do_nothing: bool = False,
        conflict_predicate_sql: sql.Composed | None = None,
    ) -> sql.Composed:
        """Build an ``INSERT ... ON CONFLICT`` statement.

        Default path: ``ON CONFLICT (cols) DO UPDATE SET ... RETURNING id`` —
        the idempotent upsert. When ``on_conflict_do_nothing`` is set the
        statement becomes ``ON CONFLICT (cols) [WHERE <predicate>] DO NOTHING
        RETURNING id`` (the partial-unique-index path); ``RETURNING id`` then
        yields a row ONLY on insert, never on the skipped-conflict path.
        """
        placeholders = [sql.Placeholder() for _ in columns]
        col_ids = [sql.Identifier(col) for col in columns]
        conflict_ids = [sql.Identifier(col) for col in conflict_columns]
        insert_head = sql.SQL("INSERT INTO {} ({}) VALUES ({}) ON CONFLICT ({})").format(
            sql.Identifier(self.config.schema_name, full_table_name),
            sql.SQL(", ").join(col_ids),
            sql.SQL(", ").join(placeholders),
            sql.SQL(", ").join(conflict_ids),
        )

        if on_conflict_do_nothing:
            if conflict_predicate_sql is not None:
                return sql.SQL("{} WHERE {} DO NOTHING RETURNING id").format(insert_head, conflict_predicate_sql)
            return sql.SQL("{} DO NOTHING RETURNING id").format(insert_head)

        update_columns = [col for col in columns if col not in conflict_columns]
        update_set = self._build_update_set(update_columns, conflict_columns)
        return sql.SQL("{} DO UPDATE SET {} RETURNING id").format(insert_head, update_set)

    def _build_update_set(self, update_columns: list[str], conflict_columns: list[str]) -> sql.Composed:
        """Build the SET clause for upsert."""
        if update_columns:
            return sql.SQL(", ").join(sql.SQL("{} = EXCLUDED.{}").format(sql.Identifier(col), sql.Identifier(col)) for col in update_columns)
        # All columns are conflict columns - use dummy update for RETURNING to work
        dummy_col = conflict_columns[0]
        return sql.SQL("{} = EXCLUDED.{}").format(sql.Identifier(dummy_col), sql.Identifier(dummy_col))

    def build_select_ordered_sql(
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
    ) -> tuple[sql.Composed, list[Any]]:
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
        full_table_name = build_table_name(namespace, table)

        select_parts: list[sql.Composable] = [sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.config.schema_name, full_table_name))]
        params: list[Any] = []
        where_clauses: list[sql.Composable] = []

        condition_clauses, condition_params = build_filter_clauses(conditions)
        where_clauses.extend(condition_clauses)
        params.extend(condition_params)

        if not include_deleted:
            where_clauses.append(sql.SQL("{} = 0").format(sql.Identifier("is_deleted")))

        if after is not None:
            where_clauses.append(build_cursor_clause(order_columns, direction))
            params.extend(after)

        if where_clauses:
            select_parts.append(sql.SQL(" WHERE "))
            select_parts.append(sql.SQL(" AND ").join(where_clauses))

        direction_kw = sql.SQL("ASC") if direction == "asc" else sql.SQL("DESC")
        order_sql = sql.SQL(", ").join(sql.SQL("{} {}").format(sql.Identifier(col), direction_kw) for col in order_columns)
        select_parts.append(sql.SQL(" ORDER BY "))
        select_parts.append(order_sql)
        select_parts.append(sql.SQL(" LIMIT {}").format(sql.Literal(limit)))

        select_sql = sql.SQL("").join(select_parts)

        return select_sql, params
