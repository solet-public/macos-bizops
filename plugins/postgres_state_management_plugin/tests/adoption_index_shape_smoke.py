#!/usr/bin/env python3
"""Adoption matches a declared index to a live one key by key (chg_20bdc6d2, design rev 4 V2).

A table on disk with no ownership row is adopted: ``lifecycle._plan_adoption`` introspects
its live indexes and plans a rename, a create, nothing, or raises ``AdoptionDivergenceError``.
The live dict carries each key's whole ``pg_get_indexdef(index, k, true)`` text and its
operator class read from ``pg_index.indclass``; the per-column text never prints the opclass,
so the declared opclass (or, with none declared, the method default) is compared to that.

Offline (no database), the ``IndexDefinition.expression_columns`` fold:

* the renderer emits ``((tags::jsonb)) jsonb_path_ops`` for an expression key with an opclass;
* ``schema_diff._indexes_equivalent`` compares ``expression_columns``;
* serialization round-trips it, and a stored declaration without the field reads None.

On a private PostgreSQL, through ``lifecycle._plan_adoption`` on tables with NO ownership row:

* A1: the shipped ``idx_memory_tags_jsonb`` built from its declaration is adopted with no op;
* A2: a live index with the same resolved name and the default ``jsonb_ops`` diverges;
* A3: a live index with the same resolved name over another expression diverges;
* A4: an hnsw ``vector_cosine_ops`` index declared like the two shipped ones is adopted with no op;
* A5: an expression whose printed text contains spaces is adopted with no op;
* A6: a declaration spelled ``(tags)::jsonb`` diverges, and the message names ``(tags::jsonb)``;

and, with an ownership row, the shipped memory declaration installed over the base declaration
creates the index once, and a second apply is a no-op.

``run_backend`` takes the lifecycle class and the renderer, so the RDS twin's smoke
(``rds_postgres_state_management_plugin/tests/rds_adoption_index_shape_smoke.py``) runs the same
steps on its own copies. The fixture database is ``fast_return_census``, the one the provisioner
gives the ``vector`` extension (A4), under this run's own schema.

Run under the repository's private PostgreSQL provisioner
(``quality_gates/provision_test_pg.py --exec``); a missing fixture exits 77 (UNMEASURED), never a pass::

    .venv/bin/python3 plugins/postgres_state_management_plugin/tests/adoption_index_shape_smoke.py
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
for _source in ("ananta/src", "plugins/postgres_state_management_plugin/src", "."):
    sys.path.insert(0, str(ROOT / _source))

from ananta.services.memory_service.schema import NAMESPACE as MEMORY_NAMESPACE  # noqa: E402
from ananta.services.memory_service.schema import get_memory_schema  # noqa: E402
from ananta.services.plugin_schema_service.serialization import from_json, to_json  # noqa: E402
from ananta.types.column_types import ColumnType  # noqa: E402
from ananta.types.schema_standardizer import SchemaStandardizer  # noqa: E402
from ananta.types.schema_types import ColumnDefinition, IndexDefinition, SchemaDefinition, TableSchema  # noqa: E402

from quality_gates.private_test_pg import MANIFEST_ENV, ledger_fixture, skip_fixture  # noqa: E402

FIXTURE_NAMESPACE = "adoption_shape_fixture"
TAGS_INDEX = IndexDefinition(
    name="idx_tags_jsonb",
    columns=["tags_jsonb"],
    using="gin",
    expression_columns={"tags_jsonb": "(tags::jsonb)"},
    column_operator_classes={"tags_jsonb": "jsonb_path_ops"},
)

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


def _memory_index() -> IndexDefinition:
    found = [index for index in get_memory_schema().tables["memory"].indexes if index.name == "idx_memory_tags_jsonb"]
    return found[0]


def check_fold(render: Callable[[str, str, IndexDefinition, str], Any], equivalent: Callable[[IndexDefinition, IndexDefinition], bool], label: str) -> None:
    """The five-surface fold that needs no database: render, diff equality, serialization."""
    index = _memory_index()
    text = render(MEMORY_NAMESPACE, "memory", index, "fold_schema").as_string(None)
    _check(
        "USING gin (((tags::jsonb)) jsonb_path_ops)" in text and "actr_memory_plugin__memory__idx_memory_tags_jsonb" in text,
        f"{label}: render emits the expression key then its opclass ({text})",
    )
    plain = render("ns", "t", IndexDefinition("idx_plain", ["a", "b"]), "fold_schema").as_string(None)
    _check('("a", "b")' in plain, f"{label}: a plain index still renders its quoted columns ({plain})")
    _check(equivalent(index, replace(index)), f"{label}: diff treats an identical expression index as equivalent")
    _check(
        not equivalent(index, replace(index, expression_columns={"tags_jsonb": "(labels::jsonb)"})),
        f"{label}: diff treats a changed expression as a different index",
    )
    _check(
        equivalent(IndexDefinition("i", ["a"]), IndexDefinition("i", ["a"], expression_columns={})),
        f"{label}: diff reads absent and empty expression_columns alike",
    )


def check_serialization() -> None:
    schema = get_memory_schema()
    restored = from_json(to_json(schema))
    _check(
        [index for index in restored.tables["memory"].indexes if index.name == "idx_memory_tags_jsonb"] == [_memory_index()],
        "serialization round-trips expression_columns and the opclass",
    )
    legacy = to_json(schema)
    for table in legacy["tables"].values():
        for index in table["indexes"]:
            index.pop("expression_columns", None)
    _check(
        all(index.expression_columns is None for table in from_json(legacy).tables.values() for index in table.indexes),
        "a stored declaration without expression_columns reads None",
    )


def _table(*indexes: IndexDefinition) -> TableSchema:
    return TableSchema(
        table_name="doc",
        id_prefix="adx",
        columns={
            "tags": ColumnDefinition(type=ColumnType.TEXT, default="[]"),
            "labels": ColumnDefinition(type=ColumnType.TEXT, default="[]"),
            "a": ColumnDefinition(type=ColumnType.TEXT),
            "b": ColumnDefinition(type=ColumnType.TEXT),
            "embedding": ColumnDefinition(type=ColumnType.VECTOR, type_params={"dimension": 3}),
        },
        indexes=list(indexes),
    )


def _standard(namespace: str, table: TableSchema) -> TableSchema:
    schema = SchemaStandardizer().standardize_schema(SchemaDefinition(namespace=namespace, tables={table.table_name: table}))
    return schema.tables[table.table_name]


class Backend:
    """One lifecycle copy and its renderer over the private PostgreSQL."""

    def __init__(self, label: str, lifecycle: Any, provider: Any, create_table_ops: Callable[..., list[Any]], adoption_error: type[Exception]) -> None:
        self.label = label
        self.lifecycle = lifecycle
        self.provider = provider
        self.create_table_ops = create_table_ops
        self.adoption_error = adoption_error
        self.schema_name = cast(str, provider.config.schema_name)

    def check(self, condition: object, name: str) -> None:
        _check(condition, f"{self.label}: {name}")

    def create_live(self, namespace: str, table: TableSchema) -> TableSchema:
        """Create a table and its indexes from ``table`` without an ownership row."""
        live = _standard(namespace, table)
        declared = SchemaDefinition(namespace=namespace, tables={live.table_name: live})
        with self.provider.get_transactional_connection() as conn, conn.cursor() as cur:
            self.provider.tables.apply_schema_change_ops(cur, declared, self.create_table_ops(namespace, live, self.schema_name))
        return live

    def plan(self, namespace: str, declared: TableSchema) -> tuple[list[Any] | None, str]:
        """``_plan_adoption``'s index and column ops, or None and the divergence message."""
        try:
            planned = self.lifecycle._plan_adoption(namespace, _standard(namespace, declared), self.schema_name)  # pyright: ignore[reportPrivateUsage]
        except self.adoption_error as error:
            return None, str(error)
        return list(planned["ops"]), ""


