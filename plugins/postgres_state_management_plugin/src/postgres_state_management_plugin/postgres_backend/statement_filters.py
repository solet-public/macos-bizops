import json
from collections.abc import Callable
from typing import Any

from psycopg import sql

from .statement_values import JSONB_UNSTORABLE

# Sanctioned AND-range comparison operators for the ``build_filter_clauses``
# grammar (Gap-A). Keys are the structured filter ops a caller passes
# (``{"op": "gte", "value": X}``); values are pre-built ``sql.SQL`` operator
# literals — a FIXED dict from string LITERALS, never built from caller input,
# so they are injection-safe. Mirrors the rds twin byte-for-byte.
_COMPARISON_OPERATORS = {
    "lt": sql.SQL("<"),
    "lte": sql.SQL("<="),
    "gt": sql.SQL(">"),
    "gte": sql.SQL(">="),
}


def _build_dict_op_clause(
    ident: sql.Identifier,
    col: str,
    val: dict[str, Any],
    ser: Callable[[Any], Any],
) -> tuple[sql.Composable, list[Any]]:
    """Compile one ``{"op": ...}`` filter entry to ``(clause, params)``.

    Split out of ``build_filter_clauses`` so that method stays rank-A: the
    dict-op grammar (``is_null`` / ``is_not_null`` / the Gap-A AND-range
    ``lt`` / ``lte`` / ``gt`` / ``gte`` / ``json_array_contains``) lives here.
    Operators are FIXED-dict ``sql.SQL`` literals (injection-safe); a comparison
    ``value`` binds through the caller's ``ser`` so it matches the write-path
    serialization. ``json_array_contains`` compiles to
    ``(col)::jsonb @> %s::jsonb`` and binds ``json.dumps([value])``; its value
    must be a non-empty ``str`` with no U+0000 and no surrogate code point,
    which ``jsonb`` cannot hold. With those refused, ``json.dumps([value])``
    is byte-identical to the write path's serialization. Fails loud on a
    missing comparison ``value``, a malformed ``json_array_contains`` value or
    an unknown op.
    """
    op = val.get("op")
    if op == "is_null":
        return sql.SQL("{} IS NULL").format(ident), []
    if op == "is_not_null":
        return sql.SQL("{} IS NOT NULL").format(ident), []
    if op in _COMPARISON_OPERATORS:
        if "value" not in val:
            raise ValueError(f"filter op {op!r} for column {col!r} requires a 'value'")
        clause = sql.SQL("{} {} {}").format(
            ident,
            _COMPARISON_OPERATORS[op],
            sql.Placeholder(),
        )
        return clause, [ser(val["value"])]
    if op == "json_array_contains":
        value = val.get("value")
        if not isinstance(value, str) or not value or JSONB_UNSTORABLE.search(value):
            raise ValueError(
                f"filter op 'json_array_contains' for column {col!r} requires a non-empty str 'value' with no U+0000 and no surrogate code point (got {value!r})",
            )
        clause = sql.SQL("({})::jsonb @> {}::jsonb").format(ident, sql.Placeholder())
        return clause, [json.dumps([value])]
    raise ValueError(
        f"unsupported filter op {op!r} for column {col!r}; expected 'is_null', 'is_not_null', 'lt', 'lte', 'gt', 'gte', or 'json_array_contains'",
    )


# Sanctioned single-scalar aggregate keywords for ``build_aggregate_query``.
# Keys are the structured ops a caller passes; values are pre-built ``sql.SQL``
# keyword literals — a FIXED dict from string LITERALS, never built from caller
# input, so they are injection-safe. ``count`` is handled separately (COUNT(*),
# no column). Extends to ``sum``/``avg`` by adding an entry. Mirrors the rds
# twin byte-for-byte.
_AGGREGATE_KEYWORDS = {
    "max": sql.SQL("MAX"),
    "min": sql.SQL("MIN"),
}


def build_aggregate_expr(op: str, column: str | None) -> sql.Composable:
    """Select the aggregate SQL expression from the closed op-map.

    Owns the op/column fail-fast contract so ``build_aggregate_query`` stays
    rank-A: ``count`` → ``COUNT(*)`` and REJECTS a ``column``; ``max``/``min``
    → ``MAX``/``MIN`` of a REQUIRED ``column`` (rendered via ``sql.Identifier``).
    The keyword is a compile-time ``sql.SQL`` literal from the FIXED map — never
    caller text. Raises ``ValueError`` on an unknown op or an op/column
    mismatch.
    """
    if op == "count":
        if column is not None:
            raise ValueError("count does not accept a 'column'")
        return sql.SQL("COUNT(*)")
    keyword = _AGGREGATE_KEYWORDS.get(op)
    if keyword is None:
        raise ValueError(f"unsupported aggregate op {op!r}; expected 'count', 'max', or 'min'")
    if not isinstance(column, str) or not column:
        raise ValueError(f"{op} aggregate requires a non-empty 'column'")
    return sql.SQL("{}({})").format(keyword, sql.Identifier(column))


