#!/usr/bin/env python3
"""Replay a stable synthetic recall roster across a knowledge refresh, paired with an exact oracle.

The recall benchmark that a knowledge refresh broke (Problem prb_b452adef) stored only live vector
row ids. A refresh deletes and regenerates knowledge rows under new ids, so most of its inputs were
gone afterwards and the before and after scores could not be compared. This smoke stores each
query as text, class, complete filter parameters and top_k
(``fixtures/recall_benchmark_replay.json``), and proves on a private PostgreSQL with pgvector that:

1. the canonical roster and its digest are identical before and after the refresh;
2. the refresh really regenerated the refreshed knowledge rows (zero old/new memory and vector id
   overlap, unchanged logical content and filter tags) and left a non-refreshed control untouched;
3. the old row-id roster fails after the refresh with a nonzero missing-input count, and is refused
   rather than refilled, resampled or scored on a partial cohort;
4. every case, in both phases, gets the same filter eligibility and the same tie-aware exact answer
   from an independent exhaustive cosine oracle over the same snapshot, with the planted member,
   tie, exclusion and distractor controls holding; and the native recall result (the HNSW search
   path) is measured against that exact answer per case and per class, with the cause of any
   difference measured too (an exact row absent from the HNSW candidates, or lost after search).
   The ANN result is reported, not gated: no production recall threshold is imported.

The oracle enumerates every memory row and every live memory vector through the state interface
(a full enumeration witness, counted against the vector service's own count), applies the class
predicates itself, and ranks by explicit cosine distance with ties broken by logical key. It does
not read the hits returned by the search or depend on its candidate cap.

Every input is synthetic: invented tokens embedded by a pinned token-count embedder declared in the
fixture. No database row id takes part in a query lookup, case identity or roster digest; results
are compared by the fixture's logical keys.

Without the provisioner manifest the offline roster checks run and the smoke exits 77 (SKIP). A
skip is not a replay pass. The run of record, from the repository root::

    .venv/bin/python3 quality_gates/provision_test_pg.py --dir <owned-private-run-root> \\
        --port <unused-loopback-port> --exec -- \\
        .venv/bin/python3 plugins/actr_memory_plugin/tests/recall_benchmark_replay_smoke.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import sys
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final, TypedDict, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
for _source in (
    "ananta/src",
    "plugins/actr_memory_plugin/src",
    "plugins/default_knowledge_plugin/src",
    "plugins/pgvector_service_plugin/src",
    "plugins/postgres_state_management_plugin/src",
):
    sys.path.insert(0, str(ROOT / _source))

from actr_memory_plugin.memory_store import get_all_memories  # noqa: E402
from actr_memory_plugin.plugin import ACTRMemoryPlugin  # noqa: E402
from actr_memory_plugin.record_helpers import build_recall_filters  # noqa: E402
from actr_memory_plugin.vector_segments import memory_id_of  # noqa: E402
from ananta.core.config.config_manager import get_config  # noqa: E402
from ananta.core.plugins.plugin_manager import PluginManager  # noqa: E402
from ananta.error_handling import FrameworkError  # noqa: E402
from ananta.services.memory_service import MemoryService  # noqa: E402
from ananta.services.memory_service.actr.constants import VECTOR_NAMESPACE  # noqa: E402
from ananta.services.memory_service.actr.vector_schema import TABLE_MEMORY_VECTORS, build_memory_vectors_schema  # noqa: E402
from ananta.services.memory_service.schema import get_memory_schema  # noqa: E402
from ananta.services.schema_manager import SchemaManager  # noqa: E402
from ananta.services.vector_service import VectorService  # noqa: E402
from default_knowledge_plugin.kb_lifecycle import install_kb  # noqa: E402
from default_knowledge_plugin.schema import get_knowledge_schema  # noqa: E402
from pgvector_service_plugin.plugin import PGVectorServicePlugin  # noqa: E402

from quality_gates.private_test_pg import MANIFEST_ENV, FixtureConfig, ledger_fixture, load_fixture, skip_fixture  # noqa: E402
from quality_gates.private_test_pg import fixture_vault as private_vault  # noqa: E402

FIXTURE_PATH: Final = Path(__file__).resolve().parent / "fixtures" / "recall_benchmark_replay.json"
FORMAT_VERSION: Final = 1
# The one provisioned database whose pgvector extension the provisioner creates.
PRIVATE_DATABASE: Final = "fast_return_census"
CLASSES: Final = ("named_knowledge", "workspace_knowledge", "tagged_episodic_memory", "default_memory")
KEY_TAG: Final = "replay:key:"
KB_ID_TAG: Final = "knowledge:kb_id:"
KB_DOC_TAG: Final = "knowledge:doc:"
TOKEN: Final = re.compile(r"[a-z0-9]+")
ROW_ID_SHAPE: Final = re.compile(r"\b(?:mem|emb|vec|kin)-[0-9a-z]{8,}")
# Distances of identical stored vectors are bitwise equal; anything within this is one tie.
TIE_TOLERANCE: Final = 1e-9
# The search reports float32 arithmetic; the oracle recomputes in float64.
DISTANCE_TOLERANCE: Final = 1e-5
FILTER_FIELDS: Final = ("memory_type", "include_archived", "tags", "exclude_tags", "score_by_similarity")


class Filters(TypedDict):
    """The complete recall arguments of one case, in canonical order."""

    memory_type: str
    include_archived: bool
    tags: list[str]
    exclude_tags: list[str]
    score_by_similarity: bool


class Planted(TypedDict):
    """Logical keys whose place in the exact answer the fixture plants as controls."""

    members: list[str]
    tie: list[str]
    excluded: list[str]
    distractors: list[str]


Case = TypedDict(
    "Case",
    {"case_key": str, "class": str, "query_text": str, "filters": Filters, "top_k": int, "source_key": str, "planted": Planted},
)


class KnowledgeDocument(TypedDict):
    """One synthetic knowledge file, keyed ``kb:<knowledge base>/<file>``."""

    key: str
    text: str


class MemoryDocument(TypedDict):
    """One synthetic memory with its own filter tags."""

    key: str
    tags: list[str]
    text: str


class EmbeddingDeclaration(TypedDict):
    """The pinned embedder: its kind, version, tokenizer and vocabulary."""

    kind: str
    version: int
    tokenizer: str
    vocabulary: list[str]


class ReplayFixture(TypedDict):
    """The versioned fixture file."""

    format_version: int
    captured_at: str
    synthetic: str
    embedding: EmbeddingDeclaration
    filler_words: list[str]
    refresh_knowledge_bases: list[str]
    knowledge: list[KnowledgeDocument]
    memories: list[MemoryDocument]
    cases: list[Case]
    roster_sha256: str


def emit(stage: str, **fields: object) -> None:
    """Print one sorted JSON receipt line for ``stage``."""
    print(json.dumps({"recall_replay": stage, **fields}, sort_keys=True), flush=True)


def check(condition: bool, message: str) -> None:
    """Fail the smoke with ``message`` unless ``condition`` holds."""
    if not condition:
        raise AssertionError(message)


def canonical_sha256(value: object) -> str:
    """SHA-256 of the compact, key-sorted JSON of ``value``."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def canonical_roster(cases: Sequence[Case]) -> list[dict[str, object]]:
    """The replayed inputs only: case key, class, text, complete filters and top_k. No row id, no expectation."""
    return [{"case_key": case["case_key"], "class": case["class"], "query_text": case["query_text"], "filters": dict(case["filters"]), "top_k": case["top_k"]} for case in sorted(cases, key=lambda item: item["case_key"])]


