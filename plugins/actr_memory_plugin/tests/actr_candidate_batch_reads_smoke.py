"""Bound Knowledge search candidate reads through real private PostgreSQL."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

if TYPE_CHECKING:
    from g1_actr_registered_admission_smoke import Harness


def candidate_statement_budget(harness: Harness) -> None:
    """A real Knowledge search over ACT-R and private PostgreSQL."""
    from ananta.services.knowledge_service import KnowledgeService
    from default_knowledge_plugin.constants import TABLE_KNOWLEDGE_INSTALL
    from default_knowledge_plugin.plugin import DefaultKnowledgePlugin

    context = harness.context
    plugin = DefaultKnowledgePlugin()
    context.registry.plugins[plugin.name] = plugin
    context.wire(plugin)
    context.schemas.initialize_schemas(plugin.get_schema_definitions())
    context.manager.save_plugin_config(plugin.name, {"knowledge_base_root": str(context.app_home)})
    plugin.prepare_for_readiness()
    search = KnowledgeService(context.registry, plugin.name).search
    for name in ("owned-a", "owned-b"):
        result = harness.state.write_state(
            plugin.name,
            {
                "table": TABLE_KNOWLEDGE_INSTALL,
                "record": {
                    "name": name,
                    "source_type": "local",
                    "resolved_path": str(context.app_home),
                    "indexed_at": "2026-11-27",
                },
            },
        )
        assert result["action_status"] == "completed", result

    def remember(index: int, name: str, *, eligible: bool = True) -> str:
        document = max(index, 1)
        tags = ["knowledge:official", "knowledge:scope:workspace", f"knowledge:kb_id:{name}", f"knowledge:doc:{document}.md"]
        result = harness.backend.records.remember(f"Owned retrieval fixture {index}", tags=tags if eligible else [], embed=False)
        return str(result["memory_id"])

    semantic = [remember(index, "owned-a") for index in range(10)]
    diversity = remember(10, "owned-b")
    untagged = remember(11, "owned-a", eligible=False)
    provider = context.registry.plugins["postgres_state_management_plugin"]._get_provider()
    observed_candidate_reads(harness, search, provider, semantic, diversity, untagged)
    assert_candidate_read_failure(harness, semantic[0])
    print("PASS Knowledge candidate statement budget and ordered top eight")


def observed_candidate_reads(harness: Harness, search: Any, provider: Any, semantic: list[str], diversity: str, untagged: str) -> None:
    select = provider.select
    counts: list[int] = []

    def observed_select(namespace: str, table: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows = cast(list[dict[str, Any]], select(namespace, table, *args, **kwargs))
        if (namespace, table) == ("actr_memory_plugin", "memory"):
            counts[-1] += 1
            rows.reverse()
        return rows

    orders = [(size, semantic) for size in (0, 12, 100, 101, 205)]
    orders.append((12, [semantic[1], semantic[0], *semantic[2:]]))
    for size, order in orders:
        missing = [f"owned-missing-{index}" for index in range(size - 11)]
        first = [*order, untagged, *missing]
        second = [*first, diversity]
        if size:
            pools = iter((first, second))
            # The first two tied memories refer to the same document.
            expected = [order[0], *order[2:], diversity]
            limits = [(size + 99) // 100, (size - 10 + 99) // 100]
        else:
            pools = iter(([],))
            expected = []
            limits = [0]
        counts.clear()

        def vector_search(pools: Iterator[list[str]] = pools, **_options: Any) -> dict[str, Any]:
            counts.append(0)
            return vector_response(next(pools))

        with patch.object(provider, "select", observed_select), patch.object(harness.vectors, "search_similar", vector_search):
            results = search("owned candidate reads", top_k=8)["data"]["results"]
        assert [row["memory_id"] for row in results] == expected
        print(f"Knowledge candidate SELECTs for {size}: {counts}, limits {limits}")
        assert len(counts) == len(limits) and all(actual <= limit for actual, limit in zip(counts, limits, strict=True)), (counts, limits)
        assert sum(counts) <= 96


def vector_response(memory_ids: list[str]) -> dict[str, Any]:
    hits = [{"external_id": key, "distance": 0.0} for key in memory_ids]
    if memory_ids:
        hits.append({"external_id": f"{memory_ids[0]}:1", "distance": 0.2})
    return {"data": {"result": {"results": hits}}}


def assert_candidate_read_failure(harness: Harness, memory_id: str) -> None:
    from ananta.error_handling import FrameworkError

    refusal = {"action_status": "error", "error": "owned candidate read refusal"}
    with patch.object(harness.state, "read_state", return_value=refusal), patch.object(harness.vectors, "search_similar", return_value=vector_response([memory_id])):
        try:
            harness.backend.recall.recall("owned read failure", score_by_similarity=True)
        except FrameworkError as error:
            assert "owned candidate read refusal" in str(error), error
        else:
            raise AssertionError("candidate read refusal was swallowed")


def main() -> int:
    from g1_actr_registered_admission_smoke import ROOT, ACTRMemoryPlugin, Harness, fixture_import_paths

    fixture_import_paths()
    from default_scheduling_plugin.plugin import SchedulingPlugin

    from quality_gates.tests.fast_return_census import Probe, Settings
    from quality_gates.tests.fast_return_census_context import plugin_context

    assert SchedulingPlugin.__module__ == "default_scheduling_plugin.plugin"
    with tempfile.TemporaryDirectory(prefix="actr-candidate-batch-", dir=ROOT / "workbench") as directory:
        scratch = Path(directory).resolve()
        with plugin_context(ROOT, scratch, "actr_memory_plugin", ACTRMemoryPlugin, Probe(Settings()), []) as context:
            candidate_statement_budget(Harness(context))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
