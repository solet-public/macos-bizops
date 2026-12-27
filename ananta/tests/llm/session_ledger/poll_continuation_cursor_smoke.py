#!/usr/bin/env python3
"""Smoke test: a transcript that grew during its read continues from its offset.

A file that grows while the importer reads it gets no completed version, so the
next cycle used to replay it from byte 0 and look up every stored event again.
The event cursor also records the selection-time file version under a
separate continuation key. The marker supports both continuation and sizing
of unread input.

* T1 ``prepare_poll_event_cursor`` continues on a continuation key only when
  the file is an append-continuation (same path and inode; size not
  smaller, and an equal size needs an equal mtime); otherwise it replays.
* T2 ``_checkpoint_session`` writes the continuation key only for a finished
  read of a file version without a fingerprint, and ``_vendor_cursor`` strips
  both reserved keys before a parser sees the cursor.
* T3 safety case through the real Claude adapter and importer: an appended
  event is looked up and imported exactly once; a replaced file (new inode) and
  a file shrunk in place are replayed from byte 0 with no event lost or doubled.
* T4 the Claude adapter restarts at byte 0, with a warning, when the stored
  offset lies beyond the end of the file.
* T5 completion markers are paged once for unchanged transcripts, including
  transcripts with a different device number in their saved cursor.
* T6 a cursor checkpoint during a visit cannot cause a second path with the
  same external ID to be skipped based on the start-of-visit completion.
* T7 a Claude Tasks directory with a legacy fingerprint is read once and the
  repository recognizes its existing event by external ID.
* T8 private PostgreSQL pages one source's completion markers in lookup-index
  order without dropping, repeating, or mixing rows from three sources.
* T9 regular visits continue large Claude and Codex files with short unread
  tails, while a replacement counts from byte zero.
* T10 both adapters give a large unread tail its leased visit after regular
  EOF even when another transcript changed after that EOF.

Run:
    .venv/bin/python3 ananta/tests/llm/session_ledger/poll_continuation_cursor_smoke.py
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "tests" / "llm" / "session_ledger"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "postgres_state_management_plugin" / "src"))

import importer_smoke as runtime  # noqa: E402  # pyright: ignore[reportMissingImports]
from _stub_state_service import StubStateService  # noqa: E402  # pyright: ignore[reportMissingImports]
from ananta.core.domain.types import ActionResult  # noqa: E402
from ananta.interfaces.llm_session_source_interface import PullingSourceMixin  # noqa: E402
from ananta.interfaces.state_management_interface import StateManagementInterface  # noqa: E402
from ananta.llm.session_ledger import filesystem_poll, poll_budget  # noqa: E402
from ananta.llm.session_ledger import importer as importer_module  # noqa: E402
from ananta.llm.session_ledger.filesystem_poll import FilesystemPollingMixin, observe_candidate  # noqa: E402
from ananta.llm.session_ledger.importer import (  # noqa: E402
    SessionLedgerImporter,
    _checkpoint_session,  # pyright: ignore[reportPrivateUsage]
    _vendor_cursor,  # pyright: ignore[reportPrivateUsage]
)
from ananta.llm.session_ledger.lease import LeaseHeartbeat  # noqa: E402
from ananta.llm.session_ledger.repository import SessionLedgerRepository, SourceRow  # noqa: E402
from ananta.llm.session_ledger.schema import TABLE_EVENT, TABLE_SESSION, TABLE_SOURCE_CURSOR  # noqa: E402
from ananta.llm.session_ledger.types import (  # noqa: E402
    CursorScope,
    ExternalSessionRef,
    IngestSourceKind,
    PollDiscoveryProgress,
    PollSessionRef,
    RawSessionEvent,
)
from ananta.services.state_service.read_bounds import MAX_READ_ROWS  # noqa: E402

from quality_gates.private_test_pg import MANIFEST_ENV, ledger_fixture  # noqa: E402

COMPLETED = "_poll_completed_version"
CONTINUATION = "_poll_continuation_version"
_SOURCE = "runtime-source"
_SID = "00000000-0000-0000-0000-00000000c0de"
# The Claude adapter is loaded through the runtime harness only when its tree is
# present, so a seed that ships this smoke without that adapter skips T3 and T4.
_CLAUDE = "claude_code_filesystem_session_source_plugin"
_CODEX = "codex_filesystem_session_source_plugin"
_TASKS = "claude_code_tasks_session_source_plugin"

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


def _now() -> datetime:
    return datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)


def _claude_fixture() -> Any:
    return runtime._fixture_module(_CLAUDE, "claude_code_filesystem_session_source_smoke.py")


def _claude_plugin() -> Any:
    return _claude_fixture()._make_plugin()


def _codex_fixture() -> Any:
    return runtime._fixture_module(_CODEX, "codex_filesystem_session_source_smoke.py")


def _file_plugin(root: Path, *, codex: bool) -> Any:
    return _codex_fixture()._make_plugin(root)[0] if codex else _claude_plugin()


def _file_ref(path: str, dev: int, ino: int, size: int, mtime: int) -> PollSessionRef:
    return PollSessionRef(_SID, None, None, _now(), selected_version={"file": [path, dev, ino, size, mtime]})


# ─── T1 prepare_poll_event_cursor ───────────────────────────────────────────


class _MetadataOnly:
    """The mixin's prepare_poll_event_cursor reads only snapshot_poll from its instance."""

    snapshot_poll = False


