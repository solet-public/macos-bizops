#!/usr/bin/env python3
"""Smoke for the action-history archive writer (History Project H4a).

The writer takes the closed flows the selector (A1) names, writes each flow's
action_events, action_results and flow_tokens rows into one gzip JSON-lines file
per table per calendar month of the flow's close time, reads the files back from
disk, compares counts and a content hash, and only then writes the month's
manifest and one receipt per flow. A flow that fails any comparison gets no
receipt and a named reason. The writer never writes a database row.

The store below serves its rows through the postgres provider's serialization (every
datetime, ``completed_at`` included, as ISO-8601 text: the live shape), honours the
filters, ordering, cursor and ``include_deleted`` the module actually sends, caps
every page at 100 rows and every id list at 100, and raises on any mutating call.

  W1  buckets and files: one set per close month, three files and a manifest
  W2  readable by standard means; manifest contents; gzip level 6
  W3  a count the selector got wrong or an unserializable row: no receipt, no lines
  W4  a damaged file is caught by the read-back: no manifest, no receipt, no .tmp
  W5  live rows that change during the run: no receipt
  W6  open flow, open month, no close time, unknown flow, read failure; floor-dated flows archived
  W7  no database write, and a second run changes no file of the first
  W8  a written month is immutable and a repeated page is already_archived
  W9  a late flow goes to .part2, .part3, ... and the first set stays byte-identical
  W10 receipt_for: unknown, incomplete, torn and repeated lines; modes 0600/0700
  W11 paging: 250 events by (sequence, id), 130 results on one event, id chunks of 100
  W12 completed_at as the live interface returns it (ISO-8601 text) is archived; any other type is read_failed

Project policy: no pytest. Prints `Ran N tests: OK` and exits 0, else exits 1.

Run:
    env -u SOLET_NAME -u AGENT_SESSION_ID -u AGENT_IDENTITY -u AGENT_WAKE_CLI \
        -u AGENT_CONTEXT_GAUGE_REPORTER_PATH -u AGENT_SESSION_LABEL \
        -u AGENT_COORDINATION_RECEIPT_PATH -u AGENT_INSTANCE_ID \
        .venv/bin/python3 ananta/tests/core/actions/action_history_archive_smoke.py
"""

from __future__ import annotations