def load_replay_fixture() -> ReplayFixture:
    """Read the tracked fixture file as stored."""
    return cast(ReplayFixture, json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))


# ---------------------------------------------------------------------------
# The pinned synthetic embedder
# ---------------------------------------------------------------------------


class SyntheticEmbedder:
    """Token-count embedding over the fixture's invented vocabulary: one axis per token, pure and offline."""

    def __init__(self, declaration: EmbeddingDeclaration) -> None:
        self.declaration = declaration
        self.axis = {token: index for index, token in enumerate(declaration["vocabulary"])}
        self.dimension = len(self.axis)

    @property
    def identity(self) -> str:
        """The digest of the declaration: the same before and after the refresh, or the pairing is void."""
        return canonical_sha256(dict(self.declaration))

    def vector(self, text: str) -> list[float]:
        """Count each vocabulary token of ``text``; a text with none is refused, never embedded as zero."""
        counts = [0.0] * self.dimension
        for token in TOKEN.findall(text.lower()):
            axis = self.axis.get(token)
            if axis is not None:
                counts[axis] += 1.0
        if not any(counts):
            raise ValueError("synthetic text carries no vocabulary token")
        return counts

    def generate_embeddings(self, inputs: list[str], **_options: object) -> dict[str, object]:
        """The embedding service's call shape, answered with the pinned vectors."""
        embeddings = [self.vector(text) for text in inputs]
        return {"action_status": "completed", "data": {"result": {"embeddings": embeddings, "dimension": self.dimension}}, "error": None}

    def input_token_budget(self) -> None:
        """No input ceiling: every text is one segment."""
        return None


# ---------------------------------------------------------------------------
# Offline roster checks (always run)
# ---------------------------------------------------------------------------


def corpus_keys(fixture: ReplayFixture) -> set[str]:
    """Every logical key in the corpus."""
    return {document["key"] for document in fixture["knowledge"]} | {memory["key"] for memory in fixture["memories"]}


def knowledge_base_of(key: str) -> str:
    """The knowledge base named by a ``kb:<base>/<file>`` key."""
    return key.removeprefix("kb:").split("/", 1)[0]


def offline_format(fixture: ReplayFixture) -> None:
    """Format version, UTC capture time, and a pinned roster digest that matches the roster."""
    check(fixture["format_version"] == FORMAT_VERSION, "unknown fixture format version")
    captured = datetime.fromisoformat(fixture["captured_at"].replace("Z", "+00:00"))
    check(captured.tzinfo is not None and captured.utcoffset() == UTC.utcoffset(None), "capture time must be UTC")
    check(fixture["roster_sha256"] == canonical_sha256(canonical_roster(fixture["cases"])), "pinned roster digest does not match the roster")
    emit("format", format_version=fixture["format_version"], captured_at=fixture["captured_at"], roster_sha256=fixture["roster_sha256"])


def offline_classes(fixture: ReplayFixture) -> None:
    """Four classes, two distinct nonempty texts each, complete filters and a positive top_k."""
    for name in CLASSES:
        texts = [case["query_text"] for case in fixture["cases"] if case["class"] == name]
        check(len(texts) >= 2 and len(set(texts)) == len(texts) and all(text.strip() for text in texts), f"{name} needs two distinct nonempty texts")
    for case in fixture["cases"]:
        check(case["class"] in CLASSES, f"unknown class {case['class']}")
        check(tuple(case["filters"]) == FILTER_FIELDS, f"{case['case_key']} filters must be complete and canonical")
        check(isinstance(cast(object, case["top_k"]), int) and case["top_k"] > 0, f"{case['case_key']} top_k must be a positive integer")
    keys = [case["case_key"] for case in fixture["cases"]]
    check(len(set(keys)) == len(keys), "case keys must be unique")


