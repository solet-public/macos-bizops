"""ProjectIndex: what the tree declares and queries, read once per run for the S4 data-access detectors.

The SQL-access gate (``quality_gates/sql_access_gate.py``) reads every in-scope non-test module once and
builds this index before its S4 detectors run, because a query is judged against declarations that live
in other files (design call 1 of plan s4-data-access-detector). The index holds:

- the declared tables: each ``TableSchema`` with its namespace (from the ``SchemaDefinition`` in the
  same function, else the same module), its unique and primary-key columns, its ``IndexDefinition``
  columns, ``using`` and ``where``, and its ``ColumnType.VECTOR`` columns;
- every typed query in each module: a dict literal with a ``"table"`` key, a call with a
  ``filters={...}`` keyword, or ``query_membership_chunked``;
- the committed growth record ``quality_gates/table_growth.txt``.

Constants (design call 7, with the Operator's one hop of 2026-12-01): a name resolves to a string literal
assigned at module level in the SAME module, or, through ONE ``from M import NAME``, to a string literal
assigned at module level in M itself, where M is a scanned module. An import inside a function binds the
name in that function only (the cycle-breaking form). Everything else is unresolved: a chain (M imported
NAME itself), an ``as`` alias, a star import, ``m.X``, a name with two values, a computed value.
``resolve_constants`` is the one function that decides which imports resolve.

One rule for an input the index cannot read (rul_becb4bed: use the best value and say so): it records
exactly one ``Advisory``, rendered ``S4 <kind>: <path>:<lineno> <detail>``, and never refuses. What the
advisory skips is named in its text.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Final, cast

STANDARD_INDEXED: Final = frozenset({"id", "external_id"})
ANN_METHODS: Final = frozenset({"hnsw", "ivfflat"})

INDEX_UNRESOLVED: Final = "index-unresolved"
COLUMNS_UNRESOLVED: Final = "columns-unresolved"
QUERY_UNRESOLVED: Final = "query-unresolved"
FILTER_UNRESOLVED: Final = "filter-unresolved"
TABLE_UNDECLARED: Final = "table-undeclared"
# What an unresolved name is told: the constants rule (resolve_constants) in one phrase.
UNRESOLVED_NAME: Final = "does not resolve to a string literal (in its module, or through one from-import of a scanned module)"
GROWTH_FILE_MISSING: Final = "growth-file-missing"
GROWTH_ROW_MALFORMED: Final = "growth-row-malformed"
CHANGED_FROM_FAILED: Final = "changed-from-failed"
ALLOWLIST_EXPIRED: Final = "allowlist-expired"
ALLOWLIST_MALFORMED: Final = "allowlist-malformed"
DETECTOR_FAILED: Final = "detector-failed"
# Advisories about the run's own inputs, not about one scanned source file: --changed-from never narrows them.
RUN_LEVEL_KINDS: Final = frozenset({GROWTH_FILE_MISSING, GROWTH_ROW_MALFORMED, CHANGED_FROM_FAILED, ALLOWLIST_EXPIRED, ALLOWLIST_MALFORMED, DETECTOR_FAILED})

GROWS: Final = "grows"
BOUNDED: Final = "bounded"
UNCLASSIFIED: Final = "unclassified"

_IDENTIFIER: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_GROWTH_ROW: Final = re.compile(r"(?P<namespace>[A-Za-z0-9_-]+)\.(?P<table>[A-Za-z0-9_]+)\s+(?P<shape>grows|bounded)\s+(?P<rows>\d+)\s+(?P<measured>\S+)")


@dataclass(frozen=True, slots=True)
class Advisory:
    """One input the detector could not read, or a run-level input problem."""

    kind: str
    path: str
    line: int
    detail: str

    def render(self) -> str:
        return f"S4 {self.kind}: {self.path}:{self.line} {self.detail}"


class AdvisorySink:
    """Collects advisories, keeping exactly one per distinct (kind, key) the plan names."""

    def __init__(self) -> None:
        self.items: list[Advisory] = []
        self._seen: set[tuple[str, str]] = set()

    def add(self, advisory: Advisory, key: str) -> None:
        if (advisory.kind, key) in self._seen:
            return
        self._seen.add((advisory.kind, key))
        self.items.append(advisory)


# ---------------------------------------------------------------------------
# Constants (design call 7 and the one hop)
# ---------------------------------------------------------------------------


def literal(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _assigned(statement: ast.Assign) -> Iterator[tuple[str, str | None]]:
    for target in statement.targets:
        if isinstance(target, ast.Name):
            yield target.id, literal(statement.value)
        else:
            yield from ((node.id, None) for node in ast.walk(target) if isinstance(node, ast.Name))


def _bindings(statement: ast.stmt, hops: Mapping[int, str]) -> Iterator[tuple[str, str | None]]:
    """(name, string or None) for each name a module-level statement binds; an import binds its hop or None."""
    if isinstance(statement, ast.Assign):
        yield from _assigned(statement)
    elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
        yield statement.target.id, literal(statement.value)
    elif isinstance(statement, ast.ImportFrom):
        yield from ((alias.asname or alias.name, hops.get(id(alias))) for alias in statement.names)
    elif isinstance(statement, ast.Import):
        yield from ((alias.asname or alias.name.split(".", 1)[0], None) for alias in statement.names)


def _module_literals(module: ast.Module, hops: Mapping[int, str]) -> dict[str, str]:
    """The names every module-level binding gives the same string; any other binding leaves a name unresolved."""
    values: dict[str, set[str]] = defaultdict(set)
    unresolved: set[str] = set()
    for statement in module.body:
        for name, text in _bindings(statement, hops):
            if text is None:
                unresolved.add(name)
            else:
                values[name].add(text)
    return {name: next(iter(found)) for name, found in values.items() if len(found) == 1 and name not in unresolved}


def _module_name(path: str) -> str:
    """The dotted import name of a scanned file: its parts after the last ``src`` segment, else all of them."""
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if "src" in parts:
        parts = parts[len(parts) - parts[::-1].index("src") :]
    return ".".join(parts[:-1] if parts[-1:] == ["__init__"] else parts)


def _import_source(path: str, statement: ast.ImportFrom) -> str:
    """The dotted module a ``from ... import`` names, relative imports resolved against the importing file."""
    if statement.level == 0:
        return statement.module or ""
    package = _module_name(path).split(".")
    package = package if path.endswith("__init__.py") else package[:-1]
    package = package[: max(len(package) - statement.level + 1, 0)]
    return ".".join([*package, *([statement.module] if statement.module else [])])


def _paths_by_module_name(modules: Mapping[str, ast.Module]) -> dict[str, list[str]]:
    by_name: dict[str, list[str]] = defaultdict(list)
    for path in modules:
        by_name[_module_name(path)].append(path)
    return by_name


@dataclass(frozen=True, slots=True)
class Constants:
    """What resolves in one module: its module-level names, and the string each resolving import alias binds."""

    names: Mapping[str, str]
    hops: Mapping[int, str]


def resolve_constants(modules: Mapping[str, ast.Module]) -> dict[str, Constants]:
    """Per module path, the names that resolve to a string: the same-module rule plus the ONE hop.

    ``own`` holds each module's own literals, where every imported name is unresolved, so a hop reads only
    what M assigned itself (no chain). A hop is ``from M import NAME`` without ``as``, at module level or
    inside a function, where M is exactly one scanned module and NAME is in M's own literals; a star import
    has no such NAME. ``hops`` maps each resolving alias node to its string; ``ModuleView`` binds a
    function-level one in that function only.
    """
    own = {path: _module_literals(module, {}) for path, module in modules.items()}
    by_name = _paths_by_module_name(modules)
    resolved: dict[str, Constants] = {}
    for path, module in modules.items():
        hops: dict[int, str] = {}
        for statement in (node for node in ast.walk(module) if isinstance(node, ast.ImportFrom)):
            sources = by_name.get(_import_source(path, statement), [])
            found = own[sources[0]] if len(sources) == 1 else {}
            hops.update((id(alias), found[alias.name]) for alias in statement.names if alias.asname is None and alias.name in found)
        resolved[path] = Constants(_module_literals(module, hops), hops)
    return resolved


# ---------------------------------------------------------------------------
# Module view: one walk per module, shared by the declaration and query readers
# ---------------------------------------------------------------------------


def call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((item.value for item in call.keywords if item.arg == name), None)


def argument(call: ast.Call, name: str, position: int) -> ast.expr | None:
    found = keyword(call, name)
    if found is None and len(call.args) > position:
        found = call.args[position]
    return found if not isinstance(found, ast.Starred) else None


@dataclass(slots=True)
class ModuleView:
    """One module as the readers need it, from a single walk.

    ``names`` are the module's resolved constants, ``parents`` maps a node id to its parent node (for the
    enclosing function of a declaration and the call that receives a query dict), and ``calls`` and
    ``dicts`` are every call and dict literal in walk order.
    """

    path: str
    constants: Constants
    parents: dict[int, ast.AST] = field(default_factory=dict[int, ast.AST])
    calls: list[ast.Call] = field(default_factory=list[ast.Call])
    dicts: list[ast.Dict] = field(default_factory=list[ast.Dict])
    scoped: dict[int, dict[str, str | None]] = field(default_factory=dict[int, dict[str, str | None]])

    @classmethod
    def of(cls, path: str, module: ast.Module, constants: Constants) -> ModuleView:
        view = cls(path, constants)
        for node in ast.walk(module):
            for child in ast.iter_child_nodes(node):
                view.parents[id(child)] = node
            if isinstance(node, ast.Call):
                view.calls.append(node)
            elif isinstance(node, ast.Dict):
                view.dicts.append(node)
            elif isinstance(node, ast.ImportFrom):
                view.bind_function_import(node)
        return view

    def bind_function_import(self, statement: ast.ImportFrom) -> None:
        """An import inside a function binds its names there: the hop's string, or None (unresolved, shadowing)."""
        scope = self.enclosing_function(statement)
        if scope is None:
            return
        names = self.scoped.setdefault(id(scope), {})
        for alias in statement.names:
            bound, text = alias.asname or alias.name, self.constants.hops.get(id(alias))
            names[bound] = text if names.get(bound, text) == text else None

    def resolve(self, node: ast.expr | None) -> str | None:
        """A literal, else a name bound by an import in an enclosing function, else a module-level name."""
        text = literal(node)
        if text is not None or not isinstance(node, ast.Name):
            return text
        scope = self.enclosing_function(node)
        while scope is not None:
            names = self.scoped.get(id(scope), {})
            if node.id in names:
                return names[node.id]
            scope = self.enclosing_function(scope)
        return self.constants.names.get(node.id)

    def enclosing_function(self, node: ast.AST) -> ast.AST | None:
        current = self.parents.get(id(node))
        while current is not None and not isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            current = self.parents.get(id(current))
        return current