import gzip
import hashlib
import importlib
import importlib.util
import json
import os
import stat
import sys
import tempfile
import traceback
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[4]
_SRC = str(REPO_ROOT / "ananta" / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

_MODULE = "ananta.core.actions.action_history_archive"
NOW = datetime(2026, 11, 22, 12, 0, 0)  # noqa: DTZ001 -- naive UTC, as the live tables store it
_TABLES = ("action_events", "action_results", "flow_tokens")
_ROW_KEYS = ("event_rows", "result_rows", "token_rows")
_FILE_NAMES = ("action_events.jsonl.gz", "action_results.jsonl.gz", "flow_tokens.jsonl.gz", "manifest.json")
_RECEIPT_KEYS = {"flow_id", "archive_id", *_ROW_KEYS, "content_sha256", "verified_readback_at"}
_WRITERS = frozenset({"update_state", "delete_records", "write_state", "upsert_state", "execute_sql"})
_LINE_SHAPE = {"flow_id": "the flow the row belongs to", "row": "the table row as stored, timestamps as ISO-8601 text"}


def _archive() -> ModuleType:
    """The module under test, imported per test so a missing module fails each one."""
    return importlib.import_module(_MODULE)


def _load_real_result_helpers() -> Any:
    """The postgres state plugin's own result constructors, so no fake envelope is looser than the live one."""
    path = REPO_ROOT / "plugins/postgres_state_management_plugin/src/postgres_state_management_plugin" / "result_helpers.py"
    spec = importlib.util.spec_from_file_location("_pg_result_helpers", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_RESULTS = _load_real_result_helpers()


def _at(year: int, month: int, day: int, hour: int = 10) -> datetime:
    return datetime(year, month, day, hour, 0, 0)  # noqa: DTZ001 -- naive UTC


def _serialize_for_json(value: Any) -> Any:
    """The postgres provider's own row serialization (postgres_backend/statement_values.py ``serialize_for_json``), copied.

    ``select_ordered`` returns ``[serialize_for_json(row) for row in results]``, so on the live path
    every datetime column, ``flows.completed_at`` included, reaches the writer as ISO-8601 text.
    """
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _serialize_for_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_serialize_for_json(item) for item in value]
    return value


def _matches(row: dict[str, Any], filters: dict[str, Any]) -> bool:
    for key, want in filters.items():
        if isinstance(want, list):
            assert len(want) <= 100, f"an id list of {len(want)} breaks the 100-id chunk"
            if row.get(key) not in want:
                return False
        elif row.get(key) != want:
            return False
    return True


def _page(rows: list[dict[str, Any]], data: dict[str, Any]) -> list[dict[str, Any]]:
    """The ordered, cursor-resumed, limited page that ``query_ordered`` returns, on the rows as the provider serializes them."""
    columns = [column for column, _ in data["order_by"]]

    def key(row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row[column] for column in columns)

    ordered = sorted((_serialize_for_json(row) for row in rows), key=key)
    if data.get("after") is not None:
        ordered = [row for row in ordered if key(row) > tuple(data["after"])]
    return ordered[: data["limit"]]


class _Store:
    """In-memory flows/action_events/action_results/flow_tokens; reads only.

    ``before_count`` is a one-shot hook run just before the first ``count`` call, so a
    test can change the live rows after the writer read them.
    """

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {name: [] for name in ("flows", *_TABLES)}
        self.before_count: Callable[[], None] | None = None
        self.failing_flows: set[str] = set()

    def __getattr__(self, name: str) -> Any:
        if name in _WRITERS:
            raise AssertionError(f"the archive writer never writes the database; it used {name}")
        raise AttributeError(name)

    def event(self, flow_id: str, event_id: str, sequence: int, at: datetime, results: int = 1, *, deleted: int = 0) -> None:
        self.tables["action_events"].append(
            {
                "id": event_id,
                "core__flows_id": flow_id,
                "sequence": sequence,
                "created_at": at,
                "updated_at": at,
                "status": "completed",
                "is_deleted": deleted,
                "name": f"{event_id}: café ☃",
            },
        )
        self.tables["action_results"].extend({"id": f"{event_id}-r{i:03d}", "core__action_events_id": event_id, "created_at": at, "result_data": f"result {i}", "is_deleted": 0} for i in range(results))

    def token(self, flow_id: str, token_id: str, at: datetime) -> None:
        self.tables["flow_tokens"].append({"id": token_id, "core__flows_id": flow_id, "created_at": at, "state": "completed", "is_deleted": 0})

    def closed(
        self,
        flow_id: str,
        completed: datetime | None,
        *,
        results: tuple[int, ...] = (1,),
        tokens: int = 1,
        created: datetime | None = None,
        status: str = "completed",
    ) -> None:
        """A flow with one event per entry of ``results`` (that many results each) and ``tokens`` tokens."""
        when = completed or _at(2026, 6, 1)
        self.tables["flows"].append({"id": flow_id, "created_at": created or when - timedelta(hours=2), "status": status, "completed_at": completed})
        for index, count in enumerate(results):
            self.event(flow_id, f"{flow_id}-e{index:03d}", index + 1, when - timedelta(hours=1), count)
        for index in range(tokens):
            self.token(flow_id, f"{flow_id}-t{index:03d}", when - timedelta(hours=1))

    def counts(self, flow_id: str) -> tuple[int, int, int]:
        """Events, results and tokens of a flow, every row (soft-deleted ones too)."""
        events = {row["id"] for row in self.tables["action_events"] if row["core__flows_id"] == flow_id}
        results = sum(row["core__action_events_id"] in events for row in self.tables["action_results"])
        return len(events), results, sum(row["core__flows_id"] == flow_id for row in self.tables["flow_tokens"])

    def rows(self, flow_ids: Iterable[str]) -> list[tuple[str, int, int, int]]:
        """The selector's page as the writer takes it: (flow_id, event_rows, result_rows, token_rows)."""
        return [(flow_id, *self.counts(flow_id)) for flow_id in flow_ids]

    def query_ordered(self, namespace: str, data: dict[str, Any]) -> Any:
        assert namespace == "core" and data.get("include_deleted") is True, "every row is archived, soft-deleted ones included"
        assert 1 <= data["limit"] <= 100 and len(data["order_by"]) >= 2, data
        if data["filters"].get("core__flows_id") in self.failing_flows:
            return {"action_status": "failed", "data": None, "error": "store is down"}
        rows = [row for row in self.tables[data["table"]] if _matches(row, data["filters"])]
        return _RESULTS.create_success_result({"records": _page(rows, data)})

    def count(self, namespace: str, data: dict[str, Any]) -> Any:
        assert "is_deleted" not in data["filters"], "a count with an is_deleted filter would not equal the rows archived"
        if self.before_count is not None:
            hook, self.before_count = self.before_count, None
            hook()
        value = sum(_matches(row, data["filters"]) for row in self.tables[data["table"]])
        return _RESULTS.create_success_result({"namespace": namespace, "result": {"value": value}})


# ---------------------------------------------------------------- helpers
@contextmanager
def _root() -> Generator[Path]:
    """A root that does not exist yet: the writer creates it."""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp) / "action-history"


