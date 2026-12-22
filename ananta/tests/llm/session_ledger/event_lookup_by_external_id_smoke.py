#!/usr/bin/env python3
"""The importer's duplicate lookups ask the unique external-id index (no pytest, offline).

For an event that carries a vendor id the importer stores that id as the row's
``external_id``. ``idx_event_session_external_unique`` on ``(session_id,
external_id)`` therefore answers "do we already hold this vendor event?", where
a filter on ``vendor_event_id`` has no index and walks the whole session. Both
``find_event_id_by_vendor_id`` and ``find_call_event_id_for_resolution`` filter
on ``external_id``.

The state service here is a small fake that APPLIES every equality filter, the
default ``is_deleted = 0`` read, the order and the limit it receives to a list
of event rows. The shared stub only records filters and returns planted rows, so
it cannot tell a lookup that selects the right row from one that does not.

T1  find_event_id_by_vendor_id filters on exactly session_id + external_id and
    returns the matching row's id, or None.
T2  find_call_event_id_for_resolution filters on session_id + external_id +
    event_type TOOL_CALL; a TOOL_RESULT with the same external id is not returned.
T3  equivalence: on a fixture where external_id equals vendor_event_id for every
    row that has a vendor id, the new lookup returns what the old rule (match on
    vendor_event_id) returns, for every vendor id in the fixture.
T4  persist_normalized_for_session over a real repository: a vendor id already
    stored is skipped (returns 0, no event write); a new one is written once and
    is skipped on the next pass.

T3 and T4 pin behavior that must not change; T1 and T2 pin the filter key.

Run:
    .venv/bin/python3 ananta/tests/llm/session_ledger/event_lookup_by_external_id_smoke.py
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "tests" / "llm" / "session_ledger"))

from _stub_state_service import StubBlobStorageService, StubStateService  # noqa: E402
from ananta.llm.session_ledger.blob_adapter import SessionLedgerBlobAdapter  # noqa: E402
from ananta.llm.session_ledger.importer_persistence import persist_normalized_for_session  # noqa: E402
from ananta.llm.session_ledger.repository import SessionLedgerRepository  # noqa: E402
from ananta.llm.session_ledger.schema import TABLE_EVENT  # noqa: E402
from ananta.llm.session_ledger.types import (  # noqa: E402
    EventType,
    IngestSourceKind,
    MessageRole,
    NormalizedSessionEvent,
    SourceVendor,
)

_passed = 0
_failed: list[str] = []

SESSION = "ses_a"
OTHER_SESSION = "ses_b"
EVENT_AT = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _row(
    row_id: str,
    session_id: str,
    sequence: int,
    event_type: EventType,
    *,
    vendor_event_id: str | None,
    external_id: str | None,
    is_deleted: int = 0,
) -> dict[str, object]:
    return {
        "id": row_id,
        "session_id": session_id,
        "sequence": sequence,
        "event_type": event_type.value,
        "vendor_event_id": vendor_event_id,
        "external_id": external_id,
        "is_deleted": is_deleted,
    }


class ApplyingStateService(StubStateService):
    """Stub state service whose ordered read applies the filters it is given."""

    def __init__(self, event_rows: list[dict[str, object]]) -> None:
        super().__init__()
        self.event_rows = event_rows

    def query_ordered(self, namespace: str, data: dict[str, Any]) -> dict[str, Any]:
        super().query_ordered(namespace, data)  # records the call shape
        if data.get("table") != TABLE_EVENT:
            return {"action_status": "completed", "data": {"records": []}, "actions": [], "error": None, "timestamp": ""}
        filters = dict(data.get("filters") or {})
        for key, value in filters.items():
            if isinstance(value, (dict, list)):
                raise AssertionError(f"fake supports equality filters only; got {key}={value!r}")
        rows = [r for r in self.event_rows if all(r.get(k) == v for k, v in filters.items()) and not r.get("is_deleted")]
        for column, direction in reversed(data["order_by"]):
            rows.sort(key=lambda r, c=column: r[c], reverse=direction == "desc")  # type: ignore[arg-type, return-value]
        return {
            "action_status": "completed",
            "data": {"records": rows[: int(data["limit"])]},
            "actions": [],
            "error": None,
            "timestamp": "",
        }

    def upsert_state(self, namespace: str, data: dict[str, Any]) -> dict[str, Any]:
        if data.get("table") == TABLE_EVENT:
            self.event_rows.append(dict(data["record"]))
        return super().upsert_state(namespace, data)


def _fixture() -> list[dict[str, object]]:
    return [
        _row("evt_msg", SESSION, 1, EventType.MESSAGE, vendor_event_id="uuid-1", external_id="uuid-1"),
        _row("evt_call", SESSION, 2, EventType.TOOL_CALL, vendor_event_id="toolu_1", external_id="toolu_1"),
        _row("evt_result", SESSION, 3, EventType.TOOL_RESULT, vendor_event_id="toolu_1:result", external_id="toolu_1:result"),
        _row("evt_nullvendor", SESSION, 4, EventType.MESSAGE, vendor_event_id=None, external_id="derived-abc"),
        _row("evt_orphan_result", SESSION, 5, EventType.TOOL_RESULT, vendor_event_id="toolu_2", external_id="toolu_2"),
        _row("evt_gone", SESSION, 6, EventType.MESSAGE, vendor_event_id="uuid-gone", external_id="uuid-gone", is_deleted=1),
        _row("evt_other_session", OTHER_SESSION, 1, EventType.MESSAGE, vendor_event_id="uuid-1", external_id="uuid-1"),
    ]


def _old_rule_lookup(rows: list[dict[str, object]], session_id: str, vendor_id: str) -> str | None:
    """The lookup as it was: match on vendor_event_id, highest sequence first."""
    hits = [r for r in rows if r["session_id"] == session_id and r["vendor_event_id"] == vendor_id and not r["is_deleted"]]
    hits.sort(key=lambda r: (r["sequence"], r["id"]), reverse=True)  # type: ignore[arg-type, return-value]
    return str(hits[0]["id"]) if hits else None


def _repository(state: ApplyingStateService) -> SessionLedgerRepository:
    return SessionLedgerRepository(state_service=state)  # type: ignore[arg-type]


def test_t1_vendor_lookup_filters_on_external_id() -> None:
    print("T1 find_event_id_by_vendor_id")
    state = ApplyingStateService(_fixture())
    repo = _repository(state)
    found = repo.find_event_id_by_vendor_id(session_id=SESSION, vendor_event_id="uuid-1")
    missing = repo.find_event_id_by_vendor_id(session_id=SESSION, vendor_event_id="uuid-unknown")
    filters = state.query_ordered_calls[0].filters
    _check(set(filters) == {"session_id", "external_id"}, f"filter keys are exactly session_id and external_id (got {sorted(filters)})")
    _check("vendor_event_id" not in filters, "no vendor_event_id key in the filter")
    _check(filters.get("external_id") == "uuid-1", f"the vendor id is passed as the external id (got {filters.get('external_id')!r})")
    _check(found == "evt_msg", f"returns the id of the row in this session whose external id matches (got {found!r})")
    _check(missing is None, f"returns None when no external id matches (got {missing!r})")
    deleted = repo.find_event_id_by_vendor_id(session_id=SESSION, vendor_event_id="uuid-gone")
    _check(deleted is None, f"a soft-deleted row is not returned (got {deleted!r})")


def test_t2_call_resolution_filters_on_external_id_and_type() -> None:
    print("T2 find_call_event_id_for_resolution")
    state = ApplyingStateService(_fixture())
    repo = _repository(state)
    found = repo.find_call_event_id_for_resolution(session_id=SESSION, tool_use_vendor_id="toolu_1")
    filters = state.query_ordered_calls[0].filters
    _check(
        set(filters) == {"session_id", "external_id", "event_type"},
        f"filter keys are exactly session_id, external_id and event_type (got {sorted(filters)})",
    )
    _check("vendor_event_id" not in filters, "no vendor_event_id key in the filter")
    _check(filters.get("event_type") == EventType.TOOL_CALL.value, f"event_type filter is TOOL_CALL (got {filters.get('event_type')!r})")
    _check(found == "evt_call", f"returns the TOOL_CALL row whose external id matches (got {found!r})")
    result_only = repo.find_call_event_id_for_resolution(session_id=SESSION, tool_use_vendor_id="toolu_2")
    _check(result_only is None, f"a TOOL_RESULT with the same external id is not returned (got {result_only!r})")
    unknown = repo.find_call_event_id_for_resolution(session_id=SESSION, tool_use_vendor_id="toolu_unknown")
    _check(unknown is None, f"returns None when no call matches (got {unknown!r})")


def test_t3_new_lookup_agrees_with_the_old_rule() -> None:
    print("T3 equivalence with the vendor_event_id rule")
    rows = _fixture()
    repo = _repository(ApplyingStateService(rows))
    vendor_ids = sorted({str(r["vendor_event_id"]) for r in rows if r["vendor_event_id"] is not None} | {"uuid-unknown"})
    for session_id in (SESSION, OTHER_SESSION):
        for vendor_id in vendor_ids:
            old = _old_rule_lookup(rows, session_id, vendor_id)
            new = repo.find_event_id_by_vendor_id(session_id=session_id, vendor_event_id=vendor_id)
            _check(new == old, f"{session_id} / {vendor_id}: new {new!r} == old {old!r}")
    _check(
        all(r["external_id"] == r["vendor_event_id"] for r in rows if r["vendor_event_id"] is not None),
        "fixture premise: external_id equals vendor_event_id for every row that has a vendor id",
    )


def _message(vendor_event_id: str | None, text: str) -> NormalizedSessionEvent:
    return NormalizedSessionEvent(
        external_session_id="ext-ses-a",
        event_type=EventType.MESSAGE,
        role=MessageRole.USER,
        content_text=text,
        content_json=None,
        event_at=EVENT_AT,
        vendor_event_id=vendor_event_id,
        vendor_parent_event_id=None,
        attachment_blob_upload=None,
        attachment_mime_type=None,
        attachment_filename=None,
    )


def _persist(repo: SessionLedgerRepository, adapter: SessionLedgerBlobAdapter, event: NormalizedSessionEvent) -> int:
    return persist_normalized_for_session(
        repo,
        adapter,
        session_id=SESSION,
        normalized=event,
        batch_id="batch_1",
        session_vendor=SourceVendor.CLAUDE_CODE,
        source_kind=IngestSourceKind.CLAUDE_CODE_LOCAL,
        ordinals={},
    )


def test_t4_importer_skips_stored_vendor_ids() -> None:
    print("T4 persist_normalized_for_session")
    state = ApplyingStateService(_fixture())
    repo = _repository(state)
    adapter = SessionLedgerBlobAdapter(StubBlobStorageService())  # type: ignore[arg-type]
    event_upserts = lambda: [u for u in state.upserts if u.table == TABLE_EVENT]  # noqa: E731

    stored = _persist(repo, adapter, _message("uuid-1", "already stored"))
    _check(stored == 0, f"a vendor id already stored returns 0 (got {stored})")
    _check(len(event_upserts()) == 0, f"no event is written for it (got {len(event_upserts())} writes)")

    first = _persist(repo, adapter, _message("uuid-new", "fresh"))
    _check(first == 1, f"a new vendor id returns 1 (got {first})")
    written = event_upserts()
    _check(len(written) == 1, f"exactly one event is written for it (got {len(written)})")
    _check(
        bool(written) and written[0].record.get("external_id") == "uuid-new" == written[0].record.get("vendor_event_id"),
        "the stored external id is the vendor id",
    )

    again = _persist(repo, adapter, _message("uuid-new", "fresh"))
    _check(again == 0, f"the same vendor id on the next pass returns 0 (got {again})")
    _check(len(event_upserts()) == 1, f"and writes nothing more (got {len(event_upserts())} writes)")


def main() -> int:
    print("=== event_lookup_by_external_id_smoke ===")
    test_t1_vendor_lookup_filters_on_external_id()
    test_t2_call_resolution_filters_on_external_id_and_type()
    test_t3_new_lookup_agrees_with_the_old_rule()
    test_t4_importer_skips_stored_vendor_ids()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    if _failed:
        for label in _failed:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
