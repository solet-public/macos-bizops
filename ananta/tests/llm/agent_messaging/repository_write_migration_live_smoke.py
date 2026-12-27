#!/usr/bin/env python3
"""Live-Postgres behavioral smoke for the agent_messaging W-write migration (W1, W4).

Pins the SQL-lockdown thread/message-write rework against a REAL
``PostgresProvider`` — writes migrated off raw ``transactional()`` SQL
onto the state-management primitives — driving them through the ACTUAL production
SQL-composition + serialization path (real JSONB columns, real ``created_at`` /
``updated_at`` DB defaults, the real BEFORE-UPDATE trigger, real ``TIMESTAMP``
naive-UTC F1 columns). A planted-rows fake models none of those — exactly the
write-migration real-schema mandate the ledger ingest smoke established.

The schema is built by the REAL standardizer (``create_tables_from_schema`` from
``get_agent_messaging_schema()``) in a THROWAWAY pg-schema and DROPped in a
``finally``. That is both isolated from live ``core`` data AND faithful where the
live DB would NOT be: ``append_message`` writes the first-class ``important``
column, which the live ``core__agent_message`` only gains at the next schema
reconciliation — so a live-table harness would hit ``UndefinedColumn`` on exactly
the column W4 exercises. The throwaway schema, minted from the declaration,
carries it.

Coverage:

* **W1 ``create_thread``** → ``write_state``: every business column round-trips;
  ``metadata`` (a Python dict) lands in the JSONB column with no caller cast and
  re-reads byte-faithfully (nested dict/list/bool/int); ``last_message_cursor``
  defaults to 0; ``created_at`` / ``updated_at`` come from the DB default
  (``NOW() AT TIME ZONE 'UTC'``, statement-stable → equal) since the migrated
  write OMITS them.
* **W4 ``append_message``** → typed-txn ``increment_and_return`` (cursor alloc,
  status gate FUSED into its ``= ANY`` WHERE) + ``write_state`` (message) +
  ``update_state`` (optional thread update): ungated append advances the cursor
  monotonically and round-trips the row; a gated append on an ALLOWED status
  applies + bundles the thread update (status → QUEUED); a gated append on a
  DISALLOWED status RAISES **and** inserts no message **and** leaves
  ``last_message_cursor`` unchanged (the no-cursor-burn proof that ``= ANY`` is in
  the increment's WHERE); a missing thread raises.

Private fixture: run under quality_gates/provision_test_pg.py using the
explicit the private manifest variable contract. Without it, exit 77; legacy enable flags
never select a live profile. See quality_gates/private_postgres.md.
"""

from __future__ import annotations

import os
import secrets
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, LiteralString, cast

_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_ROOT))
REPO_ROOT = _ROOT
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(
    0,
    str(REPO_ROOT / "plugins" / "postgres_state_management_plugin" / "src"),
)

from ananta.core.domain.types import ActionResult  # noqa: E402
from ananta.llm.agent_messaging.models import (  # noqa: E402
    MessageKind,
    MessageRole,
    OriginatorType,
    TextPart,
    ThreadStatus,
)
from ananta.llm.agent_messaging.repository import (  # noqa: E402
    AgentMessagingRepository,
    NewMessage,
    RepositoryError,
    ThreadStatusUpdate,
)
from ananta.llm.agent_messaging.schema import (  # noqa: E402
    NAMESPACE,
    get_agent_messaging_schema,
)
from ananta.services.state_service import StateService  # noqa: E402
from ananta.types.schema_standardizer import SchemaStandardizer  # noqa: E402
from postgres_state_management_plugin.plugin import (  # noqa: E402
    _PostgresStateTransaction,
)
from postgres_state_management_plugin.postgres_backend.config import (  # noqa: E402
    PostgresConfig,
)
from postgres_state_management_plugin.postgres_backend.ddl_renderer import (  # noqa: E402
    emit_create_table_ops,
)
from postgres_state_management_plugin.postgres_backend.provider import (  # noqa: E402
    PostgresProvider,
)

from quality_gates.private_test_pg import MANIFEST_ENV, load_fixture, skip_fixture  # noqa: E402

_passed = 0
_failed: list[str] = []

