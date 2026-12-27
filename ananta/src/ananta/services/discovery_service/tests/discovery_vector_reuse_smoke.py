#!/usr/bin/env python3
"""A start computes a vector only for a new or changed text or model (no pytest).

Run:
    .venv/bin/python3 ananta/src/ananta/services/discovery_service/tests/discovery_vector_reuse_smoke.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[6]
sys.path.insert(0, str(_REPO_ROOT / "ananta" / "src"))

from ananta.services.discovery_service.service import DiscoveryService  # noqa: E402

_A = "plugin::fixture::a"  # wint:negative-fixture
_B = "plugin::fixture::b"  # wint:negative-fixture


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"action_status": "completed", "data": data}


class _Fakes:
    """State, embedding and vector services in one; rows live across starts."""

    def __init__(self) -> None:
        self.rows: dict[str, str] = {}
        self.computed = 0
        self.model = "model-one"

    def create_schema(self, **_kwargs: Any) -> dict[str, Any]:
        return _ok({})

    def read_state(self, namespace: str, query: dict[str, Any]) -> dict[str, Any]:
        rows = [{"external_id": k, "metadata": m} for k, m in self.rows.items()]
        return _ok({"records": rows})

    def get_embedding_dimension(self, model: str | None = None) -> dict[str, Any]:
        return _ok({"result": {"model": self.model, "dimension": 1}})

    def generate_embeddings(self, inputs: list[str], input_type: str) -> dict[str, Any]:
        self.computed += 1
        return _ok({"result": {"embeddings": [[1.0]], "dimension": 1}})

    def store_vectors(self, namespace: str, vectors: list[dict[str, Any]]) -> dict[str, Any]:
        for vector in vectors:
            assert vector["external_id"] not in self.rows, "external_id is unique"
            self.rows[vector["external_id"]] = json.dumps(vector["metadata"])
        return _ok({})

    def delete_all_in_namespace(self, namespace: str) -> dict[str, Any]:
        self.rows.clear()  # the deliberate clear of a rebuild
        return _ok({"deleted_count": 0})

    def delete_by_external_ids(self, namespace: str, external_ids: list[str]) -> dict[str, Any]:
        for external_id in external_ids:
            del self.rows[external_id]
        return _ok({})


def _start(fakes: _Fakes, processes: dict[str, object]) -> int:
    """Run one start and return how many embeddings it computed."""
    before = fakes.computed
    DiscoveryService(
        app_home=str(_REPO_ROOT),
        state_service=fakes,  # type: ignore[arg-type]
        embedding_service=fakes,
        vector_service=fakes,
        process_registry={"processes": processes},
    )
    return fakes.computed - before


def main() -> int:
    fakes = _Fakes()
    both: dict[str, object] = {_A: {"description": "a"}, _B: {"description": "b"}}
    changed: dict[str, object] = {**both, _B: {"description": "b changed"}}
    hidden: dict[str, object] = {**changed, _B: {"is_discoverable": False}}

    checks = {"first start computes all": _start(fakes, both) == 2}
    checks["same processes compute none"] = _start(fakes, both) == 0
    checks["one changed text computes one"] = _start(fakes, changed) == 1
    checks["a process not due loses its vector"] = _start(fakes, hidden) == 0 and set(fakes.rows) == {_A}
    checks["a gone process loses its vector"] = _start(fakes, {_B: changed[_B]}) == 1 and set(fakes.rows) == {_B}
    fakes.model = "model-two"
    checks["another model computes all"] = _start(fakes, changed) == 2
    fakes.rows = {key: json.dumps({"process_key": key}) for key in fakes.rows}
    checks["a row without a text is computed"] = _start(fakes, changed) == 2

    failed = [label for label, passed in checks.items() if not passed]
    print(f"passed {len(checks) - len(failed)}/{len(checks)}")
    for label in failed:
        print(f"  FAIL: {label}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
