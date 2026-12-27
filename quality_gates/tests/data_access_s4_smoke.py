#!/usr/bin/env python3
"""Smoke for the advisory S4 data-access detector of ``quality_gates/sql_access_gate.py`` (T1 to T15).

Offline (no pytest, per project rule). Each test writes a small synthetic source tree inside a
``tempfile.TemporaryDirectory()`` (removed on exit, pass or fail), copies the gate and the modules it
imports into that tree's ``quality_gates/``, and runs the copy as a subprocess, so argv parsing,
REPO_ROOT anchoring, printing and the exit code are all the real ones. T10 builds its two-commit git
repository inside its own temporary directory. T11 runs the gate over this checkout, and also checks
that the ACT-R tag lookup reads in ``memory_store.py`` show S4c only. T15 is design rev 4's S1 to S4
(chg_20bdc6d2): the ``json_array_contains`` S4e rule and the S4a expression-key mapping.

Run: ``.venv/bin/python3 quality_gates/tests/data_access_s4_smoke.py``
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

_GATE_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _GATE_DIR.parent
_GATE_FILES = ("__init__.py", "sql_access_gate.py", "allowlist_schema.py", "git_environment.py", "lib/__init__.py", "lib/data_access_index.py", "lib/data_access_detectors.py")
# A ceiling for a hung gate, not a wait: a synthetic tree takes well under a second, this checkout about 25 s.
_GATE_TIMEOUT_S = 300
_RESULTS: dict[str, list[bool]] = {}

SCHEMA = """\
from ananta.types.schema_types import ColumnDefinition, ColumnType, IndexDefinition, SchemaDefinition, TableSchema

NAMESPACE = "demo"
TABLE_T = "t"


def schema() -> SchemaDefinition:
    return SchemaDefinition(
        namespace=NAMESPACE,
        tables={
            TABLE_T: TableSchema(
                table_name=TABLE_T,
                columns={
                    "a": ColumnDefinition(type=ColumnType.TEXT),
                    "b": ColumnDefinition(type=ColumnType.TEXT),
                    "u": ColumnDefinition(type=ColumnType.TEXT, unique=True),
                },
                indexes=[IndexDefinition(name="t_a", columns=["a"])],
            ),
            "p": TableSchema(table_name="p", columns={"b": ColumnDefinition(type=ColumnType.TEXT)}, indexes=[IndexDefinition("p_b", ["b"])]),
            "o": TableSchema(
                table_name="o",
                columns={"b": ColumnDefinition(type=ColumnType.TEXT), "created_at": ColumnDefinition(type=ColumnType.TIMESTAMP)},
                indexes=[IndexDefinition(name="o_created", columns=["created_at"])],
            ),
        },
    )
"""
GROWTH = "# demo tables\ndemo.t grows 50000 2026-12-01\ndemo.p grows 50000 2026-12-01\ndemo.o grows 50000 2026-12-01\n"
QUERIES = """\
def reads(state, x, base):
    state.read_state("demo", {"table": "t", "filters": {"b": 1}})  # T1-b
    state.read_state("demo", {"table": "t", "filters": {"a": 1}})  # T1-a
    state.read_state("demo", {"table": "t", "filters": {"b": 1, "a": 2}})  # T1-ba
    state.read_state("demo", {"table": "t", "filters": {"id": x}})  # T1-id
    state.read_state("demo", {"table": "t", "filters": {"u": x}})  # T1-u
    state.read_state("demo", {"table": "p", "filters": {"b": 1}})  # T1-pos
    state.read_state("demo", {"table": "t", "filters": {**base, "b": 1}})  # T1-spread
"""
SCHEMA_PATH = "ananta/src/demo/schema.py"
QUERIES_PATH = "ananta/src/demo/queries.py"
NAMES = 'TABLE_C = "c"\nCOLUMN_X = "x"\n'


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def check(test: str, name: str, condition: bool) -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {test} {name}")
    _RESULTS.setdefault(test, []).append(condition)


def line_of(source: str, marker: str) -> int:
    return next(number for number, text in enumerate(source.splitlines(), start=1) if marker in text)


@dataclass(frozen=True)
class GateRun:
    code: int
    out: str

    def lines(self, prefix: str) -> list[str]:
        return [line for line in self.out.splitlines() if line.startswith(prefix)]

    def finding(self, code_kind: str, path: str, line: int) -> str | None:
        """The ``[advisory] <code> <kind> <path>:<line> ...`` line, or None."""
        return next(iter(self.lines(f"[advisory] {code_kind} {path}:{line} ")), None)

    def any_finding(self, path: str, line: int) -> bool:
        return any(f" {path}:{line} " in text for text in self.lines("[advisory] "))

    def advisories(self, kind: str) -> list[str]:
        return self.lines(f"S4 {kind}: ")

    def totals(self) -> str | None:
        return next(iter(self.lines("S4 ADVISORY TOTALS")), None)


@dataclass
class Tree:
    """A synthetic source tree with a copy of the gate; ``growth`` None leaves table_growth.txt absent."""

    files: Mapping[str, str]
    growth: str | None = GROWTH
    extra_files: dict[str, str] = field(default_factory=dict[str, str])

    def write(self, root: Path) -> None:
        for name in _GATE_FILES:
            source = _GATE_DIR / name
            if source.is_file():  # the red run on master's gate has no lib modules to copy
                target = root / "quality_gates" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        for relative, text in {**self.files, **self.extra_files}.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        if self.growth is not None:
            (root / "quality_gates" / "table_growth.txt").write_text(self.growth, encoding="utf-8")


def run_gate(root: Path, *args: str, allowlist: str = "") -> GateRun:
    """Run the tree's copy of the gate with an explicit allowlist file (so no bare defaults apply)."""
    allow = root / "allow.txt"
    allow.write_text(allowlist, encoding="utf-8")
    command = [sys.executable, "-I", str(root / "quality_gates" / "sql_access_gate.py"), "--allowlist", str(allow), *args]
    proc = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=_GATE_TIMEOUT_S, check=False)
    return GateRun(proc.returncode, proc.stdout)


