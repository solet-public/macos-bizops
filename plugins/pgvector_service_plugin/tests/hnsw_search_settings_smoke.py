#!/usr/bin/env python3
"""Smoke: searches of the configured namespaces run on the provider's search pool (no pytest).

Problem prb_dc3ccd84, lane 3b. The vector provider builds a SECOND pool whose
connections carry ``hnsw.ef_search``, ``hnsw.iterative_scan`` and (by default)
``enable_seqscan=off`` as connection startup options. Searches of
``hnsw_search_namespaces`` (``memory_vectors``) run on it; every other search
runs on the default pool, which sets nothing. The search statement moved off the
state service's ``execute_sql`` onto the chosen pool, unchanged.

Both pgvector twins (``pgvector_service_plugin`` and
``rds_pgvector_service_plugin``) are run with the same cases:

T1 config defaults and refusals; the default namespace is MEMORY_VECTOR_NAMESPACE.
T2 every pool builder puts the settings in ONE ``options`` value (the rds one
   together with its ``search_path``), and leaves ``enable_seqscan`` out when
   ``hnsw_search_seqscan_off`` is False.
T3 a search runs the exact ``build_search_query`` statement on the search pool
   (another namespace on the default pool), never on the state service, and its
   rows parse to what the old ``execute_sql`` rows parsed to.
T4 initialize, pass path: effective values equal the config, no error line, in force.
T5 initialize, advisory path: a NULL, different or too-old read logs exactly ONE
   error line, the provider still initializes and searches, not in force.
T6 get_namespace_stats carries the effective search settings (none for a
   namespace outside the list).
T7 close() closes BOTH pools, and a failed initialize closes both too.
T8 no leak: the default pool carries no hnsw or enable_seqscan text; the search
   pool carries exactly the configured settings and nothing else.
T9 a search with no rows returns an empty result, no error.

Offline: a fake ConnectionPool patched into each builder's module records how it
was built and hands out a fake connection that records every statement. The rds
twin is proven only here; it has never run against a database. A tree without
the rds plugin (a shipped seed that does not carry it) runs the local twin and
prints a named SKIP for the rds twin; a tree that has it must import and pass it.

Run:
    .venv/bin/python3 plugins/pgvector_service_plugin/tests/hnsw_search_settings_smoke.py

Project policy: no pytest. Exits 0 on success, 1 on failure.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
for _source in ("ananta/src", "plugins/pgvector_service_plugin/src"):
    sys.path.insert(0, str(REPO_ROOT / _source))

from ananta.services.memory_service.actr.vector_schema import MEMORY_VECTOR_NAMESPACE  # noqa: E402
from pgvector_service_plugin.postgres_backend.vector import config as local_config  # noqa: E402
from pgvector_service_plugin.postgres_backend.vector import provider as local_provider  # noqa: E402
from pgvector_service_plugin.postgres_backend.vector import search as local_search  # noqa: E402
from pydantic import ValidationError  # noqa: E402

RDS_PLUGIN = REPO_ROOT / "plugins" / "rds_pgvector_service_plugin"

SCHEMA = "vector_smoke"
OTHER_NAMESPACE = "pgvector_service_plugin"
QUERY_VECTOR = [1.0, 0.0, 0.0]
WANTED = {"hnsw.ef_search": "200", "hnsw.iterative_scan": "strict_order", "enable_seqscan": "off"}
IN_FORCE = ("200", "strict_order", "0.8.0")
CREATED = datetime(2026, 6, 1, 0, 0, 0)
UPDATED = datetime(2026, 6, 2, 12, 30, 0)

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _run(label: str, case: Callable[[], None]) -> None:
    """Run one case; an exception is that case's failure, so master's red run reports every case."""
    print(label)
    try:
        case()
    except Exception as exc:  # every exception is a recorded failure of this case
        _check(False, f"{label} raised {type(exc).__name__}: {exc}")


class Script:
    """What the fake database answers: the settings read, the search rows, an optional failure."""

    def __init__(self, effective: tuple[str | None, str | None, str | None] = IN_FORCE, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.effective = effective
        self.rows: list[tuple[Any, ...]] = [] if rows is None else rows
        self.fail_on: str | None = None


class FakeCursor:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def fetchall(self) -> list[Any]:
        return self.rows

    def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None


class FakeStatsCursor(FakeCursor):
    """The dict_row cursor get_namespace_stats opens on the default pool."""

    def __enter__(self) -> FakeStatsCursor:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, query: Any, params: Any = None) -> FakeStatsCursor:
        return self


class FakeConnection:
    def __init__(self, pool: FakePool) -> None:
        self.pool = pool

    def execute(self, query: Any, params: Any = None) -> FakeCursor:
        text = str(query)
        self.pool.executed.append((text, params))
        script = self.pool.script
        if script.fail_on is not None and script.fail_on in text:
            raise RuntimeError(f"scripted failure on {script.fail_on!r}")
        if "current_setting" in text:
            return FakeCursor([script.effective])
        if "ORDER BY distance" in text:
            return FakeCursor(script.rows)
        return FakeCursor([(1,)])

    def cursor(self, **_kwargs: Any) -> FakeStatsCursor:
        stats = {"vector_count": 3, "dimensions": [3], "oldest_created": CREATED, "newest_created": UPDATED}
        return FakeStatsCursor([stats])


class FakePool:
    """Stands in for psycopg_pool.ConnectionPool: records how it was built, what ran, and close()."""

    def __init__(self, script: Script, conninfo: str = "", **kwargs: Any) -> None:
        self.script = script
        self.conninfo = conninfo
        self.kwargs = kwargs
        self.executed: list[tuple[str, Any]] = []
        self.closed = False

    @contextmanager
    def connection(self) -> Generator[FakeConnection]:
        yield FakeConnection(self)

    def getconn(self) -> FakeConnection:
        return FakeConnection(self)

    def putconn(self, _conn: FakeConnection) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class Twin:
    """One pgvector twin: its modules and its production pool builder."""

    def __init__(self, label: str, config: ModuleType, provider: ModuleType, search: ModuleType, builder: Callable[..., Any], builder_module: ModuleType) -> None:
        self.label = label
        self.config = config
        self.provider = provider
        self.search = search
        self.builder = builder
        self.builder_module = builder_module

    def make_config(self, **overrides: Any) -> Any:
        fields: dict[str, Any] = {"host": "db.invalid", "port": 5432, "database": "vectors", "user": "smoke", "password": "pw", "db_schema": SCHEMA, **overrides}
        return self.config.PGVectorConfig(**fields)


def twins() -> list[Twin]:
    """The local twin, and the rds twin wherever its plugin is in the tree."""
    found = [Twin("local", local_config, local_provider, local_search, local_provider.make_local_pool, local_provider)]
    if not RDS_PLUGIN.is_dir():
        print(f"SKIP rds twin: {RDS_PLUGIN.relative_to(REPO_ROOT)} is not in this tree")
        return found
    sys.path.insert(0, str(RDS_PLUGIN / "src"))
    from rds_pgvector_service_plugin.postgres_backend import rds_pool
    from rds_pgvector_service_plugin.postgres_backend.vector import config as rds_config
    from rds_pgvector_service_plugin.postgres_backend.vector import provider as rds_provider
    from rds_pgvector_service_plugin.postgres_backend.vector import search as rds_search

    found.append(Twin("rds", rds_config, rds_provider, rds_search, rds_pool.make_rds_vector_pool, rds_pool))
    return found


@contextmanager
def built_pools(module: ModuleType, script: Script) -> Generator[list[FakePool]]:
    """Patch ConnectionPool in a builder's module; yield every FakePool built under it."""
    pools: list[FakePool] = []

    def build(conninfo: str = "", **kwargs: Any) -> FakePool:
        pools.append(FakePool(script, conninfo, **kwargs))
        return pools[-1]

    with patch.object(module, "ConnectionPool", build):
        yield pools