# Fixed clock so closed_at / message created_at are deterministic across the run.
_NOW = datetime(2026, 6, 21, 12, 0, 0, tzinfo=UTC)

_TITLE = "agm-write-migration-smoke"


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _load_pg_config(schema_name: str) -> PostgresConfig:
    return PostgresConfig(**load_fixture("messaging_write").connection_config(schema_name))  # pyright: ignore[reportCallIssue]


def _envelope(data: dict[str, object]) -> ActionResult:
    return {"action_status": "completed", "data": data, "actions": [], "error": None}


class _LiveStateAdapter(StateService):
    """Full StateManagementInterface stand-in over a real provider.

    Autocommit ``write_state`` / ``update_state`` / ``query_state`` /
    ``query_ordered`` delegate to ``provider.insert`` / ``update`` / ``select`` /
    ``select_ordered``; ``transactional()`` yields the PRODUCTION
    ``_PostgresStateTransaction`` over a real non-autocommit connection — so the
    migrated writes (incl. ``append_message``'s ``increment_and_return`` +
    ``write_state``) run the actual SQL-composition + serialization path
    end-to-end.
    """

    def __init__(self, provider: PostgresProvider) -> None:
        super().__init__()
        self._provider = provider

    def write_state(
        self,
        namespace: str,
        data: dict[str, object],
        calling_service: str | None = None,
        calling_namespace: str | None = None,
    ) -> ActionResult:
        row_id = self._provider.insert(
            namespace=namespace,
            table=str(data["table"]),
            data=cast("dict[str, Any]", data.get("record")),
        )
        return _envelope({"result": {"generated_id": row_id, "inserted": 1}})

    def update_state(self, namespace: str, query: dict[str, object], updates: dict[str, object]) -> ActionResult:
        filters = query.get("filters") or {}
        affected = self._provider.update(
            namespace=namespace,
            table=str(query["table"]),
            conditions=cast("dict[str, Any]", filters) if isinstance(filters, dict) else {},
            updates=updates,
        )
        return _envelope({"result": {"updated": affected}})

    def query_state(self, namespace: str, filters: dict[str, object]) -> ActionResult:
        query = filters
        where_filters = query.get("filters") or {}
        rows = self._provider.select(
            namespace=namespace,
            table=str(query["table"]),
            conditions=cast("dict[str, Any]", where_filters) if isinstance(where_filters, dict) else None,
        )
        return _envelope({"records": rows, "count": len(rows)})

    def query_ordered(self, namespace: str, data: dict[str, object]) -> ActionResult:
        filters = data.get("filters") or {}
        order_by = cast("list[list[str]]", data.get("order_by") or [])
        rows = self._provider.select_ordered(
            namespace=namespace,
            table=str(data["table"]),
            conditions=cast("dict[str, Any]", filters) if isinstance(filters, dict) else {},
            order_columns=tuple(str(pair[0]) for pair in order_by),
            direction=str(order_by[0][1]) if order_by else "asc",
            limit=int(cast("int", data["limit"])),
        )
        return _envelope({"records": rows, "count": len(rows)})

    @contextmanager
    def transactional(self) -> Any:
        with self._provider.get_transactional_connection() as conn:
            yield _PostgresStateTransaction(conn, self._provider)


def _make_repo(provider: PostgresProvider) -> AgentMessagingRepository:
    return AgentMessagingRepository(
        cast("Any", _LiveStateAdapter(provider)),
        clock=lambda: _NOW,
    )


def _create_schema_tables(provider: PostgresProvider) -> None:
    """Build the real agent_messaging tables in the throwaway pg-schema.

    Uses the PRODUCTION DDL renderer (``emit_create_table_ops`` — the same path
    the plugin-schema lifecycle drives) applied through the provider's
    ``apply_schema_change_ops`` chokepoint, so the throwaway schema carries the
    real column types, the real ``created_at`` / ``updated_at`` defaults +
    BEFORE-UPDATE trigger, AND the ``important`` column the live
    ``core__agent_message`` lacks until its next reconciliation. (The legacy
    ``create_table`` path mis-renders a non-audit ``DATETIME`` ColumnDefinition
    such as ``closed_at``; the lifecycle renderer does not.)
    """
    # Standardize first (adds id / namespace / created_at / updated_at /
    # is_deleted / … — the canonical columns the trigger + indexes reference),
    # exactly as the lifecycle does before rendering.
    schema = SchemaStandardizer().standardize_schema(get_agent_messaging_schema())
    schema_name = provider.config.schema_name
    ops = [op for table in schema.tables.values() for op in emit_create_table_ops(NAMESPACE, table, schema_name)]
    with provider.get_transactional_connection() as conn, conn.cursor() as cur:
        provider.tables.apply_schema_change_ops(cur, schema, ops)