def _run(store: _Store, root: Path, rows: Iterable[tuple[str, int, int, int]]) -> Any:
    return _archive().archive_flows(store, root, iter(rows), now=NOW)


def _sets(root: Path) -> list[str]:
    return sorted(path.name for path in root.iterdir() if path.name != "receipts")


def _lines(path: Path) -> list[bytes]:
    with gzip.open(path, "rb") as handle:
        return handle.read().splitlines(keepends=True)


def _flow_lines(path: Path, flow_id: str) -> list[bytes]:
    return [line for line in _lines(path) if json.loads(line)["flow_id"] == flow_id]


def _counts_in(set_dir: Path, flow_id: str) -> tuple[int, ...]:
    return tuple(len(_flow_lines(set_dir / f"{table}.jsonl.gz", flow_id)) for table in _TABLES)


def _content_sha(set_dir: Path, flow_id: str) -> str:
    digest = hashlib.sha256()
    for table in _TABLES:
        for line in _flow_lines(set_dir / f"{table}.jsonl.gz", flow_id):
            digest.update(line)
    return digest.hexdigest()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _hashes(root: Path) -> dict[str, str]:
    """Every file under root (receipts excluded) with its sha256."""
    return {str(path.relative_to(root)): _sha(path) for path in sorted(root.rglob("*")) if path.is_file() and path.parent.name != "receipts"}


def _receipts(root: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in (root / "receipts").glob("*.jsonl")}


def _receipt(root: Path, flow_id: str) -> Any:
    return _archive().receipt_for(root, flow_id)


def _manifest(set_dir: Path) -> Any:
    return json.loads((set_dir / "manifest.json").read_text(encoding="utf-8"))


def _two_flow_month(store: _Store) -> None:
    """A (3 events, 2 results, 1 token) and B (1, 1, 0) both closed in 2026-08."""
    store.closed("A", _at(2026, 8, 10), results=(1, 1, 0), tokens=1)
    store.closed("B", _at(2026, 8, 31, 23), results=(1,), tokens=0)


def _check_receipt(store: _Store, root: Path, flow_id: str, home: str) -> None:
    receipt = _receipt(root, flow_id)
    assert receipt is not None and set(receipt) == _RECEIPT_KEYS, receipt
    assert receipt["archive_id"] == home and receipt["flow_id"] == flow_id and receipt["verified_readback_at"], receipt
    counts = tuple(receipt[key] for key in _ROW_KEYS)
    assert counts == store.counts(flow_id) == _counts_in(root / home, flow_id), receipt
    assert receipt["content_sha256"] == _content_sha(root / home, flow_id), receipt


def _assert_readable(store: _Store, set_dir: Path) -> None:
    for table in _TABLES:
        path = set_dir / f"{table}.jsonl.gz"
        head = path.read_bytes()[:10]
        assert head[:2] == b"\x1f\x8b" and head[8] == 0, f"{table}: XFL byte {head[8]!r} is not the level-6 value 0"
        originals = {row["id"]: row for row in store.tables[table]}
        for line in _lines(path):
            record = json.loads(line)
            assert line.endswith(b"\n") and set(record) == {"flow_id", "row"}, record
            want = {key: (value.isoformat() if isinstance(value, datetime) else value) for key, value in originals[record["row"]["id"]].items()}
            assert record["row"] == want, (record["row"], want)