def test_t1_prepare_continuation() -> None:
    print("T1 prepare_poll_event_cursor on a continuation key")
    mixin = cast(FilesystemPollingMixin, _MetadataOnly())
    stored: dict[str, object] = {"byte_offset": 40, CONTINUATION: {"file": ["p/a.jsonl", 1, 7, 100, 5]}}
    cases: list[tuple[str, PollSessionRef, dict[str, object] | None, bool]] = [
        ("larger size on the same file continues across device renumbering", _file_ref("p/a.jsonl", 2, 7, 150, 6), stored, True),
        ("same size and same mtime continues", _file_ref("p/a.jsonl", 1, 7, 100, 5), stored, True),
        ("same size and a different mtime replays", _file_ref("p/a.jsonl", 1, 7, 100, 9), stored, False),
        ("a different inode replays", _file_ref("p/a.jsonl", 1, 8, 150, 6), stored, False),
        ("a different path replays", _file_ref("p/b.jsonl", 1, 7, 150, 6), stored, False),
        ("a smaller size replays", _file_ref("p/a.jsonl", 1, 7, 60, 6), stored, False),
        ("no reserved key replays (unchanged behavior)", _file_ref("p/a.jsonl", 1, 7, 150, 6), {"byte_offset": 40}, False),
    ]
    for label, ref, cursor, continues in cases:
        prepared = FilesystemPollingMixin.prepare_poll_event_cursor(mixin, "unused", ref, cursor)
        _check(prepared == cursor if continues else prepared is None, f"T1 {label} (got {prepared!r})")


# ─── T2 _checkpoint_session and _vendor_cursor ──────────────────────────────


class _Writes:
    """Record the event cursor payloads the checkpoint writes."""

    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    def write_cursor(self, *, source_id: str, scope: CursorScope, cursor_payload: dict[str, Any], scope_key: str | None = None) -> None:
        self.payloads.append(dict(cursor_payload))


class _Plugin:
    """Answer only the two calls the checkpoint makes after a read."""

    def __init__(self, fingerprint: dict[str, object] | None) -> None:
        self.fingerprint = fingerprint

    def completed_session_fingerprint(self, root_uri: str, ref: ExternalSessionRef) -> dict[str, object] | None:
        return self.fingerprint

    def event_read_cursor(self, root_uri: str, session: ExternalSessionRef, last_event: RawSessionEvent | None) -> dict[str, object]:
        return {"byte_offset": 40}


def _checkpoint(ref: ExternalSessionRef, fingerprint: dict[str, object] | None) -> dict[str, Any]:
    writes = _Writes()
    importer = cast(SessionLedgerImporter, type("_Importer", (), {"_repository": writes})())
    heartbeat = cast(LeaseHeartbeat, type("_Heartbeat", (), {"check": lambda self: None})())
    raw = RawSessionEvent(_SID, {}, _now(), "v1", None)
    _checkpoint_session(
        importer,
        source_row=SourceRow(_SOURCE, IngestSourceKind.CLAUDE_CODE_LOCAL, "unused", None, True, {}),
        session_ref=ref,
        plugin=cast(PullingSourceMixin, _Plugin(fingerprint)),
        heartbeat=heartbeat,
        progress=PollDiscoveryProgress(),
        last_raw=raw,
        stored_cursor=None,
    )
    assert len(writes.payloads) == 1, "a finished read writes exactly one event cursor"
    return writes.payloads[0]


