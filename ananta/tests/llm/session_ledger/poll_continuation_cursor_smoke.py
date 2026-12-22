#!/usr/bin/env python3
"""Smoke test: a transcript that grew during its read continues from its offset.

A file that grows while the importer reads it gets no completed version, so the
next cycle used to replay it from byte 0 and look up every stored event again.
The event cursor now also records the selection-time file version under a
separate continuation key, used only to choose continue-versus-replay.

* T1 ``prepare_poll_event_cursor`` continues on a continuation key only when
  the file is an append-continuation (same path, device and inode; size not
  smaller, and an equal size needs an equal mtime); otherwise it replays.
* T2 ``_checkpoint_session`` writes the continuation key only for a finished
  read of a file version without a fingerprint, and ``_vendor_cursor`` strips
  both reserved keys before a parser sees the cursor.
* T3 safety case through the real Claude adapter and importer: an appended
  event is looked up and imported exactly once; a replaced file (new inode) and
  a file shrunk in place are replayed from byte 0 with no event lost or doubled.
* T4 the Claude adapter restarts at byte 0, with a warning, when the stored
  offset lies beyond the end of the file.

Run:
    .venv/bin/python3 ananta/tests/llm/session_ledger/poll_continuation_cursor_smoke.py
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "tests" / "llm" / "session_ledger"))

import importer_smoke as runtime  # noqa: E402  # pyright: ignore[reportMissingImports]
from ananta.interfaces.llm_session_source_interface import PullingSourceMixin  # noqa: E402
from ananta.llm.session_ledger import poll_budget  # noqa: E402
from ananta.llm.session_ledger.filesystem_poll import FilesystemPollingMixin  # noqa: E402
from ananta.llm.session_ledger.importer import (  # noqa: E402
    SessionLedgerImporter,
    _checkpoint_session,  # pyright: ignore[reportPrivateUsage]
    _vendor_cursor,  # pyright: ignore[reportPrivateUsage]
)
from ananta.llm.session_ledger.lease import LeaseHeartbeat  # noqa: E402
from ananta.llm.session_ledger.repository import SourceRow  # noqa: E402
from ananta.llm.session_ledger.types import (  # noqa: E402
    CursorScope,
    ExternalSessionRef,
    IngestSourceKind,
    PollDiscoveryProgress,
    PollSessionRef,
    RawSessionEvent,
)

COMPLETED = "_poll_completed_version"
CONTINUATION = "_poll_continuation_version"
_SOURCE = "runtime-source"
_SID = "00000000-0000-0000-0000-00000000c0de"
# The Claude adapter is loaded through the runtime harness only when its tree is
# present, so a seed that ships this smoke without that adapter skips T3 and T4.
_CLAUDE = "claude_code_filesystem_session_source_plugin"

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
        ("larger size on the same file continues", _file_ref("p/a.jsonl", 1, 7, 150, 6), stored, True),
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


def _line(uuid: str) -> str:
    line = cast(dict[str, Any], _claude_fixture()._line_user_text())
    line["sessionId"] = _SID
    line["uuid"] = uuid
    return json.dumps(line) + "\n"


class _Poller:
    """One durable repository across polls; each poll gets a fresh adapter."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo: Any = None
        self.state: Any = None
        self.lookups: list[str] = []

    def poll(self) -> int:
        plugin = _claude_plugin()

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

    def cursor(self) -> dict[str, object] | None:
        return self.repo.cursors.get((_SOURCE, CursorScope.EVENT_READ, _SID))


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


def main() -> int:
    test_t1_prepare_continuation()
    test_t2_checkpoint_keys()
    if runtime._plugin_present(_CLAUDE):
        test_t3_safety_case()
        test_t4_offset_beyond_end()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
