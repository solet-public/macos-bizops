#!/usr/bin/env python3
"""Offline smoke for ``populate_memory_vectors``: fill the new memory vector table from the active memories.

Problem prb_dc3ccd84, lane 2: the verb re-embeds every active memory into ``MEMORY_VECTOR_NAMESPACE``
(``memory_vectors__embeddings``) and removes the vectors of memories that are gone. It reads and writes
only that namespace, never ``VECTOR_NAMESPACE``. Removal needs no vector enumeration: the verb records
the ids it populates in the plugin's key-value store, and writes each batch's ids there before it
stores the batch, so every stored id is always recorded.

Fakes stand in for the vector service (one dict per namespace, every call recorded), the embedder
(a word budget and deterministic vectors) and the key-value store (values JSON round-tripped like
the real codec). Memory reads are patched, as in ``reindex_partial_failure_smoke.py``.

T1 a real run stores every active memory's vectors in the new namespace (a long memory in two
   segments) and makes no call of any kind on the old namespace.
T2 a dry run, also the default, reports the counts and writes nothing, not even the record.
T3 a second run embeds nothing and removes nothing.
T4 two memories added and one archived: the next run embeds the two and removes every segment of
   the archived one.
T5 a memory the embedder refuses is reported, the rest are stored, the run raises
   ``memory.populate_incomplete``, and a later run embeds only that memory.
T6 the existing callers without the keyword use the new namespace since the flip (lane 3c), and
   neither they nor the verb ever touch the old namespace, which is spelled out here as a literal.
T7 the record is the sorted list of populated ids; a memory gone from the active set is removed
   from the new namespace through the record alone.
T8 a crash in the middle of the second batch leaves both batches' ids recorded; the next run
   removes what was stored for a memory archived since, and embeds the rest.
T9 the verb is exposed on every surface and core and the plugin select the same job operations; every
   layer takes max_memories with the default 100 and passes it through.
T10 a call embeds at most ``max_memories`` and reports ``remaining`` and ``complete``; repeated calls
    finish the work (lane 3a: the verb holds the owner's queue, so it is bounded per call and yields).
T11 a call removes at most ``max_memories`` gone memories.
T12 an invalid limit (-1, 0, 501, a bool, a str, a float) is refused before any read or write; 1 and
    500 are accepted; the default works the first 100 memories by id per call.
T13 no memories is complete with nothing written; a dry run is never complete; a failed memory is
    reported with the new keys and retried first.

Run from the repository root: ``.venv/bin/python3 plugins/actr_memory_plugin/tests/populate_memory_vectors_smoke.py``.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import sys
import unittest
import zlib
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
for source in ("ananta/src", "plugins/actr_memory_plugin/src"):
    sys.path.insert(0, str(ROOT / source))

from actr_memory_plugin import backend, memory_store, vector_segments  # noqa: E402
from ananta.error_handling import FrameworkError  # noqa: E402
from ananta.interfaces.embedding_service_interface import TokenBudget  # noqa: E402
from ananta.services.memory_service.actr.vector_schema import MEMORY_VECTOR_NAMESPACE  # noqa: E402

OLD = "pgvector_service_plugin"
NEW = MEMORY_VECTOR_NAMESPACE
VERB = "populate_memory_vectors"
RECORD_KEY = "memory_vector_population_ids_v1"
RECORD_NAMESPACE = "actr_memory_plugin"
BUDGET_WORDS = 8
DIMENSION = 16
# Twelve words against an eight-word budget: two segments, stored as mem-long and mem-long:1.
LONG_TEXT = " ".join(f"w{index:02d}" for index in range(12))
OK = "completed"
WRITE_VERBS = frozenset({"store_vectors", "delete_by_external_ids", "delete_all_in_namespace"})


class Crash(BaseException):
    """A failure the per-record reindex does not catch, like an interrupt: it aborts the whole run."""


def _vector(text: str) -> list[float]:
    vector = [0.0] * DIMENSION
    for word in text.split():
        vector[zlib.crc32(word.encode()) % DIMENSION] += 1.0
    return vector


class FakeEmbedder:
    """Counts in words, refuses chosen texts with an error envelope, and can crash on one text."""

    def __init__(self) -> None:
        self.inputs: list[str] = []
        self.budget = TokenBudget(BUDGET_WORDS, lambda text: len(text.split()))
        self.refuse: set[str] = set()
        self.crash_on: str | None = None

    def input_token_budget(self) -> TokenBudget:
        return self.budget

    def generate_embeddings(self, inputs: list[str], **_options: Any) -> dict[str, Any]:
        for text in inputs:
            if text == self.crash_on:
                raise Crash(text)
            if text in self.refuse or not self.budget.fits(text):
                return {"action_status": "error", "error": {"message": f"refused: {text}"}}
        self.inputs.extend(inputs)
        return {"action_status": OK, "data": {"result": {"embeddings": [_vector(text) for text in inputs]}}}


class FakeVectors:
    """The vector verbs the memory plugin calls, one store per namespace, every call recorded.

    Like the real store it keeps one vector per external id, and it offers no way to list a
    namespace's ids, so removal can only come from the verb's own record.
    """

    def __init__(self) -> None:
        self.spaces: dict[str, dict[str, dict[str, Any]]] = {}
        self.calls: list[tuple[str, str]] = []

    def ids(self, namespace: str) -> list[str]:
        return sorted(self.spaces.get(namespace, {}))

    def namespaces_called(self) -> set[str]:
        return {namespace for _verb, namespace in self.calls}

    def writes(self, namespace: str | None = None) -> list[tuple[str, str]]:
        return [(verb, space) for verb, space in self.calls if verb in WRITE_VERBS and namespace in (None, space)]

    def store_vectors(self, namespace: str, vectors: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(("store_vectors", namespace))
        space = self.spaces.setdefault(namespace, {})
        taken = [str(vector["external_id"]) for vector in vectors if str(vector["external_id"]) in space]
        if taken:
            return {"action_status": "error", "data": None, "error": {"message": f"duplicate external_id {taken}"}}
        for vector in vectors:
            space[str(vector["external_id"])] = vector
        return {"action_status": OK, "data": {"result": {"count": len(vectors)}}, "error": None}

    def find_missing_external_ids(self, namespace: str, candidate_external_ids: list[str]) -> dict[str, Any]:
        self.calls.append(("find_missing_external_ids", namespace))
        space = self.spaces.get(namespace, {})
        missing = [key for key in candidate_external_ids if key not in space]
        return {"action_status": OK, "data": {"result": {"missing": missing}}, "error": None}

    def delete_by_external_ids(self, namespace: str, external_ids: list[str]) -> dict[str, Any]:
        self.calls.append(("delete_by_external_ids", namespace))
        space = self.spaces.get(namespace, {})
        removed = [key for key in external_ids if space.pop(key, None) is not None]
        return {"action_status": OK, "data": {"result": {"deleted_count": len(removed)}}, "error": None}

    def get_namespace_stats(self, namespace: str) -> dict[str, Any]:
        self.calls.append(("get_namespace_stats", namespace))
        space = self.spaces.get(namespace, {})
        if not space:
            # The real provider raises on an empty namespace, which reaches the caller as an error envelope.
            return {"action_status": "error", "data": None, "error": {"message": f"namespace {namespace} is empty"}}
        return {"action_status": OK, "data": {"result": {"vector_count": len(space)}}, "error": None}


class FakeKeyValue:
    """The state service's key-value verbs; a value is JSON round-tripped as the real codec does."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], str] = {}
        self.writes = 0

    def get_key_value(self, namespace: str, key: str, scope: str = "GLOBAL") -> dict[str, Any]:
        stored = self.rows.get((namespace, key, scope))
        data = {"namespace": namespace, "key": key, "scope": scope, "value": None if stored is None else json.loads(stored), "found": stored is not None}
        return {"action_status": OK, "data": data}

    def set_key_value(self, namespace: str, key: str, value: object, scope: str = "GLOBAL", ttl: int | None = None) -> dict[str, Any]:
        del ttl
        self.writes += 1
        self.rows[(namespace, key, scope)] = json.dumps(value)
        return {"action_status": OK, "data": {"namespace": namespace, "key": key, "scope": scope}}

    def record(self) -> object:
        stored = self.rows.get((RECORD_NAMESPACE, RECORD_KEY, "GLOBAL"))
        return None if stored is None else json.loads(stored)