def test_t2_checkpoint_keys() -> None:
    print("T2 _checkpoint_session reserved keys")
    snapshot = PollSessionRef(_SID, None, None, _now(), selected_version={"path": "p", "snapshot": "abc"})
    written = _checkpoint(snapshot, None)
    _check(CONTINUATION not in written and COMPLETED not in written, f"T2 snapshot source writes no continuation key (got {written!r})")
    file_ref = _file_ref("p/a.jsonl", 1, 7, 100, 5)
    fingerprint: dict[str, object] = {"file": ["p/a.jsonl", 1, 7, 100, 5]}
    written = _checkpoint(file_ref, fingerprint)
    _check(written.get(COMPLETED) == fingerprint and CONTINUATION not in written, f"T2 a fingerprint writes the completed key only (got {written!r})")
    written = _checkpoint(file_ref, None)
    _check(
        written.get(CONTINUATION) == file_ref.selected_version and COMPLETED not in written and written.get("byte_offset") == 40,
        f"T2 a grown read writes the continuation key holding the selected version (got {written!r})",
    )
    stripped = _vendor_cursor({"byte_offset": 40, COMPLETED: fingerprint, CONTINUATION: fingerprint})
    _check(stripped == {"byte_offset": 40}, f"T2 _vendor_cursor strips both reserved keys (got {stripped!r})")
    _check(getattr(poll_budget, "CONTINUATION_VERSION_KEY", None) == CONTINUATION, "T2 poll_budget names the continuation key")


# ─── T3 safety case through the real adapter and importer ───────────────────


def _line(uuid: str, session_id: str = _SID) -> str:
    line = cast(dict[str, Any], _claude_fixture()._line_user_text())
    line["sessionId"] = session_id
    line["uuid"] = uuid
    return json.dumps(line) + "\n"


class _Poller:
    """One durable repository across polls; each poll gets a fresh adapter."""

    def __init__(self, root: Path, *, codex: bool = False) -> None:
        self.root = root
        self.codex = codex
        self.repo: Any = None
        self.state: Any = None
        self.lookups: list[str] = []

    def poll(self) -> int:
        plugin = _file_plugin(self.root, codex=self.codex)

        def grew_during_read(root_uri: str, ref: ExternalSessionRef) -> dict[str, object] | None:
            return None  # The file changed during the read: no completed version.

        plugin.completed_session_fingerprint = grew_during_read  # type: ignore[method-assign]
        importer, repo, state = runtime.runtime_importer(plugin, str(self.root), repository=self.repo)
        if self.repo is None:
            self.repo, self.state = repo, state

            def counted(*, session_id: str, vendor_event_id: str) -> str | None:
                # The stub state answers reads only from planted rows and mints
                # a new session id on every upsert, so the lookup is answered
                # here from the stored rows of this test's one session, as the
                # real (session_id, vendor_event_id) query would answer it.
                del session_id
                self.lookups.append(vendor_event_id)
                for row in self._rows():
                    if row["vendor_event_id"] == vendor_event_id:
                        return str(row["id"])
                return None

            repo.find_event_id_by_vendor_id = counted
        self.lookups.clear()
        report = importer.poll_once()
        assert report.batches_failed == 0, "the synthetic transcript polls without failure"
        return int(report.events_persisted)

    def _rows(self) -> list[dict[str, Any]]:
        return [cast(dict[str, Any], row.record) for row in self.state.upserts if row.table == "event"]

    def event_ids(self) -> list[str]:
        return [str(row["vendor_event_id"]) for row in self._rows()]

    def cursor(self, external_id: str = _SID) -> dict[str, object] | None:
        return self.repo.cursors.get((_SOURCE, CursorScope.EVENT_READ, external_id))


