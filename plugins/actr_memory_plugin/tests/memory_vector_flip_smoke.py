#!/usr/bin/env python3
"""Offline smoke for the memory vector flip: every memory vector write, read and delete goes to ``memory_vectors``.

Problem prb_dc3ccd84, lane 3c: the memory plugin takes the vector namespace as a parameter everywhere and
defaults it to ``VECTOR_NAMESPACE``, so the flip is that one constant. Memory vectors now live in the table
that has the partial HNSW index; the old ``pgvector_service_plugin`` namespace gets no read and no write from
the platform or from the three knowledge tools (reload, query, ingest).

A fake vector service keeps one store per namespace and records every call. Memory reads and saves are patched,
as in ``populate_memory_vectors_smoke.py``.

T1 the constant is the new namespace, and equals the schema's ``MEMORY_VECTOR_NAMESPACE``.
T2 the default of every vector helper (remember, forget, coverage, reindex, count) is the new namespace and
   never the old one.
T3 recall's vector search asks the new namespace.
T4 the repair rebuild counts, clears and reindexes the new namespace and never touches the old one.
T5 is ``populate_memory_vectors_smoke.py`` (the verb already worked in the new namespace and its smoke
   keeps the old name as a literal): it is not repeated here.
T6 the three knowledge tools and the ingest script address ``memory_vectors__embeddings``; the ingest
   script's embeddings row carries namespace ``memory_vectors`` and its memory row keeps ``default``; the
   stale fork under ``workbench/knowledge_base_scripts`` is gone. A seed that does not carry those files
   skips T6 (shipped_smoke_contract.d/memory_vector_flip_smoke.yaml lists them as optional references).
T7 states, green before and after the flip: a memory with no vector is left out of recall without an error,
   forgetting it deletes it and the delete of its absent vector is a no-op, and an empty namespace
   searches to ``[]``.

Run from the repository root: ``.venv/bin/python3 plugins/actr_memory_plugin/tests/memory_vector_flip_smoke.py``.
"""

from __future__ import annotations

import re
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
for source in ("ananta/src", "plugins/actr_memory_plugin/src"):
    sys.path.insert(0, str(ROOT / source))

from actr_memory_plugin import memory_store, recall, records, vector_segments, vector_upkeep  # noqa: E402
from actr_memory_plugin.backend import ACTRMemoryBackend  # noqa: E402
from actr_memory_plugin.embedder import MemoryEmbedder  # noqa: E402
from ananta.services.memory_service.actr.constants import VECTOR_NAMESPACE  # noqa: E402
from ananta.services.memory_service.actr.vector_schema import MEMORY_VECTOR_NAMESPACE  # noqa: E402

OLD = "pgvector_service_plugin"
OLD_TABLE = "pgvector_service_plugin__embeddings"
NEW = "memory_vectors"
OK = "completed"
INGEST = ROOT / "ananta/knowledge_bases/ananta_platform/scripts/ingest_knowledge.py"
RELOAD = ROOT / "plugins/default_knowledge_plugin/tools/reload_knowledge_bases.py"
QUERY = ROOT / "plugins/default_knowledge_plugin/tools/query_knowledge_base.py"
STALE_FORK_DIR = ROOT / "workbench/knowledge_base_scripts"