def _skip_space(text: str, index: int) -> int:
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _value_end(text: str, index: int, stop: Callable[[str], bool]) -> int:
    """The first index at or after ``index`` whose unescaped character ``stop`` accepts."""
    while index < len(text) and not stop(text[index]):
        index += 2 if text[index] == "\\" else 1
    return index


def _conninfo_value(text: str, index: int) -> tuple[str, int]:
    """One value at ``index``: single-quoted with backslash escapes, or unquoted up to whitespace."""
    if index < len(text) and text[index] == "'":
        end = _value_end(text, index + 1, lambda char: char == "'")
        if end >= len(text):
            raise ValueError("unterminated quoted conninfo value")
        return re.sub(r"\\(.)", r"\1", text[index + 1 : end], flags=re.S), end + 1
    end = _value_end(text, index, str.isspace)
    return re.sub(r"\\(.)", r"\1", text[index:end], flags=re.S), end


def parse_conninfo(conninfo: str) -> dict[str, list[str]]:
    """Each keyword with every value given for it, read the way libpq reads a conninfo string.

    libpq skips whitespace on BOTH sides of '=', so an empty unquoted value takes the next word
    as its value (a password of '' did exactly that to the options value). A value is
    single-quoted with backslash escapes, or runs to the next whitespace. A repeated keyword
    shows twice; malformed input raises, as libpq refuses it.
    """
    parsed: dict[str, list[str]] = {}
    index = _skip_space(conninfo, 0)
    while index < len(conninfo):
        equals = conninfo.find("=", index)
        key = conninfo[index:equals].strip() if equals >= 0 else ""
        if not key or any(char.isspace() for char in key):
            raise ValueError(f"malformed conninfo near {conninfo[index:]!r}")
        value, index = _conninfo_value(conninfo, _skip_space(conninfo, equals + 1))
        parsed.setdefault(key, []).append(value)
        index = _skip_space(conninfo, index)
    return parsed


