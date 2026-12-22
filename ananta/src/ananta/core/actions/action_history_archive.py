"""Write closed action flows to a compressed month archive, read it back, and receipt it.

History Project H4a (Change chg_118914b5, Problem prb_d339e702). The user decided
(2026-11-11): "We'll back it up, compress it, and then later, if we want to analyze
it, we can analyze it. I don't want to lose it." Nothing may leave the live tables on
the word of a copy nobody read back, so this module writes the copy, reads it back
from disk and compares, and only then records the receipt the prune (A2) checks.

It takes the flows the selector (A1) names as plain tuples ``(flow_id, event_rows,
result_rows, token_rows)`` and imports no selector code. For each flow it reads the
``flows`` row (status and ``completed_at``, the close time) and ALL rows of the flow's
three tables, soft-deleted ones included (A2 deletes every row, so the archive holds
every row), and writes them to the files of the flow's close month:

    <root>/<YYYY-MM>[.partN]/action_events.jsonl.gz, action_results.jsonl.gz,
                             flow_tokens.jsonl.gz, manifest.json
    <root>/receipts/<xx>.jsonl         xx = first two hex digits of sha256(flow_id)

A month is written only when it is entirely older than 30 days; its set is built in a
``.tmp`` directory and renamed into place after the read-back and the manifest, so a
name that exists is a complete set, and a written set is never opened again. A flow
that arrives after its month was written goes into the next free ``.partN`` set.
Each flow is one gzip member per file, so a flow that fails a comparison is cut out
of the files (they are this run's own ``.tmp`` files) and leaves no line behind.

The module reads through ``StateManagementInterface`` only and writes no database row.
It writes this file tree and nothing else, calls no network or copy tool, and deletes
nothing except its own ``.tmp`` directory of the current run.

A flow gets a receipt only if every comparison passes; each refusal names its reason
and what ends it (rul_becb4bed). The component that makes the pass path true is this
module; the prune (A2) reads its receipts through ``receipt_for``, and no timer,
scheduler or retry loop lives here:

- ``flow_open`` ends when the flow closes. ``month_open`` ends when its close month is
  entirely older than 30 days. ``no_close_time`` and ``flow_not_found`` end only by the
  owner's decision (the flow stays live).
- ``read_failed``, ``count_changed``, ``live_changed`` and ``batch_readback_failed`` end
  when their cause is gone and the flow is presented again (the next run); nothing
  partial remains.
- ``unserializable`` ends by the owner's decision to extend the serializer.
- ``already_archived`` is not a refusal: the receipt exists.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import logging
import os
import shutil
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final, Protocol
from uuid import UUID, uuid4

from ananta.core.domain.enums import ActionStatus
from ananta.core.domain.types import ActionResult

FORMAT_NAME: Final = "ananta-action-history-archive"
FORMAT_VERSION: Final = 2
# The level the size estimate was measured at; the writer runs inside the live
# platform process, so a different level is a later decision with a measurement.
GZIP_LEVEL: Final = 6
AGE_DAYS: Final = 30

ALREADY_ARCHIVED: Final = "already_archived"
FLOW_OPEN: Final = "flow_open"
MONTH_OPEN: Final = "month_open"
NO_CLOSE_TIME: Final = "no_close_time"
FLOW_NOT_FOUND: Final = "flow_not_found"
READ_FAILED: Final = "read_failed"
COUNT_CHANGED: Final = "count_changed"
LIVE_CHANGED: Final = "live_changed"
UNSERIALIZABLE: Final = "unserializable"
BATCH_READBACK_FAILED: Final = "batch_readback_failed"

TABLES: Final = ("action_events", "action_results", "flow_tokens")
_FILE_NAMES: Final = {table: f"{table}.jsonl.gz" for table in TABLES}
_QUIET: Final = frozenset({FLOW_OPEN, MONTH_OPEN})  # expected states, not worth a log line per flow
_CLOSED: Final = frozenset({"completed", "failed", "cancelled"})
_PAGE: Final = 100  # query_ordered's page cap; also the id-list chunk for results
_ORDER: Final = {"action_events": ("sequence", "id"), "flow_tokens": ("created_at", "id")}
_LINE_SHAPE: Final = {"flow_id": "the flow the row belongs to", "row": "the table row as stored, timestamps as ISO-8601 text"}
_LOG = logging.getLogger(__name__)

Row = dict[str, object]
FlowCounts = tuple[str, int, int, int]


class _ArchiveStore(Protocol):
    """The read-only slice of ``StateManagementInterface`` this module needs."""

    def query_ordered(self, namespace: str, data: dict[str, object]) -> ActionResult: ...

    def count(self, namespace: str, data: dict[str, object]) -> ActionResult: ...


class _RefusedError(Exception):
    """One flow (or one month) fails a comparison; ``reason`` is one of the constants above."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class _Flow:
    flow_id: str
    counts: tuple[int, int, int]  # events, results, tokens, as written
    digest: bytes  # sha256 of the lines as written: events, then results, then tokens