def _events(uuids: list[str]) -> Iterator[str]:
    return (_line(uuid) for uuid in uuids)


def test_t3_safety_case() -> None:
    print("T3 continuation safety through the real Claude adapter")
    with tempfile.TemporaryDirectory(prefix="poll_continuation_") as scratch:
        root = Path(scratch) / "sessions"
        path = root / "-synthetic-project" / f"{_SID}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("".join(_events(["e1", "e2", "e3"])))
        poller = _Poller(root)
        persisted = poller.poll()
        _check(persisted == 3 and poller.lookups == ["e1", "e2", "e3"], f"T3 poll 1 imports 3 (persisted {persisted}, lookups {poller.lookups})")
        with path.open("a", encoding="utf-8") as handle:
            handle.write("".join(_events(["e4", "e5"])))
        persisted = poller.poll()
        _check(persisted == 2 and poller.lookups == ["e4", "e5"], f"T3 poll 2 looks up only the 2 appended events (persisted {persisted}, lookups {poller.lookups})")
        ids = poller.event_ids()
        _check(sorted(ids) == ["e1", "e2", "e3", "e4", "e5"], f"T3 5 events stored, none twice (got {ids})")
        old_ino = path.stat().st_ino
        replacement = path.with_name(path.name + ".replacement")
        replacement.write_text("".join(_events(["r1", "r2", "e1", "e2", "e3", "e4", "e5"])))
        os.replace(replacement, path)
        assert path.stat().st_ino != old_ino, "the replacement has a new inode"
        persisted = poller.poll()
        _check(persisted == 2 and len(poller.lookups) == 7, f"T3 a replaced file replays from byte 0 (persisted {persisted}, lookups {len(poller.lookups)})")
        ids = poller.event_ids()
        _check(sorted(ids) == ["e1", "e2", "e3", "e4", "e5", "r1", "r2"], f"T3 replacement loses and doubles nothing (got {ids})")
        shrunk_ino = path.stat().st_ino
        with path.open("r+b") as handle:
            handle.truncate(len("".join(_events(["r1", "r2", "e1"]))))
        assert path.stat().st_ino == shrunk_ino, "the shrink keeps the inode"
        persisted = poller.poll()
        _check(persisted == 0 and poller.lookups == ["r1", "r2", "e1"], f"T3 a file shrunk in place replays from byte 0 (persisted {persisted}, lookups {poller.lookups})")
        _check(len(poller.event_ids()) == 7, "T3 the shrink doubles nothing")
        cursor = poller.cursor()
        _check(cursor is not None and cursor.get("byte_offset") == path.stat().st_size, f"T3 the cursor ends at the shrunk file's end (got {cursor!r})")


# ─── T4 the Claude adapter's offset guard ───────────────────────────────────


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_t4_offset_beyond_end() -> None:
    print("T4 an offset beyond the end restarts at byte 0")
    with tempfile.TemporaryDirectory(prefix="poll_continuation_guard_") as scratch:
        root = Path(scratch)
        path = root / "-synthetic-project" / f"{_SID}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("".join(_events(["g1", "g2"])))
        plugin = _claude_plugin()
        ref = ExternalSessionRef(_SID, None, None, _now())
        records = _Records()
        adapter_logger = logging.getLogger(f"{_CLAUDE}.plugin")
        adapter_logger.addHandler(records)
        try:
            events = list(plugin.read_events(str(root), ref, {"byte_offset": path.stat().st_size + 100}))
        finally:
            adapter_logger.removeHandler(records)
        _check([event.vendor_event_id for event in events] == ["g1", "g2"], f"T4 the file's events are read from byte 0 (got {len(events)})")
        _check(any("beyond" in message for message in records.messages), f"T4 a warning names the restart (got {records.messages})")
        cursor = plugin.event_read_cursor(str(root), ref, events[-1] if events else None)
        _check(cursor.get("byte_offset") == path.stat().st_size, f"T4 the next cursor is the file's end (got {cursor!r})")