def parse_options(options: str) -> dict[str, str]:
    """The settings of one libpq ``options`` value: ``-c name=value`` and ``-cname=value`` words."""
    words = options.split()
    settings: dict[str, str] = {}
    index = 0
    while index < len(words):
        word = words[index]
        name_value = words[index + 1] if word == "-c" else word.removeprefix("-c")
        index += 2 if word == "-c" else 1
        name, _, value = name_value.partition("=")
        settings[name] = value
    return settings


def built_options(builder: Callable[..., Any], module: ModuleType, config: Any, *settings: Any) -> tuple[FakePool, dict[str, list[str]]]:
    with built_pools(module, Script()) as pools:
        builder(config, *settings)
    return pools[-1], parse_conninfo(pools[-1].conninfo)


def builders(twin: Twin) -> list[tuple[str, Callable[..., Any], ModuleType]]:
    """Every pool builder of the twin: its make_local_pool, and the rds plugin's production builder."""
    found: list[tuple[str, Callable[..., Any], ModuleType]] = [("make_local_pool", twin.provider.make_local_pool, twin.provider)]
    if twin.builder is not twin.provider.make_local_pool:
        found.append(("make_rds_vector_pool", twin.builder, twin.builder_module))
    return found


def started(twin: Twin, script: Script, **overrides: Any) -> tuple[Any, list[FakePool]]:
    """An initialized provider on the twin's production builder; the pools it built, default first."""
    with built_pools(twin.builder_module, script) as pools:
        provider = twin.provider.PGVectorProvider(twin.make_config(**overrides), OTHER_NAMESPACE, pool_builder=twin.builder, state_service=cast(Any, NoStateService()))
        provider.initialize()
    return provider, pools


class NoStateService:
    """A search must not reach the state service any more."""

    def execute_sql(self, *_args: object, **_kwargs: object) -> dict[str, Any]:
        raise AssertionError("search_similar used the state service's execute_sql")


class ErrorRecords(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextmanager
def error_lines(twin: Twin) -> Generator[list[logging.LogRecord]]:
    """Every ERROR record the twin's provider logs inside the block."""
    handler = ErrorRecords()
    logger = logging.getLogger(twin.provider.__name__)
    logger.addHandler(handler)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)


def t1_config(twin: Twin) -> None:
    config = twin.make_config()
    _check(config.hnsw_ef_search == 200 and config.hnsw_iterative_scan == "strict_order", f"T1 {twin.label}: defaults hnsw_ef_search 200, hnsw_iterative_scan strict_order")
    _check(config.hnsw_search_pool_size == 2 and config.hnsw_search_seqscan_off is True, f"T1 {twin.label}: defaults hnsw_search_pool_size 2, hnsw_search_seqscan_off True")
    _check(config.hnsw_search_namespaces == [MEMORY_VECTOR_NAMESPACE], f"T1 {twin.label}: default hnsw_search_namespaces is [MEMORY_VECTOR_NAMESPACE] ({MEMORY_VECTOR_NAMESPACE!r})")
    for label, overrides in (
        ("hnsw_ef_search 0", {"hnsw_ef_search": 0}),
        ("hnsw_ef_search 1001", {"hnsw_ef_search": 1001}),
        ("hnsw_iterative_scan 'bogus'", {"hnsw_iterative_scan": "bogus"}),
        ("hnsw_search_pool_size 3 above pool_size 2", {"pool_size": 2, "hnsw_search_pool_size": 3}),
        ("hnsw_search_pool_size 0", {"hnsw_search_pool_size": 0}),
    ):
        try:
            twin.make_config(**overrides)
            refused = False
        except ValidationError:
            refused = True
        _check(refused, f"T1 {twin.label}: {label} is refused with a validation error")
    _check(twin.make_config(pool_size=2, hnsw_search_pool_size=2).hnsw_search_pool_size == 2, f"T1 {twin.label}: hnsw_search_pool_size equal to pool_size is accepted")


