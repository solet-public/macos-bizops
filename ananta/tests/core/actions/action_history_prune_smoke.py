#!/usr/bin/env python3
"""Exercise archive-gated pruning through the real selector and an atomic fake store."""

from __future__ import annotations

import importlib
import json
import tempfile
import unittest
from collections.abc import Callable, Generator
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

from action_history_archive_run_smoke import _ARCHIVE_ROOT, _matches, _operator, _service
from action_history_archive_run_smoke import _Store as _ArchiveStore
from action_history_archive_smoke import NOW, REPO_ROOT, _archive, _at, _run

_PAYLOAD = "verified result"
_VERB = "prune_archived_action_history"


def _prune() -> ModuleType:
    return importlib.import_module("ananta.core.actions.action_history_prune")


class _Store(_ArchiveStore):
    def __init__(self) -> None:
        super().__init__()
        self.deletes: list[str] = []
        self.batches: list[int] = []
        self.fail_on_batch: int | None = None
        self.receipts: dict[str, dict[str, object]] = {}
        self.before_receipt: Callable[[], None] | None = None
        self.joseki_flow_ids: list[str] = []

    def add(self, flow_id: str, *, archive_id: str = "2026-08") -> None:
        self.closed(flow_id, _at(2026, 8, 10))
        self.tables["action_results"][-1]["result_data"] = _PAYLOAD
        self.receipts[flow_id] = {
            "flow_id": flow_id,
            "archive_id": archive_id,
            "verified_readback_at": "2026-11-22T12:00:00Z",
            "event_rows": 1,
            "result_rows": 1,
            "token_rows": 1,
        }

    def seal_receipts(self) -> None:
        for flow_id, receipt in self.receipts.items():
            receipt["content_sha256"] = _archive().live_flow_digest(self, flow_id)[0]

    def receipt(self, flow_id: str) -> dict[str, object] | None:
        if self.before_receipt is not None:
            hook, self.before_receipt = self.before_receipt, None
            hook()
        return self.receipts.get(flow_id)

    def count(self, namespace: str, data: dict[str, Any]) -> Any:
        if data["table"] == "thinking_joseki_run":
            ids = data["filters"]["flow_id"]
            value = sum(flow_id in ids for flow_id in self.joseki_flow_ids)
            return {"action_status": "completed", "data": {"result": {"value": value}}}
        return super().count(namespace, data)

    @contextmanager
    def transactional(self) -> Generator[_Transaction]:
        before = deepcopy(self.tables)
        tx = _Transaction(self)
        try:
            yield tx
        except Exception:
            self.tables = before
            raise
        else:
            if tx.deleted_events:
                self.batches.append(tx.deleted_events)


class _Transaction:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.deleted_events = 0

    def query_state(self, namespace: str, query: dict[str, Any]) -> list[dict[str, Any]]:
        assert namespace == "core"
        return [row for row in self.store.tables[query["table"]] if _matches(row, query["filters"])]

    def count(self, namespace: str, query: dict[str, Any]) -> int:
        return len(self.query_state(namespace, query))

    def delete_records(self, namespace: str, query: dict[str, Any]) -> int:
        assert namespace == "core" and query["soft_delete"] is False
        table = query["table"]
        self.store.deletes.append(table)
        rows = self.query_state(namespace, query)
        self.store.tables[table] = [row for row in self.store.tables[table] if row not in rows]
        if table == "action_events":
            self.deleted_events += len(rows)
        if self.store.fail_on_batch == len(self.store.batches) + 1 and table == "flow_tokens":
            raise RuntimeError("second transaction failed")
        return len(rows)


def _call(store: _Store, **changes: Any) -> dict[str, Any]:
    from ananta.core.actions.action_history_retention import select_flows
    from ananta.services.flow_service.action_history_archive_run import _Datetimes

    module = _prune()
    select = partial(select_flows, _Datetimes(store), now=NOW, page_size=500)
    return module.run(store, store.receipt, partial(_archive().live_flow_digest, store), select, now=NOW, **changes)