def scan(tree: Tree, *args: str, allowlist: str = "") -> GateRun:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        tree.write(root)
        return run_gate(root, *args, allowlist=allowlist)


def base_tree(**extra: str) -> Tree:
    return Tree({SCHEMA_PATH: SCHEMA, QUERIES_PATH: QUERIES}, extra_files=dict(extra))


def entry(key: str, expires: date) -> str:
    return f"{key}  # owner: smoke reason: smoke fixture expires: {expires.isoformat()}\n"


# ---------------------------------------------------------------------------
# T1 to T14
# ---------------------------------------------------------------------------


def t1_no_index() -> None:
    print("T1 S4a no-index: leading index, id, unique column, positional IndexDefinition, ** spread:")
    run = scan(base_tree())
    found = run.finding("S4a no-index", QUERIES_PATH, line_of(QUERIES, "# T1-b"))
    check("T1", "{'b': 1} on an index leading with 'a' is reported", found is not None)
    for marker, why in (("T1-a", "{'a': 1} is served"), ("T1-ba", "{'b': 1, 'a': 2} is served by 'a'"), ("T1-id", "{'id': x} is served"), ("T1-u", "a unique=True column alone is served"), ("T1-pos", "IndexDefinition('p_b', ['b']) given positionally counts")):
        check("T1", f"{why}: not reported", run.finding("S4a no-index", QUERIES_PATH, line_of(QUERIES, f"# {marker}")) is None)
    spread = line_of(QUERIES, "# T1-spread")
    check("T1", "a ** spread filter is skipped (no finding on its line)", not run.any_finding(QUERIES_PATH, spread))
    check("T1", "and prints exactly one filter-unresolved line for it", [line for line in run.advisories("filter-unresolved") if f"{QUERIES_PATH}:{spread} " in line] != [] and len(run.advisories("filter-unresolved")) == 1)


ORDERED = """\
def ordered(state, column):
    state.query_ordered("demo", {"table": "o", "filters": {"b": 1}, "order_by": [["created_at", "asc"]], "limit": 10})  # T2-walk
    state.query_ordered("demo", {"table": "o", "filters": {"b": 1}, "order_by": [[column, "asc"]], "limit": 10})  # T2-unknown
"""


def t2_order_walk() -> None:
    print("T2 order-walk: an index leading with the order column only; a filtered query whose order is not readable:")
    path = "ananta/src/demo/ordered.py"
    run = scan(Tree({SCHEMA_PATH: SCHEMA, path: ORDERED}))
    line = line_of(ORDERED, "# T2-walk")
    check("T2", "reported as order-walk", run.finding("S4a order-walk", path, line) is not None)
    check("T2", "not reported as no-index", run.finding("S4a no-index", path, line) is None)
    unknown = run.finding("S4a no-index", path, line_of(ORDERED, "# T2-unknown"))
    check("T2", "an unreadable ORDER BY column with a filter: the filters are judged and the line says the order is unknown", unknown is not None and "is not readable" in unknown)


LOOPS = """\
FLOW_IDS = ("f1", "f2")


def loops(state, ids):
    for item in ids:
        state.read_state("demo", {"table": "t", "filters": {"a": item}})  # T3-item
    for item in ("x", "y"):
        state.read_state("demo", {"table": "t", "filters": {"a": item}})  # T3-literal
    for item in FLOW_IDS:
        state.read_state("demo", {"table": "t", "filters": {"a": item}})  # T3-const
    cursor = None
    while True:
        page = state.read_state("demo", {"table": "t", "filters": {"a": cursor}, "limit": 10})  # T3-while
        if not page:
            break
        cursor = page
    for chunk in batched(ids, 100):
        state.read_state("demo", {"table": "t", "filters": {"a": list(chunk)}})  # T3-batched
"""