def offline_references(fixture: ReplayFixture) -> None:
    """Unique keys, every referenced key in the corpus, one open slot for a two-way tie, and a control KB."""
    known = corpus_keys(fixture)
    check(len(known) == len(fixture["knowledge"]) + len(fixture["memories"]), "corpus keys must be unique")
    for case in fixture["cases"]:
        planted = case["planted"]
        referenced = {case["source_key"], *planted["members"], *planted["tie"], *planted["excluded"], *planted["distractors"]}
        check(referenced <= known, f"{case['case_key']} names a key outside the corpus")
        check(len(planted["tie"]) == 2 and case["top_k"] - len(planted["members"]) == 1, f"{case['case_key']} needs one slot for a two-way cutoff tie")
    refreshed = set(fixture["refresh_knowledge_bases"])
    present = {knowledge_base_of(document["key"]) for document in fixture["knowledge"]}
    check(refreshed < present, "a non-refreshed knowledge control must remain")


def offline_synthetic(fixture: ReplayFixture, embedder: SyntheticEmbedder) -> None:
    """Every fixture text is built only from the declared invented vocabulary and declared filler words."""
    allowed = set(fixture["embedding"]["vocabulary"]) | set(fixture["filler_words"])
    texts = [case["query_text"] for case in fixture["cases"]] + [document["text"] for document in fixture["knowledge"]]
    texts += [memory["text"] for memory in fixture["memories"]]
    for text in texts:
        check(set(TOKEN.findall(text.lower())) <= allowed, f"undeclared word in fixture text: {text!r}")
        embedder.vector(text)
    check(not ROW_ID_SHAPE.search(FIXTURE_PATH.read_text(encoding="utf-8")), "the fixture must not carry a row id")
    emit("synthetic", texts=len(texts), vocabulary=embedder.dimension, filler_words=len(fixture["filler_words"]), embedding_sha256=embedder.identity)


def offline_checks(fixture: ReplayFixture) -> SyntheticEmbedder:
    """Run every check that needs no database and report the representative fixture count."""
    embedder = SyntheticEmbedder(fixture["embedding"])
    for step in (offline_format, offline_classes, offline_references):
        step(fixture)
        print(f"PASS {step.__name__}", flush=True)
    offline_synthetic(fixture, embedder)
    print("PASS offline_synthetic", flush=True)
    counts = {name: sum(case["class"] == name for case in fixture["cases"]) for name in CLASSES}
    emit("representative_count", cases=len(fixture["cases"]), per_class=counts, knowledge_rows=len(fixture["knowledge"]), memory_rows=len(fixture["memories"]))
    return embedder


# ---------------------------------------------------------------------------
# Private service graph: real state, pgvector, memory and knowledge code
# ---------------------------------------------------------------------------


class FixtureAddressBook:
    """The ``pgvector_service_db`` entry for the owned private endpoint, and nothing else."""

    def __init__(self, config: FixtureConfig, schema: str) -> None:
        self.values = {"host": config.host, "port": str(config.port), "user": config.user, "database": config.database, "db_schema": schema}

    def resolve(self, name: str) -> dict[str, object]:
        """Answer the vector plugin's one lookup; any other name is a wiring error."""
        check(name == "pgvector_service_db", f"unexpected address-book lookup {name!r}")
        entries = [{"field_type": "text", "description": key, "value": value} for key, value in self.values.items()]
        return {"action_status": "completed", "data": {"entries": entries}, "error": None}


@dataclass(frozen=True)
class Graph:
    """The production services the replay drives, bound to the private endpoint."""

    state: Any
    vectors: VectorService
    memory: MemoryService
    kb_root: Path


def _completed(result: Mapping[str, object], what: str) -> None:
    """Fail loudly unless a service envelope completed."""
    check(result.get("action_status") == "completed", f"{what} failed: {result!r}")


def _start_vectors(state: Any, config: FixtureConfig, schema: str, identity: str) -> PGVectorServicePlugin:
    """Start the real pgvector plugin through its own lifecycle, on the private endpoint only."""
    plugin = PGVectorServicePlugin()
    services: dict[str, object] = {"state_service": state, "address_book_service": FixtureAddressBook(config, schema)}
    cast(Any, plugin).orchestrator_ref = SimpleNamespace(get_service=services.get)
    plugin.set_vault_service(private_vault(f"{identity}.pgvector_service_plugin.password", []))
    plugin.prepare_for_readiness()
    check(get_config().save_plugin_config(plugin.name, {"pool_size": 2}), "could not save the private vector configuration")
    _completed(asyncio.run(plugin.start_services()), "private vector start")
    return plugin


def _stop_vectors(plugin: PGVectorServicePlugin) -> None:
    """Release the provider role and stop the plugin, closing its pools."""
    for interface in plugin.get_supported_interfaces():
        plugin.unset_as_active_provider(interface)
    _completed(asyncio.run(plugin.stop_services()), "private vector stop")


def _memory_service(state: Any, vectors: VectorService, embedder: SyntheticEmbedder, app_home: Path) -> MemoryService:
    """The real ACT-R memory plugin behind the real memory service, with the pinned embedder."""
    plugin = ACTRMemoryPlugin()
    services: dict[str, object] = {"state_service": state, "vector_service": vectors, "embedding_service": embedder}
    cast(Any, plugin).orchestrator_ref = SimpleNamespace(APP_HOME=str(app_home), get_service=services.get)
    plugin.prepare_for_readiness()
    registry = PluginManager()
    registry.plugins[plugin.name] = plugin
    return MemoryService(registry, plugin.name)