def _store(count: int = 1) -> _Store:
    _prune()
    store = _Store()
    for index in range(count):
        store.add(f"flow-{index:04d}")
    store.seal_receipts()
    return store


class PruneSmoke(unittest.TestCase):
    def _refusal(self, store: _Store, reason: str, *, before: dict[str, Any] | None = None) -> None:
        expected = deepcopy(store.tables) if before is None else before
        result = _call(store, confirm=True)
        self.assertEqual(result["refused"], {"flow-0000": reason})
        self.assertEqual(result["pruned_flows"], 0)
        self.assertEqual(store.tables, expected)
        self.assertEqual(store.deletes, [])

    def test_p01_children_before_events_and_flow_row_kept(self) -> None:
        store = _store()
        flows = deepcopy(store.tables["flows"])
        result = _call(store, confirm=True)
        self.assertEqual([result[key] for key in ("pruned_flows", "event_rows", "result_rows", "token_rows")], [1] * 4)
        self.assertEqual(store.deletes, ["action_results", "flow_tokens", "action_events"])
        self.assertEqual(store.tables, {"flows": flows, "action_events": [], "action_results": [], "flow_tokens": []})

    def test_p02_missing_receipt(self) -> None:
        store = _store()
        store.receipts.clear()
        self._refusal(store, "no_receipt")

    def test_p03_unverified_receipt(self) -> None:
        store = _store()
        store.receipts["flow-0000"]["verified_readback_at"] = ""
        self._refusal(store, "receipt_unverified")

    def test_p04_count_mismatch(self) -> None:
        store = _store()
        store.receipts["flow-0000"]["result_rows"] = 2
        self._refusal(store, "count_mismatch")

    def test_p05_new_event_after_selection(self) -> None:
        store = _store()
        expected = deepcopy(store.tables)

        def insert_late_event() -> None:
            store.event("flow-0000", "late", 2, NOW)
            expected["action_events"].append(deepcopy(store.tables["action_events"][-1]))
            expected["action_results"].append(deepcopy(store.tables["action_results"][-1]))

        store.before_receipt = insert_late_event
        self._refusal(store, "active", before=expected)

    def test_p06_floor_appears_after_selection(self) -> None:
        store = _store()
        expected = deepcopy(store.tables)

        def move_to_floor() -> None:
            for tables in (store.tables, expected):
                tables["flows"][0]["created_at"] = _at(2026, 7, 1, 0)

        store.before_receipt = move_to_floor
        self._refusal(store, "floor", before=expected)

    def test_p07_default_preview_lists_receipt_and_counts(self) -> None:
        store = _store()
        store.joseki_flow_ids = ["flow-0000", "unrelated"]
        before = deepcopy(store.tables)
        result = _call(store)
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["pruned_flows"], 0)
        self.assertIn({"flow_id": "flow-0000", "archive_id": "2026-08", "event_rows": 1, "result_rows": 1, "token_rows": 1}, result["advisories"])
        self.assertIn({"running_joseki_runs": 1}, result["advisories"])
        self.assertEqual(store.tables, before)

    def test_p08_bounded_batches_and_failed_batch_rolls_back(self) -> None:
        success = _store(1200)
        self.assertEqual(_call(success, confirm=True)["pruned_flows"], 1200)
        self.assertEqual(success.batches, [500, 500, 200])
        failure = _store(1200)
        before = deepcopy(failure.tables)
        failure.fail_on_batch = 2
        with self.assertRaisesRegex(RuntimeError, "second transaction failed"):
            _call(failure, confirm=True)
        self.assertEqual(failure.batches, [500])
        for table, rows in failure.tables.items():
            self.assertEqual(rows, before[table] if table == "flows" else before[table][500:])

    def test_p09_repeated_passes_skip_pruned_flows(self) -> None:
        store = _store(3)
        self.assertEqual(_call(store, confirm=True)["pruned_flows"], 3)
        before = list(store.deletes)
        for confirm in (True, False):
            with self.subTest(confirm=confirm):
                repeated = _call(store, confirm=confirm)
                self.assertEqual(repeated["pruned_flows"], 0)
                self.assertEqual(repeated["candidate_flows"], 0)
                self.assertEqual(repeated["refused"], {})
                self.assertEqual(repeated["refused_count"], 0)
                self.assertEqual(store.deletes, before)

    def test_p10_service_dry_run_by_default(self) -> None:
        store = _store()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).joinpath(*_ARCHIVE_ROOT)
            _run(store, root, store.rows(["flow-0000"]))
            with mock.patch("ananta.services.flow_service.service.datetime") as dt:
                dt.now.return_value = NOW.replace(tzinfo=UTC)
                result = _service(store, Path(tmp)).prune_archived_action_history(call_context=_operator())
        self.assertEqual(result["candidate_flows"], 1)
        self.assertEqual(result["event_rows"], 1)
        self.assertFalse(result["confirmed"])
        self.assertEqual(store.deletes, [])

    def test_p11_budget_cursor_resumes_without_overlap(self) -> None:
        store = _store(501)
        first = _call(store, confirm=True, clock=lambda: 21.0 if store.batches else 0.0)
        self.assertEqual(first["pruned_flows"], 500)
        self.assertFalse(first["complete"])
        self.assertEqual(first["next_after"], [_at(2026, 8, 10, 8).isoformat(), "flow-0499"])
        second = _call(store, confirm=True, after=first["next_after"])
        self.assertTrue(second["complete"])
        self.assertEqual(second["pruned_flows"], 1)
        self.assertEqual(store.batches, [500, 1])

    def test_p12_month_validation_authority_and_registered_schema(self) -> None:
        store = _store(2)
        store.receipts["flow-0000"]["archive_id"] = "2026-08.part2"
        store.receipts["flow-0001"]["archive_id"] = "2026-09"
        scoped = _call(store, month="2026-08", confirm=True)
        self.assertEqual(scoped["pruned_flows"], 1)
        self.assertEqual(store.tables["action_events"][0]["core__flows_id"], "flow-0001")
        self._check_registration(scoped)

    def _check_registration(self, scoped: dict[str, Any]) -> None:
        from ananta.core.actions.registered_operations import REGISTERED_JOB_OPERATIONS
        from ananta.core.services.call_context import CallContext

        store = _Store()
        service = _service(store, Path("/unused"))
        with self.assertRaises(PermissionError):
            service.prune_archived_action_history(confirm=True, call_context=CallContext.for_external("example"))
        for budget in (0.5, 61):
            with self.assertRaises(ValueError):
                service.prune_archived_action_history(budget_seconds=budget, call_context=_operator())
        self.assertEqual(store.reads, 0)
        public = importlib.import_module("ananta.services.flow_service.interfaces.public")
        metadata = public.FlowServiceAPI.prune_archived_action_history._service_interface_metadata
        self.assertTrue(metadata.is_async and metadata.requires_call_context)
        self.assertIn(_VERB, REGISTERED_JOB_OPERATIONS["flow_service"])
        self.assertEqual(set(metadata.parameters), {"month", "confirm", "budget_seconds", "after"})
        self.assertEqual(set(public.PRUNE_RETURN_SCHEMA.properties), set(scoped))
        path = REPO_ROOT / f"ananta/knowledge_base/processes/flow_service/{_VERB}.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["process_key"], f"service_interface::flow_service::{_VERB}")

    def test_p13_result_payload_changed_with_same_count_and_status(self) -> None:
        store = _store()
        store.tables["action_results"][0]["result_data"] = "changed in place"
        self._refusal(store, "content_changed_since_archive")


if __name__ == "__main__":
    unittest.main(verbosity=2)