def t3_loop_query() -> None:
    print("T3 S4b loop-query: per-item, literal, ALL_CAPS, while pagination, batched:")
    path = "ananta/src/demo/loops.py"
    run = scan(Tree({SCHEMA_PATH: SCHEMA, path: LOOPS}))
    item = run.finding("S4b loop-query", path, line_of(LOOPS, "# T3-item"))
    check("T3", "a for loop querying with its loop variable is reported (per-item)", item is not None and "(per-item)" in item)
    for marker, why in (("T3-literal", "a loop over a literal tuple"), ("T3-const", "a loop over FLOW_IDS"), ("T3-while", "a while pagination loop")):
        check("T3", f"{why} is not reported", run.finding("S4b loop-query", path, line_of(LOOPS, f"# {marker}")) is None)
    chunked = run.finding("S4b loop-query", path, line_of(LOOPS, "# T3-batched"))
    check("T3", "a loop over batched(ids, 100) is reported as chunked", chunked is not None and "(chunked)" in chunked)


UNBOUNDED = """\
def unbounded(state):
    state.read_state("demo", {"table": "t"})  # T4-bare
    state.read_state("demo", {"table": "t", "filters": {"a": 1}, "unbounded": True})  # T4-flag
    state.read_state("demo", {"table": "t", "limit": 5})  # T4-limit
    state.update_state("demo", {"table": "t", "record": {"a": 1}, "filters": {"b": 2}})  # T4-write
"""


def t4_unbounded() -> None:
    print("T4 S4c unbounded read: no filter and no limit, unbounded True, limit, write dict:")
    path = "ananta/src/demo/unbounded.py"
    run = scan(Tree({SCHEMA_PATH: SCHEMA, path: UNBOUNDED}))
    check("T4", "a read with no filter and no limit is reported", run.finding("S4c unbounded", path, line_of(UNBOUNDED, "# T4-bare")) is not None)
    check("T4", 'a read with "unbounded": True is reported', run.finding("S4c unbounded", path, line_of(UNBOUNDED, "# T4-flag")) is not None)
    check("T4", "a read with a limit is not reported", run.finding("S4c unbounded", path, line_of(UNBOUNDED, "# T4-limit")) is None)
    check("T4", "a write dict ({table, record}) is never reported", not run.any_finding(path, line_of(UNBOUNDED, "# T4-write")))


def _vector_schema(index: str, marker: str) -> str:
    return f'def schema():\n    return SchemaDefinition(namespace="vs", tables={{"v": TableSchema(table_name="v", columns={{\n        "embedding": ColumnDefinition(type=ColumnType.VECTOR),  # {marker}\n    }}, indexes=[{index}])}})\n'


def t5_vector() -> None:
    print("T5 S4d vector-no-index: judged per TableSchema, not per table name:")
    bare = _vector_schema("", "T5-bare")
    indexed = _vector_schema('IndexDefinition(name="i", columns=["embedding"], using="hnsw")', "T5-hnsw")
    run = scan(Tree({"ananta/src/demo/vec_a.py": bare, "ananta/src/demo/vec_b.py": indexed}))
    check("T5", "a VECTOR column with no hnsw index in its TableSchema is reported", run.finding("S4d vector-no-index", "ananta/src/demo/vec_a.py", line_of(bare, "# T5-bare")) is not None)
    check("T5", "one with an hnsw IndexDefinition in the same TableSchema is not", run.finding("S4d vector-no-index", "ananta/src/demo/vec_b.py", line_of(indexed, "# T5-hnsw")) is None)


JSON = '''\
def json_reads(state):
    """Docstring is prose: SELECT data->>'k' FROM t WHERE id = 1."""
    jsonb = "SELECT id FROM t WHERE tags::jsonb @> %s::jsonb"  # T6-jsonb
    state.read_state("demo", {"table": "t", "filters": {"a": {"op": "like", "value": "x"}}})  # T6-like
    arrow = "SELECT data->>'k' FROM t WHERE id = %s"  # T6-arrow
    pattern = "SELECT id FROM t WHERE name LIKE '%x%'"  # T6-pattern
    return jsonb, arrow, pattern
'''


def t6_json_marker() -> None:
    print("T6 S4e json-marker: ::jsonb @>, typed like, ->>, LIKE '%x%', docstring:")
    path = "ananta/src/demo/json_reads.py"
    run = scan(Tree({SCHEMA_PATH: SCHEMA, path: JSON}))
    for marker, why in (("T6-jsonb", "a SELECT string with ::jsonb @>"), ("T6-like", "a typed filter with op like"), ("T6-arrow", "a SELECT string with ->>"), ("T6-pattern", "a SELECT string with LIKE '%x%'")):
        check("T6", f"{why} is reported", run.finding("S4e json-marker", path, line_of(JSON, f"# {marker}")) is not None)
    check("T6", "a docstring containing ->> is not", run.finding("S4e json-marker", path, line_of(JSON, "Docstring is prose")) is None)