def source_text(node: ast.AST) -> str:
    text = ast.unparse(node)
    return text if len(text) <= 60 else text[:59] + "…"


# ---------------------------------------------------------------------------
# Declarations: TableSchema / IndexDefinition / ColumnDefinition / SchemaDefinition
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IndexDecl:
    """One readable IndexDefinition: its columns in order, its method (``using``) and partial predicate.

    An expression key (``expression_columns``) is recorded in ``columns`` as its source column, the one
    declared column its expression names; ``expression_sources`` holds those source columns.
    """

    columns: tuple[str, ...]
    using: str | None
    where: str | None
    expression_sources: frozenset[str] = frozenset()


@dataclass(slots=True)
class TableDecl:
    """One TableSchema declaration.

    ``namespace`` is None when no single SchemaDefinition namespace resolves in its function or module;
    its growth class is then unclassified. ``index_set_known`` is False when an index input was not
    readable (index-unresolved): S4a and S4d then skip the table. ``key`` is ``<namespace>.<table>``,
    the growth record's key. ``columns`` holds every readable column key, so an expression index key
    can be mapped to the column it is built on.
    """

    table: str
    namespace: str | None
    path: str
    line: int
    unique_columns: set[str] = field(default_factory=set[str])
    columns: set[str] = field(default_factory=set[str])
    indexes: list[IndexDecl] = field(default_factory=list[IndexDecl])
    vector_columns: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])
    index_set_known: bool = True

    @property
    def key(self) -> str:
        return f"{self.namespace}.{self.table}" if self.namespace else self.table

    def leading_columns(self) -> frozenset[str]:
        return STANDARD_INDEXED | self.unique_columns | {index.columns[0] for index in self.indexes if index.columns}

    def ann_indexed_columns(self) -> frozenset[str]:
        return frozenset(column for index in self.indexes if index.using in ANN_METHODS for column in index.columns)

    def json_indexed_columns(self) -> frozenset[str]:
        """The source columns of GIN expression keys: the columns a JSON containment index serves."""
        return frozenset(column for index in self.indexes if index.using == "gin" for column in index.expression_sources)


