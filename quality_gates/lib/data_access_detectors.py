"""The five S4 data-access detectors of the SQL-access gate: advisory, they never change its exit code.

Each detector has the gate's S4 registry signature ``detect(module, path, index)`` and judges one module
against the ``ProjectIndex`` built from the whole tree (``data_access_index.py``):

- S4a no-index: a typed query whose filter columns have no declared index leading with one of them
  (``id``, ``external_id``, unique and primary-key columns count as indexed). A query served only by
  walking its ORDER BY index is ``order-walk``; an ordered, limited read with no filter and no index on
  its first order column is ``no-index`` too (each call sorts the table).
- S4b loop-query: a typed query inside a for loop or comprehension whose arguments use the loop
  variable. A loop over a literal or an ALL_CAPS constant is bounded and skipped; a loop over
  ``batched``/``chunk``/``islice`` is marked ``chunked``, not dropped.
- S4c unbounded: a read with no filter and no limit, or ``"unbounded": True``.
- S4d vector-no-index: a ``ColumnType.VECTOR`` column with no hnsw or ivfflat ``IndexDefinition`` in the
  SAME ``TableSchema``.
- S4e json-marker: a non-docstring string with ``::jsonb @>``, ``->>`` or ``LIKE '%..'`` beside a
  SELECT/WHERE/FROM word, a typed filter whose op is like, ilike or contains, or a typed
  ``json_array_contains`` filter on a column no GIN expression index serves (judged only when the
  table's index set is known).

The false-positive rules are those of the 2026-12-01 static data-access audit prototype (prb_fdc4e7bb):
write dicts, ``**`` spreads and non-literal filters are not judged (the index prints why), loops over
constants are bounded, a while loop never binds a loop variable. The gate, not a detector, drops S4a to
S4c findings on tables listed ``bounded`` and counts them.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Final

from quality_gates.lib.data_access_index import (
    FILTER_UNRESOLVED,
    QUERY_UNRESOLVED,
    STANDARD_INDEXED,
    UNRESOLVED_NAME,
    Advisory,
    AdvisorySink,
    ModuleView,
    ProjectIndex,
    Target,
    TypedQuery,
    call_name,
    keyword,
    literal,
    source_text,
)

_BOUNDED_ITERATOR: Final = re.compile(r"[A-Z][A-Z0-9_]*")
_CHUNKED_ITERATOR: Final = re.compile(r"batched|chunk|_chunks|islice|\[\s*i\s*:")
_COMPREHENSIONS: Final = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_JSON_MARKER: Final = re.compile(r"::jsonb\s*@>|->>|\bLIKE\s+'%|\bILIKE\s+'%|metadata\s+LIKE|content\w*\s+LIKE", re.IGNORECASE)
_STATEMENT_WORD: Final = re.compile(r"\b(?:select|where|from)\b", re.IGNORECASE)
_PATTERN_OPS: Final = frozenset({"like", "ilike", "contains"})
_JSON_ARRAY_CONTAINS: Final = "json_array_contains"
_MIN_MARKER_TEXT: Final = 13


@dataclass(frozen=True, slots=True)
class DataAccessFinding:
    """One S4 finding: printed ``[advisory]`` with its fix, never counted toward the exit code."""

    code: str
    kind: str
    path: str
    line: int
    detail: str
    fix: str
    shape: str  # the growth shape of the table it concerns; "" when it concerns no table

    def render(self) -> str:
        return f"[advisory] {self.code} {self.kind} {self.path}:{self.line} {self.detail}; fix: {self.fix}"


# ---------------------------------------------------------------------------
# Typed queries: what counts as one (the prototype's shapes and false-positive rules)
# ---------------------------------------------------------------------------

_READ_CALLS: Final = frozenset({"read_state", "read_records", "read_state_page", "count_records", "count_state", "query_state", "read_state_returning"})
_QUERY_WRAPPERS: Final = frozenset({"query_membership_chunked"})
_WRITE_KEYS: Final = frozenset({"record", "records", "data", "updates"})
_READ_ENVELOPE_KEYS: Final = frozenset({"filters", "order_by", "limit", "unbounded"})


class _UnreadableError(Exception):
    """A query input that cannot be read; carries the advisory kind and the unreadable text."""

    def __init__(self, kind: str, text: str) -> None:
        super().__init__(text)
        self.kind = kind
        self.text = text


@dataclass(frozen=True, slots=True)
class _Parts:
    filter_keys: tuple[str, ...]
    ops: tuple[str, ...]
    op_columns: tuple[tuple[str, str], ...]


class _QueryReader:
    """Reads the typed queries of one module (the prototype's shapes, its false-positive rules kept)."""

    def __init__(self, view: ModuleView, sink: AdvisorySink) -> None:
        self.view = view
        self.sink = sink

    def read(self) -> Iterator[TypedQuery]:
        read_dicts = self._read_call_arguments()
        for node in self.view.dicts:
            try:
                query = self._from_dict(node, read_dicts)
            except _UnreadableError as unreadable:
                self._unreadable(node, unreadable)
                continue
            if query is not None:
                yield query
        for call in self.view.calls:
            try:
                query = self._from_call(call)
            except _UnreadableError as unreadable:
                self._unreadable(call, unreadable)
                continue
            if query is not None:
                yield query

    def _unreadable(self, node: ast.expr, unreadable: _UnreadableError) -> None:
        line = node.lineno
        if unreadable.kind == FILTER_UNRESOLVED:
            detail = f"filters {unreadable.text} is not a readable dict literal; the query is skipped"
        else:
            detail = f"{unreadable.text} {UNRESOLVED_NAME}; the query is skipped"
        self.sink.add(Advisory(unreadable.kind, self.view.path, line, detail), f"{self.view.path}:{line}::{unreadable.text}")

    def _read_call_arguments(self) -> set[int]:
        found: set[int] = set()
        for call in self.view.calls:
            if call_name(call) in _READ_CALLS:
                found.update(id(item) for item in (*call.args, *(kw.value for kw in call.keywords)) if isinstance(item, ast.Dict))
        return found

    def _envelope(self, node: ast.Dict) -> dict[str, ast.expr]:
        keys: dict[str, ast.expr] = {}
        for key, value in zip(node.keys, node.values, strict=True):
            name = self.view.resolve(key) if key is not None else None
            if name is not None:
                keys[name] = value
        return keys

    def _from_dict(self, node: ast.Dict, read_dicts: set[int]) -> TypedQuery | None:
        keys = self._envelope(node)
        if "table" not in keys or _WRITE_KEYS & keys.keys():
            return None
        if id(node) not in read_dicts and not _READ_ENVELOPE_KEYS & keys.keys():
            return None
        table = self._name(keys["table"])
        filters = keys.get("filters")
        if filters is not None and not isinstance(filters, ast.Dict):
            raise _UnreadableError(FILTER_UNRESOLVED, source_text(filters))
        parts = self._filters(filters)
        order = self._order(keys.get("order_by"), node.lineno, filtered=bool(parts.filter_keys))
        unbounded = keys.get("unbounded")
        return TypedQuery(self.view.path, node.lineno, table, self._dict_namespace(node), parts.filter_keys, parts.ops, parts.op_columns, order, "limit" in keys, _flag(unbounded), node)

    def _dict_namespace(self, node: ast.Dict) -> str | None:
        parent = self.view.parents.get(id(node))
        if isinstance(parent, ast.keyword):
            parent = self.view.parents.get(id(parent))
        if isinstance(parent, ast.Call) and parent.args and parent.args[0] is not node:
            return self.view.resolve(parent.args[0])
        return None

    def _from_call(self, call: ast.Call) -> TypedQuery | None:
        name = call_name(call)
        filters = keyword(call, "filters")
        wrapper = name in _QUERY_WRAPPERS
        if not wrapper and not isinstance(filters, ast.Dict):
            return None
        if isinstance(filters, ast.Dict) and "table" in self._envelope(filters):
            return None  # a {table, filters} envelope passed as filters=: read once, as its dict
        table_node = keyword(call, "table") or (call.args[0] if call.args else None)
        if table_node is None:
            return None
        table = self._name(table_node)
        parts = self._filters(filters if isinstance(filters, ast.Dict) else None)
        if wrapper:
            parts = self._wrapper_parts(call, parts)
        order = self._order(keyword(call, "order_by"), call.lineno, filtered=bool(parts.filter_keys))
        unbounded = keyword(call, "unbounded")
        namespace = self.view.resolve(keyword(call, "namespace"))
        return TypedQuery(self.view.path, call.lineno, table, namespace, parts.filter_keys, parts.ops, parts.op_columns, order, keyword(call, "limit") is not None, _flag(unbounded), call)

    def _wrapper_parts(self, call: ast.Call, parts: _Parts) -> _Parts:
        column = keyword(call, "column")
        extra = keyword(call, "extra_filters")
        if extra is not None and not isinstance(extra, ast.Dict) and not (isinstance(extra, ast.Constant) and extra.value is None):
            raise _UnreadableError(FILTER_UNRESOLVED, source_text(extra))
        extra_parts = self._filters(extra if isinstance(extra, ast.Dict) else None)
        keys = parts.filter_keys + extra_parts.filter_keys + ((self._name(column),) if column is not None else ())
        return _Parts(keys, parts.ops + extra_parts.ops, parts.op_columns + extra_parts.op_columns)

    def _name(self, node: ast.expr) -> str:
        name = self.view.resolve(node)
        if name is None:
            raise _UnreadableError(QUERY_UNRESOLVED, source_text(node))
        return name

    def _filters(self, node: ast.Dict | None) -> _Parts:
        if node is None:
            return _Parts((), (), ())
        keys: list[str] = []
        op_columns: list[tuple[str, str]] = []
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                raise _UnreadableError(FILTER_UNRESOLVED, f"**{source_text(value)}")
            column = self._name(key)
            keys.append(column)
            if isinstance(value, ast.Dict):
                op_columns.extend((column, op) for op_key, op_value in zip(value.keys, value.values, strict=True) if literal(op_key) == "op" and (op := literal(op_value)) is not None)
        return _Parts(tuple(keys), tuple(op for _, op in op_columns), tuple(op_columns))

    def _order(self, node: ast.expr | None, line: int, *, filtered: bool) -> tuple[str | None, ...]:
        """ORDER BY columns; an unreadable one is None.

        With a filter, S4a judges the filters and its line says the order is unknown. With no filter S4a
        would judge only the order, so an unreadable first column prints one query-unresolved line and S4a
        does not judge the query; S4b and S4c still do.
        """
        items = _order_items(node)
        columns = tuple(_order_column(self.view.resolve(item)) for item in items)
        if items and columns[0] is None and not filtered:
            self._unjudged_order(items[0], line)
        return columns

    def _unjudged_order(self, item: ast.expr, line: int) -> None:
        text = source_text(item)
        detail = f"the first ORDER BY item {text} {UNRESOLVED_NAME} and the query has no filter; S4a does not judge it, S4b and S4c still do"
        self.sink.add(Advisory(QUERY_UNRESOLVED, self.view.path, line, detail), f"{self.view.path}:{line}::order::{text}")


def _order_items(node: ast.expr | None) -> list[ast.expr]:
    """The ORDER BY column expressions: each element, or the first item of a (column, direction) pair."""
    if node is None:
        return []
    elements: Sequence[ast.expr] = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
    return [element.elts[0] if isinstance(element, (ast.List, ast.Tuple)) and element.elts else element for element in elements]


def _order_column(name: str | None) -> str | None:
    """The column of a resolved ORDER BY text: "name ASC" orders by column name."""
    return name.split()[0] if name and name.strip() else name


def _flag(node: ast.expr | None) -> bool | None:
    """The ``unbounded`` value: False when absent, the literal's truth, None when it is not a literal."""
    if node is None:
        return False
    if isinstance(node, ast.Constant):
        return node.value is True
    return None


def read_queries(view: ModuleView, sink: AdvisorySink) -> Iterator[TypedQuery]:
    """The typed queries of one module, for ``build_index``; each unreadable one is one advisory."""
    return _QueryReader(view, sink).read()


# ---------------------------------------------------------------------------
# S4a no-index
# ---------------------------------------------------------------------------


def _order_text(order: Sequence[str | None]) -> list[str]:
    return [column if column is not None else "<unreadable>" for column in order]


def _unserved(query: TypedQuery, target: Target, columns: list[str]) -> DataAccessFinding:
    """Filters with no index leading with any of them: order-walk when the first ORDER BY column is indexed."""
    first = query.order[0] if query.order else None
    if first is not None and first in target.leading:
        detail = f"table {target.label}: filters {columns} have no declared index; it is served only by walking the order index on {first!r} and filtering, so its cost follows the filter density"
        fix = f"declare an IndexDefinition leading with the most selective of {columns} (then {first!r}) on its TableSchema"
        return DataAccessFinding("S4a", "order-walk", query.path, query.line, detail, fix, target.shape)
    unknown = "; its first ORDER BY column is not readable, so whether an order index serves it is unknown" if query.order and first is None else ""
    leading = sorted(target.leading - STANDARD_INDEXED)
    detail = f"table {target.label}: filters {columns} have no declared index leading with any of them (leading index columns {leading}){unknown}"
    fix = f"declare an IndexDefinition leading with the most selective of {columns} on its TableSchema, or filter on an indexed column"
    return DataAccessFinding("S4a", "no-index", query.path, query.line, detail, fix, target.shape)


def _no_index(query: TypedQuery, target: Target) -> DataAccessFinding | None:
    columns = sorted(set(query.filter_keys))
    if columns and not any(column in target.leading for column in columns):
        return _unserved(query, target, columns)
    first = query.order[0] if query.order else None
    if not columns and query.has_limit and first is not None and first not in target.leading:  # an unreadable first column: the reader printed it
        order = _order_text(query.order)
        detail = f"table {target.label}: order by {order} with no filter and no index on {first!r}, so each call sorts the whole table"
        fix = f"declare IndexDefinition(columns=[{first!r}, ...]) on its TableSchema"
        return DataAccessFinding("S4a", "no-index", query.path, query.line, detail, fix, target.shape)
    return None


def detect_no_index(module: ast.Module, path: str, index: ProjectIndex) -> Iterator[DataAccessFinding]:
    del module  # S4a reads the queries the index pass extracted from this module
    for query in index.queries.get(path, ()):
        target = index.target(query)
        finding = _no_index(query, target) if target.index_set_known else None
        if finding is not None:
            yield finding


# ---------------------------------------------------------------------------
# S4b loop-query
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Loop:
    targets: frozenset[str]
    chunked: bool


def _names(node: ast.AST | None) -> frozenset[str]:
    return frozenset(item.id for item in ast.walk(node) if isinstance(item, ast.Name)) if node is not None else frozenset()


def _loop_of(node: ast.AST) -> _Loop | None:
    """The loop a node opens, or None when it opens none or iterates a literal or an ALL_CAPS constant."""
    if isinstance(node, ast.While):
        return _Loop(frozenset(), chunked=False)
    if isinstance(node, (ast.For, ast.AsyncFor)):
        iterator, target = node.iter, node.target
    elif isinstance(node, _COMPREHENSIONS) and node.generators:
        iterator, target = node.generators[0].iter, node.generators[0].target
    else:
        return None
    text = ast.unparse(iterator)
    if isinstance(iterator, (ast.List, ast.Tuple, ast.Set)) or _BOUNDED_ITERATOR.fullmatch(text):
        return None
    return _Loop(_names(target), chunked=bool(_CHUNKED_ITERATOR.search(text)))


def loop_stacks(module: ast.Module) -> dict[int, tuple[_Loop, ...]]:
    """For each node id, the loops around it, outermost first (iterative: deep trees do not recurse)."""
    stacks: dict[int, tuple[_Loop, ...]] = {}
    pending: list[tuple[ast.AST, tuple[_Loop, ...]]] = [(module, ())]
    while pending:
        node, stack = pending.pop()
        loop = _loop_of(node)
        inner = (*stack, loop) if loop is not None else stack
        stacks[id(node)] = inner
        pending.extend((child, inner) for child in ast.iter_child_nodes(node))
    return stacks


def detect_loop_query(module: ast.Module, path: str, index: ProjectIndex) -> Iterator[DataAccessFinding]:
    queries = index.queries.get(path, ())
    if not queries:
        return
    stacks = loop_stacks(module)
    for query in queries:
        stack = stacks.get(id(query.node), ())
        used = _names(query.node)
        variables = sorted({name for loop in stack for name in loop.targets & used})
        if not variables:
            continue
        mode = "chunked" if all(loop.chunked for loop in stack) else "per-item"
        target = index.target(query)
        detail = f"({mode}) table {target.label}: typed query inside a loop whose arguments use the loop variable {variables} (filters {sorted(set(query.filter_keys))})"
        fix = "read the whole set in one query with a list filter or query_membership_chunked, outside the loop"
        yield DataAccessFinding("S4b", "loop-query", query.path, query.line, detail, fix, target.shape)


# ---------------------------------------------------------------------------
# S4c unbounded read
# ---------------------------------------------------------------------------


def _unbounded_reason(query: TypedQuery) -> str | None:
    if query.unbounded is True:
        return 'read with "unbounded": True, which opts out of the row bound'
    if query.unbounded is None:
        return 'read whose "unbounded" is not a literal, judged as possibly unbounded'
    if not query.filter_keys and not query.has_limit:
        return "read with no filter and no limit"
    return None


def detect_unbounded_read(module: ast.Module, path: str, index: ProjectIndex) -> Iterator[DataAccessFinding]:
    del module  # S4c reads the queries the index pass extracted from this module
    for query in index.queries.get(path, ()):
        reason = _unbounded_reason(query)
        if reason is None:
            continue
        target = index.target(query)
        fix = "filter on an indexed column and set a limit, or page it with query_ordered"
        yield DataAccessFinding("S4c", "unbounded", query.path, query.line, f"table {target.label}: {reason}", fix, target.shape)


# ---------------------------------------------------------------------------
# S4d vector-no-index
# ---------------------------------------------------------------------------


def detect_vector_no_index(module: ast.Module, path: str, index: ProjectIndex) -> Iterator[DataAccessFinding]:
    del module  # S4d reads the declarations the index pass extracted from this module
    for decl in index.declarations.get(path, ()):
        if not decl.index_set_known:
            continue
        indexed = decl.ann_indexed_columns()
        target = index.target_of_declaration(decl)
        for column, line in decl.vector_columns:
            if column in indexed:
                continue
            detail = f"table {target.label}: VECTOR column {column!r} has no hnsw or ivfflat IndexDefinition in this TableSchema"
            fix = f'declare IndexDefinition(name=..., columns=[{column!r}], using="hnsw", column_operator_classes=...) in the same TableSchema'
            yield DataAccessFinding("S4d", "vector-no-index", path, line, detail, fix, target.shape)


# ---------------------------------------------------------------------------
# S4e json-marker
# ---------------------------------------------------------------------------


def _docstring_id(node: ast.AST) -> int | None:
    if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) or not node.body:
        return None
    first = node.body[0]
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return id(first.value)
    return None