class FakeVectors:
    """The vector verbs the memory plugin calls: one store per namespace, every call recorded with its namespace."""

    def __init__(self) -> None:
        self.spaces: dict[str, dict[str, dict[str, Any]]] = {}
        self.calls: list[tuple[str, str]] = []

    def namespaces_called(self) -> set[str]:
        return {namespace for _verb, namespace in self.calls}

    def store_vectors(self, namespace: str, vectors: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(("store_vectors", namespace))
        space = self.spaces.setdefault(namespace, {})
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

    def delete_all_in_namespace(self, namespace: str) -> dict[str, Any]:
        self.calls.append(("delete_all_in_namespace", namespace))
        removed = len(self.spaces.pop(namespace, {}))
        return {"action_status": OK, "data": {"result": {"deleted_count": removed}}, "error": None}

    def get_namespace_stats(self, namespace: str) -> dict[str, Any]:
        self.calls.append(("get_namespace_stats", namespace))
        space = self.spaces.get(namespace, {})
        if not space:
            # The real provider raises on an empty namespace, which reaches the caller as an error envelope.
            return {"action_status": "error", "data": None, "error": {"message": f"namespace {namespace} is empty"}}
        return {"action_status": OK, "data": {"result": {"vector_count": len(space)}}, "error": None}

    def search_similar(self, namespace: str, query_vector: list[float], top_k: int, filters: dict[str, Any] | None = None) -> dict[str, Any]:
        del query_vector, filters
        self.calls.append(("search_similar", namespace))
        space = self.spaces.get(namespace, {})
        hits = [{"external_id": external_id, "distance": 0.1 * (rank + 1)} for rank, external_id in enumerate(sorted(space))][:top_k]
        return {"action_status": OK, "data": {"result": {"results": hits}}, "error": None}


class NoBudgetEmbedder:
    """An embedding provider that declares no input budget: every text is one segment."""

    def input_token_budget(self) -> None:
        return None


def _vector(external_id: str) -> dict[str, Any]:
    return {"external_id": external_id, "vector": [1.0, 2.0], "dimension": 2, "metadata": {}}


def _memory(memory_id: str) -> dict[str, Any]:
    return {"id": memory_id, "content": f"content of {memory_id}", "tags": [], "status": "active", "memory_type": "episodic"}


class MemoryVectorFlipTests(unittest.TestCase):
    def setUp(self) -> None:
        self.vectors = FakeVectors()
        self.service = ACTRMemoryBackend(None, self.vectors, NoBudgetEmbedder())

    def _assert_only_new(self) -> None:
        self.assertTrue(self.vectors.calls, "the path made at least one vector call")
        self.assertEqual(self.vectors.namespaces_called(), {NEW}, "every vector call names the memory_vectors namespace")

    def test_t1_the_constant_is_the_new_namespace(self) -> None:
        self.assertEqual(VECTOR_NAMESPACE, NEW)
        self.assertEqual(VECTOR_NAMESPACE, MEMORY_VECTOR_NAMESPACE, "the two spellings of the namespace agree")

    def test_t2_every_default_helper_uses_the_new_namespace(self) -> None:
        memory_store.store_memory_vectors(self.vectors, "mem-a", [[1.0], [2.0]], {})
        self.assertEqual(sorted(self.vectors.spaces.get(NEW, {})), ["mem-a", "mem-a:1"], "remember stores both segments in the new namespace")
        self.assertEqual(vector_segments.missing_external_ids(self.vectors, ["mem-a", "mem-x"]), {"mem-x"})
        self.assertEqual(vector_segments.stored_vector_ids(self.vectors, ["mem-a"]), ["mem-a", "mem-a:1"])
        self.assertEqual(vector_segments.uncovered_memory_ids(self.vectors, ["mem-a", "mem-x"], lambda _id: "text", lambda: None), ["mem-x"])
        self.assertEqual(self.service.vector_upkeep._memory_ids_without_vector({"mem-a": _memory("mem-a"), "mem-x": _memory("mem-x")}), ["mem-x"])
        self.assertEqual(self.service.vector_upkeep._current_vector_count(), 2)
        self.service.vector_upkeep._replace_memory_vectors("mem-b", [[3.0]], "2026-12-02T00:00:00+00:00")
        self.assertEqual(sorted(self.vectors.spaces.get(NEW, {})), ["mem-a", "mem-a:1", "mem-b"], "the reindex replaces in the new namespace")
        deleted = vector_segments.delete_memory_vectors(self.vectors, ["mem-a"])
        self.assertEqual(deleted["action_status"], OK)
        self.assertEqual(sorted(self.vectors.spaces.get(NEW, {})), ["mem-b"], "forget removes every segment from the new namespace")
        self._assert_only_new()
        self.assertNotIn(OLD, self.vectors.spaces, "nothing was ever written to the old namespace")

    def test_t3_recall_searches_the_new_namespace(self) -> None:
        self.vectors.spaces[NEW] = {"mem-a": _vector("mem-a")}
        self.vectors.spaces[OLD] = {"mem-old": _vector("mem-old")}
        hits = self.service.recall._search_recall_vectors([0.1, 0.2], 5, {}, False)
        self.assertEqual([hit["external_id"] for hit in hits], ["mem-a"], "the hits come from the new namespace only")
        self.assertEqual(self.vectors.calls, [("search_similar", NEW)])

    def test_exclusion_only_recall_fetches_past_threefold_and_limits_results(self) -> None:
        # The first six hits are excluded; eligible memories begin beyond 3 * top_k.
        memories = {f"mem-{i:02}": _memory(f"mem-{i:02}") for i in range(10)}
        for i, memory in enumerate(memories.values()):
            memory["tags"] = ["excluded"] if i < 6 else []
        self.vectors.spaces[NEW] = {key: _vector(key) for key in memories}
        with patch.object(MemoryEmbedder, "generate_embedding", return_value=[0.1, 0.2]), patch.object(recall, "get_recall_memories", return_value=memories), patch.object(self.vectors, "search_similar", wraps=self.vectors.search_similar) as search:
            result = self.service.recall._execute_recall("query", 2, "all", False, None, None, True, ["excluded"])
        self.assertEqual(search.call_args.kwargs["top_k"], 100)
        self.assertEqual([m["id"] for m in result["memories"]], ["mem-06", "mem-07"])
        self.assertEqual(result["count"], 2)

    def test_recall_candidate_budgets_for_other_filters(self) -> None:
        for tags, excluded_ids, expected in ((None, None, 6), (["wanted"], None, 100), (None, ["mem-x"], 100)):
            with self.subTest(tags=tags, excluded_ids=excluded_ids), patch.object(self.vectors, "search_similar", wraps=self.vectors.search_similar) as search:
                self.service.recall._get_recall_matches([0.1, 0.2], 2, "all", False, tags, excluded_ids, None)
                self.assertEqual(search.call_args.kwargs["top_k"], expected)

    def test_t4_the_repair_rebuild_clears_and_reindexes_the_new_namespace(self) -> None:
        self.vectors.spaces[NEW] = {"mem-a": _vector("mem-a")}
        self.vectors.spaces[OLD] = {"mem-old": _vector("mem-old")}
        with patch.object(vector_upkeep, "get_all_memories", return_value=[]):
            dry = self.service.vector_upkeep.cleanup_orphaned_vectors(dry_run=True)
            self.assertEqual(dry["cleared"], 1, "the would-clear count is the new namespace's")
            report = self.service.vector_upkeep.cleanup_orphaned_vectors(confirm=True)
        self.assertEqual(report, {"dry_run": False, "cleared": 1, "reindexed": 0})
        self.assertIn(("delete_all_in_namespace", NEW), self.vectors.calls)
        self._assert_only_new()
        self.assertEqual(self.vectors.spaces[OLD], {"mem-old": _vector("mem-old")}, "the old namespace is left exactly as it was")

    def test_t6_the_knowledge_tools_follow_the_flip(self) -> None:
        absent = [path.name for path in (RELOAD, QUERY, INGEST) if not path.is_file()]
        if absent:
            self.skipTest(f"SKIP T6: {', '.join(absent)} is not in this tree")
        for path in (RELOAD, QUERY, INGEST):
            with self.subTest(path=path.name):
                self.assertNotIn(OLD_TABLE, path.read_text(), "the old table is not named")
        self.assertIn('VECTOR_TABLE = f"{SCHEMA}.memory_vectors__embeddings"', RELOAD.read_text())
        self.assertIn(f'VECTOR_NAMESPACE = "{NEW}"', RELOAD.read_text())
        self.assertRegex(QUERY.read_text(), r"FROM \w+\.memory_vectors__embeddings e\b")
        ingest = INGEST.read_text()
        self.assertEqual(ingest.count('"memory_vectors__embeddings"'), 2, "the ingest script's delete and its embeddings insert name the new table")
        embeddings_insert = _function_source(ingest, "insert_embeddings")
        self.assertIn(f'"{NEW}",', embeddings_insert, "the embeddings row carries the new namespace")
        self.assertNotIn('"default",', embeddings_insert)
        self.assertIn('"default",  # namespace', _function_source(ingest, "insert_memories"), "the memory row keeps its own namespace")
        self.assertEqual(sorted(path.name for path in STALE_FORK_DIR.glob("*.py")), [], "the stale fork that wrote the old table is removed")

    def test_t7_a_memory_without_a_vector_and_an_empty_namespace(self) -> None:
        # Seeded in the namespace the platform uses (VECTOR_NAMESPACE): the states hold on either side of the flip.
        self.vectors.spaces[VECTOR_NAMESPACE] = {"mem-a": _vector("mem-a"), "mem-b": _vector("mem-b")}
        matches = self.service.recall._search_recall_vectors([0.1, 0.2], 5, {}, False)
        memories = {"mem-a": _memory("mem-a"), "mem-b": _memory("mem-b")}
        with patch.object(recall, "get_recall_memories", return_value=memories):
            results = self.service.recall._process_recall_matches(matches, set(), None, datetime.now(UTC), True)
        self.assertEqual(sorted(result["id"] for result in results), ["mem-a", "mem-b"], "recall returns the memories that have vectors; mem-c has none and is not an error")
        saved: list[dict[str, Any]] = []
        with patch.object(records, "get_memory", return_value=_memory("mem-c")), patch.object(records, "save_memory", side_effect=lambda _state, memory: saved.append(dict(memory))):
            self.assertEqual(self.service.records.forget("mem-c"), {"message": "Archived memory: mem-c"})
        self.assertEqual([memory["status"] for memory in saved], ["archived"], "forget archives the memory")
        self.assertEqual(sorted(self.vectors.spaces[VECTOR_NAMESPACE]), ["mem-a", "mem-b"], "the delete of an absent vector removed nothing else")
        self.vectors.spaces.clear()
        self.assertEqual(self.service.recall._search_recall_vectors([0.1, 0.2], 5, {}, False), [], "an empty namespace searches to []")


def _function_source(text: str, name: str) -> str:
    """The source of the top-level function ``name``: from its ``def`` to the next top-level ``def``."""
    match = re.search(rf"^def {name}\(.*?(?=^def |\Z)", text, flags=re.DOTALL | re.MULTILINE)
    assert match is not None, f"{name} not found"
    return match.group(0)


if __name__ == "__main__":
    print("flip module:", vector_upkeep.__file__, flush=True)
    unittest.main(verbosity=2)