def _assert_manifest(store: _Store, root: Path, set_dir: Path) -> None:
    manifest = _manifest(set_dir)
    assert (manifest["format"], manifest["version"], manifest["gzip_level"]) == ("ananta-action-history-archive", 2, 6), manifest
    assert manifest["written_at"] and manifest["line_shape"] == _LINE_SHAPE, manifest
    assert [entry["flow_id"] for entry in manifest["flows"]] == ["A", "B"]
    for entry in manifest["flows"]:
        flow_id = entry["flow_id"]
        assert tuple(entry[key] for key in _ROW_KEYS) == store.counts(flow_id), entry
        assert entry["content_sha256"] == _receipt(root, flow_id)["content_sha256"] == _content_sha(set_dir, flow_id), entry
    for table, key in zip(_TABLES, _ROW_KEYS, strict=True):
        _assert_file_info(store, set_dir, manifest, table, key)


def _assert_file_info(store: _Store, set_dir: Path, manifest: Any, table: str, key: str) -> None:
    path, info = set_dir / f"{table}.jsonl.gz", manifest["files"][table]
    assert info["file"] == path.name and info["rows"] == sum(entry[key] for entry in manifest["flows"]) == len(_lines(path)), info
    assert info["sha256"] == _sha(path) and info["bytes"] == path.stat().st_size, info
    assert info["columns"] == sorted({column for row in store.tables[table] for column in row}), info


def _assert_part(root: Path, part: str, flow_id: str) -> None:
    """A late flow's own set: three files and a manifest holding only that flow, named by its receipt."""
    assert sorted(path.name for path in (root / part).iterdir()) == sorted(_FILE_NAMES), part
    assert [entry["flow_id"] for entry in _manifest(root / part)["flows"]] == [flow_id]
    assert _receipt(root, flow_id)["archive_id"] == part


def _assert_paged(found: dict[str, list[dict[str, Any]]], results: list[int]) -> None:
    keys = [(row["sequence"], row["id"]) for row in found["action_events"]]
    assert keys == sorted(keys), "events are written in (sequence, id) order"
    assert [len(found[table]) for table in _TABLES] == [250, sum(results), 130]
    assert all(len({row["id"] for row in rows}) == len(rows) for rows in found.values()), "a row was written twice"


def _hand_receipt(archive_id: str, *, stamped: bool = True) -> str:
    record = {"flow_id": "hand", "archive_id": archive_id, "event_rows": 1, "result_rows": 1, "token_rows": 1, "content_sha256": "0" * 64}
    if stamped:
        record["verified_readback_at"] = "2026-11-22T12:00:00Z"
    return json.dumps(record, sort_keys=True) + "\n"


# ------------------------------------------------------------------ tests
def test_w1_buckets_and_files() -> None:
    store = _Store()
    _two_flow_month(store)
    # Created in 2026-08, completed on 2026-09-01 00:00:00: the close time decides, not the creation.
    store.closed("C", _at(2026, 9, 1, 0), results=(1, 1), created=_at(2026, 8, 31, 20))
    store.event("A", "A-deleted", 9, _at(2026, 8, 10), 1, deleted=1)  # a soft-deleted row is archived too
    with _root() as root:
        result = _run(store, root, store.rows(["A", "B", "C"]))
        assert result["archived"] == 3 and result["refused"] == {}, result
        assert _sets(root) == ["2026-08", "2026-09"], _sets(root)
        for name in _sets(root):
            assert sorted(path.name for path in (root / name).iterdir()) == sorted(_FILE_NAMES), name
        for flow_id, home, other in (("A", "2026-08", "2026-09"), ("B", "2026-08", "2026-09"), ("C", "2026-09", "2026-08")):
            _check_receipt(store, root, flow_id, home)
            assert _counts_in(root / other, flow_id) == (0, 0, 0), (flow_id, other)
        assert store.counts("A") == (4, 3, 1)  # the soft-deleted event and its result are in the counts and the files


def test_w2_readable_by_standard_means_and_manifest() -> None:
    store = _Store()
    _two_flow_month(store)
    with _root() as root:
        _run(store, root, store.rows(["A", "B"]))
        assert _archive().GZIP_LEVEL == 6
        _assert_readable(store, root / "2026-08")
        _assert_manifest(store, root, root / "2026-08")