class _CursorPageState(StubStateService):
    """Apply keyset pagination to the existing stub's planted records."""

    def query_ordered(self, namespace: str, data: dict[str, Any]) -> dict[str, Any]:
        result = super().query_ordered(namespace, data)
        if data["table"] != TABLE_SOURCE_CURSOR:
            return result
        after = data.get("after")
        rows = sorted(result["data"]["records"], key=lambda row: (row["scope_key"], row["id"]))
        if after is not None:
            rows = [row for row in rows if (row["scope_key"], row["id"]) > tuple(after)]
        result["data"]["records"] = rows[: data["limit"]]
        return result


class _MeasuredRepository(runtime.RuntimeRepository):
    """Use the real repository's cursor reads with the runtime lease fixture."""

    def read_cursor(self, *, source_id: str, scope: CursorScope, scope_key: str | None = None) -> dict[str, object] | None:
        return SessionLedgerRepository.read_cursor(self, source_id=source_id, scope=scope, scope_key=scope_key)

    def read_poll_event_cursors(self, *, source_id: str) -> dict[str, dict[str, object]]:
        return SessionLedgerRepository.read_poll_event_cursors(self, source_id=source_id)


def _plant_completed_cursors(state: _CursorPageState, plugin: FilesystemPollingMixin, root: Path, *, old_device: bool) -> None:
    rows: list[dict[str, object]] = []
    candidates = sorted(plugin._poll_candidates(str(root)), key=lambda candidate: candidate.external_id)  # pyright: ignore[reportPrivateUsage]
    for index, candidate in enumerate(candidates):
        version = candidate.version
        if old_device:
            stored_file = version["file"]
            assert isinstance(stored_file, list)
            path, device, inode, size, mtime = stored_file
            assert isinstance(device, int)
            version = {"file": [path, device + 1, inode, size, mtime]}
        row: dict[str, object] = {
            "id": f"cursor-{len(candidates) - 1 - index:04}",
            "scope_key": candidate.external_id,
            "cursor_payload": {COMPLETED: version},
        }
        rows.append(row)
        state.query_responses.append(
            (
                TABLE_SOURCE_CURSOR,
                lambda filters, key=candidate.external_id: filters.get("source_id") == _SOURCE and filters.get("cursor_scope") == CursorScope.EVENT_READ.value and filters.get("scope_key") == key,
                [row],
            )
        )
    state.query_responses.append(
        (
            TABLE_SOURCE_CURSOR,
            lambda filters: filters.get("source_id") == _SOURCE and filters.get("cursor_scope") == CursorScope.EVENT_READ.value and "scope_key" not in filters,
            rows,
        )
    )


def _transcript_key(index: int) -> str:
    return f"00000000-0000-0000-0000-{index:012x}"


def test_t5_unchanged_cursor_queries(file_count: int, *, old_device: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="poll_cursor_pages_") as scratch:
        root = Path(scratch)
        project = root / "-synthetic-project"
        project.mkdir()
        for index in range(file_count):
            (project / f"{_transcript_key(index)}.jsonl").touch()

        plugin = _claude_plugin()
        state = _CursorPageState()
        repo = _MeasuredRepository(state, SourceRow(_SOURCE, plugin.describe().source_kind, str(root), None, True, {}))
        _plant_completed_cursors(state, plugin, root, old_device=old_device)
        importer, _, _ = runtime.runtime_importer(plugin, str(root), repository=repo)
        report = importer.poll_once()

        fixture = f"T5 {file_count} files, old device={old_device}"
        _check(
            report.batches_failed == 0 and report.sessions_seen == 0,
            f"{fixture}: selected {report.sessions_seen} sessions",
        )
        _check_cursor_pages(state, file_count, fixture)


def _check_cursor_pages(state: _CursorPageState, file_count: int, label: str) -> None:
    singles = [call for call in state.query_state_calls if call.table == TABLE_SOURCE_CURSOR and call.filters["cursor_scope"] == CursorScope.EVENT_READ.value]
    pages = [call for call in state.query_ordered_calls if call.table == TABLE_SOURCE_CURSOR]
    expected_after = [None, *[[_transcript_key(end - 1), f"cursor-{file_count - end:04}"] for end in range(MAX_READ_ROWS, file_count + 1, MAX_READ_ROWS)]]
    _check(not singles, f"{label}: {len(singles)} individual reads")
    _check(len(pages) == len(expected_after), f"{label}: {len(pages)} page reads")
    _check({call.limit for call in pages} == {MAX_READ_ROWS}, f"{label}: interface page cap")
    _check([call.after for call in pages] == expected_after, f"{label}: stable continuation by scope key and cursor id")