@contextmanager
def private_graph(embedder: SyntheticEmbedder) -> Generator[Graph]:
    """Validate the owned endpoint before any write, then wire production code to it explicitly."""
    config = load_fixture(PRIVATE_DATABASE)
    schema = f"recall_replay_{secrets.token_hex(6)}"
    emit("endpoint", host=config.host, port=config.port, database_key=config.key, schema=schema, ownership="validated")
    with ledger_fixture(PRIVATE_DATABASE, schema=schema) as fixture:
        identity = f"private_fixture_{config.nonce[:12]}"
        with patch.dict(os.environ, {"SOLET_NAME": identity, "APP_HOME": str(fixture.app_home)}):
            vector_plugin = _start_vectors(fixture.state, config, schema, identity)
            try:
                schemas = SchemaManager(fixture.state, fixture.plugin)
                schemas.initialize_schemas([get_memory_schema(), build_memory_vectors_schema(embedder.dimension), get_knowledge_schema()])
                fixture.state.fields.set_schema_manager(schemas)
                registry = PluginManager()
                registry.plugins[vector_plugin.name] = vector_plugin
                vectors = VectorService(registry, vector_plugin.name, fixture.state)
                memory = _memory_service(fixture.state, vectors, embedder, fixture.app_home)
                kb_root = fixture.app_home / "synthetic_knowledge_bases"
                kb_root.mkdir()
                yield Graph(fixture.state, vectors, memory, kb_root)
            finally:
                _stop_vectors(vector_plugin)


# ---------------------------------------------------------------------------
# Seeding and the native selective refresh
# ---------------------------------------------------------------------------


def write_knowledge_files(fixture: ReplayFixture, kb_root: Path) -> dict[str, int]:
    """Write the synthetic knowledge bases under the private root; returns documents per base."""
    documents: dict[str, int] = {}
    for document in fixture["knowledge"]:
        base, name = document["key"].removeprefix("kb:").split("/", 1)
        directory = kb_root / base
        directory.mkdir(exist_ok=True)
        (directory / name).write_text(document["text"], encoding="utf-8")
        documents[base] = documents.get(base, 0) + 1
    return documents


def install(graph: Graph, base: str, documents: int) -> None:
    """The native install: a KB with a record is purged by tag and reindexed whole, under new ids."""
    result = install_kb(base, None, graph.kb_root, graph.state, graph.memory, None, budget=None)
    check(result["status"] == "success" and result["chunk_count"] == documents, f"install of {base} did not index one chunk per document: {result!r}")


def seed(fixture: ReplayFixture, graph: Graph) -> None:
    """Install every knowledge base and remember every memory, each tagged with its logical key."""
    documents = write_knowledge_files(fixture, graph.kb_root)
    for base in sorted(documents):
        install(graph, base, documents[base])
    for memory in fixture["memories"]:
        result = graph.memory.remember(content=memory["text"], tags=[*memory["tags"], KEY_TAG + memory["key"]])
        check(bool(result.get("memory_id")), f"remember failed for {memory['key']}")
    emit("seeded", knowledge_bases=documents, memories=len(fixture["memories"]))


def refresh(fixture: ReplayFixture, graph: Graph) -> None:
    """Reinstall only the refreshed knowledge bases: identical content, fresh memory and vector ids."""
    documents = {base: sum(knowledge_base_of(item["key"]) == base for item in fixture["knowledge"]) for base in fixture["refresh_knowledge_bases"]}
    for base in sorted(documents):
        install(graph, base, documents[base])
    emit("refreshed", knowledge_bases=documents, path="default_knowledge_plugin.kb_lifecycle.install_kb")


# ---------------------------------------------------------------------------
# Snapshot: full enumeration through the state interface
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    """One memory row as the oracle sees it, with its live vectors."""

    key: str
    memory_id: str
    status: str
    memory_type: str
    deleted: bool
    tags: frozenset[str]
    content_sha256: str
    vectors: tuple[tuple[str, tuple[float, ...]], ...]


@dataclass(frozen=True)
class Snapshot:
    """Every memory row and live memory vector at one moment, by logical key."""

    rows: dict[str, Row]
    memory_rows: int
    vector_rows: int
    namespace_vector_count: int

    def by_memory_id(self) -> dict[str, str]:
        """Memory id to logical key, for naming the search's hits."""
        return {row.memory_id: row.key for row in self.rows.values()}

    def identity_digest(self) -> str:
        """Digest of every key with its memory and vector ids: equal only if nothing was written."""
        return canonical_sha256(sorted((row.key, row.memory_id, [vector_id for vector_id, _ in row.vectors]) for row in self.rows.values()))


def logical_key(tags: Iterable[str]) -> str:
    """A memory's ``replay:key:`` tag, or ``kb:<base>/<doc>`` from a knowledge chunk's own tags."""
    values = list(tags)
    keyed = [tag.removeprefix(KEY_TAG) for tag in values if tag.startswith(KEY_TAG)]
    if keyed:
        check(len(keyed) == 1, f"a memory carries {len(keyed)} logical keys")
        return keyed[0]
    bases = [tag.removeprefix(KB_ID_TAG) for tag in values if tag.startswith(KB_ID_TAG)]
    documents = [tag.removeprefix(KB_DOC_TAG) for tag in values if tag.startswith(KB_DOC_TAG)]
    check(len(bases) == 1 and len(documents) == 1, f"a row carries no logical key: {values!r}")
    return f"kb:{bases[0]}/{documents[0]}"


