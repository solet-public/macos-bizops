#!/usr/bin/env python3
"""Unit smoke: tagged exports read a subset and preserve ALL-tag matching.

Unified-memory-passthrough Slice 1(b). ``export_memories(tags=...)`` filters with
ALL semantics (a record must carry EVERY listed tag, matching recall's documented
tag filter), so a per-origin hydrate export cannot leak another agent's projection.
The load-bearing case: two origins seeded, ``tags=["agent_memory",
"agent_memory:origin:<X>"]`` exports ONLY origin X.

PURE UNIT (no DB): captures the state reads and compares the exported JSON
records with a whole-table read filtered by all requested tags.

Run::

    .venv/bin/python3 plugins/actr_memory_plugin/tests/actr_memory_export_tag_filter_smoke.py
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "actr_memory_plugin" / "src"))

importlib.import_module("ananta.core.config.config_manager")
from actr_memory_plugin.record_helpers import filter_memories_by_all_tags, serialize_memory_for_storage  # noqa: E402
from actr_memory_plugin.transfer import MemoryTransfer  # noqa: E402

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


_ORIGIN_A = "agent_memory:origin:claude_code.a"
_ORIGIN_B = "agent_memory:origin:codex"


def _fixtures() -> list[dict[str, Any]]:
    return [
        {"id": "a1", "tags": ["agent_memory", _ORIGIN_A, "agent_memory:slot:a:one"]},
        {"id": "a2", "tags": ["agent_memory", _ORIGIN_A, "agent_memory:slot:a:two"]},
        {"id": "b1", "tags": ["agent_memory", _ORIGIN_B, "agent_memory:slot:b:one"]},
        {"id": "plain", "tags": ["conversation"]},
        {"id": "notags", "tags": []},
    ]


def _ids(memories: list[dict[str, Any]]) -> set[str]:
    return {m["id"] for m in memories}


def test_all_semantics_and_origin_isolation() -> None:
    memories = _fixtures()

    umbrella_only = _ids(filter_memories_by_all_tags(memories, ["agent_memory"]))
    _check(
        umbrella_only == {"a1", "a2", "b1"},
        f"umbrella tag returns all agent_memory records across origins (got {sorted(umbrella_only)})",
    )

    origin_a = _ids(filter_memories_by_all_tags(memories, ["agent_memory", _ORIGIN_A]))
    _check(
        origin_a == {"a1", "a2"},
        f"ALL filter [agent_memory, origin:A] returns ONLY origin A (got {sorted(origin_a)}) — the leak guard",
    )

    origin_b = _ids(filter_memories_by_all_tags(memories, ["agent_memory", _ORIGIN_B]))
    _check(
        origin_b == {"b1"},
        f"origin B isolated from origin A (got {sorted(origin_b)})",
    )

    none_all = _ids(filter_memories_by_all_tags(memories, None))
    _check(none_all == _ids(memories), "tags=None returns every record unchanged")

    empty_all = _ids(filter_memories_by_all_tags(memories, []))
    _check(empty_all == _ids(memories), "tags=[] returns every record unchanged")

    absent = filter_memories_by_all_tags(memories, ["agent_memory", "agent_memory:origin:nobody"])
    _check(absent == [], "a tag no record fully carries returns empty (not a partial match)")

    # Subset must NOT satisfy an ALL filter: a record with the umbrella but not the
    # origin is excluded when both are required.
    subset = _ids(filter_memories_by_all_tags([{"id": "u", "tags": ["agent_memory"]}], ["agent_memory", _ORIGIN_A]))
    _check(subset == set(), "umbrella-only record excluded when origin tag also required (ALL, not ANY)")


class _ExportState:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.reads: list[tuple[str, dict[str, Any]]] = []

    def read_state(self, namespace: str, query: dict[str, Any]) -> dict[str, Any]:
        self.reads.append((namespace, query))
        filters = query.get("filters", {})
        status = filters.get("status")
        tag_filter = filters.get("tags")
        rows = [serialize_memory_for_storage(row) for row in self.rows if (status is None or row["status"] == status) and (tag_filter is None or tag_filter["value"] in row["tags"])]
        return {"action_status": "completed", "data": {"records": rows}}


def test_export_reads_and_records() -> None:
    rows = [{**row, "status": "active", "content": f"memory {row['id']}"} for row in _fixtures()] + [
        {"id": "archived", "status": "archived", "tags": ["agent_memory", _ORIGIN_A], "content": "archived memory"},
        {"id": "origin-only", "status": "active", "tags": [_ORIGIN_A], "content": "origin without umbrella"},
    ]
    active_rows = [row for row in rows if row["status"] == "active"]
    state = _ExportState(rows)
    backend = object.__new__(MemoryTransfer)
    backend.state_service = state
    tags = ["agent_memory", _ORIGIN_A]
    tag_filter = {"op": "json_array_contains", "value": tags[0]}
    cases: list[tuple[str, list[str] | None, bool, dict[str, Any] | None]] = [
        ("untagged active", None, False, {"status": "active"}),
        ("empty tag list, all statuses", [], True, {}),
        ("tagged active", tags, False, {"tags": tag_filter, "status": "active"}),
        ("tagged with archived", tags, True, {"tags": tag_filter}),
        ("empty first tag", ["", _ORIGIN_A], True, None),
        ("empty later tag", ["agent_memory", ""], True, None),
    ]
    with TemporaryDirectory() as directory:
        output = Path(directory) / "snapshot.json"
        backend.export_allowed_roots = [directory]
        for label, requested_tags, include_archived, filters in cases:
            state.reads.clear()
            result = backend.export_memories(file_path=str(output), tags=requested_tags, include_archived=include_archived)
            snapshot = json.loads(output.read_text(encoding="utf-8"))
            expected = filter_memories_by_all_tags(rows if include_archived else active_rows, requested_tags)
            _check(
                sorted(snapshot["memories"], key=lambda row: row["id"]) == sorted(expected, key=lambda row: row["id"]) and snapshot["memory_count"] == result["memory_count"] == len(expected),
                f"{label}: complete exported records and count match whole-table filtering",
            )
            if filters is not None:
                query: dict[str, Any] = {"table": "memory", "unbounded": True}
                if filters:
                    query["filters"] = filters
                _check(state.reads == [("actr_memory_plugin", query)], f"{label}: exactly one expected read, got {state.reads}")


def main() -> int:
    print("=== actr_memory_export_tag_filter_smoke ===")
    test_all_semantics_and_origin_isolation()
    test_export_reads_and_records()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    if _failed:
        for label in _failed:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