def test_t6_invalidate_checkpointed_key() -> None:
    with tempfile.TemporaryDirectory(prefix="poll_cursor_duplicate_key_") as scratch:
        root = Path(scratch)
        older = root / "-older" / f"{_SID}.jsonl"
        newer = root / "-newer" / f"{_SID}.jsonl"
        older.parent.mkdir()
        newer.parent.mkdir()
        older.write_text(_line("older"))
        newer.write_text(_line("newer"))
        os.utime(older, (1_700_000_000, 1_700_000_000))
        os.utime(newer, (1_700_000_001, 1_700_000_001))
        stored = observe_candidate(older, external_id=_SID, relative_path=older.relative_to(root).as_posix())
        assert stored is not None
        importer, repo, state = runtime.runtime_importer(_claude_plugin(), str(root))
        repo.cursors[_SOURCE, CursorScope.EVENT_READ, _SID] = {COMPLETED: stored.version}

        report = importer.poll_once()

        identities = [upsert.record["external_id"] for upsert in state.upserts if upsert.table == TABLE_EVENT]
        _check(
            report.batches_failed == 0 and identities == ["newer", "older"],
            f"T6 a checkpoint cannot skip the later path with the same ID (got {identities})",
        )
        _check(
            repo.trace.count("read:poll_event_cursors") == 1 and repo.trace.count("write:event_read") == 2,
            "T6 one visit snapshot and two event checkpoints",
        )


def _task_fingerprint(row: tuple[object, ...]) -> dict[str, object]:
    digest = hashlib.sha256(json.dumps([row], separators=(",", ":")).encode()).hexdigest()
    return {"path": "session", "snapshot": digest}


def test_t7_rebuild_task_fingerprint_once() -> None:
    fixture = runtime._fixture_module(_TASKS, "cursor_smoke.py")
    with tempfile.TemporaryDirectory(prefix="poll_legacy_task_snapshot_") as scratch:
        root = Path(scratch)
        task = root / "session" / "1.json"
        task.parent.mkdir()
        fixture._make_task(task, "task-1")
        plugin = fixture.ClaudeCodeTasksSessionSourcePlugin()
        plugin.initialize({"glob": "*.json"})
        importer, repo, state = runtime.runtime_importer(plugin, str(root))
        assert importer.poll_once().events_persisted == 1
        (session,) = [upsert.record for upsert in state.upserts if upsert.table == TABLE_SESSION]
        (event,) = [upsert.record for upsert in state.upserts if upsert.table == TABLE_EVENT]
        state.query_responses.extend(
            [
                (
                    TABLE_SESSION,
                    lambda filters: filters == {"source_id": _SOURCE, "external_session_id": "session", "is_deleted": 0},
                    [session],
                ),
                (
                    TABLE_EVENT,
                    lambda filters: filters == {"session_id": session["id"], "external_id": "task_session_task-1"},
                    [event],
                ),
            ]
        )
        key = (_SOURCE, CursorScope.EVENT_READ, "session")
        stat = task.stat()
        repo.cursors[key][COMPLETED] = _task_fingerprint((task.name, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))

        replay = importer.poll_once()

        _check(
            replay.batches_failed == 0 and replay.sessions_seen == 1 and replay.events_persisted == 0,
            "T7 legacy fingerprint replays without persisting a second event",
        )
        _check(
            [upsert.record for upsert in state.upserts if upsert.table == TABLE_EVENT] == [event],
            "T7 replay leaves exactly one event with the original external ID",
        )
        expected = _task_fingerprint((task.name, stat.st_ino, stat.st_size, stat.st_mtime_ns))
        _check(
            repo.cursors[key][COMPLETED] == expected,
            "T7 the new completion fingerprint excludes the device number",
        )
        _check(
            importer.poll_once().sessions_seen == 0,
            "T7 the matching new fingerprint skips the next visit",
        )


def _insert_cursor_source(repo: SessionLedgerRepository, name: str) -> str:
    return repo.insert_source(
        source_kind=IngestSourceKind.CLAUDE_CODE_LOCAL,
        root_uri=f"/synthetic/poll-cursor-{name}",
        account_label=None,
    )