def embedding_values(value: object) -> tuple[float, ...]:
    """A stored embedding as floats. The state layer registers no vector adapter, so it reads pgvector text."""
    check(isinstance(value, str), f"unexpected stored embedding type {type(value).__name__}")
    items = cast(list[object], json.loads(cast(str, value)))
    check(all(isinstance(item, int | float) for item in items), "a stored embedding holds a non-number")
    return tuple(float(cast(float, item)) for item in items)


def live_vectors(state: Any) -> dict[str, list[tuple[str, tuple[float, ...]]]]:
    """Every live memory vector, grouped by the memory it belongs to (segments included)."""
    result = state.read_state(namespace=VECTOR_NAMESPACE, query={"table": TABLE_MEMORY_VECTORS, "unbounded": True})
    _completed(result, "memory vector enumeration")
    grouped: dict[str, list[tuple[str, tuple[float, ...]]]] = {}
    for record in cast(list[dict[str, Any]], result["data"]["records"]):
        if record.get("is_deleted") in (None, 0):
            grouped.setdefault(memory_id_of(str(record["external_id"])), []).append((str(record["id"]), embedding_values(record["embedding"])))
    return grouped


def namespace_count(vectors: VectorService) -> int:
    """The vector service's own count of live vectors, the witness the enumeration must equal."""
    result = cast(dict[str, Any], vectors.get_namespace_stats(VECTOR_NAMESPACE))
    _completed(result, "namespace stats")
    return int(result["data"]["result"]["vector_count"])


def take_snapshot(graph: Graph) -> Snapshot:
    """Enumerate every memory and vector; every vector must belong to a memory and the counts agree."""
    vectors = live_vectors(graph.state)
    memories = get_all_memories(graph.state)
    rows: dict[str, Row] = {}
    for memory in memories:
        tags = frozenset(str(tag) for tag in memory.get("tags", []))
        row = Row(
            key=logical_key(tags),
            memory_id=str(memory["id"]),
            status=str(memory.get("status", "")),
            memory_type=str(memory.get("memory_type", "")),
            deleted=memory.get("is_deleted") not in (None, 0),
            tags=tags,
            content_sha256=hashlib.sha256(str(memory["content"]).encode("utf-8")).hexdigest(),
            vectors=tuple(sorted(vectors.pop(str(memory["id"]), []))),
        )
        check(row.key not in rows, f"duplicate logical key {row.key}")
        rows[row.key] = row
    check(not vectors, f"vectors without a memory row: {len(vectors)}")
    vector_rows = sum(len(row.vectors) for row in rows.values())
    counted = namespace_count(graph.vectors)
    check(vector_rows == counted, f"enumeration saw {vector_rows} vectors, the vector service counts {counted}")
    return Snapshot(rows, len(memories), vector_rows, counted)


# ---------------------------------------------------------------------------
# The independent exact oracle
# ---------------------------------------------------------------------------


def cosine_distance(left: Sequence[float], right: Sequence[float]) -> float:
    """Explicit cosine distance, 1 - cos, in float64."""
    dot = math.fsum(a * b for a, b in zip(left, right, strict=True))
    norm = math.sqrt(math.fsum(a * a for a in left)) * math.sqrt(math.fsum(b * b for b in right))
    return 1.0 - dot / norm


def eligible(row: Row, filters: Filters) -> bool:
    """The recall predicates: live and active, memory type, every required tag, no excluded tag, a vector."""
    if row.deleted or not row.vectors or (row.status != "active" and not filters["include_archived"]):
        return False
    if filters["memory_type"] != "all" and row.memory_type != filters["memory_type"]:
        return False
    return set(filters["tags"]) <= row.tags and not set(filters["exclude_tags"]) & row.tags


@dataclass(frozen=True)
class Exact:
    """The oracle's answer for one case: every row's distance, the eligible ones, and the cutoff split."""

    enumerated: int
    every: dict[str, float]
    distances: dict[str, float]
    ranked: list[str]
    strict: frozenset[str]
    tied: frozenset[str]
    cutoff: float

    @property
    def expected(self) -> int:
        """How many rows a correct answer returns: top_k, or fewer when fewer rows are eligible."""
        return len(self.ranked)

    def logical_answer(self) -> dict[str, object]:
        """The tie-aware exact answer: the rows below the cutoff, the rows tied at it, and the open slots."""
        return {"strict": sorted(self.strict), "tied": sorted(self.tied), "slots_for_tied": self.expected - len(self.strict)}


def row_distances(snapshot: Snapshot, query: Sequence[float]) -> dict[str, float]:
    """Every row's cosine distance to ``query``; a memory's distance is its best segment's."""
    return {row.key: min(cosine_distance(query, vector) for _, vector in row.vectors) for row in snapshot.rows.values() if row.vectors}


def exact_answer(snapshot: Snapshot, query: Sequence[float], filters: Filters, top_k: int) -> Exact:
    """Exhaustive: every enumerated row is measured, then the class predicates select the eligible ones.

    Ties: rows within ``TIE_TOLERANCE`` of the cutoff are interchangeable; the ranked list breaks
    them by logical key only so that it is deterministic.
    """
    every = row_distances(snapshot, query)
    distances = {key: every[key] for key, row in snapshot.rows.items() if eligible(row, filters)}
    ranked = sorted(distances, key=lambda key: (distances[key], key))[:top_k]
    check(bool(ranked), "a case with no eligible row proves nothing")
    cutoff = distances[ranked[-1]]
    strict = frozenset(key for key in distances if distances[key] < cutoff - TIE_TOLERANCE)
    return Exact(len(snapshot.rows), every, distances, ranked, strict, frozenset(key for key in distances if abs(distances[key] - cutoff) <= TIE_TOLERANCE), cutoff)