def _source_column(columns: set[str], expression: str | None) -> str | None:
    """The one column of ``columns`` that ``expression`` names, else None."""
    named = {word for word in _IDENTIFIER.findall(expression or "") if word in columns}
    return named.pop() if len(named) == 1 else None


def _schema_namespaces(view: ModuleView) -> tuple[dict[int, set[str | None]], set[str | None]]:
    """Namespaces of the SchemaDefinition calls per enclosing function id (0 = module level) and for the module."""
    by_scope: dict[int, set[str | None]] = defaultdict(set)
    whole: set[str | None] = set()
    for call in view.calls:
        if call_name(call) != "SchemaDefinition":
            continue
        namespace = view.resolve(argument(call, "namespace", 0))
        scope = view.enclosing_function(call)
        by_scope[id(scope) if scope is not None else 0].add(namespace)
        whole.add(namespace)
    return by_scope, whole


def _single(found: set[str | None]) -> str | None:
    return next(iter(found)) if len(found) == 1 else None


@dataclass(frozen=True, slots=True)
class _ColumnShape:
    unique: bool
    vector: bool

    @property
    def decides_index(self) -> bool:
        return self.unique or self.vector


def _unique_flag(call: ast.Call) -> bool | None:
    """True when unique= or primary_key= is the literal True; None when either is not a literal."""
    flags = [keyword(call, flag) for flag in ("unique", "primary_key")]
    if not all(flag is None or isinstance(flag, ast.Constant) for flag in flags):
        return None
    return any(isinstance(flag, ast.Constant) and flag.value is True for flag in flags)