def _drop_schema(provider: PostgresProvider, schema_name: str) -> None:
    with provider.get_transactional_connection() as conn, conn.cursor() as cur:
        cur.execute(cast(LiteralString, f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))


def _new_thread(repo: AgentMessagingRepository, *, status: ThreadStatus, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "originator_type": OriginatorType.MCP_BRIDGE,
        "target_backend": "peer:claude_code",
        "target_plugin_name": "agent_messaging_plugin",
        "status": status,
        "title": _TITLE,
    }
    kwargs.update(overrides)
    return repo.create_thread(**kwargs)


def test_w1_create_thread(repo: AgentMessagingRepository) -> str:
    metadata = {"flag": True, "count": 3, "nested": {"a": [1, 2]}, "label": "x"}
    thread = _new_thread(
        repo,
        status=ThreadStatus.OPEN,
        originator_id="orig-1",
        originator_session_id="sess-1",
        originator_bridge_id="bridge-1",
        working_directory="/tmp/wd",
        metadata=metadata,
        recipient_agent_instance_id="agi-recip-1",
        originator_session_label="Coordinator",
        originator_agent_instance_id="agi-orig-1",
        recipient_session_label="Architect",
    )
    _check(thread.id.startswith("agt-_"), f"W1: minted thread id (got {thread.id!r})")

    fetched = repo.get_thread(thread.id)
    assert fetched is not None, "W1: thread must be visible after insert"
    _check(fetched.originator_type == OriginatorType.MCP_BRIDGE, "W1: originator_type round-trips")
    _check(fetched.target_backend == "peer:claude_code", "W1: target_backend round-trips")
    _check(fetched.target_plugin_name == "agent_messaging_plugin", "W1: target_plugin_name round-trips")
    _check(fetched.status == ThreadStatus.OPEN, "W1: status round-trips")
    _check(fetched.originator_id == "orig-1", "W1: originator_id round-trips")
    _check(fetched.originator_session_id == "sess-1", "W1: originator_session_id round-trips")
    _check(fetched.originator_bridge_id == "bridge-1", "W1: originator_bridge_id round-trips")
    _check(fetched.working_directory == "/tmp/wd", "W1: working_directory round-trips")
    _check(fetched.recipient_agent_instance_id == "agi-recip-1", "W1: recipient_agent_instance_id round-trips")
    _check(fetched.originator_session_label == "Coordinator", "W1: originator_session_label round-trips")
    _check(fetched.originator_agent_instance_id == "agi-orig-1", "W1: originator_agent_instance_id round-trips")
    _check(fetched.recipient_session_label == "Architect", "W1: recipient_session_label round-trips")
    _check(
        fetched.metadata == metadata,
        f"W1: metadata dict round-trips through JSONB (no caller cast); got {fetched.metadata!r}",
    )
    _check(fetched.last_message_cursor == 0, "W1: last_message_cursor defaults to 0")
    _check(
        fetched.created_at == fetched.updated_at,
        f"W1: created_at == updated_at from the DB default (statement-stable NOW(), omitted by the migration); got {fetched.created_at} vs {fetched.updated_at}",
    )
    _check(fetched.closed_at is None, "W1: closed_at is NULL on a fresh thread")
    return thread.id


def _text_message(text: str, **kw: Any) -> NewMessage:
    return NewMessage(
        role=kw.pop("role", MessageRole.AGENT),
        kind=MessageKind.MESSAGE,
        content=[TextPart(type="text", text=text)],
        **kw,
    )