def tie_aware_hits(actual: Sequence[str], exact: Exact) -> int:
    """Rows below the cutoff found, plus tied rows found up to the slots the cutoff leaves open."""
    returned = set(actual)
    return len(returned & exact.strict) + min(len(returned & exact.tied), exact.expected - len(exact.strict))


def planted_controls(case: Case, exact: Exact) -> dict[str, object]:
    """The planted witnesses must hold on the oracle, or the case proves nothing."""
    planted = case["planted"]
    check(set(planted["members"]) <= exact.strict, f"{case['case_key']} planted members are not exact members")
    check(exact.tied == frozenset(planted["tie"]) and exact.expected - len(exact.strict) == 1, f"{case['case_key']} planted cutoff tie does not hold")
    for key in planted["excluded"]:
        check(key not in exact.distances and exact.every[key] < exact.cutoff, f"{case['case_key']} {key} is not a closer excluded candidate")
    for key in planted["distractors"]:
        check(key in exact.distances and key not in exact.strict | exact.tied, f"{case['case_key']} {key} is not an eligible distractor")
    return {"members": len(planted["members"]), "tie": len(planted["tie"]), "excluded_closer": len(planted["excluded"]), "distractors": len(planted["distractors"])}


# ---------------------------------------------------------------------------
# Replay and the legacy row-id roster
# ---------------------------------------------------------------------------


def recall(graph: Graph, case: Case) -> list[dict[str, Any]]:
    """The native recall through the memory service, with the case's complete filter arguments."""
    filters = case["filters"]
    result = graph.memory.recall(
        query=case["query_text"],
        top_k=case["top_k"],
        memory_type=filters["memory_type"],
        include_archived=filters["include_archived"],
        tags=list(filters["tags"]),
        exclude_ids=None,
        score_by_similarity=filters["score_by_similarity"],
        exclude_tags=list(filters["exclude_tags"]),
    )
    return cast(list[dict[str, Any]], result["memories"])


def ann_loss(graph: Graph, snapshot: Snapshot, case: Case, query: list[float], exact: Exact, actual: Sequence[str]) -> dict[str, object]:
    """Why the native result differs: is an exact row absent from the HNSW candidates themselves?

    Asks the vector service for as many candidates as there are vectors, under the metadata filter
    the recall builds, so only HNSW graph coverage can leave an exact row out.
    """
    filters = case["filters"]
    result = cast(
        dict[str, Any],
        graph.vectors.search_similar(
            namespace=VECTOR_NAMESPACE,
            query_vector=query,
            top_k=snapshot.vector_rows,
            filters=build_recall_filters(filters["memory_type"], filters["include_archived"]) or None,
        ),
    )
    _completed(result, "candidate coverage search")
    names = snapshot.by_memory_id()
    candidates = {names[memory_id_of(str(hit["external_id"]))] for hit in result["data"]["result"]["results"]}
    wanted = (exact.strict | exact.tied) - set(actual)
    return {
        "candidates_returned": len(candidates),
        "vectors_present": snapshot.vector_rows,
        "exact_rows_not_returned": len(wanted),
        "absent_from_hnsw_candidates": len(wanted - candidates),
        "cause": "hnsw_candidate_coverage" if wanted - candidates else "after_search",
    }


def native_hits(graph: Graph, snapshot: Snapshot, case: Case, exact: Exact) -> tuple[list[str], float, str | None]:
    """The native result as logical keys, the largest distance gap from the oracle, and any error.

    A returned row the oracle finds ineligible has no oracle distance, so its gap is infinite.
    """
    names = snapshot.by_memory_id()
    actual: list[str] = []
    gap = 0.0
    try:
        for hit in recall(graph, case):
            key = names[str(hit["id"])]
            actual.append(key)
            gap = max(gap, abs((1.0 - float(hit["similarity"])) - exact.distances[key]) if key in exact.distances else math.inf)
    except (FrameworkError, RuntimeError, ValueError, KeyError) as failure:
        return actual, gap, f"{type(failure).__name__}: {failure}"
    return actual, gap, None


def replay_case(graph: Graph, snapshot: Snapshot, embedder: SyntheticEmbedder, case: Case) -> dict[str, object]:
    """One case in one phase: the exact answer, its controls, and the measured native result."""
    query = embedder.vector(case["query_text"])
    exact = exact_answer(snapshot, query, case["filters"], case["top_k"])
    controls = planted_controls(case, exact)
    actual, gap, error = native_hits(graph, snapshot, case, exact)
    hits = tie_aware_hits(actual, exact)
    ann_exact = error is None and hits == exact.expected == len(actual)
    return {
        "case_key": case["case_key"],
        "class": case["class"],
        "filters_sha256": canonical_sha256(dict(case["filters"])),
        "query_text_sha256": hashlib.sha256(case["query_text"].encode("utf-8")).hexdigest(),
        "query_embedding_sha256": canonical_sha256(query),
        "eligible": len(exact.distances),
        "enumerated": exact.enumerated,
        "exact": exact.logical_answer(),
        "exact_ranked": exact.ranked,
        "exact_distances": {key: round(exact.distances[key], 9) for key in exact.ranked},
        "actual": actual,
        "max_distance_delta": gap,
        "hits": hits,
        "expected": exact.expected,
        "recall": hits / exact.expected,
        "ann_exact": ann_exact,
        "ann_loss": None if ann_exact or error is not None else ann_loss(graph, snapshot, case, query, exact, actual),
        "error": error,
        "controls": controls,
    }