def t2_pool_options(twin: Twin) -> None:
    config = twin.make_config()
    for name, builder, module in builders(twin):
        pool, conninfo = built_options(builder, module, config, config.hnsw_search_settings())
        options = conninfo.get("options", [])
        _check(len(options) == 1 and "options='" in pool.conninfo, f"T2 {twin.label} {name}: the search pool has exactly ONE single-quoted options value ({options})")
        settings = parse_options(options[0]) if options else {}
        _check(all(settings.get(key) == value for key, value in WANTED.items()), f"T2 {twin.label} {name}: the options value holds hnsw.ef_search=200, hnsw.iterative_scan=strict_order, enable_seqscan=off ({settings})")
        _check(pool.kwargs.get("max_size") == config.hnsw_search_pool_size, f"T2 {twin.label} {name}: the search pool's max_size is hnsw_search_pool_size ({pool.kwargs.get('max_size')})")
        if name == "make_rds_vector_pool":
            _check(settings.get("search_path") == f"{SCHEMA},public", f"T2 {twin.label} {name}: the SAME options value also holds -csearch_path={SCHEMA},public")
        seqscan_on = twin.make_config(hnsw_search_seqscan_off=False)
        _pool, kept = built_options(builder, module, seqscan_on, seqscan_on.hnsw_search_settings())
        kept_settings = parse_options(kept["options"][0])
        _check("enable_seqscan" not in kept_settings and kept_settings.get("hnsw.ef_search") == "200", f"T2 {twin.label} {name}: hnsw_search_seqscan_off False leaves enable_seqscan out ({kept_settings})")


def t2_empty_password(twin: Twin) -> None:
    """A password of '' (trust authentication, as the private test PostgreSQL uses) keeps the options value whole."""
    config = twin.make_config(password="")
    for name, builder, module in builders(twin):
        if name != "make_local_pool":
            continue
        _pool, conninfo = built_options(builder, module, config, config.hnsw_search_settings())
        settings = parse_options(conninfo["options"][0]) if len(conninfo.get("options", [])) == 1 else {}
        _check(conninfo.get("password") == [""] and settings == WANTED, f"T2 {twin.label} {name}: with password '' libpq still reads an empty password and the whole options value ({conninfo})")


def expected_parse(twin: Twin, row: tuple[Any, ...]) -> dict[str, Any] | None:
    """What the old path returned: execute_sql handed rows as lists with dates as ISO text."""
    as_execute_sql_returned = [value.isoformat() if isinstance(value, datetime) else value for value in row]
    return cast(dict[str, Any] | None, twin.search.parse_search_row(as_execute_sql_returned))


def searches_on(pool: FakePool) -> list[tuple[str, Any]]:
    """The search statements, with their params, that a pool ran."""
    return [(text, params) for text, params in pool.executed if "ORDER BY distance" in text]


def same_shape(parsed: dict[str, Any], expected: dict[str, Any] | None) -> bool:
    """The same keys, and each value of the same type."""
    return expected is not None and sorted(parsed) == sorted(expected) and all(type(parsed.get(key)) is type(value) for key, value in expected.items())