def t7_advisory() -> None:
    print("T7 advisory: S4 never changes the exit code; S0 to S3 and --warn-only unchanged:")
    clean = scan(base_tree())
    check("T7", "an S4 finding prints a line beginning [advisory]", any(line.startswith("[advisory] S4a ") for line in clean.out.splitlines()))
    check("T7", "and the exit code is 0", clean.code == 0)
    with_s0 = base_tree(**{"ananta/src/demo/raw.py": "import psycopg\n"})
    check("T7", "an S0 finding in the same run still exits 1", scan(with_s0).code == 1)
    warn = scan(with_s0, "--warn-only")
    check("T7", "--warn-only still exits 0 and says MODE=warn", warn.code == 0 and "MODE=warn" in warn.out)
    many = "def q(state):\n" + "".join(f'    state.read_state("demo", {{"table": "t", "filters": {{"b": {n}}}}})\n' for n in range(30))
    failing = scan(base_tree(**{"ananta/src/demo/raw.py": "import psycopg\n", "ananta/src/demo/many.py": many}))
    relevant = "\n".join(line for line in failing.out.splitlines() if "[allowlisted]" not in line).strip()
    check("T7", "with 30 S4 findings, the last 800 characters of non-allowlisted output (the code-vetting scanner's evidence) still name the S0 file", "ananta/src/demo/raw.py" in relevant[-800:])


GROWTH_QUERIES = """\
def grow(state, ids):
    state.read_state("demo", {"table": "g1", "filters": {"x": 1}})  # T8-g1
    state.read_state("demo", {"table": "g1"})  # T8-g1-bare
    for item in ids:
        state.read_state("demo", {"table": "g1", "filters": {"x": item}})  # T8-g1-loop
    state.read_state("demo", {"table": "g2", "filters": {"x": 1}})  # T8-g2
    state.read_state("demo", {"table": "g3", "filters": {"x": 1}})  # T8-g3
"""
GROWTH_SCHEMA = """\
def schema():
    return SchemaDefinition(namespace="demo", tables={
        "g1": TableSchema(table_name="g1", columns={"x": ColumnDefinition(type=ColumnType.TEXT)}),
        "g2": TableSchema(table_name="g2", columns={"x": ColumnDefinition(type=ColumnType.TEXT)}),
        "g3": TableSchema(table_name="g3", columns={"x": ColumnDefinition(type=ColumnType.TEXT)}),
    })
"""


def t8_growth() -> None:
    print("T8 growth: S4a to S4c skip a table listed bounded; grows is reported; unlisted is unclassified:")
    path = "ananta/src/demo/grow.py"
    run = scan(Tree({"ananta/src/demo/grow_schema.py": GROWTH_SCHEMA, path: GROWTH_QUERIES}, growth="demo.g1 bounded 10 2026-12-01\ndemo.g2 grows 20000 2026-12-01\n"))
    for marker in ("T8-g1", "T8-g1-bare", "T8-g1-loop"):
        check("T8", f"{marker}: nothing reported on the bounded table", not run.any_finding(path, line_of(GROWTH_QUERIES, f"# {marker}")))
    totals = run.totals() or ""
    check("T8", "the totals line counts the 4 findings skipped on the bounded table (S4a, S4c, S4a and S4b)", "4 skipped on tables listed bounded" in totals)
    grows = run.finding("S4a no-index", path, line_of(GROWTH_QUERIES, "# T8-g2"))
    check("T8", "the table listed grows is reported with its size", grows is not None and "demo.g2 [grows, 20,000 rows on 2026-12-01]" in grows)
    unlisted = run.finding("S4a no-index", path, line_of(GROWTH_QUERIES, "# T8-g3"))
    check("T8", "the unlisted table is reported unclassified", unlisted is not None and "unclassified" in unlisted)


def t9_allowlist() -> None:
    print("T9 allowlist: a valid S4 line clears its finding; a malformed S4 line is one advisory; S0 to S3 unaffected:")
    tree = base_tree(**{"ananta/src/demo/raw.py": "import psycopg\n"})
    line = line_of(QUERIES, "# T1-b")
    allowlist = "S0::ananta/src/demo/raw.py::1  # false-positive: fixture\n" + entry(f"S4::demo/queries.py::{line}", date(2099, 12, 31)) + f"S4::demo/queries.py::{line_of(QUERIES, '# T1-a')}  # owner: smoke reason: no expiry\n"
    run = scan(tree, allowlist=allowlist)
    cleared = run.finding("S4a no-index", QUERIES_PATH, line)
    check("T9", "the valid S4 entry clears its finding: it prints [allowlisted]", cleared is not None and cleared.endswith("[allowlisted]"))
    check("T9", "the malformed S4 line prints exactly one allowlist-malformed advisory", len(run.advisories("allowlist-malformed")) == 1)
    check("T9", "the exit code stays 0", run.code == 0)
    check("T9", "S0 is unaffected: its entry still clears it and its SUMMARY counts are unchanged", "ananta/src/demo/raw.py:1  import psycopg [allowlisted]" in run.out and "SUMMARY: 1 finding(s) — 0 non-allowlisted, 1 allowlisted." in run.out)


def _git(root: Path, *args: str) -> None:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
    subprocess.run(["git", "-C", str(root), "-c", "user.name=smoke", "-c", "user.email=smoke@example.invalid", *args], check=True, capture_output=True, env=environment, timeout=60)


