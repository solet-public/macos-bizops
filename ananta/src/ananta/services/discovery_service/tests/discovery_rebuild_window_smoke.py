#!/usr/bin/env python3
"""A registered process is found by key while its vectors are computed (no pytest).

Drives the real start route (``build_and_populate_registry`` without discovery,
then ``populate_discovery_after_registration``) and ``rebuild_index``, with an
embedding service that blocks on its first vector. All services are fakes.

Run:
    .venv/bin/python3 ananta/src/ananta/services/discovery_service/tests/discovery_rebuild_window_smoke.py
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[6]
sys.path.insert(0, str(_REPO_ROOT / "ananta" / "src"))

from ananta.core.orchestration.managers.process_registry_manager import (  # noqa: E402
    ProcessRegistryManager,
)
from ananta.services.discovery_service.service import DiscoveryService  # noqa: E402

_BUILDER = "ananta.core.orchestration.managers.process_registry_manager.build_process_registry"
_FIRST = "plugin::fixture::first"  # wint:negative-fixture
_LAST = "plugin::fixture::last"  # wint:negative-fixture
_GONE = "plugin::fixture::gone"  # wint:negative-fixture
_NEW = "plugin::fixture::new"  # wint:negative-fixture
_ABSENT = "plugin::fixture::absent"  # wint:negative-fixture
_ENTRY = {"description": "fixture"}
_REGISTRY: dict[str, object] = {"processes": {_FIRST: _ENTRY, _LAST: _ENTRY}}


def _ok(result: dict[str, Any]) -> dict[str, Any]:
    return {"action_status": "completed", "data": {"result": result}}


class _Fakes:
    """State, embedding and vector services in one; process vectors wait for the gate."""

    def __init__(self) -> None:
        self.gate, self.holding = threading.Event(), threading.Event()
        self.stored: list[str] = [_GONE]  # left by the version before

    def create_schema(self, **_kwargs: Any) -> dict[str, Any]:
        return _ok({})

    def read_state(self, **_kwargs: Any) -> dict[str, Any]:
        return {"action_status": "completed", "data": {"records": []}}

    def get_embedding_dimension(self) -> dict[str, Any]:
        return _ok({"model": "fixture"})

    def generate_embeddings(self, inputs: list[str], input_type: str) -> dict[str, Any]:
        if not inputs[0].startswith("search_query:"):
            self.holding.set()
            self.gate.wait(10)
        return _ok({"embeddings": [[1.0]], "dimension": 1})

    def store_vectors(self, namespace: str, vectors: list[dict[str, Any]]) -> dict[str, Any]:
        self.stored += [vector["external_id"] for vector in vectors]
        return _ok({})

    def delete_all_in_namespace(self, namespace: str) -> dict[str, Any]:
        self.stored.clear()
        return _ok({})

    def search_similar(self, **_kwargs: Any) -> dict[str, Any]:
        return _ok({"results": [{"metadata": {"process_key": k}} for k in self.stored]})


def _found(service: DiscoveryService, key: str) -> bool:
    return service.get_process_schema(key).get("action_status") == "completed"


def _while_blocked(fakes: _Fakes, run: Callable[[], None], check: Callable[[], bool]) -> bool:
    fakes.gate.clear()
    fakes.holding.clear()
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    result = fakes.holding.wait(10) and check()
    fakes.gate.set()
    worker.join(10)
    return result


def main() -> int:
    fakes = _Fakes()
    service = DiscoveryService(
        app_home=str(_REPO_ROOT),
        state_service=fakes,  # type: ignore[arg-type]
        embedding_service=fakes,
        vector_service=fakes,
        min_similarity_threshold=0.5,
    )
    manager = ProcessRegistryManager(object(), fakes, object())  # type: ignore[arg-type]
    manager.set_discovery_service(service)
    with patch(_BUILDER, return_value=_REGISTRY):
        manager.build_and_populate_registry(populate_discovery=False)

    checks = {
        "registry built: the last process is found": _found(service, _LAST),
        "an absent key is not found": "Process not found" in str(service.get_process_schema(_ABSENT).get("error")),
        "a gone process's vector is left out": service.query_process_registry("q").get("process_keys") == [],
        "first vector blocked: the last process is found": _while_blocked(
            fakes,
            manager.populate_discovery_after_registration,
            lambda: _found(service, _LAST),
        ),
        "rebuild: found while blocked, and a removed process is gone": _while_blocked(
            fakes,
            lambda: service.rebuild_index({"processes": {_NEW: _ENTRY, _LAST: _ENTRY}}),
            lambda: _found(service, _LAST) and not _found(service, _FIRST),
        ),
    }
    failed = [label for label, passed in checks.items() if not passed]
    print(f"passed {len(checks) - len(failed)}/{len(checks)}")
    for label in failed:
        print(f"  FAIL: {label}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