def by_class(cases: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, object]]:
    """Counts, eligibility, tie-aware hits, recall and errors per class, with each class's filter digests."""
    summary: dict[str, dict[str, object]] = {}
    for name in CLASSES:
        group = [case for case in cases if case["class"] == name]
        hits, expected = sum(int(case["hits"]) for case in group), sum(int(case["expected"]) for case in group)
        summary[name] = {
            "cases": len(group),
            "eligible": sum(int(case["eligible"]) for case in group),
            "hits": hits,
            "expected": expected,
            "recall": hits / expected,
            "errors": sum(case["error"] is not None for case in group),
            "filters_sha256": sorted({str(case["filters_sha256"]) for case in group}),
        }
    return summary


def exact_digest(cases: Sequence[Mapping[str, Any]]) -> str:
    """Digest of each case's inputs, eligibility and tie-aware exact answer: must not change across the refresh."""
    return canonical_sha256([[case[field] for field in ("case_key", "filters_sha256", "query_text_sha256", "query_embedding_sha256", "eligible", "exact")] for case in cases])


def replay_phase(phase: str, fixture: ReplayFixture, graph: Graph, embedder: SyntheticEmbedder) -> dict[str, Any]:
    """Replay the stored roster on one snapshot; the replay itself must write nothing."""
    stored = load_replay_fixture()
    roster = canonical_roster(stored["cases"])
    check(canonical_sha256(roster) == fixture["roster_sha256"], f"{phase}: stored roster digest changed")
    snapshot = take_snapshot(graph)
    cases = [replay_case(graph, snapshot, embedder, case) for case in sorted(stored["cases"], key=lambda item: item["case_key"])]
    check(take_snapshot(graph).identity_digest() == snapshot.identity_digest(), f"{phase}: the replay changed the snapshot")
    check(all(cast(float, case["max_distance_delta"]) <= DISTANCE_TOLERANCE for case in cases), f"{phase}: a returned row is ineligible or its distance disagrees with the oracle")
    receipt: dict[str, Any] = {
        "phase": phase,
        "roster_sha256": canonical_sha256(roster),
        "roster_cases": len(roster),
        "embedding_sha256": embedder.identity,
        "snapshot": {"memory_rows": snapshot.memory_rows, "vector_rows": snapshot.vector_rows, "namespace_vector_count": snapshot.namespace_vector_count, "witness": "full enumeration through the state interface"},
        "cases": cases,
        "by_class": by_class(cases),
        "errors": sum(case["error"] is not None for case in cases),
        "exact_sha256": exact_digest(cases),
    }
    receipt["proof_sha256"] = canonical_sha256({"roster": receipt["roster_sha256"], "cases": cases})
    emit("phase", **receipt)
    return receipt


def legacy_roster(fixture: ReplayFixture, snapshot: Snapshot) -> dict[str, str]:
    """What the old benchmark kept: each case's source vector row id, and no text, class or filter."""
    roster: dict[str, str] = {}
    for case in fixture["cases"]:
        row = snapshot.rows[case["source_key"]]
        check(len(row.vectors) == 1, f"{case['source_key']} has {len(row.vectors)} vectors")
        roster[case["case_key"]] = row.vectors[0][0]
    return roster


def legacy_lookup(graph: Graph, roster: Mapping[str, str]) -> dict[str, list[str]]:
    """Look each stored row id up again; only "not found" counts as missing, any other failure stops."""
    outcome: dict[str, list[str]] = {"surviving": [], "missing": []}
    for case_key, vector_id in sorted(roster.items()):
        result = cast(dict[str, Any], graph.vectors.get_vector(VECTOR_NAMESPACE, vector_id))
        if result.get("action_status") == "completed":
            outcome["surviving"].append(case_key)
            continue
        message = str(cast(dict[str, Any], result.get("error") or {}).get("message", ""))
        check(message.startswith("Vector not found"), f"legacy lookup of {case_key} failed for another reason: {message}")
        outcome["missing"].append(case_key)
    return outcome


def legacy_proof(fixture: ReplayFixture, roster: Mapping[str, str], before: Mapping[str, list[str]], after: Mapping[str, list[str]]) -> dict[str, object]:
    """The red proof: complete before, then exactly the refreshed sources missing, and no score."""
    refreshed = set(fixture["refresh_knowledge_bases"])
    predicted = sorted(case["case_key"] for case in fixture["cases"] if case["source_key"].startswith("kb:") and knowledge_base_of(case["source_key"]) in refreshed)
    check(not before["missing"] and len(before["surviving"]) == len(roster), "the legacy roster must resolve fully before the refresh")
    check(after["missing"] == predicted and len(after["missing"]) > 0, f"legacy missing inputs {after['missing']} differ from the refreshed sources {predicted}")
    proof: dict[str, object] = {
        "expected": len(roster),
        "surviving": len(after["surviving"]),
        "missing": len(after["missing"]),
        "missing_cases": after["missing"],
        "verdict": "refused: the old row-id roster lost inputs; no refill, resampling or partial-cohort score",
        "score": None,
    }
    emit("legacy", **proof)
    return proof


# ---------------------------------------------------------------------------
# Churn and the before/after pairing
# ---------------------------------------------------------------------------


def _ids(rows: Iterable[Row]) -> tuple[set[str], set[str]]:
    """The memory ids and vector ids of ``rows``."""
    selected = list(rows)
    return {row.memory_id for row in selected}, {vector_id for row in selected for vector_id, _ in row.vectors}


