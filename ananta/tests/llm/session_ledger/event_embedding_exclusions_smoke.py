#!/usr/bin/env python3
"""Smoke: the ledger's event-embedding writer skips vendor-injected lines and recorded boilerplate texts.

prb_9046eec0 / prb_9ba76d90 (Change chg_1f2dd3ec, plan A1): 51.6% of the 1.73M stored event vectors were exact
copies, almost all injected boilerplate. The writer (the drain and ``embed_event``) now refuses (a) a Claude user
line the vendor itself declares injected and (b) an event whose text is on the exclusion map the operator records under
the KV key ``event_embedding_text_exclusions_v1``, so the drain does not bring back a vector the clean-up removed.

T1 vendor lines: the parser marks a user line with isMeta and no origin kind, and a task-notification line, with
   payload subtype ``vendor_injected`` and their origin kind; channel, peer, human and plain lines, and assistant
   lines, carry no marker.
T2 predicate: a ``vendor_injected`` event is not embeddable; ``reasoning`` still is not; ``worklog`` still is.
T3 map, remove all: a text hash mapped to null is never embedded; its twin with other text is.
T4 map, keep one: a text hash mapped to an event id embeds only that event.
T5 three states of the map read: absent = nothing excluded; a failed read halts the drain fire (cursor kept, no
   text embedded, one log line naming the read); a malformed value = nothing excluded plus one warning; bad entries
   are ignored with one warning per load while the others apply; a kept id naming no row excludes every copy.
T6 drain: the map is read once per fire; a page of five with two mapped and one vendor-injected embeds two, and a
   reconciliation sweep over the same page embeds nothing (the excluded events have no vector and stay without).
T7, the chain from a real vendor line through normalize and the store to the writer's decision, is in the source
plugin's smoke (plugins/claude_code_filesystem_session_source_plugin/tests), because the plugin may import core.

The map key is pinned below as a literal on purpose: it is the contract the operator writes to.
Offline: the stub state service's in-memory KV store, the stub embedder and vector service of event_embeddings_smoke.

Run:
    .venv/bin/python3 ananta/tests/llm/session_ledger/event_embedding_exclusions_smoke.py
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "tests" / "llm" / "session_ledger"))

from _stub_state_service import StubStateService  # noqa: E402
from ananta.llm.session_ledger.event_embedding_exclusions import EventEmbeddingExclusions, content_text_hash, decode_exclusions  # noqa: E402
from ananta.llm.session_ledger.event_embeddings import _RECONCILE_EVERY_FIRES, EventEmbeddingWriter, is_embeddable_event  # noqa: E402
from ananta.llm.session_ledger.vendor.claude_code import parse_line  # noqa: E402
from event_embeddings_smoke import _DrainRepo, _event_row, _StubEmbeddingService, _StubVectorService  # noqa: E402  # pyright: ignore[reportMissingImports]

_KV_NAMESPACE = "session_ledger"
_MAP_KEY = "event_embedding_text_exclusions_v1"
_INJECTED = {"subtype": "vendor_injected", "origin_kind": "meta"}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _MapState(StubStateService):
    """The stub KV store, counting reads of the exclusion map key and failing them on demand."""

    def __init__(self) -> None:
        super().__init__()
        self.map_reads = 0
        self.fail_map_read = False

    def get_key_value(self, namespace: str, key: str, scope: str = "GLOBAL") -> dict[str, Any]:
        if key == _MAP_KEY:
            self.map_reads += 1
            if self.fail_map_read:
                return {"action_status": "failed", "data": {}, "actions": [], "error": {"code": "kv.get_failed", "message": "stub KV outage"}, "timestamp": ""}
        return super().get_key_value(namespace, key, scope)


class _World:
    """One writer over a fixed corpus, with the stub KV store, embedder and vector store it runs against."""

    def __init__(self, rows: list[dict[str, Any]], exclusion_map: object = None) -> None:
        self.state = _MapState()
        if exclusion_map is not None:
            self.state.set_key_value(_KV_NAMESPACE, _MAP_KEY, exclusion_map)
        self.repo = _DrainRepo(self.state, rows)
        self.embedder = _StubEmbeddingService()
        self.vectors = _StubVectorService()
        self.vectors.missing_all = False
        self.writer = EventEmbeddingWriter(repository=self.repo, embedding_service=self.embedder, vector_service=self.vectors)  # pyright: ignore[reportArgumentType]

    def embedded_texts(self) -> list[str]:
        return [text for batch in self.embedder.batches for text in batch]

    def stored_ids(self) -> list[str]:
        return [str(record["external_id"]) for call in self.vectors.store_calls for record in call["vectors"]]


def _map(entries: dict[str, object]) -> dict[str, object]:
    return {"entries": entries, "recorded_at": "2026-12-02T06:00:00+00:00", "reason": "smoke"}


def _row(row_id: str, text: str, hour: int, content_json: dict[str, Any] | None = None) -> dict[str, Any]:
    """An embeddable user MESSAGE row; old arrival times keep the drain's duty-cycle pacer idle (no sleeps)."""
    return _event_row(row_id=row_id, role="user", content_text=text, content_json=content_json, imported_at=f"2026-07-06T{hour:02d}:00:00")