def _column_shape(value: ast.expr) -> _ColumnShape | None:
    """Unique-or-primary-key and VECTOR flags of a ColumnDefinition(...) value; None when it is not readable."""
    if not (isinstance(value, ast.Call) and call_name(value) == "ColumnDefinition"):
        return None
    unique = _unique_flag(value)
    column_type = keyword(value, "type") or (value.args[0] if value.args else None)
    vector = isinstance(column_type, ast.Attribute) and column_type.attr == "VECTOR"
    return _ColumnShape(unique, vector) if unique is not None else None


def _column_text(key: ast.expr, value: ast.expr) -> str:
    """How an unreadable column is named: a helper call by its name (one line per table and helper)."""
    if isinstance(value, ast.Call) and call_name(value) != "ColumnDefinition":
        return f"{call_name(value) or source_text(value.func)}(...)"
    return f"{source_text(key)}: {source_text(value)}"


class _DeclarationReader:
    """Reads the TableSchema calls of one module into TableDecl rows."""

    def __init__(self, view: ModuleView, sink: AdvisorySink) -> None:
        self.view = view
        self.sink = sink
        self.by_scope, self.whole = _schema_namespaces(view)

    def read(self) -> Iterator[TableDecl]:
        for call in self.view.calls:
            if call_name(call) == "TableSchema":
                decl = self._table(call)
                if decl is not None:
                    yield decl

    def _namespace(self, call: ast.Call) -> str | None:
        scope = self.view.enclosing_function(call)
        found = self.by_scope.get(id(scope)) if scope is not None else None
        return _single(found) if found else _single(self.whole)

    def _index_unresolved(self, node: ast.expr, table: str, what: str, text: str) -> None:
        detail = f"table {table}: {what} {text} {UNRESOLVED_NAME}; this table's index set is unknown, S4a and S4d skip it"
        self.sink.add(Advisory(INDEX_UNRESOLVED, self.view.path, node.lineno, detail), f"{table}::{text}")

    def _table(self, call: ast.Call) -> TableDecl | None:
        name_node = argument(call, "table_name", 0)
        table = self.view.resolve(name_node)
        if table is None:
            text = source_text(name_node) if name_node is not None else "(missing)"
            detail = f"TableSchema table_name {text} {UNRESOLVED_NAME}; this declaration is not read, queries on it print table-undeclared"
            self.sink.add(Advisory(INDEX_UNRESOLVED, self.view.path, call.lineno, detail), f"{self.view.path}:{call.lineno}::{text}")
            return None
        decl = TableDecl(table, self._namespace(call), self.view.path, call.lineno)
        self._columns(decl, argument(call, "columns", 1))
        self._indexes(decl, argument(call, "indexes", 2))
        return decl

    def _columns_unresolved(self, decl: TableDecl, line: int, text: str) -> None:
        detail = f"table {decl.table}: column declaration {text} is not readable; its unique, primary-key and VECTOR columns are unknown, S4a judges this table by its declared indexes and readable columns, S4d by its readable columns"
        self.sink.add(Advisory(COLUMNS_UNRESOLVED, self.view.path, line, detail), f"{decl.key}::{text}")

    def _columns(self, decl: TableDecl, node: ast.expr | None) -> None:
        if not isinstance(node, ast.Dict):
            text = source_text(node) if node is not None else "(missing)"
            self._columns_unresolved(decl, node.lineno if node is not None else decl.line, f"columns={text}")
            return
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                self._columns_unresolved(decl, value.lineno, f"**{source_text(value)}")
                continue
            self._column(decl, key, value)

    def _column(self, decl: TableDecl, key: ast.expr, value: ast.expr) -> None:
        shape = _column_shape(value)
        name = self.view.resolve(key)
        if name is not None:
            decl.columns.add(name)
        if shape is None or (name is None and shape.decides_index):
            self._columns_unresolved(decl, value.lineno, _column_text(key, value))
            return
        if name is not None and shape.unique:
            decl.unique_columns.add(name)
        if name is not None and shape.vector:
            decl.vector_columns.append((name, value.lineno))

    def _indexes(self, decl: TableDecl, node: ast.expr | None) -> None:
        if node is None:
            return
        if not isinstance(node, (ast.List, ast.Tuple)):
            decl.index_set_known = False
            self._index_unresolved(node, decl.table, "indexes=", source_text(node))
            return
        for element in node.elts:
            if isinstance(element, ast.Call) and call_name(element) == "IndexDefinition":
                self._index(decl, element)
            else:
                decl.index_set_known = False
                self._index_unresolved(element, decl.table, "index entry", source_text(element))

    def _index_columns(self, decl: TableDecl, call: ast.Call, node: ast.expr | None) -> tuple[str, ...] | None:
        if node is None:
            self._index_unresolved(call, decl.table, "IndexDefinition columns", "(missing)")
            return None
        elements: Sequence[ast.expr] = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
        columns: list[str] = []
        for element in elements:
            item = element.elts[0] if isinstance(element, (ast.List, ast.Tuple)) and element.elts else element
            column = self.view.resolve(item)
            if column is None:
                self._index_unresolved(call, decl.table, "IndexDefinition column", source_text(item))
                return None
            columns.append(column)
        return tuple(columns)

    def _optional_text(self, decl: TableDecl, call: ast.Call, name: str) -> tuple[bool, str | None]:
        node = keyword(call, name)
        if node is None or (isinstance(node, ast.Constant) and node.value is None):
            return True, None
        text = self.view.resolve(node)
        if text is None:
            self._index_unresolved(call, decl.table, f"IndexDefinition {name}=", source_text(node))
        return text is not None, text

    def _index(self, decl: TableDecl, call: ast.Call) -> None:
        columns = self._index_columns(decl, call, argument(call, "columns", 1))
        using_known, using = self._optional_text(decl, call, "using")
        where_known, where = self._optional_text(decl, call, "where")
        sources = self._expression_sources(decl, call)
        if columns is None or not using_known or not where_known or sources is None:
            decl.index_set_known = False
            return
        decl.indexes.append(IndexDecl(tuple(sources.get(column, column) for column in columns), using, where, frozenset(sources.values())))

    def _expression_sources(self, decl: TableDecl, call: ast.Call) -> dict[str, str] | None:
        """``expression_columns`` as ``{key: source column}``, the one declared column each expression names.

        {} when absent. None, with one index-unresolved advisory, when it is not a readable dict literal or an
        expression names no declared column or several (its key then maps to no single column).
        """
        node = keyword(call, "expression_columns")
        if node is None:
            return {}
        texts = {self.view.resolve(key): self.view.resolve(value) for key, value in zip(node.keys, node.values, strict=True)} if isinstance(node, ast.Dict) else {None: None}
        sources = {key: _source_column(decl.columns, text) for key, text in texts.items()}
        if None in sources or None in sources.values():
            detail = f"table {decl.table}: IndexDefinition expression_columns={source_text(node)} is not a readable dict whose every expression names exactly one declared column; this table's index set is unknown, S4a, S4d and S4e skip it"
            self.sink.add(Advisory(INDEX_UNRESOLVED, self.view.path, call.lineno, detail), f"{decl.table}::{source_text(node)}")
            return None
        return cast(dict[str, str], sources)