def _joined_text(node: ast.JoinedStr) -> str:
    """An f-string as one text: literal parts verbatim, each {...} a space (the gate's S2 reading)."""
    return "".join(value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else " " for value in node.values)


def string_literals(module: ast.Module) -> Iterator[tuple[int, str]]:
    """(lineno, text) of every string except docstrings; an f-string is one text.

    ``ast.walk`` yields a node before its children, so a docstring's owner and an f-string are seen
    before the constants they hold.
    """
    skip: set[int] = set()
    for node in ast.walk(module):
        docstring = _docstring_id(node)
        if docstring is not None:
            skip.add(docstring)
        if isinstance(node, ast.JoinedStr):
            skip.update(id(value) for value in node.values)
            yield node.lineno, _joined_text(node)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node.lineno, node.value


def _snippet(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= 100 else flat[:99] + "…"


def detect_json_marker(module: ast.Module, path: str, index: ProjectIndex) -> Iterator[DataAccessFinding]:
    for query in index.queries.get(path, ()):
        ops = sorted(set(query.ops) & _PATTERN_OPS)
        if ops:
            target = index.target(query)
            detail = f"table {target.label}: filter op {ops} on {sorted(set(query.filter_keys))} cannot use a btree index"
            fix = 'filter on an indexed column, or declare a trigram index (using="gin", gin_trgm_ops) for the pattern'
            yield DataAccessFinding("S4e", "json-marker", path, query.line, detail, fix, target.shape)
        yield from _json_array_findings(query, path, index)
    for line, text in string_literals(module):
        if len(text) < _MIN_MARKER_TEXT:
            continue
        marker = _JSON_MARKER.search(text)
        if marker is not None and _STATEMENT_WORD.search(text):
            detail = f"raw SQL string matches {marker.group(0)!r}, which no btree index serves: {_snippet(text)}"
            fix = "promote the JSON field or pattern to a typed, indexed column and filter on it"
            yield DataAccessFinding("S4e", "json-marker", path, line, detail, fix, "")


def _json_array_findings(query: TypedQuery, path: str, index: ProjectIndex) -> Iterator[DataAccessFinding]:
    """S4e for a ``json_array_contains`` filter on a column no GIN expression index serves.

    Judged only when the table's index set is known; an unknown set already printed index-unresolved.
    """
    columns = sorted({column for column, op in query.op_columns if op == _JSON_ARRAY_CONTAINS})
    if not columns:
        return
    target = index.target(query)
    if not target.index_set_known:
        return
    for column in columns:
        if column in target.json_indexed:
            continue
        detail = f"table {target.label}: filter op json_array_contains on {column!r} has no GIN expression index over {column!r}, so every call casts and scans every row"
        key = f"{column}_jsonb"
        fix = f'declare IndexDefinition(columns=["{key}"], using="gin", expression_columns={{"{key}": "({column}::jsonb)"}}, column_operator_classes={{"{key}": "jsonb_path_ops"}})'
        yield DataAccessFinding("S4e", "json-marker", path, query.line, detail, fix, target.shape)
