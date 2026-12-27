"""Slow probes get larger Manager budgets; other probes keep 30 s (iss_1086dfbb)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_ROOT), str(_ROOT / "solet_cli" / "src")]

from solet_manager.adapter_protocol import (  # noqa: E402
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    PROBE_TIMEOUT_OVERRIDES,
    probe_timeout_seconds,
)
from solet_manager.operation_records import operation_probe_request  # noqa: E402

from bootstrap_adapter.postgres_compatibility import APP_LOGIN_WAIT_SECONDS  # noqa: E402

_LLAMA_PROBE_REF = "setup::llama_cpp.server_available"
_ROSTER_PROBE_REF = "service_interface::lifecycle_management_service.list_plugins"
_ROUTER_PROBE_REF = "service_interface::local_self_deployment_service.swap_status"
_OTHER_PROBE_REF = "setup::llama_cpp.models_present"
_checks_passed = 0


def _check(condition: bool, label: str) -> None:
    global _checks_passed
    _checks_passed += 1
    if not condition:
        raise AssertionError(label)


def _probe_request_budget(probe_ref: str, purpose: str = "postcondition") -> int:
    transaction = SimpleNamespace(name="fixture", target="/fixture/target", answers_fingerprint="sha256:" + "a" * 64)
    bundle = SimpleNamespace(
        flow_id="macos.repository_setup",
        source_revision="a" * 40,
        probes={"probe": {"probe_ref": probe_ref, "runner": "system"}},
    )
    operation = SimpleNamespace(operation_id="op")
    with_inputs = cast(Any, sys.modules["solet_manager.operation_records"])
    original = with_inputs.probe_public_inputs
    with_inputs.probe_public_inputs = lambda _transaction, _ref: {}
    try:
        _runner, request = operation_probe_request(cast(Any, transaction), cast(Any, bundle), cast(Any, operation), probe_id="probe", purpose=purpose, attempt=1)
    finally:
        with_inputs.probe_public_inputs = original
    return request.timeout_seconds


def _shipped_postgres_refs(node: object) -> dict[str, set[str]]:
    """Every ``bootstrap::postgres.`` reference of the flow, by the key that holds it."""
    found: dict[str, set[str]] = {"operation_ref": set(), "probe_ref": set()}
    values = node.values() if isinstance(node, dict) else node if isinstance(node, list) else []
    for value in values:
        for key, refs in _shipped_postgres_refs(value).items():
            found[key] |= refs
    if isinstance(node, dict):
        for key in found:
            ref = node.get(key)
            if isinstance(ref, str) and ref.startswith("bootstrap::postgres."):
                found[key].add(ref)
    return found


def _check_postgres_budgets() -> set[str]:
    flow = _ROOT / "plugins" / "github_midwife_plugin" / "knowledge_base" / "macos_setup_flow.json"
    shipped = _shipped_postgres_refs(json.loads(flow.read_text()))
    refs = shipped["operation_ref"] | shipped["probe_ref"]
    _check(len(refs) == 7, f"the flow ships seven postgres references: {sorted(refs)}")
    for ref in refs:
        _check(probe_timeout_seconds(ref) == 120, f"{ref} has 120 s")
        _check(probe_timeout_seconds(ref) >= APP_LOGIN_WAIT_SECONDS + 30, f"{ref} outlasts the login wait")
        _check(_probe_request_budget(ref) == 120, f"{ref} probe request")
    for ref in shipped["operation_ref"]:
        _check(_probe_request_budget(ref, "preview") == 120, f"{ref} operation preview request")
    return refs


def main() -> int:
    _check(DEFAULT_PROBE_TIMEOUT_SECONDS == 30, "the global probe default is unchanged")
    postgres = _check_postgres_budgets()
    _check(set(PROBE_TIMEOUT_OVERRIDES) - postgres == {_LLAMA_PROBE_REF, _ROSTER_PROBE_REF, _ROUTER_PROBE_REF}, "the remaining llama, roster and router probes carry an override")
    _check(probe_timeout_seconds(_LLAMA_PROBE_REF) == 90, "llama-server probe budget is 90 s")
    _check(probe_timeout_seconds(_ROSTER_PROBE_REF) == 390, "roster probe budget is 390 s: a 300 s wait plus the 90 s margin")
    _check(probe_timeout_seconds(_ROUTER_PROBE_REF) == 210, "router probe budget is 210 s: a 120 s wait plus the 90 s margin")
    _check(_probe_request_budget(_ROUTER_PROBE_REF) == 210, "operation probe request carries the router override")
    _check(probe_timeout_seconds(_OTHER_PROBE_REF) == 30, "other probes keep the default budget")
    _check(_probe_request_budget(_LLAMA_PROBE_REF) == 90, "operation probe request carries the llama-server override")
    _check(_probe_request_budget(_ROSTER_PROBE_REF) == 390, "operation probe request carries the roster override")
    _check(_probe_request_budget(_ROSTER_PROBE_REF) - 90 == 300, "the roster wait is the probe budget less the doctor's 90 s margin")
    _check(_probe_request_budget(_OTHER_PROBE_REF) == 30, "operation probe request keeps the default for others")
    print(f"probe_timeout_override_smoke: {_checks_passed} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