def t10_changed_from() -> None:
    print("T10 --changed-from: a two-commit temporary repository prints only the changed file's findings:")
    query = 'def q(state):\n    state.read_state("demo", {"table": "t", "filters": {"b": 1}})\n'
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        Tree({SCHEMA_PATH: SCHEMA, "ananta/src/demo/first.py": query}).write(root)
        _git(root, "init", "-q")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "first")
        (root / "ananta/src/demo/second.py").write_text(query, encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "second")
        run = run_gate(root, "--changed-from", "HEAD~1")
    check("T10", "the changed file's finding prints", run.finding("S4a no-index", "ananta/src/demo/second.py", 2) is not None)
    check("T10", "the unchanged file's finding does not", run.finding("S4a no-index", "ananta/src/demo/first.py", 2) is None)
    check("T10", "the narrowing is said, not silent", any(line.startswith("S4 narrowed by --changed-from HEAD~1 to 1 changed file(s)") for line in run.out.splitlines()))
    check("T10", "the exit code is 0", run.code == 0)


_SUMMARY = re.compile(r"^SUMMARY: \d+ finding\(s\) — (\d+) non-allowlisted, \d+ allowlisted\.$", re.MULTILINE)
_REQUIRE_CLEAN = re.compile(r"^--require-clean .*: (\d+) violation\(s\)\.$", re.MULTILINE)


def t11_whole_tree() -> None:
    print("T11 whole tree: the gate over this checkout prints the S4 counts; its exit code is the S0 to S3 verdict:")
    proc = subprocess.run([sys.executable, str(_GATE_DIR / "sql_access_gate.py")], cwd=_REPO_ROOT, capture_output=True, text=True, timeout=_GATE_TIMEOUT_S, check=False)
    run = GateRun(proc.returncode, proc.stdout)
    for line in (*run.lines("S4 index read:"), *run.lines("S4 ADVISORY TOTALS")):
        print(f"    {line}")
    summary, clean = _SUMMARY.search(run.out), _REQUIRE_CLEAN.search(run.out)
    expected = 1 if (summary and int(summary.group(1))) or (clean and int(clean.group(1))) else 0
    check("T11", "the S4 index line and the S4 totals line print", run.totals() is not None and bool(run.lines("S4 index read:")))
    check("T11", "no S4 detector-failed line", not run.advisories("detector-failed"))
    check("T11", f"the exit code ({run.code}) is the S0 to S3 verdict from SUMMARY and --require-clean ({expected})", summary is not None and run.code == expected)
    _check_tag_lookups(run)


def _check_tag_lookups(run: GateRun) -> None:
    """The gate over this checkout reports the ACT-R tag lookup reads as S4c only (design rev 4 section 7)."""
    lookups = _tag_lookup_lines()
    check("T11", f"memory_store.py has its two literal json_array_contains lookup reads (lines {lookups})", len(lookups) == 2)
    for line in lookups:
        check("T11", f"memory_store.py:{line} tag lookup: S4c unbounded only (no S4a, no S4e)", run.finding("S4c unbounded", MEMORY_STORE, line) is not None and run.finding("S4a no-index", MEMORY_STORE, line) is None and run.finding("S4e json-marker", MEMORY_STORE, line) is None)


MEMORY_STORE = "plugins/actr_memory_plugin/src/actr_memory_plugin/memory_store.py"


def _tag_lookup_lines() -> list[int]:
    """The line of each read envelope (``query={``) whose filters use json_array_contains."""
    lines = (_REPO_ROOT / MEMORY_STORE).read_text(encoding="utf-8").splitlines()
    found: list[int] = []
    for number, text in enumerate(lines, start=1):
        if '"json_array_contains"' in text:
            found.append(next(start for start in range(number, 0, -1) if "query={" in lines[start - 1]))
    return found


TWO_NAMESPACES = {
    "ananta/src/demo/na.py": 'def schema():\n    return SchemaDefinition(namespace="na", tables={"t": TableSchema(table_name="t", columns={"x": ColumnDefinition(type=ColumnType.TEXT)})})\n',
    "ananta/src/demo/nb.py": 'def schema():\n    return SchemaDefinition(namespace="nb", tables={"t": TableSchema(table_name="t", columns={"x": ColumnDefinition(type=ColumnType.TEXT)})})\n',
    "ananta/src/demo/nc.py": 'def schema():\n    return SchemaDefinition(namespace="nc", tables={"w": TableSchema(table_name="w", columns={"x": ColumnDefinition(type=ColumnType.TEXT)})})\n',
}
KEYED = """\
def keyed(state):
    state.read_state("na", {"table": "t", "filters": {"x": 1}})  # T12-na
    state.read_state("nb", {"table": "t", "filters": {"x": 1}})  # T12-nb
    state.read_state("nc", {"table": "w", "filters": {"x": 1}})  # T12-w
"""