def test_t8_postgres_cursor_pages() -> None:
    with ledger_fixture("ledger_ingest", schema="poll_cursor_index") as fixture:
        repo = SessionLedgerRepository(cast(StateManagementInterface, fixture.state))
        source_id = _insert_cursor_source(repo, "primary")
        for name in ("second", "third"):
            other_id = _insert_cursor_source(repo, name)
            for key in ("cursor-000", name):
                repo.write_cursor(source_id=other_id, scope=CursorScope.EVENT_READ, scope_key=key, cursor_payload={COMPLETED: name})
        expected: dict[str, dict[str, object]] = {f"cursor-{index:03}": {COMPLETED if index % 2 == 0 else CONTINUATION: index} for index in range(205)}
        for key in reversed(expected):
            repo.write_cursor(
                source_id=source_id,
                scope=CursorScope.EVENT_READ,
                scope_key=key,
                cursor_payload={**expected[key], "byte_offset": 100, "line_offset": 5, "vendor_private": True},
            )

        queries: list[dict[str, object]] = []
        identities: list[tuple[object, object]] = []
        query_ordered = fixture.state.query_ordered

        def observe_page(namespace: str, query: dict[str, object]) -> ActionResult:
            queries.append(query)
            result = query_ordered(namespace, query)
            data = result.get("data")
            assert data is not None, f"Ordered cursor query returned no data: {result!r}"
            page = cast(list[dict[str, object]], data["records"])
            identities.extend((row["source_id"], row["scope_key"]) for row in page)
            return result

        with patch.object(fixture.state, "query_ordered", side_effect=observe_page):
            actual = repo.read_poll_event_cursors(source_id=source_id)

    _check(actual == expected, "T8 PostgreSQL returns only completion or continuation versions for 205 markers")
    _check(identities == [(source_id, key) for key in expected], "T8 every target row occurs once, in order, with no rows from either other source")
    _check(
        [query["order_by"] for query in queries] == [[["scope_key", "asc"], ["id", "asc"]]] * 3,
        "T8 PostgreSQL reads three pages ordered by scope key then cursor id",
    )


def _poll_line(event_id: str, session_id: str, *, codex: bool) -> str:
    if not codex:
        return _line(event_id, session_id)
    return (
        json.dumps(
            {
                "timestamp": "2026-01-01T12:00:00Z",
                "type": "response_item",
                "payload": {"type": "function_call", "name": "fixture_tool", "call_id": event_id, "arguments": "{}"},
            }
        )
        + "\n"
    )


def _poll_file(root: Path, session_id: str, event_ids: list[str], *, codex: bool) -> Path:
    events = (_poll_line(event, session_id, codex=codex) for event in event_ids)
    if codex:
        path = root / "2026/01/01" / f"rollout-{session_id}.jsonl"
        header = json.dumps(_codex_fixture()._basic_rollout_lines(session_id)[0]) + "\n"
    else:
        path = root / "-synthetic-project" / f"{session_id}.jsonl"
        header = ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + "".join(events), encoding="utf-8")
    return path


def test_t9_regular_short_tail(*, codex: bool) -> None:
    label = "T9 Codex" if codex else "T9 Claude"
    with tempfile.TemporaryDirectory(prefix="poll_short_tail_") as scratch:
        root = Path(scratch) / "sessions"
        path = _poll_file(root, _SID, ["e1", "e2"], codex=codex)
        threshold = path.stat().st_size
        poller = _Poller(root, codex=codex)
        assert poller.poll() == 2
        cursor = poller.cursor(path.stem)
        assert cursor is not None and CONTINUATION in cursor
        assert ("line_offset" if codex else "byte_offset") in cursor
        with path.open("a", encoding="utf-8") as transcript:
            transcript.write(_poll_line("e3", _SID, codex=codex))
        assert 0 < path.stat().st_size - threshold <= threshold

        with patch.object(filesystem_poll, "OVERSIZED_SESSION_BYTES", threshold):
            _check(poller.poll() == 1 and poller.lookups == ["e3"], f"{label} the regular visit reads only the short unread tail")
            _check(poller.event_ids() == ["e1", "e2", "e3"], f"{label} each event is persisted once")

            inode = path.stat().st_ino
            replacement = _poll_file(root, _transcript_key(98), ["r1", "r2", "r3"], codex=codex)
            os.replace(replacement, path)
            assert path.stat().st_ino != inode and path.stat().st_size > threshold
            _check(poller.poll() == 0 and not poller.lookups, f"{label} a new inode defers the entire oversized replacement")