def test_w4_append_message(repo: AgentMessagingRepository) -> None:
    # Ungated append: cursor advances monotonically; the row round-trips.
    t = _new_thread(repo, status=ThreadStatus.OPEN).id
    m1 = repo.append_message(thread_id=t, message=_text_message("one"))
    m2 = repo.append_message(thread_id=t, message=_text_message("two"))
    _check(m1.id.startswith("agm-_"), "W4 ungated: minted message id")
    _check(
        m1.cursor == 1 and m2.cursor == 2,
        f"W4 ungated: cursor advances monotonically (got {m1.cursor}, {m2.cursor})",
    )
    back = _find_message(repo, t, m2.id)
    _check(
        bool(back.content) and back.content[0].text == "two",
        "W4 ungated: content round-trips through JSONB",
    )
    t_after = repo.get_thread(t)
    assert t_after is not None
    _check(t_after.last_message_cursor == 2, "W4 ungated: thread last_message_cursor advanced to 2")

    # Gated-allowed: OPEN is in the allowed set -> applies + bundles the thread
    # update (status -> QUEUED) atomically with the append.
    g = _new_thread(repo, status=ThreadStatus.OPEN).id
    gm = repo.append_message(
        thread_id=g,
        message=_text_message("go", role=MessageRole.ORIGINATOR, metadata={"important": True}),
        require_status_in=(ThreadStatus.OPEN, ThreadStatus.IDLE),
        update=ThreadStatusUpdate(status=ThreadStatus.QUEUED),
    )
    _check(gm.cursor == 1, "W4 gated-allowed: cursor allocated under the fused status gate")
    g_after = repo.get_thread(g)
    assert g_after is not None
    _check(g_after.status == ThreadStatus.QUEUED, "W4 gated-allowed: bundled thread update applied (->QUEUED)")
    _check(g_after.last_message_cursor == 1, "W4 gated-allowed: cursor persisted")

    # Gated-miss: g is now QUEUED, NOT in {OPEN, IDLE} -> raise AND no message
    # inserted AND last_message_cursor unchanged. The no-cursor-burn + no-row
    # proof is what shows status=ANY is actually in the increment's WHERE.
    before_cursor = g_after.last_message_cursor
    before_count = len(repo.list_messages(g, 0, 50))
    raised = False
    try:
        repo.append_message(
            thread_id=g,
            message=_text_message("nope", role=MessageRole.ORIGINATOR),
            require_status_in=(ThreadStatus.OPEN, ThreadStatus.IDLE),
        )
    except RepositoryError:
        raised = True
    _check(raised, "W4 gated-miss: disallowed status raises RepositoryError")
    g_miss = repo.get_thread(g)
    assert g_miss is not None
    after_count = len(repo.list_messages(g, 0, 50))
    _check(
        g_miss.last_message_cursor == before_cursor and after_count == before_count,
        f"W4 gated-miss: NO cursor burn + NO message inserted (=ANY held); cursor {before_cursor}->{g_miss.last_message_cursor}, msgs {before_count}->{after_count}",
    )

    # Not-found: missing thread -> raise (0-row increment).
    raised = False
    try:
        repo.append_message(thread_id="agt-_does_not_exist", message=_text_message("x"))
    except RepositoryError:
        raised = True
    _check(raised, "W4 not-found: missing thread raises RepositoryError")


def _find_message(repo: AgentMessagingRepository, thread_id: str, message_id: str) -> Any:
    for row in repo.list_messages(thread_id, 0, 50):
        if row.id == message_id:
            return row
    raise AssertionError(f"message {message_id} not found in list_messages({thread_id})")


def main() -> int:
    if not os.environ.get(MANIFEST_ENV):
        return skip_fixture()
    print("=== repository_write_migration_live_smoke ===")
    schema_name = f"example_test_agm_write_{secrets.token_hex(3)}"
    provider = PostgresProvider(_load_pg_config(schema_name))
    provider.initialize()
    try:
        _create_schema_tables(provider)
        repo = _make_repo(provider)

        test_w1_create_thread(repo)

        test_w4_append_message(repo)
    finally:
        _drop_schema(provider, schema_name)

    print(f"\n{_passed} passed, {len(_failed)} failed")
    if _failed:
        for label in _failed:
            print(f"  FAILED: {label}")
        return 1
    print("PRIVATE_PG_BODY messaging_write")
    return 0


if __name__ == "__main__":
    sys.exit(main())