def t12_keys() -> None:
    print("T12 keys: one table name in two namespaces gets its own size and hits; a row without a namespace is unclassified:")
    path = "ananta/src/demo/keyed.py"
    run = scan(Tree({**TWO_NAMESPACES, path: KEYED}, growth="na.t grows 20000 2026-12-01\nnb.t bounded 10 2026-12-01\nw grows 5 2026-12-01\n"))
    na = run.finding("S4a no-index", path, line_of(KEYED, "# T12-na"))
    check("T12", "na.t (20,000 rows, grows) is reported with its own size", na is not None and "na.t [grows, 20,000 rows on 2026-12-01]" in na)
    check("T12", "nb.t (10 rows, bounded) is skipped", not run.any_finding(path, line_of(KEYED, "# T12-nb")))
    w = run.finding("S4a no-index", path, line_of(KEYED, "# T12-w"))
    check("T12", "the growth row without a namespace leaves its table unclassified", w is not None and "nc.w [unclassified: not in table_growth.txt]" in w)
    check("T12", "and prints one growth-row-malformed line for that row", [line for line in run.advisories("growth-row-malformed") if "quality_gates/table_growth.txt:3 " in line] != [] and len(run.advisories("growth-row-malformed")) == 1)


CONSTANT_QUERIES = """\
from demo.names import TABLE_C
from .names import COLUMN_X

TABLE_LOCAL = "c"


def same_module(state):
    state.read_state("demo", {"table": TABLE_LOCAL, "filters": {"x": 1}})  # T13-local


def one_hop(state):
    state.read_state("demo", {"table": TABLE_C, "filters": {COLUMN_X: 1}})  # T13-hop


def function_hop(state):
    from .names import TABLE_C

    state.read_state("demo", {"table": TABLE_C, "filters": {"x": 1}})  # T13-function
"""
CONSTANT_SCHEMA = """\
import demo.names as names

TABLE_LOCAL = "c"
EMBED_COLUMN = "emb" + "edding"


def schema():
    return SchemaDefinition(namespace="demo", tables={
        TABLE_LOCAL: TableSchema(table_name=TABLE_LOCAL, columns={"x": ColumnDefinition(type=ColumnType.TEXT)}),
        "vu1": TableSchema(table_name="vu1", columns={
            "embedding": ColumnDefinition(type=ColumnType.VECTOR),  # T13-vu1
        }, indexes=[IndexDefinition(name="i1", columns=["embedding"], using=names.METHOD)]),
        "vu2": TableSchema(table_name="vu2", columns={
            "embedding": ColumnDefinition(type=ColumnType.VECTOR),  # T13-vu2
        }, indexes=[IndexDefinition(name="i2", columns=[EMBED_COLUMN], using="hnsw")]),
    })
"""


def t13_constants() -> None:
    print("T13 constants: a same-module literal and one hop resolve; an unresolved using or index column makes S4d skip:")
    query_path, schema_path = "ananta/src/demo/constants_query.py", "ananta/src/demo/constants_schema.py"
    run = scan(Tree({"ananta/src/demo/names.py": NAMES + 'METHOD = "hnsw"\n', schema_path: CONSTANT_SCHEMA, query_path: CONSTANT_QUERIES}))
    for marker, why in (("T13-local", "a same-module literal resolves"), ("T13-hop", "one hop (from M import NAME) resolves, for the table and a filter key"), ("T13-function", "one hop inside a function resolves")):
        check("T13", f"{why}: the query is judged (reported)", run.finding("S4a no-index", query_path, line_of(CONSTANT_QUERIES, f"# {marker}")) is not None)
    check("T13", "no query-unresolved line for those queries", not run.advisories("query-unresolved"))
    for marker, name in (("T13-vu1", "names.METHOD"), ("T13-vu2", "EMBED_COLUMN")):
        skipped = run.finding("S4d vector-no-index", schema_path, line_of(CONSTANT_SCHEMA, f"# {marker}")) is None
        check("T13", f"{marker}: an unresolved {name} makes S4d skip the table and prints index-unresolved", skipped and any(name in line for line in run.advisories("index-unresolved")))


@dataclass(frozen=True)
class Row:
    """One T14 row: a tree whose only unreadable input is of ``kind``."""

    kind: str
    tree: Tree
    args: tuple[str, ...] = ()
    allowlist: str = ""
    extra: Callable[[GateRun], bool] | None = None
    extra_says: str = "the whole tree is still reported / the finding prints with the line"


def _prints_unallowlisted(run: GateRun, line: int) -> bool:
    finding = run.finding("S4a no-index", QUERIES_PATH, line)
    return finding is not None and not finding.endswith("[allowlisted]")


def _one_query(table: str, header: str = "") -> dict[str, str]:
    return {"ananta/src/demo/names.py": NAMES, "ananta/src/demo/one.py": f'{header}\n\ndef q(state):\n    state.read_state("demo", {{"table": {table}, "filters": {{"a": 1}}}})\n'}