def t3_search_path(twin: Twin) -> None:
    row = ("emb-1", MEMORY_VECTOR_NAMESPACE, 3, '{"memory_type": "episodic"}', "cosine", CREATED, UPDATED, "mem-1", 0.25)
    provider, pools = started(twin, Script(rows=[row]))
    filters = {"memory_type": "episodic"}
    result = provider.search_similar([MEMORY_VECTOR_NAMESPACE], QUERY_VECTOR, 400, filters)
    statement = twin.search.build_search_query(SCHEMA, [MEMORY_VECTOR_NAMESPACE], QUERY_VECTOR, 400, filters, twin.search.DistanceMetric.COSINE)
    _check(searches_on(pools[-1]) == [statement], f"T3 {twin.label}: the search pool ran exactly build_search_query's statement and params")
    _check(searches_on(pools[0]) == [], f"T3 {twin.label}: the default pool ran no {MEMORY_VECTOR_NAMESPACE} search")
    expected = expected_parse(twin, row)
    results = cast(list[dict[str, Any]], result.get("results", []))
    _check(results == [expected] and result.get("count") == 1 and result.get("namespaces_searched") == [MEMORY_VECTOR_NAMESPACE], f"T3 {twin.label}: rows parse to what execute_sql's rows parsed to ({results})")
    parsed = results[0] if results else {}
    _check(same_shape(parsed, expected), f"T3 {twin.label}: same keys and value types (created_at {type(parsed.get('created_at')).__name__})")


def t3_routing(twin: Twin) -> None:
    provider, pools = started(twin, Script())
    provider.search_similar([OTHER_NAMESPACE], QUERY_VECTOR, 10)
    other_statement = twin.search.build_search_query(SCHEMA, [OTHER_NAMESPACE], QUERY_VECTOR, 10, None, twin.search.DistanceMetric.COSINE)
    _check(searches_on(pools[0]) == [other_statement] and searches_on(pools[-1]) == [], f"T3 {twin.label}: a namespace outside the list is searched on the default pool, not the search pool")
    try:
        provider.search_similar([], QUERY_VECTOR, 10)
        validated = False
    except ValueError:
        validated = True
    _check(validated, f"T3 {twin.label}: an empty namespace list is still refused by the search validation (ValueError)")


def t4_initialize_pass(twin: Twin) -> None:
    with error_lines(twin) as errors:
        provider, pools = started(twin, Script(effective=IN_FORCE))
    _check(len(pools) == 2, f"T4 {twin.label}: initialize built the default pool and the search pool ({len(pools)} pools)")
    statements = [text for text, _ in pools[-1].executed]
    loaded = next((i for i, text in enumerate(statements) if "'[1]'::vector" in text), -1)
    read = next((i for i, text in enumerate(statements) if "current_setting('hnsw.iterative_scan', true)" in text and "extversion" in text), -1)
    _check(0 <= loaded < read, f"T4 {twin.label}: on a search-pool connection pgvector is loaded, then the settings and its version are read")
    _check(not errors, f"T4 {twin.label}: effective values equal the config: no error line ({[r.getMessage() for r in errors]})")
    stats = provider.get_namespace_stats(MEMORY_VECTOR_NAMESPACE)
    _check(stats.get("search_settings", {}).get("in_force") is True, f"T4 {twin.label}: in_force True")


def t5_initialize_advisory(twin: Twin) -> None:
    for case, effective, wanted_text, effective_text in (
        ("iterative_scan NULL", ("200", None, "0.8.0"), "hnsw.iterative_scan=strict_order", "hnsw.iterative_scan=None"),
        ("ef_search 40", ("40", "strict_order", "0.8.0"), "hnsw.ef_search=200", "hnsw.ef_search=40"),
        ("pgvector 0.7.4", ("200", "strict_order", "0.7.4"), "pgvector 0.8.0 or later", "pgvector 0.7.4"),
    ):
        with error_lines(twin) as errors:
            provider, pools = started(twin, Script(effective=effective, rows=[("emb-1", MEMORY_VECTOR_NAMESPACE, 3, "{}", "cosine", CREATED, UPDATED, None, 0.5)]))
        messages = [record.getMessage() for record in errors]
        _check(len(messages) == 1 and wanted_text in messages[0] and effective_text in messages[0], f"T5 {twin.label} {case}: exactly ONE error line naming wanted and effective ({messages})")
        searched = provider.search_similar([MEMORY_VECTOR_NAMESPACE], QUERY_VECTOR, 10)
        _check(searched.get("count") == 1 and not pools[-1].closed, f"T5 {twin.label} {case}: the provider initialized and the search works")
        _check(provider.get_namespace_stats(MEMORY_VECTOR_NAMESPACE).get("search_settings", {}).get("in_force") is False, f"T5 {twin.label} {case}: in_force False")