# ---------------------------------------------------------------------------
# Typed queries
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TypedQuery:
    """One readable typed query, as the detectors' reader found it.

    ``filter_keys`` are the filter columns (with ``query_membership_chunked``'s column and extra filters),
    ``ops`` the ``{"op": ...}`` operators among them, ``op_columns`` each ``(column, op)`` pair, ``order`` the ORDER BY columns, ``namespace`` the
    resolved namespace argument of the call that receives it (None when not resolvable), and ``node`` the
    dict or call, so S4b can find the loops around it.
    """

    path: str
    line: int
    table: str
    namespace: str | None
    filter_keys: tuple[str, ...]
    ops: tuple[str, ...]
    op_columns: tuple[tuple[str, str], ...]
    order: tuple[str | None, ...]  # None: an ORDER BY column that is not readable
    has_limit: bool
    unbounded: bool | None  # True: literal True; None: present but not a literal; False: absent or False
    node: ast.AST = field(compare=False, hash=False)


# ---------------------------------------------------------------------------
# Growth record: quality_gates/table_growth.txt (design call 5)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GrowthRow:
    shape: str
    rows: int
    measured: date


@dataclass(frozen=True, slots=True)
class GrowthRecord:
    """``<namespace>.<table> <grows|bounded> <rows> <YYYY-MM-DD>`` rows; ``present`` False when the file is absent."""

    rows: Mapping[str, GrowthRow]
    present: bool