def _rows() -> list[Row]:
    yesterday = date.today() - timedelta(days=1)
    finding_line = line_of(QUERIES, "# T1-b")
    with_table = {SCHEMA_PATH: SCHEMA}
    computed_index = SCHEMA.replace('columns=["a"]', 'columns=["a" + "x"]')
    return [
        Row("index-unresolved", Tree({SCHEMA_PATH: computed_index})),
        Row("query-unresolved", Tree({**with_table, **_one_query("make_table()")})),
        Row("filter-unresolved", Tree({**with_table, "ananta/src/demo/one.py": 'def q(state, base):\n    state.read_state("demo", {"table": "t", "filters": {**base}})\n'})),
        Row("table-undeclared", Tree({**with_table, **_one_query('"nope"')})),
        Row("growth-file-missing", Tree({SCHEMA_PATH: SCHEMA, QUERIES_PATH: QUERIES.replace("**base, ", "")}, growth=None), extra=lambda run: run.finding("S4a no-index", QUERIES_PATH, finding_line) is not None),
        Row("growth-row-malformed", Tree(dict(with_table), growth="demo.t sometimes 5 2026-12-01\n")),
        Row("changed-from-failed", Tree({SCHEMA_PATH: SCHEMA, QUERIES_PATH: QUERIES.replace("**base, ", "")}), args=("--changed-from", "no-such-ref-s4-smoke"), extra=lambda run: run.finding("S4a no-index", QUERIES_PATH, finding_line) is not None),
        Row("allowlist-expired", Tree({SCHEMA_PATH: SCHEMA, QUERIES_PATH: QUERIES.replace("**base, ", "")}), allowlist=entry(f"S4::demo/queries.py::{finding_line}", yesterday), extra=lambda run: _prints_unallowlisted(run, finding_line) and yesterday.isoformat() in " ".join(run.advisories("allowlist-expired"))),
        Row("query-unresolved", Tree({**with_table, **_one_query("TABLE_C", "from demo.chain import TABLE_C"), "ananta/src/demo/chain.py": "from demo.names import TABLE_C\n"})),
        Row("query-unresolved", Tree({**with_table, **_one_query("T", "from demo.names import TABLE_C as T")})),
        Row("query-unresolved", Tree({**with_table, **_one_query("TABLE_C", "from demo.names import *")})),
        Row("query-unresolved", Tree({**with_table, **_one_query("names.TABLE_C", "import demo.names as names")})),
        Row("columns-unresolved", Tree({SCHEMA_PATH: SCHEMA.replace('"p", columns={"b": ColumnDefinition(type=ColumnType.TEXT)}', '"p", columns=dict(P_COLUMNS)')})),
        Row("allowlist-malformed", Tree(dict(with_table)), allowlist="S4::demo/schema.py::1  # owner: smoke\n"),
        Row(
            "query-unresolved",
            Tree({**with_table, "ananta/src/demo/one.py": 'def q(state, column):\n    state.read_state("demo", {"table": "t", "order_by": [[column, "asc"]], "limit": 5})\n'}),
            extra=lambda run: not run.any_finding("ananta/src/demo/one.py", 2),
            extra_says="S4a does not judge the query: no finding on its line",
        ),
    ]


_ROW_NAMES = ("index-unresolved", "query-unresolved", "filter-unresolved", "table-undeclared", "growth-file-missing", "growth-row-malformed", "changed-from-failed", "allowlist-expired", "chain", "alias", "star", "m.X", "columns-unresolved", "allowlist-malformed", "unreadable order, no filter")
_LOCATED = re.compile(r"^S4 [a-z-]+: (?P<path>\S+):(?P<line>\d+) ")


def _clearable(row: Row, run: GateRun) -> bool:
    """Re-run with an allowlist line keyed on the advisory's own path and line: it prints [allowlisted]."""
    located = _LOCATED.match(run.advisories(row.kind)[0])
    if located is None:
        return False
    key = f"S4::{located['path']}::{located['line']}"
    cleared = scan(row.tree, *row.args, allowlist=row.allowlist + entry(key, date(2099, 12, 31)))
    return any(line.endswith("[allowlisted]") for line in cleared.advisories(row.kind))


def t14_one_rule() -> None:
    print("T14 one rule, table-driven: exactly ONE `S4 <kind>:` line, exit 0, clearable by its key where it has a line:")
    for name, row in zip(_ROW_NAMES, _rows(), strict=True):
        run = scan(row.tree, *row.args, allowlist=row.allowlist)
        lines = run.advisories(row.kind)
        check("T14", f"{name}: exactly one `S4 {row.kind}:` line and exit 0", len(lines) == 1 and run.code == 0)
        if row.extra is not None:
            check("T14", f"{name}: {row.extra_says}", row.extra(run))
        if lines and not re.search(r":0 ", lines[0]):
            check("T14", f"{name}: cleared by its S4::<path-suffix>::<lineno> key", _clearable(row, run))
    tests = {"ananta/src/demo/tests/q.py": QUERIES, "ananta/src/demo/q_smoke.py": QUERIES, "ananta/src/demo/test_q.py": QUERIES}
    run = scan(Tree({SCHEMA_PATH: SCHEMA, **tests}))
    check("T14", "test files (a tests/ dir, *_smoke.py, test_*) are not scanned", not any(path in run.out for path in tests))