def test_w3_a_wrong_count_or_an_unserializable_row_leaves_no_receipt_and_no_lines() -> None:
    module = _archive()
    store = _Store()
    _two_flow_month(store)
    store.closed("S", _at(2026, 8, 12))
    store.tables["action_events"][-1]["payload"] = {1, 2}  # a set: not serializable
    rows = [("A", 4, 2, 1), *store.rows(["B", "S"])]  # A: the selector counted one event too many
    with _root() as root:
        result = _run(store, root, rows)
        assert result["refused"] == {"A": module.COUNT_CHANGED, "S": module.UNSERIALIZABLE} and result["archived"] == 1, result
        for flow_id in ("A", "S"):
            assert _counts_in(root / "2026-08", flow_id) == (0, 0, 0) and _receipt(root, flow_id) is None, flow_id
        assert _counts_in(root / "2026-08", "B") == store.counts("B") and _receipt(root, "B") is not None
        assert [entry["flow_id"] for entry in _manifest(root / "2026-08")["flows"]] == ["B"]


def test_w4_the_readback_catches_a_damaged_file() -> None:
    module = _archive()
    store = _Store()
    _two_flow_month(store)
    store.closed("N", _at(2026, 9, 3), results=(1, 1))
    original = module._seal_file

    def damaged(raw: Any, path: Path) -> None:
        original(raw, path)
        if path.name == "action_results.jsonl.gz" and path.parent.name.startswith("2026-08"):
            kept = _lines(path)[:-1]
            with gzip.open(path, "wb") as out:
                out.write(b"".join(kept))

    with _root() as root, mock.patch.object(module, "_seal_file", damaged):
        result = _run(store, root, store.rows(["A", "B", "N"]))
        assert result["refused"] == {"A": module.BATCH_READBACK_FAILED, "B": module.BATCH_READBACK_FAILED} and result["archived"] == 1, result
        assert _sets(root) == ["2026-09"], _sets(root)  # no 2026-08 set and no .tmp directory
        assert [_receipt(root, flow_id) is None for flow_id in ("A", "B", "N")] == [True, True, False]


def test_w5_live_rows_that_change_during_the_run_leave_no_receipt() -> None:
    module = _archive()
    store = _Store()
    _two_flow_month(store)
    rows = store.rows(["A", "B"])
    store.before_count = lambda: store.event("A", "A-new", 99, _at(2026, 8, 10), 0)
    with _root() as root:
        result = _run(store, root, rows)
        assert result["refused"] == {"A": module.LIVE_CHANGED}, result
        assert _receipt(root, "A") is None and _receipt(root, "B") is not None
        assert _counts_in(root / "2026-08", "A") == (0, 0, 0)


def test_w6_open_flows_open_months_missing_close_time_and_floor_dated_flows() -> None:
    module = _archive()
    store = _Store()
    store.closed("R", None, status="active")
    store.closed("M1", _at(2026, 11, 5))  # the current month
    store.closed("M2", _at(2026, 10, 5))  # October ends 2026-11-01, not yet 30 days ago on 2026-11-22
    store.closed("N", None, status="failed")
    store.closed("X", _at(2026, 9, 5))
    store.closed("F", _at(2026, 6, 30), created=_at(2026, 6, 30, 1))  # at or before the old evidence floor: archived
    rows = [*store.rows(["R", "M1", "M2", "N", "X", "F"]), ("ghost", 0, 0, 0)]
    store.failing_flows = {"X"}
    want = {"R": module.FLOW_OPEN, "M1": module.MONTH_OPEN, "M2": module.MONTH_OPEN, "N": module.NO_CLOSE_TIME, "X": module.READ_FAILED, "ghost": module.FLOW_NOT_FOUND}
    with _root() as root:
        result = _run(store, root, rows)
        assert result["refused"] == want and result["archived"] == 1 and _sets(root) == ["2026-06"], (result, _sets(root))
        assert _receipt(root, "F")["archive_id"] == "2026-06"
        assert all(_receipt(root, flow_id) is None for flow_id in want)
        aware = NOW.replace(tzinfo=UTC)
        try:
            module.archive_flows(store, root, iter(()), now=aware)
        except ValueError:
            return
        raise AssertionError("an aware now must be refused: the tables store naive UTC")


def test_w7_never_writes_the_database_and_never_rewrites_a_file() -> None:
    store = _Store()  # every mutating call raises AssertionError at the call
    _two_flow_month(store)
    store.closed("C", _at(2026, 9, 7))
    with _root() as root:
        _run(store, root, store.rows(["A", "B"]))
        files, receipts = _hashes(root), _receipts(root)
        _run(store, root, store.rows(["A", "B", "C"]))
        after = _hashes(root)
        assert {key: after[key] for key in files} == files, "a file of the first run changed or disappeared"
        assert set(after) - set(files) == {f"2026-09/{name}" for name in _FILE_NAMES}, sorted(after)
        assert all((root / "receipts" / name).read_bytes().startswith(data) for name, data in receipts.items()), "a receipt file was rewritten"