def _growth_row(text: str) -> tuple[str, GrowthRow] | str:
    """A parsed row, or the reason it is malformed."""
    match = _GROWTH_ROW.fullmatch(text)
    if match is None:
        return "expected `<namespace>.<table> <grows|bounded> <rows> <YYYY-MM-DD>`"
    try:
        measured = date.fromisoformat(match["measured"])
    except ValueError:
        return f"date {match['measured']!r} is not YYYY-MM-DD"
    return f"{match['namespace']}.{match['table']}", GrowthRow(match["shape"], int(match["rows"]), measured)


def load_growth(path: Path, shown: str, sink: AdvisorySink) -> GrowthRecord:
    """Read the growth record; a missing file or a malformed row is one advisory, never a refusal.

    A row is ``<namespace>.<table> <grows|bounded> <rows> <YYYY-MM-DD>``; text from ``#`` is a comment.
    A row without a namespace, with an unknown shape or date, or repeating a key is malformed: it is
    ignored and its table stays unclassified, so S4a to S4c still report it.
    """
    if not path.is_file():
        detail = "the growth record is absent; every table is unclassified and still reported"
        sink.add(Advisory(GROWTH_FILE_MISSING, shown, 0, detail), shown)
        return GrowthRecord({}, present=False)
    rows: dict[str, GrowthRow] = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = raw.partition("#")[0].strip()
        if not text:
            continue
        parsed = _growth_row(text)
        if isinstance(parsed, tuple) and parsed[0] in rows:
            parsed = f"{parsed[0]} is listed twice; the first row stands"
        if isinstance(parsed, str):
            detail = f"{text!r}: {parsed}; this row is ignored and its table is unclassified"
            sink.add(Advisory(GROWTH_ROW_MALFORMED, shown, lineno, detail), f"{lineno}")
            continue
        rows[parsed[0]] = parsed[1]
    return GrowthRecord(rows, present=True)


# ---------------------------------------------------------------------------
# The index
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Target:
    """The declared table(s) a query or declaration is judged against.

    ``json_indexed`` holds the columns a GIN expression index serves for JSON containment.
    """

    leading: frozenset[str]
    index_set_known: bool
    shape: str
    label: str
    json_indexed: frozenset[str]


