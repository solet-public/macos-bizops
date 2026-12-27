#!/usr/bin/env python3
"""Smoke: old conversations go only on request, as a whole, and do not come back by themselves.

Runs on a private PostgreSQL with the real importer, reading session files the test writes:
    .venv/bin/python3 quality_gates/provision_test_pg.py --exec .venv/bin/python3 ananta/tests/llm/session_ledger/old_conversations_smoke.py
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT), str(ROOT / "ananta" / "src"), *(str(ROOT / "plugins" / name / "src") for name in ("default_blob_storage_plugin", "postgres_state_management_plugin"))]

from ananta.core.actions.registered_operations import REGISTERED_JOB_OPERATIONS  # noqa: E402
from ananta.core.services.call_context import CallContext  # noqa: E402
from ananta.interfaces.llm_session_source_interface import LLMSessionSourceInterface, PullingSourceMixin  # noqa: E402
from ananta.llm.session_ledger.event_embeddings import event_chunk_external_id  # noqa: E402
from ananta.llm.session_ledger.importer import LedgerPollError  # noqa: E402
from ananta.llm.session_ledger.root_uri import root_uri_to_path  # noqa: E402
from ananta.llm.session_ledger.schema import EVENT_VECTOR_NAMESPACE, SUMMARY_VECTOR_NAMESPACE, get_session_ledger_schema  # noqa: E402
from ananta.llm.session_ledger.types import (  # noqa: E402
    EventType,
    ExternalSessionRef,
    IngestMode,
    IngestSourceKind,
    MessageRole,
    NormalizedSessionEvent,
    RawSessionEvent,
    SessionSourceDescriptor,
    SourceVendor,
)
from ananta.services.schema_manager import SchemaManager  # noqa: E402
from ananta.services.session_ledger_service import old_conversations  # noqa: E402
from ananta.services.session_ledger_service.enforcement import LedgerAuthorizationError  # noqa: E402
from ananta.services.session_ledger_service.service import SessionLedgerService  # noqa: E402

from default_blob_storage_plugin.providers.filesystem_provider import FilesystemProvider  # noqa: E402
from default_blob_storage_plugin.schema import get_blob_storage_schema  # noqa: E402
from quality_gates.private_test_pg import MANIFEST_ENV, ledger_fixture, skip_fixture  # noqa: E402

NOW = datetime.now(UTC)
OPERATOR = CallContext.for_operator()
TABLES = ("session", "event", "tool_call", "summary", "session_source_kind")
_failed: list[str] = []


def _check(condition: bool, label: str) -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        _failed.append(label)


class _Vectors:
    """The search entries as a set of (namespace, external id)."""

    def __init__(self) -> None:
        self.held: set[tuple[str, str]] = set()
        self.down = False

    def delete_by_external_ids(self, namespace: str, external_ids: list[str]) -> dict[str, Any]:
        if self.down:
            return {"action_status": "error", "error": "planted"}
        self.held -= {(namespace, external_id) for external_id in external_ids}
        return {"action_status": "completed"}


class _FileSource(LLMSessionSourceInterface, PullingSourceMixin):
    """One session per file, one event per line; the event cursor counts the lines read.

    No source plugin is used: this test ships to seeds that carry none.
    """

    def describe(self) -> SessionSourceDescriptor:
        return SessionSourceDescriptor(source_kind=IngestSourceKind.CLAUDE_CODE_LOCAL, vendor=SourceVendor.CLAUDE_CODE, supported_modes=(IngestMode.PULLING,))

    def discover_sessions(self, root_uri: str, cursor_payload: dict[str, object] | None) -> Iterator[ExternalSessionRef]:
        for path in sorted(root_uri_to_path(root_uri).glob("*.jsonl")):
            first = json.loads(path.read_text().splitlines()[0])
            yield ExternalSessionRef(external_session_id=path.stem, vendor_session_label=None, project_path=None, first_seen_at=datetime.fromisoformat(first["at"]))

    def read_events(self, root_uri: str, session: ExternalSessionRef, cursor_payload: dict[str, object] | None) -> Iterator[RawSessionEvent]:
        read = int(str((cursor_payload or {}).get("lines", 0)))
        for number, line in enumerate((root_uri_to_path(root_uri) / f"{session.external_session_id}.jsonl").read_text().splitlines(), start=1):
            if number > read:
                entry = json.loads(line)
                yield RawSessionEvent(external_session_id=session.external_session_id, payload={**entry, "line": number}, event_at=datetime.fromisoformat(entry["at"]), vendor_event_id=entry["id"], vendor_parent_event_id=None)

    def normalize(self, raw: RawSessionEvent) -> NormalizedSessionEvent:
        text = raw.payload.get("text")
        return NormalizedSessionEvent(
            external_session_id=raw.external_session_id,
            event_type=EventType.TOOL_CALL if text is None else EventType.MESSAGE,
            role=None if text is None else MessageRole.USER,
            content_text=text,
            content_json={"tool_name": "Read", "tool_use_id": raw.vendor_event_id, "input": {}} if text is None else None,
            event_at=raw.event_at,
            vendor_event_id=raw.vendor_event_id,
            vendor_parent_event_id=None,
            attachment_blob_upload=None,
            attachment_mime_type=None,
            attachment_filename=None,
        )

    def session_discovery_cursor(self, root_uri: str, last_seen: ExternalSessionRef | None) -> dict[str, object]:
        return {}

    def event_read_cursor(self, root_uri: str, session: ExternalSessionRef, last_event: RawSessionEvent | None) -> dict[str, object]:
        return {} if last_event is None else {"lines": last_event.payload["line"]}


class _World:
    def __init__(self, fixture: Any) -> None:
        self.state = fixture.state
        self.folder = fixture.app_home / "projects"
        self.archive = fixture.app_home / "archive"
        self.vectors = _Vectors()
        self.blobs = FilesystemProvider(str(fixture.app_home), {})
        self.blobs.set_state_service(fixture.state)
        self.service = SessionLedgerService(
            state_service=fixture.state,
            blob_storage_service=cast(Any, self.blobs),
            plugin_manager=cast(Any, SimpleNamespace(plugins={"files": _FileSource()})),
            embedding_service=cast(Any, object()),
            vector_service=cast(Any, self.vectors),
            history_archive=self.archive,
        )
        self.folder.mkdir()
        self.source = self.service._repository.insert_source(source_kind=IngestSourceKind.CLAUDE_CODE_LOCAL, root_uri=str(self.folder), account_label="test", config={})

    def say(self, name: str, days: float, *texts: str) -> None:
        """Append one line per text, and one for a tool call, ``days`` ago."""
        when = NOW - timedelta(days=days)
        with (self.folder / f"{name}.jsonl").open("a") as handle:
            for number, text in enumerate((*texts, None)):
                stamp = (when + timedelta(seconds=number)).isoformat()
                handle.write(json.dumps({"id": str(uuid4()), "at": stamp, "text": text}) + "\n")

    def poll(self) -> None:
        self.service.poll_source(self.source)

    def rows(self, table: str, **filters: Any) -> list[dict[str, Any]]:
        return list(self.state.query_ordered("session_ledger", {"table": table, "filters": filters, "order_by": [["created_at", "asc"], ["id", "asc"]], "limit": 100})["data"]["records"])

    def sizes(self) -> dict[str, int]:
        return {table: self.state.count("session_ledger", {"table": table, "filters": {}})["data"]["result"]["value"] for table in TABLES}

    def names(self) -> set[str]:
        return {str(row["external_session_id"]) for row in self.rows("session")}

    def index(self) -> None:
        """Search entries for every message, and one summary per conversation."""
        self.vectors.held = {(EVENT_VECTOR_NAMESPACE, event_chunk_external_id(str(row["id"]), number)) for row in self.rows("event", event_type=EventType.MESSAGE.value) for number in (0, 15)}
        for row in self.rows("session"):
            if not self.rows("summary", session_id=row["id"]):
                result = self.state.write_state("session_ledger", {"table": "summary", "record": {"session_id": row["id"], "chunk_index": 0, "summary_text": "s", "embedding_vector_id": f"{row['id']}:0", "generated_at": NOW, "generated_by_client_id": "test"}})
                assert result["action_status"] == "completed", result
            self.vectors.held.add((SUMMARY_VECTOR_NAMESPACE, f"{row['id']}:0"))

    def delete(self, days: int | None = 90, confirm: bool = True) -> dict[str, Any]:
        return self.service.delete_old_conversations(days, confirm, call_context=OPERATOR)

    def texts(self) -> int:
        return sum(1 for path in self.blobs.blobs_dir.iterdir() if path.is_file() and not path.name.startswith("."))

    def age_texts(self) -> None:
        """A text younger than an hour is never removed; make these older."""
        result = self.state.update_state("default_blob_storage_plugin", {"table": "metadata", "filters": {"plugin_namespace": "session_ledger"}}, {"created_at": NOW - timedelta(hours=2)})
        assert result["action_status"] == "completed", result


def _world(fixture: Any) -> _World:
    schemas = SchemaManager(fixture.state, fixture.plugin)  # type: ignore[arg-type]
    schemas.initialize_schemas([get_session_ledger_schema(), get_blob_storage_schema()])
    fixture.state.fields.set_schema_manager(schemas)
    return _World(fixture)


def _case_only_on_request(world: _World) -> None:
    shared, own = "shared " * 20000, "own " * 30000
    world.say("old", 200, "hello", shared, own)
    world.say("young", 10, "hello", shared)
    world.say("long-running", 200, "first")
    world.say("long-running", 5, "last")
    world.poll()
    world.index()
    world.age_texts()
    before, entries = world.sizes(), set(world.vectors.held)
    _check(world.names() == {"old", "young", "long-running"} and world.texts() == 2 and len(entries) == 17, "three conversations, two long texts, seven messages in the search")
    _check(world.delete(days=None) == {"status": "keeps_everything"}, "without a number of days everything stays")
    counted = world.delete(confirm=False)
    _check((counted["status"], counted["conversations"], counted["events"], counted["counted_all"]) == ("preview", 1, 4, True), "the count names one conversation with four events")
    _check(world.sizes() == before and world.vectors.held == entries and world.texts() == 2, "counting changes nothing")
    try:
        world.delete(confirm=cast(Any, "false"))
        _check(False, "a confirm that is not a boolean is refused")
    except TypeError:
        _check(world.sizes() == before and world.vectors.held == entries, "a confirm that is not a boolean is refused")
    for days in (0, -1, True, 1.5):
        try:
            world.delete(days=cast(Any, days))
            _check(False, f"{days!r} days is refused")
        except ValueError:
            _check(world.sizes() == before, f"{days!r} days is refused")
    try:
        world.service.delete_old_conversations(90, True, call_context=CallContext.for_external("someone"))
        _check(False, "only the operator may call it")
    except LedgerAuthorizationError:
        _check(world.sizes() == before, "only the operator may call it")


def _case_a_failure_loses_no_entry(world: _World) -> None:
    before = world.sizes()
    world.vectors.down = True
    try:
        world.delete()
        _check(False, "a failed search delete stops the run")
    except RuntimeError:
        _check(world.sizes() == before, "a failed search delete stops the run before its events go")
    world.vectors.down = False
    world.poll()
    _check(world.sizes() == before, "and the source can be read again")


def _case_the_old_one_goes_whole(world: _World) -> None:
    old = next(str(row["id"]) for row in world.rows("session", external_session_id="old"))
    done = world.delete()
    _check((done["status"], done["conversations"], done["events"], done["texts"]) == ("done", 1, 4, 1), "one conversation, its four events and its own long text go")
    _check(world.names() == {"young", "long-running"} and world.texts() == 1, "the others stay, with the text the old one shared")
    _check(all(not world.rows(table, session_id=old) for table in ("event", "tool_call", "summary")) and not world.rows("session_source_kind", canonical_session_id=old), "nothing of it is left in any table")
    kept = {str(row["id"]) for table in ("event", "session") for row in world.rows(table)}
    _check(len(world.vectors.held) == 2 * len(world.rows("event", event_type=EventType.MESSAGE.value)) + 2 and all(name.rpartition(":")[0] in kept for _, name in world.vectors.held), "its search entries are gone, the others are there")


def _case_it_does_not_come_back(world: _World) -> None:
    before = world.sizes()
    world.poll()
    _check(world.sizes() == before, "the unchanged file is not imported again")
    world.say("old", 0.01, "I am back")
    world.poll()
    again = world.rows("session", external_session_id="old")
    _check(len(again) == 1 and len(world.rows("event", session_id=again[0]["id"])) == 2, "continued later, it starts with the new events only")
    world.service._repository.reset_source_cursor(world.source)
    world.poll()
    _check(len(world.rows("event", session_id=again[0]["id"])) == 6, "after a cursor reset the old events come back from the file")
    _check(world.delete()["conversations"] == 0 and len(world.rows("event", session_id=again[0]["id"])) == 6, "and stay, because the conversation goes on")


def _case_rows_of_other_sources(world: _World) -> None:
    repository = world.service._repository
    other = repository.insert_source(source_kind=IngestSourceKind.CLAUDE_CODE_HISTORY, root_uri="history", account_label="test", config={})
    world.say("twice", 150, "hello")
    world.poll()

    def second(days: float) -> str:
        when = NOW - timedelta(days=days)
        return str(repository.upsert_session(source_id=other, external_session_id="twice", vendor=SourceVendor.CLAUDE_CODE, source_kind=IngestSourceKind.CLAUDE_CODE_HISTORY, vendor_session_label=None, project_path=None, first_event_at=when, last_event_at=when))

    added = second(3)
    _check(world.delete()["conversations"] == 0 and len(world.rows("session", external_session_id="twice")) == 2, "a young row of another source keeps the whole conversation")
    world.state.update_state("session_ledger", {"table": "session", "filters": {"id": added}}, {"last_event_at": NOW - timedelta(days=140)})
    _check(world.delete()["conversations"] == 1 and "twice" not in world.names(), "with both rows old it goes, both rows")


def _case_in_steps(world: _World) -> None:
    for number in range(3):
        world.say(f"step-{number}", 300 - number, *("word" for _ in range(60)))
    world.poll()
    ticks = iter([0.0, 1.0, 100.0])
    first = old_conversations.OldConversations(world.service._repository, None, None, NOW - timedelta(days=90), clock=lambda: next(ticks)).delete()
    left = len({name for name in world.names() if name.startswith("step-")})
    _check(first["status"] == "goes_on" and first["conversations"] == 1 and left == 2, "when its time is up it stops, the oldest first")
    second = world.delete()
    _check(second["status"] == "done" and second["conversations"] == 2, "the next call goes on with the rest")


def _case_into_a_running_import(world: _World) -> None:
    world.say("running", 200, "hello")
    repository = type(world.service._repository)
    append = repository.append_event
    during: list[dict[str, Any]] = []

    def append_after_a_delete(self: Any, **arguments: Any) -> Any:
        if not during:
            during.append(world.delete())
        return append(self, **arguments)

    repository.append_event = append_after_a_delete  # type: ignore[method-assign]
    try:
        world.poll()
        ended = True
    except (LedgerPollError, RuntimeError):
        ended = False
    finally:
        repository.append_event = append  # type: ignore[method-assign]
    _check(bool(during) and during[0]["status"] == "goes_on" and during[0].get("being_read", 0) >= 1, "a run that falls into a running import leaves that conversation and says goes_on")
    held = {str(row["id"]) for row in world.rows("session")}
    _check(all(str(row["session_id"]) in held for row in world.rows("event")), "no event is left without its session row")
    _check(ended and "running" in world.names(), "and the import ends without an error")
    later = world.delete()
    _check((later["status"], later["conversations"], later["being_read"]) == ("done", 1, 0) and "running" not in world.names(), "a later run deletes it")


def _case_a_removed_source(world: _World) -> None:
    repository = world.service._repository
    gone = repository.insert_source(source_kind=IngestSourceKind.CLAUDE_CODE_HISTORY, root_uri="removed", account_label="test", config={})
    when = NOW - timedelta(days=200)
    repository.upsert_session(source_id=gone, external_session_id="orphaned", vendor=SourceVendor.CLAUDE_CODE, source_kind=IngestSourceKind.CLAUDE_CODE_HISTORY, vendor_session_label=None, project_path=None, first_event_at=when, last_event_at=when)
    result = world.state.update_state("session_ledger", {"table": "source", "filters": {"id": gone}}, {"is_deleted": 1})
    assert result["action_status"] == "completed", result
    _check(world.delete()["conversations"] == 1 and "orphaned" not in world.names(), "a conversation whose source was removed goes too")


def _case_archive(world: _World) -> None:
    world.say("archived", 400, "hello")
    world.poll()
    (world.archive / "receipts").mkdir(parents=True)
    _check(world.delete()["status"] == "kept_by_archive" and "archived" in world.names(), "a solet that keeps an archive deletes nothing here")


def _case_a_database_zone_off_utc(zone: str) -> None:
    os.environ["PGTZ"] = zone
    try:
        with ledger_fixture("ledger_ingest", schema="old_conversations_" + uuid4().hex[:12]) as fixture:
            world = _world(fixture)
            world.say("younger", 90 - 2 / 24, "hello")
            world.say("older", 90 + 2 / 24, "hello")
            world.poll()
            counted = world.delete(confirm=False)
            _check((counted["conversations"], counted["events"]) == (1, 2), f"{zone}: the count names the older conversation only")
            done = world.delete()
            _check((done["status"], done["conversations"], done["events"]) == ("done", 1, 2), f"{zone}: the older conversation goes")
            _check(world.names() == {"younger"}, f"{zone}: the younger conversation stays")
            _check((len(world.rows("session")), len(world.rows("event"))) == (1, 2), f"{zone}: its session row and two event rows are left")
    finally:
        os.environ.pop("PGTZ", None)


def main() -> int:
    print("=== old_conversations_smoke ===")
    _check("delete_old_conversations" in REGISTERED_JOB_OPERATIONS["session_ledger_service"], "the verb runs as a job")
    if not os.environ.get(MANIFEST_ENV):
        return skip_fixture()
    with ledger_fixture("ledger_ingest", schema="old_conversations_" + uuid4().hex[:12]) as fixture:
        world = _world(fixture)
        for case in (_case_only_on_request, _case_a_failure_loses_no_entry, _case_the_old_one_goes_whole, _case_it_does_not_come_back, _case_rows_of_other_sources, _case_into_a_running_import, _case_a_removed_source, _case_in_steps, _case_archive):
            case(world)
    for zone in ("Asia/Tokyo", "America/Los_Angeles"):
        _case_a_database_zone_off_utc(zone)
    print(f"\n{len(_failed)} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