def check_adoption(backend: Backend) -> None:
    memory = get_memory_schema().tables["memory"]
    backend.create_live(MEMORY_NAMESPACE, memory)
    ops, message = backend.plan(MEMORY_NAMESPACE, memory)
    backend.check(ops == [], f"A1 the shipped idx_memory_tags_jsonb is adopted with no op ({ops!r} {message})")

    cases: list[tuple[str, str, IndexDefinition, IndexDefinition, str]] = [
        ("a2", "A2 default jsonb_ops under the same resolved name diverges", replace(TAGS_INDEX, column_operator_classes=None), TAGS_INDEX, "'jsonb_ops' (default)"),
        ("a3", "A3 another expression under the same resolved name diverges", replace(TAGS_INDEX, expression_columns={"tags_jsonb": "(labels::jsonb)"}), TAGS_INDEX, "'(labels::jsonb)'"),
        ("a6", "A6 a declaration spelled (tags)::jsonb diverges and names the live text", TAGS_INDEX, replace(TAGS_INDEX, expression_columns={"tags_jsonb": "(tags)::jsonb"}), "'(tags::jsonb)' opclass='jsonb_path_ops'"),
    ]
    for suffix, name, live, declared, expected in cases:
        namespace = f"{FIXTURE_NAMESPACE}_{suffix}"
        backend.create_live(namespace, _table(live))
        ops, message = backend.plan(namespace, _table(declared))
        backend.check(ops is None and "different shape" in message and expected in message, f"{name} ({message or ops!r})")

    hnsw = IndexDefinition(
        name="idx_embedding_hnsw",
        columns=["embedding"],
        using="hnsw",
        column_operator_classes={"embedding": "vector_cosine_ops"},
        index_with_options={"m": 16, "ef_construction": 64},
        where="(is_deleted IS NULL OR is_deleted = 0)",
    )
    spaced = IndexDefinition(name="idx_ab", columns=["ab"], expression_columns={"ab": "((lower(a) || ' '::text) || b)"})
    for suffix, name, index in (
        ("a4", "A4 an hnsw vector_cosine_ops index is adopted with no op", hnsw),
        ("a5", "A5 an expression whose text holds spaces is adopted with no op", spaced),
    ):
        namespace = f"{FIXTURE_NAMESPACE}_{suffix}"
        backend.create_live(namespace, _table(index))
        ops, message = backend.plan(namespace, _table(index))
        backend.check(ops == [], f"{name} ({ops!r} {message})")