@dataclass(slots=True)
class ProjectIndex:
    """Everything the S4 detectors judge against, built once per run by ``build_index``.

    ``tables`` maps a bare table name to its declarations (the same name may be declared in several
    namespaces or twice, as the local and RDS twins do), ``declarations`` maps a file to the
    declarations in it, ``queries`` maps a file to its typed queries on declared tables, and
    ``advisories`` holds one line per input that could not be read.
    """

    tables: dict[str, list[TableDecl]]
    declarations: dict[str, list[TableDecl]]
    queries: dict[str, list[TypedQuery]]
    growth: GrowthRecord
    advisories: list[Advisory]

    def growth_of(self, decl: TableDecl) -> tuple[str, str]:
        """(shape, description) of one declared table from the growth record."""
        if decl.namespace is None:
            return UNCLASSIFIED, "unclassified: its namespace is not determined"
        if not self.growth.present:
            return UNCLASSIFIED, "unclassified: table_growth.txt absent"
        row = self.growth.rows.get(decl.key)
        if row is None:
            return UNCLASSIFIED, "unclassified: not in table_growth.txt"
        return row.shape, f"{row.shape}, {row.rows:,} rows on {row.measured.isoformat()}"

    def target_of_declaration(self, decl: TableDecl) -> Target:
        shape, description = self.growth_of(decl)
        return Target(decl.leading_columns(), decl.index_set_known, shape, f"{decl.key} [{description}]", decl.json_indexed_columns())

    def target(self, query: TypedQuery) -> Target:
        """Judge a query against the declarations of its namespace, else every declaration of its bare name."""
        declared = self.tables[query.table]
        matching = [decl for decl in declared if query.namespace is not None and decl.namespace == query.namespace]
        candidates = matching or declared
        if len({decl.key for decl in candidates}) == 1:
            return self.target_of_declaration(candidates[0])
        return self._merged(candidates)

    def _merged(self, candidates: Sequence[TableDecl]) -> Target:
        """One name in several namespaces and no namespace on the query: indexed by any, bounded only if all are."""
        shapes = {self.growth_of(decl)[0] for decl in candidates}
        shape = BOUNDED if shapes == {BOUNDED} else GROWS if GROWS in shapes else UNCLASSIFIED
        keys = sorted({decl.key for decl in candidates})
        leading = frozenset[str]().union(*(decl.leading_columns() for decl in candidates))
        known = all(decl.index_set_known for decl in candidates)
        json_indexed = frozenset[str]().union(*(decl.json_indexed_columns() for decl in candidates))
        return Target(leading, known, shape, f"{'|'.join(keys)} [declared in {len(keys)} namespaces and the query's namespace is not determined: judged against all of them; {shape}]", json_indexed)


def _judge_tables(found: Iterable[TypedQuery], tables: Mapping[str, list[TableDecl]], sink: AdvisorySink) -> dict[str, list[TypedQuery]]:
    """Keep the queries on a declared table; each other one is one table-undeclared advisory."""
    queries: dict[str, list[TypedQuery]] = defaultdict(list)
    for query in found:
        if query.table in tables:
            queries[query.path].append(query)
            continue
        detail = f"table {query.table!r} has no TableSchema in the scanned tree; the query is skipped"
        sink.add(Advisory(TABLE_UNDECLARED, query.path, query.line, detail), f"{query.path}:{query.line}::{query.table}")
    return dict(queries)


QueryReader = Callable[[ModuleView, AdvisorySink], Iterable[TypedQuery]]


def build_index(modules: Mapping[str, ast.Module], growth_path: Path, growth_shown: str, read_queries: QueryReader) -> ProjectIndex:
    """Read every module once, one module view alive at a time: its declarations, then its typed queries.

    ``read_queries`` is the detectors' reading of what a typed query is (``data_access_detectors.read_queries``);
    it runs on the same view, so each module is walked once. Each query's table is judged against all
    declarations after the last module.
    """
    sink = AdvisorySink()
    growth = load_growth(growth_path, growth_shown, sink)
    constants = resolve_constants(modules)
    tables: dict[str, list[TableDecl]] = defaultdict(list)
    declarations: dict[str, list[TableDecl]] = defaultdict(list)
    found: list[TypedQuery] = []
    for path, module in modules.items():
        view = ModuleView.of(path, module, constants[path])
        for decl in _DeclarationReader(view, sink).read():
            tables[decl.table].append(decl)
            declarations[decl.path].append(decl)
        found.extend(read_queries(view, sink))
    return ProjectIndex(dict(tables), dict(declarations), _judge_tables(found, tables, sink), growth, sink.items)