class _Captured(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextmanager
def _warnings() -> Generator[list[logging.LogRecord]]:
    """Every WARNING-or-worse record the ledger logs inside the block."""
    handler = _Captured()
    target = logging.getLogger("ananta.llm.session_ledger")
    target.addHandler(handler)
    try:
        yield handler.records
    finally:
        target.removeHandler(handler)


def _naming_the_map(records: list[logging.LogRecord]) -> list[str]:
    return [record.getMessage() for record in records if _MAP_KEY in record.getMessage()]


def _user_line(**fields: object) -> str:
    """One real Claude Code ``type=user`` line; ``fields`` adds or replaces top-level keys (isMeta, origin)."""
    line: dict[str, object] = {
        "parentUuid": None,
        "type": "user",
        "message": {"role": "user", "content": "line text"},
        "uuid": "u-0001",
        "timestamp": "2026-12-01T10:00:00.000Z",
        "cwd": "/Users/alice/Workspace/example",
        "sessionId": "s-0001",
        "version": "2.1.334",
    }
    line.update(fields)
    return json.dumps(line)


def _marker(line: str) -> tuple[object, object]:
    payload = parse_line(line)[0].payload
    return payload.get("subtype"), payload.get("origin_kind")


class VendorLinesT1(unittest.TestCase):
    def test_injected_user_lines_are_marked(self) -> None:
        self.assertEqual(_marker(_user_line(isMeta=True)), ("vendor_injected", "meta"), "isMeta with no origin is vendor-injected")
        self.assertEqual(_marker(_user_line(origin={"kind": "task-notification"})), ("vendor_injected", "task-notification"))
        list_content = _user_line(isMeta=True, message={"role": "user", "content": [{"type": "text", "text": "<system-reminder>x</system-reminder>"}]})
        self.assertEqual(_marker(list_content), ("vendor_injected", "meta"), "the list-content caller is marked too")

    def test_other_shapes_are_not_marked(self) -> None:
        for fields in ({"isMeta": True, "origin": {"kind": "channel"}}, {"isMeta": True, "origin": {"kind": "peer"}}, {"origin": {"kind": "human"}}, {}):
            with self.subTest(fields=fields):
                self.assertEqual(_marker(_user_line(**fields)), (None, None))
        assistant = _user_line(type="assistant", isMeta=True, message={"role": "assistant", "content": [{"type": "text", "text": "an answer"}]})
        self.assertEqual(_marker(assistant), (None, None), "an assistant line never carries the marker")


class PredicateT2(unittest.TestCase):
    def test_vendor_injected_is_not_embeddable(self) -> None:
        self.assertFalse(is_embeddable_event(_row("evt_i", "a reminder", 1, _INJECTED)), "a vendor_injected event is not embeddable")
        self.assertFalse(is_embeddable_event(_row("evt_r", "thinking", 1, {"subtype": "reasoning"})), "reasoning is still not embeddable")
        self.assertTrue(is_embeddable_event(_row("evt_w", "narration", 1, {"subtype": "worklog"})), "worklog is still embeddable")


class MapRemoveAllT3(unittest.TestCase):
    def test_mapped_text_is_never_embedded(self) -> None:
        world = _World([_row("evt_a", "boilerplate", 1), _row("evt_b", "real content", 2)], _map({_sha("boilerplate"): None}))
        outcome = world.writer.embed_missing_events(batch_limit=10, page_size=10)
        self.assertEqual(world.embedded_texts(), ["real content"], "the mapped text is not embedded; its twin with other text is")
        self.assertEqual(outcome["events_skipped_filtered"], 1)
        with self.assertRaises(ValueError, msg="a direct embed_event of the mapped text is refused"):
            world.writer.embed_event(_row("evt_a", "boilerplate", 1))
        exclusions = world.repo.get_event_embedding_exclusions()
        self.assertFalse(is_embeddable_event(_row("evt_a", "boilerplate", 1), exclusions), "the mapped event is not embeddable")
        self.assertTrue(is_embeddable_event(_row("evt_b", "real content", 2), exclusions), "its twin with other text is")
        self.assertTrue(is_embeddable_event(_row("evt_a", "boilerplate", 1)), "omitting the map embeds the mapped text, as documented")


class MapKeepOneT4(unittest.TestCase):
    def test_only_the_kept_event_is_embedded(self) -> None:
        world = _World([_row("evt_keep", "boilerplate", 1), _row("evt_copy", "boilerplate", 2)], _map({_sha("boilerplate"): "evt_keep"}))
        world.writer.embed_missing_events(batch_limit=10, page_size=10)
        self.assertEqual(world.stored_ids(), ["evt_keep:0"], "only the kept event is embedded")
        with self.assertRaises(ValueError, msg="a direct embed_event of a copy is refused"):
            world.writer.embed_event(_row("evt_copy", "boilerplate", 2))

    def test_the_map_decision_and_its_hash(self) -> None:
        self.assertEqual(content_text_hash("boilerplate ✓"), _sha("boilerplate ✓"), "the map key is the SHA-256 of the UTF-8 content_text, lower-case hex")
        exclusions = decode_exclusions(_map({content_text_hash("boilerplate"): "evt_keep"}))
        self.assertFalse(exclusions.excludes(_row("evt_keep", "boilerplate", 1)), "the kept event is not excluded")
        self.assertTrue(exclusions.excludes(_row("evt_copy", "boilerplate", 2)), "a copy with another id is")
        self.assertFalse(exclusions.excludes(_row("evt_other", "other text", 3)), "a text off the map is not")


class MapReadStatesT5(unittest.TestCase):
    def test_absent_key_excludes_nothing(self) -> None:
        world = _World([_row("evt_a", "boilerplate", 1), _row("evt_b", "real content", 2)])
        world.writer.embed_missing_events(batch_limit=10, page_size=10)
        self.assertEqual(sorted(world.embedded_texts()), ["boilerplate", "real content"])
        self.assertEqual(world.repo.get_event_embedding_exclusions(), EventEmbeddingExclusions(), "the absent key reads as the empty map")

    def test_failed_read_halts_the_fire(self) -> None:
        world = _World([_row("evt_a", "boilerplate", 1), _row("evt_b", "real content", 2)])
        world.repo.set_event_embed_cursor("2026-07-06T00:00:00")
        world.state.fail_map_read = True
        with _warnings() as records:
            outcome = world.writer.drain_missing_events(page_size=10)
        self.assertEqual(world.embedded_texts(), [], "the embedder is called for no text")
        self.assertTrue(outcome["halted_on_error"], "the fire halts through the drain's own handler")
        self.assertEqual(outcome["events_failed"], 0, "the failure is not swallowed as a per-event skip")
        self.assertEqual(world.repo.get_event_embed_cursor(), "2026-07-06T00:00:00", "the cursor is kept")
        self.assertEqual(len(_naming_the_map(records)), 1, f"exactly one log line names the failed read: {_naming_the_map(records)}")

    def test_malformed_value_excludes_nothing_with_one_warning(self) -> None:
        for value in ("not a map", {"entries": ["not", "a", "dict"]}):
            with self.subTest(value=value):
                world = _World([_row("evt_a", "boilerplate", 1)], value)
                with _warnings() as records:
                    world.writer.embed_missing_events(batch_limit=10, page_size=10)
                self.assertEqual(world.embedded_texts(), ["boilerplate"], "a malformed map excludes nothing")
                self.assertEqual(len(_naming_the_map(records)), 1, f"exactly one warning names the key: {_naming_the_map(records)}")

    def test_bad_entries_are_ignored_and_the_rest_apply(self) -> None:
        entries: dict[str, object] = {_sha("numbered"): 5, "NOT-A-SHA256": None, _sha("boilerplate"): None}
        world = _World([_row("evt_n", "numbered", 1), _row("evt_b", "boilerplate", 2)], _map(entries))
        with _warnings() as records:
            world.writer.embed_missing_events(batch_limit=10, page_size=10)
            world.writer.embed_missing_events(batch_limit=10, page_size=10)
        self.assertEqual(world.embedded_texts(), ["numbered"], "the ignored entry excludes nothing; the valid one still applies")
        self.assertEqual(len(_naming_the_map(records)), 2, f"one warning per load: {_naming_the_map(records)}")

    def test_kept_id_naming_no_row_excludes_every_copy(self) -> None:
        world = _World([_row("evt_c1", "boilerplate", 1), _row("evt_c2", "boilerplate", 2)], _map({_sha("boilerplate"): "evt_gone"}))
        world.writer.embed_missing_events(batch_limit=10, page_size=10)
        self.assertEqual(world.embedded_texts(), [])


class DrainT6(unittest.TestCase):
    def test_drain_reads_the_map_once_per_fire_and_never_brings_back_an_excluded_vector(self) -> None:
        rows = [
            _row("evt_1", "plain one", 1),
            _row("evt_2", "wake nudge", 2),
            _row("evt_3", "hook envelope", 3),
            _row("evt_4", "a reminder", 4, _INJECTED),
            _row("evt_5", "plain two", 5),
        ]
        world = _World(rows, _map({_sha("wake nudge"): None, _sha("hook envelope"): None}))
        outcome = world.writer.drain_missing_events(page_size=2)
        self.assertEqual(world.embedded_texts(), ["plain one", "plain two"], "the embedder is called for the two plain texts only")
        self.assertEqual((outcome["events_embedded"], outcome["events_skipped_filtered"]), (2, 3))
        self.assertEqual(world.stored_ids(), ["evt_1:0", "evt_5:0"])
        self.assertEqual(world.state.map_reads, 1, "the map is read once for the whole fire (three pages), not per page or per event")
        world.state.set_key_value(_KV_NAMESPACE, "event_embed_drain_fires", str(_RECONCILE_EVERY_FIRES - 1))
        again = world.writer.drain_missing_events(page_size=2)
        self.assertTrue(again["reconcile"], "the second fire is a reconciliation sweep over the same page")
        self.assertEqual(world.embedded_texts(), ["plain one", "plain two"], "the sweep embeds nothing: the excluded events stay without a vector")
        self.assertEqual(world.state.map_reads, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