def build_filter_clauses(
    conditions: dict[str, Any],
    *,
    serialize: Callable[[Any], Any] | None = None,
) -> tuple[list[sql.Composable], list[Any]]:
    """Compile a filter dict to WHERE clauses + ordered params.

    The sanctioned per-value filter grammar (SQL composition confined
    here; no caller-controlled SQL text). For each ``col: val``:

    * scalar value                 -> ``col = %s``, bound via ``serialize``
      when given else RAW. Callers pass the value serializer matching their
      execution path so the WHERE binding matches how that path WROTE the
      value: autocommit ``update`` passes ``serialize_value_for_sql``
      (datetime->isoformat), the typed txn filter paths pass
      ``serialize_value_for_txn`` (tz-aware->naive UTC, the F1 seam), and
      ``select`` / ``select_ordered`` keep raw (their pre-existing behavior).
      Binding raw here when the write path serialized is the 2026-06-20
      regression Codex caught: a datetime WHERE silently matched 0 rows.
    * list / tuple value           -> ``col = ANY(%s)`` (one bound array;
      each element bound via ``serialize`` when given, else RAW -- mirroring
      the scalar branch so an array filter respects the same write-path
      serialization as a scalar one. The 2026-06-20 follow-up Codex caught:
      binding the array raw while the typed-txn paths wrote tz-aware
      datetimes as naive UTC made ``= ANY`` arrays of aware datetimes
      silently match 0 rows. Empty list matches nothing, unlike ``IN ()``.)
    * ``{"op": "is_null"}``        -> ``col IS NULL``
    * ``{"op": "is_not_null"}``    -> ``col IS NOT NULL``
    * ``{"op": "lt"|"lte"|"gt"|"gte", "value": X}`` -> ``col <op> %s`` (the
      Gap-A AND-range predicate; the ``value`` binds via ``serialize`` like
      the scalar branch). All dict-op compilation lives in
      :func:`_build_dict_op_clause` so this method stays rank-A.

    Every column is rendered via ``sql.Identifier``; every value via
    ``sql.Placeholder``; the operator keywords are compile-time literals.
    """
    ser: Callable[[Any], Any] = serialize if serialize is not None else (lambda value: value)
    clauses: list[sql.Composable] = []
    params: list[Any] = []
    for col, val in conditions.items():
        ident = sql.Identifier(col)
        if isinstance(val, dict):
            clause, extra = _build_dict_op_clause(ident, col, val, ser)
            clauses.append(clause)
            params.extend(extra)
        elif isinstance(val, (list, tuple)):
            clauses.append(sql.SQL("{} = ANY({})").format(ident, sql.Placeholder()))
            params.append([ser(item) for item in val])
        else:
            clauses.append(sql.SQL("{} = {}").format(ident, sql.Placeholder()))
            params.append(ser(val))
    return clauses, params


def build_cursor_clause(order_columns: tuple[str, ...], direction: str) -> sql.Composable:
    """Row-value comparison clause for the ``after`` cursor.

    The comparison operator (``>`` ascending, ``<`` descending) is a
    compile-time literal selected by the validated ``direction`` enum —
    never built from caller input; every column is rendered via
    ``sql.Identifier``. The caller appends the ``after`` values to
    ``params`` in ``order_columns`` order to match the placeholders here.
    """
    cols_csv = sql.SQL(", ").join(sql.Identifier(col) for col in order_columns)
    placeholders = sql.SQL(", ").join(sql.Placeholder() for _ in order_columns)
    if direction == "asc":
        return sql.SQL("({}) > ({})").format(cols_csv, placeholders)
    return sql.SQL("({}) < ({})").format(cols_csv, placeholders)


def build_conflict_predicate(
    predicate: list[Any],
) -> sql.Composed:
    """Compile a structured conflict predicate to an ON CONFLICT WHERE clause.

    Each entry is ``{"column", "op", "value"?}`` with ``op`` in the fixed
    enum ``{is_null, is_not_null, eq}`` (exactly what the partial-unique
    ledger index needs). Column -> ``sql.Identifier``; ``eq`` value ->
    ``sql.Literal`` (NOT a bind placeholder). The literal is deliberate:
    Postgres' ON CONFLICT arbiter inference matches a partial index's
    ``WHERE`` only against a constant-folded predicate, so a bound
    ``is_deleted = $1`` cannot be proven to imply the index's
    ``is_deleted = 0`` at plan time and inference fails — whereas the
    constant ``is_deleted = 0`` matches. The operator keyword is a
    compile-time literal; no caller-controlled SQL text. Clauses AND-joined.
    """
    clauses: list[sql.Composable] = []
    for entry in predicate:
        if not isinstance(entry, dict):
            raise ValueError(f"conflict_predicate entry must be a dict with 'column'/'op'[/'value'], got {type(entry).__name__}")
        column = entry.get("column")
        op = entry.get("op")
        if not isinstance(column, str):
            raise ValueError(f"conflict_predicate entry 'column' must be a str, got {column!r}")
        ident = sql.Identifier(column)
        if op == "is_null":
            clauses.append(sql.SQL("{} IS NULL").format(ident))
        elif op == "is_not_null":
            clauses.append(sql.SQL("{} IS NOT NULL").format(ident))
        elif op == "eq":
            if "value" not in entry:
                raise ValueError(f"conflict_predicate 'eq' entry for column {column!r} requires a 'value'")
            clauses.append(sql.SQL("{} = {}").format(ident, sql.Literal(entry["value"])))
        else:
            raise ValueError(f"unsupported conflict-predicate op {op!r} for column {column!r}; expected 'is_null', 'is_not_null', or 'eq'")
    return sql.SQL(" AND ").join(clauses)