def _stored_event_ids(state: StubStateService) -> list[object]:
    return [write.record["vendor_event_id"] for write in state.upserts if write.table == TABLE_EVENT]


def test_t10_oversized_turn_after_caught_up(*, codex: bool) -> None:
    label = "T10 Codex" if codex else "T10 Claude"
    offset_key = "line_offset" if codex else "byte_offset"
    with tempfile.TemporaryDirectory(prefix="poll_oversized_turn_") as scratch:
        root = Path(scratch) / "sessions"
        large = _poll_file(root, _SID, ["b0"], codex=codex)
        threshold = large.stat().st_size
        importer, repo, state = runtime.runtime_importer(_file_plugin(root, codex=codex), str(root))
        discovery_key = (_SOURCE, CursorScope.DISCOVERY, None)
        with patch.object(filesystem_poll, "OVERSIZED_SESSION_BYTES", threshold), patch.object(importer_module, "OVERSIZED_SESSION_BYTES", threshold):
            assert importer.poll_once().events_persisted == 1
            caught_up = dict(repo.cursors[discovery_key])
            assert caught_up["state"] == "caught_up"
            cursor = repo.cursors[_SOURCE, CursorScope.EVENT_READ, large.stem]
            assert COMPLETED in cursor and offset_key in cursor
            with large.open("a", encoding="utf-8") as transcript:
                transcript.write(_poll_line("b1", _SID, codex=codex))
            assert 0 < large.stat().st_size - threshold <= threshold
            importer.poll_one_oversized()
            _check(_stored_event_ids(state) == ["b0"], f"{label} the oversized worker leaves a short tail for the regular visit")

            with large.open("a", encoding="utf-8") as transcript:
                transcript.writelines(_poll_line(event, _SID, codex=codex) for event in ("b2", "b3", "b4"))
            assert large.stat().st_size - threshold > threshold
            regular = _poll_file(root, _transcript_key(99), ["r0"], codex=codex)
            assert regular.stat().st_size <= threshold
            os.utime(regular, ns=(large.stat().st_mtime_ns + 1, large.stat().st_mtime_ns + 1))

            importer.poll_one_oversized()
            expected = ["b0", "b1", "b2", "b3", "b4"]
            _check(_stored_event_ids(state) == expected, f"{label} the oversized visit imports the large tail while the regular file waits")
            _check(repo.cursors[discovery_key] == caught_up, f"{label} the oversized visit preserves the caught-up discovery cursor")
            result = importer.poll_once()
            observed = (result.events_persisted, _stored_event_ids(state))
            _check(observed == (1, [*expected, "r0"]), f"{label} the following regular visit imports the waiting file once")


def main() -> int:
    test_t1_prepare_continuation()
    test_t2_checkpoint_keys()
    if runtime._plugin_present(_CLAUDE):
        test_t3_safety_case()
        test_t4_offset_beyond_end()
        test_t5_unchanged_cursor_queries(50, old_device=False)
        test_t5_unchanged_cursor_queries(500, old_device=False)
        test_t5_unchanged_cursor_queries(50, old_device=True)
        test_t6_invalidate_checkpointed_key()
        test_t9_regular_short_tail(codex=False)
        test_t10_oversized_turn_after_caught_up(codex=False)
    if runtime._plugin_present(_CODEX):
        test_t9_regular_short_tail(codex=True)
        test_t10_oversized_turn_after_caught_up(codex=True)
    if runtime._plugin_present(_TASKS):
        test_t7_rebuild_task_fingerprint_once()
    if os.environ.get(MANIFEST_ENV):
        test_t8_postgres_cursor_pages()
    else:
        print(f"  SKIP  T8 needs {MANIFEST_ENV}; use quality_gates/provision_test_pg.py --exec")
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