# ----------------------------------------------------------------- reading
def _data(result: ActionResult, what: str) -> dict[str, object]:
    if str(result.get("action_status")) != ActionStatus.COMPLETED.value:
        raise _RefusedError(READ_FAILED, f"{what} did not complete: {result!r}")
    data = result.get("data")
    if not isinstance(data, dict):
        raise _RefusedError(READ_FAILED, f"{what} returned no data: {result!r}")
    return data


def _records(result: ActionResult, what: str) -> list[Row]:
    records = _data(result, what).get("records")
    if not isinstance(records, list):
        raise _RefusedError(READ_FAILED, f"{what} returned no records: {result!r}")
    return [row for row in records if isinstance(row, dict)]


def _count(state: _ArchiveStore, table: str, filters: dict[str, object]) -> int:
    inner = _data(state.count("core", {"table": table, "filters": filters}), f"{table} count").get("result")
    value = inner.get("value") if isinstance(inner, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _RefusedError(READ_FAILED, f"{table} count has no integer data.result.value: {inner!r}")
    return value


def _walk(state: _ArchiveStore, table: str, filters: dict[str, object], order: tuple[str, str]) -> Iterator[Row]:
    """Every row matching ``filters``, soft-deleted ones included, as tie-safe ordered pages."""
    after: list[object] | None = None
    while True:
        query: dict[str, object] = {
            "table": table,
            "filters": filters,
            "order_by": [[column, "asc"] for column in order],
            "limit": _PAGE,
            "include_deleted": True,
        }
        if after is not None:
            query["after"] = after
        records = _records(state.query_ordered("core", query), f"{table} read")
        yield from records
        if len(records) < _PAGE:
            return
        if any(column not in records[-1] for column in order):
            raise _RefusedError(READ_FAILED, f"{table} row has no cursor column {order}: {records[-1]!r}")
        after = [records[-1][column] for column in order]


def _row_id(row: Row) -> str:
    value = row.get("id")
    if value is None:
        raise _RefusedError(READ_FAILED, f"action_events row has no id: {row!r}")
    return str(value)


def _result_rows(state: _ArchiveStore, event_ids: list[str]) -> Iterator[Row]:
    """A flow's results are the results of its events, found in id chunks of at most 100."""
    for start in range(0, len(event_ids), _PAGE):
        yield from _walk(state, "action_results", {"core__action_events_id": event_ids[start : start + _PAGE]}, ("core__action_events_id", "id"))


def _live_counts(state: _ArchiveStore, flow_id: str, event_ids: list[str]) -> tuple[int, int, int]:
    """The three tables recounted now, every row (no is_deleted filter), for the post-write comparison."""
    events = _count(state, "action_events", {"core__flows_id": flow_id})
    results = sum(_count(state, "action_results", {"core__action_events_id": event_ids[start : start + _PAGE]}) for start in range(0, len(event_ids), _PAGE))
    return events, results, _count(state, "flow_tokens", {"core__flows_id": flow_id})


def _close_time(value: object) -> datetime:
    """``flows.completed_at`` as the state interface hands it: ISO-8601 text (the postgres provider
    serializes every datetime on read) or a datetime. Any other type, or text that is no timestamp, is ``read_failed``."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise _RefusedError(READ_FAILED, f"completed_at is not an ISO-8601 timestamp: {value!r}") from exc
    if isinstance(value, datetime):
        return value if value.tzinfo is None else value.astimezone(UTC).replace(tzinfo=None)  # the column is naive UTC
    raise _RefusedError(READ_FAILED, f"completed_at is {type(value).__name__}, not ISO-8601 text or a datetime")


def _close_month(state: _ArchiveStore, flow_id: str, line: datetime) -> str:
    """The UTC calendar month of ``flows.completed_at``, or the refusal that says why not."""
    query: dict[str, object] = {
        "table": "flows",
        "filters": {"id": flow_id},
        "order_by": [["created_at", "asc"], ["id", "asc"]],
        "limit": 1,
        "include_deleted": True,
    }
    rows = _records(state.query_ordered("core", query), "flows read")
    if not rows:
        raise _RefusedError(FLOW_NOT_FOUND)
    if rows[0].get("status") not in _CLOSED:
        raise _RefusedError(FLOW_OPEN)
    completed = rows[0].get("completed_at")
    if completed is None:
        raise _RefusedError(NO_CLOSE_TIME)
    completed = _close_time(completed)
    following = datetime(completed.year + completed.month // 12, completed.month % 12 + 1, 1)  # noqa: DTZ001 -- naive UTC, as stored
    if following > line:
        raise _RefusedError(MONTH_OPEN)
    return f"{completed.year:04d}-{completed.month:02d}"


# ----------------------------------------------------------------- writing
def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    raise TypeError(f"{type(value).__name__} is not archivable")


def _line(flow_id: str, row: Row) -> bytes:
    try:
        text = json.dumps({"flow_id": flow_id, "row": row}, sort_keys=True, separators=(",", ":"), default=_json_default)
    except (TypeError, ValueError) as exc:
        raise _RefusedError(UNSERIALIZABLE, str(exc)) from exc
    return f"{text}\n".encode("ascii")


def _flow_rows(state: _ArchiveStore, flow_id: str, event_ids: list[str]) -> Iterator[tuple[str, Iterator[Row]]]:
    """Visit the live rows in archive order, including soft-deleted rows."""
    filters: dict[str, object] = {"core__flows_id": flow_id}

    def events() -> Iterator[Row]:
        for row in _walk(state, "action_events", filters, _ORDER["action_events"]):
            event_ids.append(_row_id(row))
            yield row

    yield "action_events", events()
    yield "action_results", _result_rows(state, event_ids)
    yield "flow_tokens", _walk(state, "flow_tokens", filters, _ORDER["flow_tokens"])


def _flow_digest(canonical_rows: Iterable[bytes]) -> bytes:
    """Hash canonical JSONL rows in events, results, tokens order."""
    digest = hashlib.sha256()
    for line in canonical_rows:
        digest.update(line)
    return digest.digest()


def live_flow_digest(state: _ArchiveStore, flow_id: str) -> tuple[str, tuple[int, int, int], list[str]]:
    """Read the canonical flow digest, row counts and event ids without creating an archive."""
    event_ids: list[str] = []
    counts: list[int] = []

    def lines() -> Iterator[bytes]:
        for _, rows in _flow_rows(state, flow_id, event_ids):
            count = 0
            for row in rows:
                count += 1
                yield _line(flow_id, row)
            counts.append(count)

    digest = _flow_digest(lines()).hex()
    events, results, tokens = counts
    return digest, (events, results, tokens), event_ids


def _prefix(flow_id: str) -> bytes:
    """How every line of ``flow_id`` begins (keys are sorted, so flow_id comes first)."""
    return f'{{"flow_id":{json.dumps(flow_id)},"row":'.encode("ascii")


def _open_new(path: Path) -> io.BufferedWriter:
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def _seal_file(raw: io.BufferedWriter, path: Path) -> None:
    """Flush, fsync and close one finished file, and check that every byte reached it."""
    raw.flush()
    os.fsync(raw.fileno())
    if path.stat().st_size != raw.tell():
        raise OSError(f"{path} holds {path.stat().st_size} bytes, {raw.tell()} were written")
    raw.close()


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _file_digest(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _read_flow(handles: list[gzip.GzipFile], flow: _Flow) -> str:
    """The flow's lines as read back (events, then results, then tokens): their count, owner and hash must match."""
    digest, prefix = hashlib.sha256(), _prefix(flow.flow_id)
    for handle, count in zip(handles, flow.counts, strict=True):
        for _ in range(count):
            line = handle.readline()
            if not line.startswith(prefix) or not line.endswith(b"\n"):
                raise _RefusedError(BATCH_READBACK_FAILED, f"a line of {flow.flow_id} is missing or foreign")
            digest.update(line)
    if digest.digest() != flow.digest:
        raise _RefusedError(BATCH_READBACK_FAILED, f"the hash of {flow.flow_id} read back differs from what was written")
    return digest.hexdigest()


def _read_back(directory: Path, flows: list[_Flow]) -> list[str]:
    """Reopen the three files, walk them flow by flow, and return each flow's hash as read back.

    Every line must belong to the flow in turn, the counts must equal what was written,
    each flow's hash must equal the hash of the lines as written, and each file must end
    where the last flow ends. Anything else is ``batch_readback_failed`` for the month.
    """
    try:
        with contextlib.ExitStack() as stack:
            handles = [stack.enter_context(gzip.open(directory / _FILE_NAMES[table], "rb")) for table in TABLES]
            hashes = [_read_flow(handles, flow) for flow in flows]
            if any(handle.read(1) for handle in handles):
                raise _RefusedError(BATCH_READBACK_FAILED, "a file holds lines beyond its last flow")
    except (OSError, EOFError, zlib.error) as exc:
        raise _RefusedError(BATCH_READBACK_FAILED, f"{type(exc).__name__}: {exc}") from exc
    return hashes


def _write_manifest(path: Path, head: dict[str, object], flows: list[_Flow], hashes: list[str]) -> None:
    """The head, then the flow list written one entry at a time (a month holds ~165,000 flows)."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(json.dumps(head, sort_keys=True)[:-1].encode("ascii") + b',"flows":[')
        for index, (flow, sha) in enumerate(zip(flows, hashes, strict=True)):
            events, results, tokens = flow.counts
            entry = {"flow_id": flow.flow_id, "event_rows": events, "result_rows": results, "token_rows": tokens, "content_sha256": sha}
            out.write((b"," if index else b"") + json.dumps(entry, sort_keys=True).encode("ascii"))
        out.write(b"]}")
        out.flush()
        os.fsync(out.fileno())


class _MonthSet:
    """One calendar month's three files, open in a private ``.tmp`` directory until published."""

    def __init__(self, root: Path, month: str) -> None:
        self.month = month
        # Staging inside the archive root, renamed into place or removed on every path (not a system temp dir).
        self.tmp = root / f"{month}.{uuid4().hex[:12]}.tmp"
        self.tmp.mkdir(mode=0o700)
        self.files = {table: _open_new(self.tmp / _FILE_NAMES[table]) for table in TABLES}
        self.columns: dict[str, set[str]] = {table: set() for table in TABLES}
        self.flows: list[_Flow] = []

    def starts(self) -> dict[str, int]:
        return {table: raw.tell() for table, raw in self.files.items()}

    def rewind(self, starts: dict[str, int]) -> None:
        """Cut a refused flow out of the files: they are this run's own ``.tmp`` files."""
        for table, raw in self.files.items():
            raw.truncate(starts[table])
            raw.seek(starts[table])

    def _member(self, table: str, flow_id: str, rows: Iterable[Row], counts: list[int]) -> Iterator[bytes]:
        count = 0
        with gzip.GzipFile(filename="", fileobj=self.files[table], mode="wb", compresslevel=GZIP_LEVEL, mtime=0) as member:
            for row in rows:
                line = _line(flow_id, row)
                member.write(line)
                self.columns[table].update(row)
                count += 1
                yield line
        counts.append(count)

    def write(self, state: _ArchiveStore, flow_id: str) -> tuple[_Flow, list[str]]:
        """Stream the flow's events, then results, then tokens, each as one gzip member."""
        event_ids: list[str] = []
        counts: list[int] = []

        def lines() -> Iterator[bytes]:
            for table, rows in _flow_rows(state, flow_id, event_ids):
                yield from self._member(table, flow_id, rows, counts)

        digest = _flow_digest(lines())
        events, results, tokens = counts
        return _Flow(flow_id, (events, results, tokens), digest), event_ids

    def _head(self, written_at: str) -> dict[str, object]:
        files: dict[str, object] = {}
        for index, table in enumerate(TABLES):
            sha, size = _file_digest(self.tmp / _FILE_NAMES[table])
            rows = sum(flow.counts[index] for flow in self.flows)
            files[table] = {"file": _FILE_NAMES[table], "rows": rows, "sha256": sha, "bytes": size, "columns": sorted(self.columns[table])}
        return {
            "format": FORMAT_NAME,
            "version": FORMAT_VERSION,
            "gzip_level": GZIP_LEVEL,
            "line_shape": _LINE_SHAPE,
            "month": self.month,
            "written_at": written_at,
            "files": files,
        }

    def publish(self, root: Path) -> tuple[str, list[str], str]:
        """Seal, read back, write the manifest, rename into place: the set's name, flow hashes, read-back time."""
        for table, raw in self.files.items():
            _seal_file(raw, self.tmp / _FILE_NAMES[table])
        hashes = _read_back(self.tmp, self.flows)
        verified_at = _stamp()
        _write_manifest(self.tmp / "manifest.json", self._head(verified_at), self.flows, hashes)
        _fsync_dir(self.tmp)
        name, part = self.month, 1
        while (root / name).exists():
            part += 1
            name = f"{self.month}.part{part}"
        self.tmp.rename(root / name)
        _fsync_dir(root)
        return name, hashes, verified_at

    def discard(self) -> None:
        for raw in self.files.values():
            with contextlib.suppress(OSError):
                raw.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- receipts
def _bucket(flow_id: str) -> str:
    return hashlib.sha256(flow_id.encode("utf-8")).hexdigest()[:2]


def _valid_receipts(path: Path) -> Iterator[Row]:
    """Complete lines that name a flow and carry ``verified_readback_at``; a torn last line is ignored."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return
    for raw in data.split(b"\n")[:-1]:
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if isinstance(record, dict) and isinstance(record.get("flow_id"), str) and record.get("verified_readback_at"):
            yield record


def receipt_for(root: str | Path, flow_id: str) -> Row | None:
    """The flow's receipt (the last valid line wins), or ``None`` if the flow is not archived."""
    found: Row | None = None
    for record in _valid_receipts(Path(root) / "receipts" / f"{_bucket(flow_id)}.jsonl"):
        if record["flow_id"] == flow_id:
            found = record
    return found


def _append_receipts(root: Path, flows: list[_Flow], hashes: list[str], archive_id: str, verified_at: str) -> None:
    grouped: dict[str, list[bytes]] = {}
    for flow, sha in zip(flows, hashes, strict=True):
        events, results, tokens = flow.counts
        record = {
            "flow_id": flow.flow_id,
            "archive_id": archive_id,
            "event_rows": events,
            "result_rows": results,
            "token_rows": tokens,
            "content_sha256": sha,
            "verified_readback_at": verified_at,
        }
        grouped.setdefault(_bucket(flow.flow_id), []).append(f"{json.dumps(record, sort_keys=True, separators=(',', ':'))}\n".encode("ascii"))
    folder = root / "receipts"
    folder.mkdir(mode=0o700, exist_ok=True)
    for bucket, lines in grouped.items():
        fd = os.open(folder / f"{bucket}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            for data in lines:
                if os.write(fd, data) != len(data):
                    raise OSError(f"short write to receipts/{bucket}.jsonl")
            os.fsync(fd)
        finally:
            os.close(fd)


# --------------------------------------------------------------------- run
class _Run:
    def __init__(self, state: _ArchiveStore, root: Path, now: datetime) -> None:
        if now.tzinfo is not None:
            raise ValueError("now must be a naive UTC datetime: the action tables store naive UTC")
        self.state, self.root, self.line = state, root, now - timedelta(days=AGE_DAYS)
        self.sets: dict[str, _MonthSet] = {}
        self.pending: set[str] = set()
        self.receipted: dict[str, set[str]] = {}
        self.refused: dict[str, str] = {}
        self.names: list[str] = []
        self.archived = self.already = 0

    def _is_archived(self, flow_id: str) -> bool:
        bucket = _bucket(flow_id)
        if bucket not in self.receipted:
            self.receipted[bucket] = {str(record["flow_id"]) for record in _valid_receipts(self.root / "receipts" / f"{bucket}.jsonl")}
        return flow_id in self.receipted[bucket] or flow_id in self.pending

    def _month_set(self, month: str) -> _MonthSet:
        if month not in self.sets:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.sets[month] = _MonthSet(self.root, month)
        return self.sets[month]

    def _refuse(self, flow_id: str, refused: _RefusedError) -> None:
        self.refused[flow_id] = refused.reason
        if refused.reason not in _QUIET:
            _LOG.warning("action history archive refused flow %s: %s", flow_id, refused)

    def _write_one(self, mset: _MonthSet, flow_id: str, expected: tuple[int, int, int]) -> None:
        starts = mset.starts()
        try:
            flow, event_ids = mset.write(self.state, flow_id)
            if flow.counts != expected:
                raise _RefusedError(COUNT_CHANGED, f"the selector counted {expected}, {flow.counts} were read")
            if (live := _live_counts(self.state, flow_id, event_ids)) != flow.counts:
                raise _RefusedError(LIVE_CHANGED, f"{flow.counts} were written, {live} are live")
        except _RefusedError:
            mset.rewind(starts)
            raise
        mset.flows.append(flow)
        self.pending.add(flow_id)

    def take(self, row: FlowCounts) -> None:
        flow_id, *expected = row
        if self._is_archived(flow_id):
            self.already += 1
            return
        try:
            month = _close_month(self.state, flow_id, self.line)
            self._write_one(self._month_set(month), flow_id, (expected[0], expected[1], expected[2]))
        except _RefusedError as refused:
            self._refuse(flow_id, refused)

    def _publish(self, mset: _MonthSet) -> None:
        try:
            name, hashes, verified_at = mset.publish(self.root)
        except _RefusedError as refused:
            mset.discard()
            _LOG.warning("action history archive month %s failed: %s", mset.month, refused)
            for flow in mset.flows:
                self.refused[flow.flow_id] = refused.reason
            return
        _append_receipts(self.root, mset.flows, hashes, name, verified_at)
        self.archived += len(mset.flows)
        self.names.append(name)

    def finish(self) -> None:
        for month in sorted(self.sets):
            mset = self.sets[month]  # stays in self.sets until done, so abort() still reaches its .tmp
            if mset.flows:
                self._publish(mset)
            else:
                mset.discard()
            del self.sets[month]

    def abort(self) -> None:
        for mset in self.sets.values():
            mset.discard()

    def report(self) -> dict[str, object]:
        stale = sorted(path.name for path in self.root.glob("*.tmp")) if self.root.is_dir() else []
        return {
            "archived": self.archived,
            "already_archived": self.already,
            "refused": dict(self.refused),
            "sets": list(self.names),
            "advisories": [f"{name} is a .tmp directory this run does not own; a killed run left it, and only its owner removes it" for name in stale],
        }


def archive_flows(state: _ArchiveStore, root: str | Path, flows: Iterable[FlowCounts], *, now: datetime) -> dict[str, object]:
    """Archive the flows, read the files back, and receipt each flow that passes every comparison.

    ``flows`` is consumed once, a flow at a time (a generator over selector pages); ``now`` is
    naive UTC. Returns ``archived`` and ``already_archived`` counts, ``refused`` (flow id to
    reason), the ``sets`` written, and ``advisories``. A flow of a month not yet entirely older
    than 30 days is refused ``month_open`` and presented again by a later run.
    """
    run = _Run(state, Path(root), now)
    try:
        for row in flows:
            run.take(row)
        run.finish()
    except BaseException:
        run.abort()
        raise
    return run.report()


__all__ = [
    "AGE_DAYS",
    "ALREADY_ARCHIVED",
    "BATCH_READBACK_FAILED",
    "COUNT_CHANGED",
    "FLOW_NOT_FOUND",
    "FLOW_OPEN",
    "FORMAT_NAME",
    "FORMAT_VERSION",
    "GZIP_LEVEL",
    "LIVE_CHANGED",
    "MONTH_OPEN",
    "NO_CLOSE_TIME",
    "READ_FAILED",
    "TABLES",
    "UNSERIALIZABLE",
    "archive_flows",
    "live_flow_digest",
    "receipt_for",
]