def check_owned_second_apply(backend: Backend) -> None:
    """With an ownership row: base declaration, then the candidate creates the index once, then no-op."""
    namespace = f"{MEMORY_NAMESPACE}_owned"
    candidate = get_memory_schema()
    memory = candidate.tables["memory"]
    base_memory = replace(memory, indexes=[index for index in memory.indexes if index.name != "idx_memory_tags_jsonb"])
    base = SchemaDefinition(namespace=namespace, tables={"memory": base_memory})
    declared = SchemaDefinition(namespace=namespace, tables={"memory": memory})
    first = backend.lifecycle.install_plugin_schema(namespace, to_json(base))
    backend.check(first["status"] == "installed", f"base declaration installs ({first['status']})")
    second = backend.lifecycle.install_plugin_schema(namespace, to_json(declared))
    with backend.provider.get_connection() as conn:
        live = _live_index_names(conn, backend, namespace)
    backend.check(
        second["status"] != "no_op" and f"{namespace}__memory__idx_memory_tags_jsonb" in live,
        f"candidate over base creates idx_memory_tags_jsonb ({second['status']})",
    )
    third = backend.lifecycle.install_plugin_schema(namespace, to_json(declared))
    backend.check(third["status"] == "no_op", f"a second apply with an ownership row makes no change ({third['status']})")


def _live_index_names(conn: Any, backend: Backend, namespace: str) -> set[str]:
    introspect = sys.modules[type(backend.lifecycle).__module__].introspect_table_indexes
    return {row["name"] for row in introspect(conn, backend.schema_name, f"{namespace}__memory")}


def run_backend(label: str, lifecycle_class: Any, create_table_ops: Callable[..., list[Any]], adoption_error: type[Exception]) -> None:
    """Run every database step on one lifecycle copy over the private PostgreSQL."""
    if not os.environ.get(MANIFEST_ENV):
        print(f"UNMEASURED: {MANIFEST_ENV} absent; run quality_gates/provision_test_pg.py --exec")
        raise SystemExit(skip_fixture())
    with ledger_fixture("fast_return_census", schema="adoption_shape_" + uuid4().hex[:12]) as fixture:
        provider = cast(Any, fixture.plugin)._get_provider()  # pyright: ignore[reportPrivateUsage]
        backend = Backend(label, lifecycle_class(provider), provider, create_table_ops, adoption_error)
        check_adoption(backend)
        check_owned_second_apply(backend)


def report_failed() -> bool:
    """True when a step has already failed, so the database steps are not run."""
    return bool(_failed)


def report() -> int:
    print(f"\n{_passed} passed, {len(_failed)} failed")
    return 1 if _failed else 0


def main() -> int:
    from postgres_state_management_plugin.postgres_backend import schema_diff
    from postgres_state_management_plugin.postgres_backend.adoption import AdoptionDivergenceError
    from postgres_state_management_plugin.postgres_backend.ddl_renderer import emit_create_index_op, emit_create_table_ops
    from postgres_state_management_plugin.postgres_backend.lifecycle import PluginSchemaLifecycle

    check_fold(emit_create_index_op, schema_diff._indexes_equivalent, "local")  # pyright: ignore[reportPrivateUsage]
    check_serialization()
    if not _failed:
        run_backend("local", PluginSchemaLifecycle, emit_create_table_ops, AdoptionDivergenceError)
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