def t6_stats(twin: Twin) -> None:
    provider, _pools = started(twin, Script(effective=IN_FORCE))
    stats = provider.get_namespace_stats(MEMORY_VECTOR_NAMESPACE)
    _check(stats.get("search_settings") == {"hnsw_ef_search": "200", "hnsw_iterative_scan": "strict_order", "in_force": True}, f"T6 {twin.label}: search_settings carries the effective values ({stats.get('search_settings')})")
    _check({"vector_count", "dimensions", "oldest_created", "newest_created"} <= stats.keys() and stats.get("oldest_created") == CREATED.isoformat(), f"T6 {twin.label}: the existing stats keys are unchanged")
    other = provider.get_namespace_stats(OTHER_NAMESPACE).get("search_settings")
    _check(other == {"hnsw_ef_search": None, "hnsw_iterative_scan": None, "in_force": False}, f"T6 {twin.label}: a namespace outside the list reports no search settings ({other})")


def t7_close(twin: Twin) -> None:
    provider, pools = started(twin, Script())
    provider.close()
    _check(len(pools) == 2 and all(pool.closed for pool in pools), f"T7 {twin.label}: close() closed BOTH pools ({[pool.closed for pool in pools]})")
    script = Script()
    script.fail_on = "'[1]'::vector"
    with built_pools(twin.builder_module, script) as failed_pools:
        failing = twin.provider.PGVectorProvider(twin.make_config(), OTHER_NAMESPACE, pool_builder=twin.builder, state_service=cast(Any, NoStateService()))
        try:
            failing.initialize()
            raised = False
        except RuntimeError:
            raised = True
    _check(raised and len(failed_pools) == 2 and all(pool.closed for pool in failed_pools), f"T7 {twin.label}: a failed initialize raises and closes both pools ({[pool.closed for pool in failed_pools]})")


def t8a_default_pool(twin: Twin) -> None:
    config = twin.make_config()
    for name, builder, module in builders(twin):
        pool, conninfo = built_options(builder, module, config)
        _check("hnsw" not in pool.conninfo and "enable_seqscan" not in pool.conninfo, f"T8 {twin.label} {name}: the default pool carries NO hnsw and NO enable_seqscan text")
        expected = [f"-csearch_path={SCHEMA},public"] if name == "make_rds_vector_pool" else []
        _check(conninfo.get("options", []) == expected and pool.kwargs.get("max_size") == config.pool_size, f"T8 {twin.label} {name}: the default pool's options and size are unchanged ({conninfo.get('options')})")


def t8b_search_pool(twin: Twin) -> None:
    config = twin.make_config()
    for name, builder, module in builders(twin):
        _pool, conninfo = built_options(builder, module, config, config.hnsw_search_settings())
        settings = parse_options(conninfo["options"][0])
        expected = {"search_path": f"{SCHEMA},public", **WANTED} if name == "make_rds_vector_pool" else WANTED
        _check(settings == expected, f"T8 {twin.label} {name}: the search pool carries exactly the configured settings and nothing else ({settings})")


def t9_empty(twin: Twin) -> None:
    provider, _pools = started(twin, Script(rows=[]))
    result = provider.search_similar([MEMORY_VECTOR_NAMESPACE], QUERY_VECTOR, 10)
    _check(result == {"results": [], "count": 0, "namespaces_searched": [MEMORY_VECTOR_NAMESPACE]}, f"T9 {twin.label}: no rows return an empty result, no error ({result})")


def main() -> int:
    with tempfile.TemporaryDirectory() as home:
        bundle = Path(home) / "rds-global-bundle.pem"
        bundle.write_text("offline smoke: no certificate is read\n", encoding="utf-8")
        with patch.dict(os.environ, {"RDS_CA_BUNDLE_PATH": str(bundle)}):
            for twin in twins():
                print(f"== twin {twin.label}")
                for label, case in (
                    ("T1 config", t1_config),
                    ("T2 pool options", t2_pool_options),
                    ("T2 pool options: empty password", t2_empty_password),
                    ("T3 search path", t3_search_path),
                    ("T3 search path: routing", t3_routing),
                    ("T4 initialize pass path", t4_initialize_pass),
                    ("T5 initialize advisory path", t5_initialize_advisory),
                    ("T6 stats", t6_stats),
                    ("T7 close", t7_close),
                    ("T8 no leak: default pool", t8a_default_pool),
                    ("T8 no leak: search pool", t8b_search_pool),
                    ("T9 empty", t9_empty),
                ):
                    _run(f"{label} ({twin.label})", partial(case, twin))
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