def _memory(memory_id: str, content: str, status: str = "active") -> dict[str, Any]:
    return {"id": memory_id, "content": content, "tags": [], "status": status, "memory_type": "episodic", "is_deleted": 0, "created_at": "2026-12-01T00:00:00+00:00"}


class PopulateMemoryVectorsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.memories: dict[str, dict[str, Any]] = {}
        self.embedder = FakeEmbedder()
        self.vectors = FakeVectors()
        self.kv = FakeKeyValue()
        service = backend.ACTRMemoryBackend.__new__(backend.ACTRMemoryBackend)
        service.actr_enabled = True
        service.embedding_service = self.embedder
        service.vector_service = self.vectors
        service.state_service = self.kv
        self.service = service
        reads = patch.object(backend, "get_all_memories", side_effect=self._read_memories)
        reads.start()
        self.addCleanup(reads.stop)
        # The old namespace already holds the platform's vectors; the verb must leave it exactly as it is.
        for external_id in ("mem-a", "mem-legacy"):
            self.vectors.spaces.setdefault(OLD, {})[external_id] = {"external_id": external_id, "vector": [9.0], "metadata": {}}
        self.old_before = copy.deepcopy(self.vectors.spaces[OLD])

    def _read_memories(self, _state: object, status: str | None = None, **_filters: Any) -> list[dict[str, Any]]:
        return [dict(memory) for memory in self.memories.values() if status is None or memory["status"] == status]

    def _add(self, memory_id: str, content: str) -> None:
        self.memories[memory_id] = _memory(memory_id, content)

    def _archive(self, memory_id: str) -> None:
        self.memories[memory_id]["status"] = "archived"

    def _seed_five(self) -> None:
        for name in ("a", "b", "c", "d"):
            self._add(f"mem-{name}", f"content {name}")
        self._add("mem-long", LONG_TEXT)

    def _populate(self, **arguments: Any) -> dict[str, Any]:
        report: dict[str, Any] = getattr(self.service, VERB)(**arguments)
        return report

    def _assert_old_untouched(self) -> None:
        self.assertNotIn(OLD, self.vectors.namespaces_called(), "the verb makes no call of any kind on the old namespace")
        self.assertEqual(self.vectors.spaces[OLD], self.old_before, "the old namespace is unchanged")

    def test_t1_populates_every_active_memory_into_the_new_namespace_only(self) -> None:
        self._seed_five()
        self.memories["mem-gone"] = _memory("mem-gone", "archived content", status="archived")
        report = self._populate(dry_run=False)
        self.assertEqual(report, {"dry_run": False, "active_memories": 5, "uncovered": 5, "embedded": 5, "removed": 0, "failed": [], "target_count": 6, "max_memories": 100, "remaining": 0, "complete": True})
        self.assertEqual(self.vectors.ids(NEW), ["mem-a", "mem-b", "mem-c", "mem-d", "mem-long", "mem-long:1"])
        self.assertEqual(self.vectors.spaces[NEW]["mem-a"]["vector"], _vector("content a"), "the vector is the embedding of the memory's text")
        windows = [text for text in self.embedder.inputs if text.startswith("w")]
        self.assertEqual(len(windows), 2)
        self.assertEqual("".join(windows), LONG_TEXT, "the long memory is embedded whole, in two budgeted segments")
        self.assertEqual(self.vectors.spaces[NEW]["mem-long:1"]["vector"], _vector(windows[1]))
        self.assertNotIn("archived content", self.embedder.inputs, "an archived memory has no vector by design")
        self._assert_old_untouched()

    def test_t2_dry_run_reports_counts_and_writes_nothing(self) -> None:
        self._seed_five()
        fresh = self._populate()
        self.assertEqual(fresh, {"dry_run": True, "active_memories": 5, "uncovered": 5, "embedded": 0, "removed": 0, "failed": [], "target_count": 0, "max_memories": 100, "remaining": 0, "complete": False})
        self.assertEqual((self.vectors.writes(), self.kv.writes, self.kv.rows, self.embedder.inputs), ([], 0, {}, []), "a dry run is the default and writes nothing, not even the record")
        self._populate(dry_run=False)
        self._add("mem-new", "content new")
        self._archive("mem-b")
        record, writes, stored, embedded = self.kv.record(), self.kv.writes, copy.deepcopy(self.vectors.spaces[NEW]), list(self.embedder.inputs)
        self.vectors.calls.clear()
        report = self._populate(dry_run=True)
        self.assertEqual(report, {"dry_run": True, "active_memories": 5, "uncovered": 1, "embedded": 0, "removed": 1, "failed": [], "target_count": 6, "max_memories": 100, "remaining": 0, "complete": False})
        self.assertEqual(self.vectors.writes(), [])
        self.assertEqual((self.kv.record(), self.kv.writes), (record, writes), "the record is untouched")
        self.assertEqual((self.vectors.spaces[NEW], self.embedder.inputs), (stored, embedded))
        self._assert_old_untouched()

    def test_t3_a_second_run_embeds_nothing_and_removes_nothing(self) -> None:
        self._seed_five()
        self._populate(dry_run=False)
        embedded = len(self.embedder.inputs)
        self.vectors.calls.clear()
        report = self._populate(dry_run=False)
        self.assertEqual(report, {"dry_run": False, "active_memories": 5, "uncovered": 0, "embedded": 0, "removed": 0, "failed": [], "target_count": 6, "max_memories": 100, "remaining": 0, "complete": True})
        self.assertEqual((len(self.embedder.inputs), self.vectors.writes()), (embedded, []))
        self._assert_old_untouched()

    def test_t4_churn_embeds_the_added_and_removes_every_segment_of_the_archived(self) -> None:
        self._seed_five()
        self._populate(dry_run=False)
        self._add("mem-e", "content e")
        self._add("mem-f", "content f")
        self._archive("mem-long")
        report = self._populate(dry_run=False)
        self.assertEqual(report, {"dry_run": False, "active_memories": 6, "uncovered": 2, "embedded": 2, "removed": 1, "failed": [], "target_count": 6, "max_memories": 100, "remaining": 0, "complete": True})
        self.assertEqual(self.vectors.ids(NEW), ["mem-a", "mem-b", "mem-c", "mem-d", "mem-e", "mem-f"])
        self.assertEqual(report["target_count"], len(self.vectors.ids(NEW)))
        self.assertEqual(self.kv.record(), ["mem-a", "mem-b", "mem-c", "mem-d", "mem-e", "mem-f"])
        self._assert_old_untouched()

    def test_t5_a_refused_memory_is_reported_and_a_later_run_embeds_only_it(self) -> None:
        self._seed_five()
        self.embedder.refuse.add("content c")
        with self.assertRaises(FrameworkError) as raised, self.assertLogs(backend.logger, level="ERROR"):
            self._populate(dry_run=False)
        self.assertEqual(raised.exception.error_code, "memory.populate_incomplete")
        report = cast(dict[str, Any], raised.exception.details)
        self.assertEqual([failure["memory_id"] for failure in report["failed"]], ["mem-c"])
        self.assertIn("refused: content c", report["failed"][0]["error"])
        self.assertEqual((report["embedded"], report["uncovered"]), (4, 5))
        self.assertEqual((report["max_memories"], report["remaining"], report["complete"]), (100, 0, False))
        self.assertEqual(self.vectors.ids(NEW), ["mem-a", "mem-b", "mem-d", "mem-long", "mem-long:1"], "the others are stored")
        self.embedder.refuse.clear()
        before = len(self.embedder.inputs)
        retry = self._populate(dry_run=False)
        self.assertEqual((retry["uncovered"], retry["embedded"], retry["failed"], retry["remaining"], retry["complete"]), (1, 1, [], 0, True))
        self.assertEqual(self.embedder.inputs[before:], ["content c"], "only the failed memory is embedded again")
        self.assertEqual(self.vectors.ids(NEW), ["mem-a", "mem-b", "mem-c", "mem-d", "mem-long", "mem-long:1"])
        self._assert_old_untouched()

    def test_t6_existing_callers_use_the_new_namespace_and_never_touch_the_old(self) -> None:
        vector_segments.uncovered_memory_ids(self.vectors, ["mem-a", "mem-x"], lambda _memory_id: "content", lambda: None)
        memory_store.store_memory_vectors(self.vectors, "mem-x", [[1.0], [2.0]], {})
        vector_segments.delete_memory_vectors(self.vectors, ["mem-x"])
        self.assertEqual(
            self.vectors.calls,
            [("find_missing_external_ids", NEW), ("store_vectors", NEW), ("find_missing_external_ids", NEW), ("find_missing_external_ids", NEW), ("delete_by_external_ids", NEW)],
        )
        self.assertNotIn("mem-x", self.vectors.spaces[NEW], "the default delete removed every segment it stored")
        self._seed_five()
        self.vectors.calls.clear()
        reconciled = self.service.reindex_orphaned_vectors()["data"]
        self.assertEqual(reconciled["failed_records"], [])
        self.assertEqual(self.vectors.namespaces_called(), {NEW}, "the existing reconcile writes the new namespace")
        self.vectors.calls.clear()
        self._populate(dry_run=False)
        self.assertEqual(self.vectors.namespaces_called(), {NEW}, "the verb writes only the new namespace")
        self._assert_old_untouched()

    def test_t7_the_record_alone_drives_removal(self) -> None:
        self._seed_five()
        self._populate(dry_run=False)
        self.assertEqual(self.kv.record(), ["mem-a", "mem-b", "mem-c", "mem-d", "mem-long"])
        self.assertFalse(any(hasattr(self.vectors, name) for name in ("list_external_ids", "list_vectors", "scan")), "the fake offers no enumeration")
        del self.memories["mem-long"]
        report = self._populate(dry_run=False)
        self.assertEqual((report["removed"], report["embedded"], report["remaining"], report["complete"]), (1, 0, 0, True))
        self.assertEqual(self.vectors.ids(NEW), ["mem-a", "mem-b", "mem-c", "mem-d"])
        self.assertEqual(self.kv.record(), ["mem-a", "mem-b", "mem-c", "mem-d"])
        self._assert_old_untouched()

    def test_t8_a_crash_mid_batch_leaves_recorded_ids_and_the_next_run_finishes(self) -> None:
        for index in range(6):
            self._add(f"mem-{index}", f"content {index}")
        self.embedder.crash_on = "content 3"
        with patch.object(backend, "_REINDEX_BATCH_LIMIT", 2):
            with self.assertRaises(Crash):
                self._populate(dry_run=False)
            self.assertEqual(self.kv.record(), ["mem-0", "mem-1", "mem-2", "mem-3"], "the second batch was recorded before any of it was stored")
            self.assertEqual(self.vectors.ids(NEW), ["mem-0", "mem-1", "mem-2"], "the crash stopped the run inside the second batch")
            self.embedder.crash_on = None
            self._archive("mem-2")  # recorded and stored
            self._archive("mem-3")  # recorded, never stored: its delete is a no-op
            report = self._populate(dry_run=False)
        self.assertEqual((report["removed"], report["embedded"], report["failed"], report["remaining"], report["complete"]), (2, 2, [], 0, True))
        self.assertEqual(self.vectors.ids(NEW), ["mem-0", "mem-1", "mem-4", "mem-5"])
        self.assertEqual(self.kv.record(), ["mem-0", "mem-1", "mem-4", "mem-5"])
        self._assert_old_untouched()

    def test_t9_the_verb_is_exposed_on_every_surface(self) -> None:
        from actr_memory_plugin.async_jobs import REGISTERED_MEMORY_OPERATIONS
        from actr_memory_plugin.plugin import ACTRMemoryPlugin
        from ananta.core.actions.action_processor import _REGISTERED_JOB_OPERATIONS
        from ananta.interfaces.memory_service_interface import MemoryServiceInterface
        from ananta.services.memory_service import MemoryService
        from ananta.services.memory_service.interfaces.public import MemoryServiceAPI

        self.assertIn(VERB, REGISTERED_MEMORY_OPERATIONS)
        self.assertEqual(_REGISTERED_JOB_OPERATIONS["memory_service"], REGISTERED_MEMORY_OPERATIONS, "core and the plugin select the same job operations")
        self.assertIn(VERB, MemoryServiceInterface.__abstractmethods__)
        definition = getattr(MemoryServiceAPI, VERB)._service_interface_metadata.to_process_dict()
        self.assertTrue(definition["is_async"])
        self.assertEqual(set(definition["return_value_schema"]["properties"]), {"job_id", "status"})
        self.assertIs(definition["parameters"]["dry_run"]["default"], True, "the published verb defaults to a dry run")
        self.assertEqual(definition["parameters"]["max_memories"]["default"], 100, "the published verb works 100 memories per call by default")
        document = json.loads((ROOT / "ananta/knowledge_base/processes/memory_service" / f"{VERB}.json").read_text())
        self.assertEqual(document["process_key"], f"service_interface::memory_service::{VERB}")
        self.assertIs(document["is_async"], True)

        owned = Mock()
        getattr(owned, VERB).return_value = {"dry_run": True}
        plugin = ACTRMemoryPlugin.__new__(ACTRMemoryPlugin)
        plugin._backend = owned
        self.assertEqual(getattr(plugin, VERB)(), {"dry_run": True})
        asyncio.run(getattr(plugin, f"{VERB}_async")(dry_run=False, max_memories=7))
        self.assertEqual(
            [each.kwargs for each in getattr(owned, VERB).call_args_list],
            [{"dry_run": True, "max_memories": 100}, {"dry_run": False, "max_memories": 7}],
            "the wrapper and its async twin pass dry_run and max_memories through",
        )
        service = MemoryService.__new__(MemoryService)
        service._memory_plugin = Mock()
        getattr(service, VERB)()
        getattr(service, VERB)(dry_run=False, max_memories=7)
        self.assertEqual(
            [each.kwargs for each in getattr(service._memory_plugin, VERB).call_args_list],
            [{"dry_run": True, "max_memories": 100}, {"dry_run": False, "max_memories": 7}],
            "the service forwards max_memories and its default",
        )
        for layer in (MemoryServiceInterface, MemoryServiceAPI, MemoryService, ACTRMemoryPlugin, backend.ACTRMemoryBackend):
            with self.subTest(layer=layer.__name__):
                self.assertEqual(inspect.signature(getattr(layer, VERB)).parameters["max_memories"].default, 100, "no layer drops or re-defaults max_memories")
        self.assertEqual(inspect.signature(getattr(ACTRMemoryPlugin, f"{VERB}_async")).parameters["max_memories"].default, 100)

    def test_t10_a_call_works_at_most_max_memories_and_reports_what_remains(self) -> None:
        self._seed_five()
        first = self._populate(dry_run=False, max_memories=2)
        self.assertEqual(
            (first["uncovered"], first["embedded"], first["remaining"], first["complete"], first["max_memories"]),
            (5, 2, 3, False, 2),
        )
        second = self._populate(dry_run=False, max_memories=2)
        self.assertEqual((second["uncovered"], second["embedded"], second["remaining"], second["complete"]), (3, 2, 1, False))
        third = self._populate(dry_run=False, max_memories=2)
        self.assertEqual(
            third,
            {"dry_run": False, "active_memories": 5, "uncovered": 1, "embedded": 1, "removed": 0, "failed": [], "target_count": 6, "max_memories": 2, "remaining": 0, "complete": True},
        )
        self.assertEqual(self.vectors.ids(NEW), ["mem-a", "mem-b", "mem-c", "mem-d", "mem-long", "mem-long:1"], "the three calls store exactly the five memories")
        self.assertEqual(self.kv.record(), ["mem-a", "mem-b", "mem-c", "mem-d", "mem-long"], "the record equals the stored memory ids")
        self._assert_old_untouched()

    def test_t11_a_call_removes_at_most_max_memories(self) -> None:
        self._seed_five()
        self._populate(dry_run=False)
        for name in ("a", "b", "c", "d"):
            self._archive(f"mem-{name}")
        first = self._populate(dry_run=False, max_memories=3)
        self.assertEqual((first["removed"], first["embedded"], first["remaining"], first["complete"]), (3, 0, 1, False))
        self.assertEqual(self.vectors.ids(NEW), ["mem-d", "mem-long", "mem-long:1"], "the sorted first three gone memories are removed")
        self.assertEqual(self.kv.record(), ["mem-d", "mem-long"])
        second = self._populate(dry_run=False, max_memories=3)
        self.assertEqual((second["removed"], second["remaining"], second["complete"]), (1, 0, True))
        self.assertEqual((self.vectors.ids(NEW), self.kv.record()), (["mem-long", "mem-long:1"], ["mem-long"]))
        self._assert_old_untouched()

    def test_t12_an_invalid_limit_is_refused_before_any_read_or_write(self) -> None:
        self._seed_five()
        for dry_run in (True, False):
            for limit in (-1, 0, 501, True, "5", 1.5):
                with self.subTest(dry_run=dry_run, limit=limit), patch.object(backend, "get_all_memories") as reads:
                    with self.assertRaises(FrameworkError) as raised:
                        self._populate(dry_run=dry_run, max_memories=limit)
                    self.assertEqual(raised.exception.error_code, "memory.populate_limit_invalid")
                    reads.assert_not_called()
        self.assertEqual((self.embedder.inputs, self.vectors.calls, self.kv.writes, self.kv.rows), ([], [], 0, {}), "no embedder call, no vector call, no record write")
        for index in range(101):
            self._add(f"mem-{index:03d}", f"content {index}")
        for name in ("a", "b", "c", "d", "long"):
            del self.memories[f"mem-{name}"]
        report = self._populate(dry_run=False)
        self.assertEqual((report["max_memories"], report["embedded"], report["remaining"], report["complete"]), (100, 100, 1, False), "the default works 100 memories per call")
        self.assertEqual(self.vectors.ids(NEW), [f"mem-{index:03d}" for index in range(100)], "the first 100 by memory id")
        for limit in (1, 500):
            with self.subTest(limit=limit):
                self.assertEqual(self._populate(max_memories=limit)["max_memories"], limit, "the boundaries are accepted")

    def test_t13_a_dry_run_is_never_complete_and_a_failed_memory_is_retried_first(self) -> None:
        empty = self._populate(dry_run=False)
        self.assertEqual((empty["uncovered"], empty["remaining"], empty["complete"], self.vectors.writes(), self.kv.writes), (0, 0, True, [], 0), "no memories: complete with nothing written")
        self._seed_five()
        dry = self._populate(max_memories=2)
        self.assertEqual(
            dry,
            {"dry_run": True, "active_memories": 5, "uncovered": 5, "embedded": 0, "removed": 0, "failed": [], "target_count": 0, "max_memories": 2, "remaining": 3, "complete": False},
        )
        self.assertEqual((self.vectors.writes(), self.kv.writes, self.embedder.inputs), ([], 0, []), "a dry run writes nothing")
        self.embedder.refuse.add("content a")
        with self.assertRaises(FrameworkError) as raised, self.assertLogs(backend.logger, level="ERROR"):
            self._populate(dry_run=False, max_memories=2)
        self.assertEqual(raised.exception.error_code, "memory.populate_incomplete")
        details = cast(dict[str, Any], raised.exception.details)
        self.assertEqual((details["max_memories"], details["remaining"], details["embedded"], details["complete"]), (2, 3, 1, False))
        self.assertEqual([failure["memory_id"] for failure in details["failed"]], ["mem-a"])
        self.embedder.refuse.clear()
        before = len(self.embedder.inputs)
        retry = self._populate(dry_run=False, max_memories=2)
        self.assertEqual(self.embedder.inputs[before:], ["content a", "content c"], "the failed memory is retried first")
        self.assertEqual((retry["embedded"], retry["remaining"], retry["failed"], retry["complete"]), (2, 2, [], False))
        self._assert_old_untouched()


if __name__ == "__main__":
    print("populate module:", backend.__file__, flush=True)
    unittest.main(verbosity=2)