def test_w8_a_written_month_is_immutable_and_a_repeated_page_is_already_archived() -> None:
    store = _Store()
    _two_flow_month(store)
    with _root() as root:
        _run(store, root, store.rows(["A", "B"]))
        files, receipts = _hashes(root), _receipts(root)
        opened: list[str] = []
        real_open = os.open

        def spy(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT):
                opened.append(str(path))
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(os, "open", spy):
            result = _run(store, root, store.rows(["A", "B"]))
        assert (result["archived"], result["already_archived"], result["refused"]) == (0, 2, {}), result
        assert opened == [], f"a repeated page opened for writing: {opened}"
        assert _sets(root) == ["2026-08"] and _hashes(root) == files and _receipts(root) == receipts


def test_w9_a_late_flow_goes_to_the_next_part_and_leaves_the_first_set_byte_identical() -> None:
    module = _archive()
    store = _Store()
    _two_flow_month(store)
    with _root() as root:
        _run(store, root, store.rows(["A", "B"]))
        first = {name: _sha(root / "2026-08" / name) for name in _FILE_NAMES}
        for flow_id, day in (("L2", 20), ("L3", 21)):
            store.closed(flow_id, _at(2026, 8, day), results=(1, 2))
            _run(store, root, store.rows([flow_id]))
        assert _sets(root) == ["2026-08", "2026-08.part2", "2026-08.part3"], _sets(root)
        _assert_part(root, "2026-08.part2", "L2")
        _assert_part(root, "2026-08.part3", "L3")
        # A flow refused earlier and presented again once its cause is gone goes into the next free set.
        store.closed("X", _at(2026, 8, 22))
        assert _run(store, root, [("X", 99, 99, 99)])["refused"] == {"X": module.COUNT_CHANGED}
        assert len(_sets(root)) == 3, "a refusal must leave no set behind"
        _run(store, root, store.rows(["X"]))
        assert _receipt(root, "X")["archive_id"] == "2026-08.part4", _receipt(root, "X")
        assert {name: _sha(root / "2026-08" / name) for name in _FILE_NAMES} == first