JSON_ARRAY_SCHEMA = """\
def schema():
    return SchemaDefinition(
        namespace="ja",
        tables={
            "bare": TableSchema(table_name="bare", columns={"tags": ColumnDefinition(type=ColumnType.TEXT), "s": ColumnDefinition(type=ColumnType.TEXT)}),
            "gin": TableSchema(
                table_name="gin",
                columns={"tags": ColumnDefinition(type=ColumnType.TEXT), "s": ColumnDefinition(type=ColumnType.TEXT)},
                indexes=[
                    IndexDefinition(name="gin_s", columns=["s"]),
                    IndexDefinition(
                        name="gin_tags",
                        columns=["tags_jsonb"],
                        using="gin",
                        expression_columns={"tags_jsonb": "(tags::jsonb)"},
                        column_operator_classes={"tags_jsonb": "jsonb_path_ops"},
                    ),
                ],
            ),
            "two": TableSchema(
                table_name="two",
                columns={"a": ColumnDefinition(type=ColumnType.TEXT), "b": ColumnDefinition(type=ColumnType.TEXT)},
                indexes=[IndexDefinition(name="two_ab", columns=["ab"], expression_columns={"ab": "(a || b)"})],  # S3-two
            ),
        },
    )
"""
JSON_ARRAY_QUERIES = """\
def lookups(state, tag):
    state.read_state("ja", {"table": "bare", "filters": {"tags": {"op": "json_array_contains", "value": tag}}, "limit": 5})  # S1-bare
    state.read_state("ja", {"table": "gin", "filters": {"tags": {"op": "json_array_contains", "value": tag}}, "limit": 5})  # S2-gin
    state.read_state("ja", {"table": "gin", "filters": {"tags": {"op": "json_array_contains", "value": tag}, "s": "x"}, "limit": 5})  # S2-gin-status
    state.read_state("ja", {"table": "gin", "filters": {"s": {"op": "like", "value": "x%"}}, "limit": 5})  # S4-like
    state.read_state("ja", {"table": "gin", "filters": {"s": {"op": "ilike", "value": "x%"}}, "limit": 5})  # S4-ilike
    state.read_state("ja", {"table": "gin", "filters": {"s": {"op": "contains", "value": "x"}}, "limit": 5})  # S4-contains
"""
JSON_ARRAY_GROWTH = "ja.bare grows 50000 2026-12-01\nja.gin grows 50000 2026-12-01\nja.two grows 50000 2026-12-01\n"


def t15_json_array_contains() -> None:
    print("T15 S4e json_array_contains and the S4a expression-key mapping (design rev 4 S1 to S4):")
    schema_path, queries_path = "ananta/src/ja/schema.py", "ananta/src/ja/queries.py"
    run = scan(Tree({schema_path: JSON_ARRAY_SCHEMA, queries_path: JSON_ARRAY_QUERIES}, growth=JSON_ARRAY_GROWTH))
    bare = run.finding("S4e json-marker", queries_path, line_of(JSON_ARRAY_QUERIES, "# S1-bare"))
    check("T15", "S1 json_array_contains on a column with no GIN expression index is one S4e json-marker", bare is not None and "json_array_contains on 'tags'" in bare and 'expression_columns={"tags_jsonb": "(tags::jsonb)"}' in bare)
    for marker in ("S2-gin", "S2-gin-status"):
        line = line_of(JSON_ARRAY_QUERIES, f"# {marker}")
        check("T15", f"S2 {marker}: the GIN expression index serves it, so no S4e and no S4a", run.finding("S4e json-marker", queries_path, line) is None and run.finding("S4a no-index", queries_path, line) is None)
    two = [text for text in run.advisories("index-unresolved") if "(a || b)" in text]
    check("T15", f"S3 an expression naming two declared columns prints one index-unresolved advisory ({two})", len(two) == 1 and "every expression names exactly one declared column" in two[0] and "table two:" in two[0])
    _check_pattern_ops_unchanged(run, queries_path)


def _check_pattern_ops_unchanged(run: GateRun, queries_path: str) -> None:
    """S4: the like, ilike and contains findings keep their text."""
    for marker in ("S4-like", "S4-ilike", "S4-contains"):
        found = run.finding("S4e json-marker", queries_path, line_of(JSON_ARRAY_QUERIES, f"# {marker}"))
        check("T15", f"S4 {marker}: the pattern-op finding is unchanged", found is not None and "cannot use a btree index" in found)


def main() -> int:
    tests = (t1_no_index, t2_order_walk, t3_loop_query, t4_unbounded, t5_vector, t6_json_marker, t7_advisory, t8_growth, t9_allowlist, t10_changed_from, t11_whole_tree, t12_keys, t13_constants, t14_one_rule, t15_json_array_contains)
    for number, test in enumerate(tests, start=1):
        try:
            test()
        except Exception as exc:  # a crash is that test's FAIL, and the other tests still run
            check(f"T{number}", f"raised {type(exc).__name__}: {exc}", False)
    print()
    for number in range(1, len(tests) + 1):
        results = _RESULTS.get(f"T{number}", [False])
        failed = results.count(False)
        print(f"T{number} {'PASS' if not failed else 'FAIL'} ({len(results) - failed} of {len(results)} checks)")
    failed_tests = [name for name, results in _RESULTS.items() if not all(results)]
    print(f"\n{'ALL SMOKE CHECKS PASSED' if not failed_tests else 'FAILED: ' + ', '.join(failed_tests)}")
    return 1 if failed_tests else 0


if __name__ == "__main__":
    raise SystemExit(main())