def id_overlap(old: Snapshot, new: Snapshot, keys: Sequence[str]) -> tuple[int, int]:
    """How many memory ids and vector ids the rows of ``keys`` share across the refresh; counts must match."""
    old_memory, old_vectors = _ids(old.rows[key] for key in keys)
    new_memory, new_vectors = _ids(new.rows[key] for key in keys)
    check(len(old_memory) == len(new_memory) == len(keys) and len(old_vectors) == len(new_vectors), "the refresh changed a row count")
    return len(old_memory & new_memory), len(old_vectors & new_vectors)


def unchanged_logical_rows(old: Snapshot, new: Snapshot) -> None:
    """The same logical corpus, each row with the same content and the same filter tags."""
    check(set(old.rows) == set(new.rows), "the refresh changed the logical corpus")
    for key, row in old.rows.items():
        check((row.content_sha256, row.tags) == (new.rows[key].content_sha256, new.rows[key].tags), f"{key} content or filter tags changed")


def churn_proof(fixture: ReplayFixture, old: Snapshot, new: Snapshot) -> dict[str, object]:
    """Deliberate id churn: refreshed rows share no id, query source rows included; control rows keep theirs."""
    unchanged_logical_rows(old, new)
    refreshed_bases = set(fixture["refresh_knowledge_bases"])
    refreshed = sorted(key for key in old.rows if key.startswith("kb:") and knowledge_base_of(key) in refreshed_bases)
    control = sorted(set(old.rows) - set(refreshed))
    sources = sorted({case["source_key"] for case in fixture["cases"]} & set(refreshed))
    memory_overlap, vector_overlap = id_overlap(old, new, refreshed)
    source_memory_overlap, source_vector_overlap = id_overlap(old, new, sources)
    proof: dict[str, object] = {
        "refreshed_rows": len(refreshed),
        "memory_id_overlap": memory_overlap,
        "vector_id_overlap": vector_overlap,
        "regenerated_source_rows": len(sources),
        "source_memory_id_overlap": source_memory_overlap,
        "source_vector_id_overlap": source_vector_overlap,
        "control_rows": len(control),
        "control_unchanged": sum(_ids([old.rows[key]]) == _ids([new.rows[key]]) for key in control),
    }
    check(memory_overlap == vector_overlap == 0 and len(sources) > 0, f"the refresh did not regenerate ids: {proof}")
    check(proof["control_unchanged"] == len(control), f"a non-refreshed control row changed: {proof}")
    emit("churn", **proof)
    return proof


def pairing_proof(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, object]:
    """Identical roster and digest, a per-case bijection, the same inputs and the same exact answers."""
    check(before["roster_sha256"] == after["roster_sha256"], "roster digest differs between phases")
    first = {case["case_key"]: case for case in before["cases"]}
    second = {case["case_key"]: case for case in after["cases"]}
    check(set(first) == set(second) and len(first) == before["roster_cases"] == after["roster_cases"], "the phases are not a bijection over the roster")
    check(before["exact_sha256"] == after["exact_sha256"], "inputs, eligibility or exact answers differ between phases")
    check(before["errors"] == after["errors"] == 0, "execution errors in a replay phase")
    proof: dict[str, object] = {"cases": len(first), "input_loss": 0, "eligibility_and_exact_equal": len(first), "roster_sha256": before["roster_sha256"], "exact_sha256": before["exact_sha256"]}
    emit("pairing", **proof)
    return proof


def ann_summary(phases: Sequence[Mapping[str, Any]]) -> dict[str, object]:
    """Measured, not gated: the native recall result against the exact answer, per phase."""
    summary: dict[str, object] = {}
    for phase in phases:
        cases = cast(list[dict[str, Any]], phase["cases"])
        differing = [case for case in cases if not case["ann_exact"]]
        summary[str(phase["phase"])] = {
            "cases_exact": len(cases) - len(differing),
            "cases_differing": {case["case_key"]: case["ann_loss"] for case in differing},
            "max_distance_delta": max(float(case["max_distance_delta"]) for case in cases),
        }
    emit("ann", **summary)
    return summary


def replay(fixture: ReplayFixture, embedder: SyntheticEmbedder) -> dict[str, object]:
    """Seed, capture the legacy roster, replay, refresh, prove churn and the red proof, replay again."""
    with private_graph(embedder) as graph:
        seed(fixture, graph)
        before_snapshot = take_snapshot(graph)
        roster = legacy_roster(fixture, before_snapshot)
        legacy_before = legacy_lookup(graph, roster)
        before = replay_phase("before", fixture, graph, embedder)
        refresh(fixture, graph)
        after_snapshot = take_snapshot(graph)
        churn = churn_proof(fixture, before_snapshot, after_snapshot)
        legacy = legacy_proof(fixture, roster, legacy_before, legacy_lookup(graph, roster))
        after = replay_phase("after", fixture, graph, embedder)
    pairing = pairing_proof(before, after)
    return {
        "roster_sha256": fixture["roster_sha256"],
        "exact_sha256": pairing["exact_sha256"],
        "proof_sha256": {"before": before["proof_sha256"], "after": after["proof_sha256"]},
        "pairing": pairing,
        "churn": churn,
        "legacy": legacy,
        "ann": ann_summary([before, after]),
        "by_class": {"before": before["by_class"], "after": after["by_class"]},
    }


def main() -> int:
    """Offline checks always; the private replay only under the provisioner's manifest, else SKIP 77."""
    fixture = load_replay_fixture()
    embedder = offline_checks(fixture)
    if not os.environ.get(MANIFEST_ENV):
        return skip_fixture()
    emit("summary", **replay(fixture, embedder))
    print("PASS recall_benchmark_replay", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