def test_w10_receipt_for_and_file_modes() -> None:
    store = _Store()
    _two_flow_month(store)
    with _root() as root:
        _run(store, root, store.rows(["A", "B"]))
        assert _receipt(root, "unknown") is None
        for path in (root, root / "receipts", root / "2026-08"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o700, (path, oct(path.stat().st_mode))
        for path in [*(root / "2026-08").iterdir(), *(root / "receipts").iterdir()]:
            assert stat.S_IMODE(path.stat().st_mode) == 0o600, (path, oct(path.stat().st_mode))
        hand = root / "receipts" / f"{hashlib.sha256(b'hand').hexdigest()[:2]}.jsonl"
        hand.write_text(_hand_receipt("2026-01", stamped=False), encoding="utf-8")
        assert _receipt(root, "hand") is None, "a receipt without verified_readback_at is not a receipt"
        hand.write_text(_hand_receipt("2026-01") + _hand_receipt("2026-02").rstrip("\n"), encoding="utf-8")  # the last line is torn
        assert _receipt(root, "hand")["archive_id"] == "2026-01"
        hand.write_text(_hand_receipt("2026-01") + _hand_receipt("2026-02"), encoding="utf-8")
        assert _receipt(root, "hand")["archive_id"] == "2026-02", "the later valid line wins"


def test_w11_paging_by_sequence_and_id_and_result_chunks() -> None:
    store = _Store()
    results = [130 if index == 7 else 1 for index in range(250)]
    store.tables["flows"].append({"id": "P", "created_at": _at(2026, 8, 1), "status": "completed", "completed_at": _at(2026, 8, 2)})
    for index, count in enumerate(results):
        # Sequence ties (three events share one) and an id order that differs from the sequence order.
        store.event("P", f"P-e{249 - index:03d}", index // 3, _at(2026, 8, 2), count)
    for index in range(130):
        store.token("P", f"P-t{index:03d}", _at(2026, 8, 2))
    with _root() as root:
        assert _run(store, root, store.rows(["P"]))["archived"] == 1
        found = {table: [json.loads(line)["row"] for line in _lines(root / "2026-08" / f"{table}.jsonl.gz")] for table in _TABLES}
        _assert_paged(found, results)
        assert tuple(_receipt(root, "P")[key] for key in _ROW_KEYS) == (250, sum(results), 130)


def test_w12_completed_at_as_iso_text_is_archived_and_any_other_type_is_refused() -> None:
    module = _archive()
    store = _Store()
    store.closed("T", _at(2026, 8, 10))
    store.closed("U", _at(2026, 8, 11))
    store.closed("V", _at(2026, 8, 12))
    store.closed("W", _at(2026, 8, 13))
    # Text as the provider writes it, with and without microseconds; then types no column holds.
    for flow_id, value in (("T", "2026-08-10T10:00:00"), ("U", "2026-08-11T10:00:00.123456"), ("V", 1786000000), ("W", "not a time")):
        next(row for row in store.tables["flows"] if row["id"] == flow_id)["completed_at"] = value
    with _root() as root:
        result = _run(store, root, store.rows(["T", "U", "V", "W"]))
        assert result["archived"] == 2 and result["refused"] == {"V": module.READ_FAILED, "W": module.READ_FAILED}, result
        for flow_id in ("T", "U"):
            _check_receipt(store, root, flow_id, "2026-08")
        assert all(_receipt(root, flow_id) is None for flow_id in ("V", "W")) and _sets(root) == ["2026-08"], _sets(root)


def test_w13_shared_live_digest_preserves_the_pre_refactor_archive() -> None:
    store = _Store()
    flow_id = "digest-fixture"
    store.closed(flow_id, _at(2026, 8, 10), results=(2, 0, 1), tokens=2)
    module = _archive()
    # Captured from the same fixture on the unmodified writer.
    manifest_sha = "c6f59b6d78b585e1e5c27adf758b93afa7f3d4debff8e1d556f82ce32a1e66cf"
    content_sha = "5768725274fb1533aec0fa377af6b643d783e314f4e29514a8d761093af2cc5b"
    with _root() as root, mock.patch.object(module, "_stamp", return_value="2026-11-22T12:00:00Z"):
        digest, counts, event_ids = module.live_flow_digest(store, flow_id)
        assert digest == content_sha and counts == (3, 3, 2)
        assert event_ids == [f"{flow_id}-e00{index}" for index in range(3)]
        assert not root.exists()
        assert _run(store, root, store.rows([flow_id]))["archived"] == 1
        assert _sha(root / "2026-08" / "manifest.json") == manifest_sha
        assert _receipt(root, flow_id)["content_sha256"] == content_sha


TESTS: tuple[Callable[[], None], ...] = (
    test_w1_buckets_and_files,
    test_w2_readable_by_standard_means_and_manifest,
    test_w3_a_wrong_count_or_an_unserializable_row_leaves_no_receipt_and_no_lines,
    test_w4_the_readback_catches_a_damaged_file,
    test_w5_live_rows_that_change_during_the_run_leave_no_receipt,
    test_w6_open_flows_open_months_missing_close_time_and_floor_dated_flows,
    test_w7_never_writes_the_database_and_never_rewrites_a_file,
    test_w8_a_written_month_is_immutable_and_a_repeated_page_is_already_archived,
    test_w9_a_late_flow_goes_to_the_next_part_and_leaves_the_first_set_byte_identical,
    test_w10_receipt_for_and_file_modes,
    test_w11_paging_by_sequence_and_id_and_result_chunks,
    test_w12_completed_at_as_iso_text_is_archived_and_any_other_type_is_refused,
    test_w13_shared_live_digest_preserves_the_pre_refactor_archive,
)


def main() -> int:
    failures = 0
    for test in TESTS:
        try:
            test()
        except Exception as exc:  # noqa: BLE001 -- a smoke reports every test, then exits non-zero
            failures += 1
            print(f"  FAIL {test.__name__}: {type(exc).__name__}: {exc}")
            if not isinstance(exc, (AssertionError, ModuleNotFoundError)):
                traceback.print_exc()
        else:
            print(f"  ok   {test.__name__}")
    verdict = "OK" if failures == 0 else f"FAILED (failures={failures})"
    print(f"Ran {len(TESTS)} tests: {verdict}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
