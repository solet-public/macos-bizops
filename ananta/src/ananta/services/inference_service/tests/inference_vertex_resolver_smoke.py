#!/usr/bin/env python3
"""Per-flow inference resolution and direct vertex routing smoke."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import cast
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from ananta.services.inference_service import InferenceService  # noqa: E402
from ananta.services.inference_service.vertex_resolver import (  # noqa: E402
    InferenceProviderResolver,
    VertexRouting,
)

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


class _FakeProvider:
    """Stand-in for SessionInferenceProvider (VertexProvider structural type)."""

    def __init__(self, instance: str) -> None:
        self.instance = instance
        self.error_calls = 0
        self.result_calls = 0

    def process_error(
        self,
        params: dict[str, object],
        state: dict[str, object],
    ) -> dict[str, object]:
        del params, state
        self.error_calls += 1
        return self._envelope("bridge_delivery_error")

    def process_results(
        self,
        params: dict[str, object],
        state: dict[str, object],
    ) -> dict[str, object]:
        del params, state
        self.result_calls += 1
        return self._envelope("bridge_delivery_result")

    def _envelope(self, event_type: str) -> dict[str, object]:
        return {
            "action_status": "completed",
            "data": {"delivered_to_vertex": self.instance, "event_type": event_type},
            "actions": [],
            "error": None,
            "timestamp": "",
        }


class _FakePlugin:
    """The AgentMessagingPlugin subset the resolver depends on."""

    def __init__(
        self,
        *,
        role_map: dict[str, str] | None = None,
        providers: dict[str, _FakeProvider] | None = None,
        tombstones: set[str] | None = None,
        raise_role: bool = False,
        raise_provider: bool = False,
    ) -> None:
        self._role_map = role_map or {}
        self._providers = providers or {}
        self._tombstones = tombstones or set()
        self._raise_role = raise_role
        self._raise_provider = raise_provider

    @property
    def session_inference(self) -> _FakePlugin:
        return self

    def resolve_role_to_instance(self, role: str) -> str | None:
        if self._raise_role:
            raise RuntimeError("simulated agent_role_binding read fault")
        return self._role_map.get(role)

    def get_inference_provider(self, agent_instance_id: str) -> _FakeProvider | None:
        if self._raise_provider:
            raise RuntimeError("simulated sidecar lookup fault")
        return self._providers.get(agent_instance_id)

    def was_inference_provider_bound(self, agent_instance_id: str) -> bool:
        return agent_instance_id in self._tombstones


class _FakePluginManager:
    def __init__(self, plugin: object | None) -> None:
        self._plugin = plugin

    def get_plugin(self, plugin_name: str) -> object:
        if plugin_name == "agent_messaging_plugin" and self._plugin is not None:
            return self._plugin
        raise RuntimeError(f"plugin not found: {plugin_name}")


class _FakeState:
    """Read the flow tags and record any attempted state mutation."""

    def __init__(self, trigger_by_flow: dict[str, object]) -> None:
        self._trigger_by_flow = trigger_by_flow
        self.writes: list[dict[str, object]] = []

    def read_state(
        self,
        *,
        namespace: str,
        query: dict[str, object],
    ) -> dict[str, object]:
        del namespace
        filters = query.get("filters")
        flow_id = filters.get("id") if isinstance(filters, dict) else None
        if flow_id not in self._trigger_by_flow:
            return {"data": {"records": []}}
        trigger = self._trigger_by_flow[flow_id]
        return {"data": {"records": [{"trigger_data": trigger}]}}

    def write_state(self, namespace: str, data: dict[str, object]) -> dict[str, object]:
        self.writes.append(data)
        return {"action_status": "completed", "data": {}}

    upsert_state = write_state
    delete_records = write_state

    def update_state(
        self,
        namespace: str,
        query: dict[str, object],
        updates: dict[str, object],
    ) -> dict[str, object]:
        return self.write_state(namespace, updates)


def _resolver(
    *,
    plugin: object | None,
    trigger_by_flow: dict[str, object],
) -> InferenceProviderResolver:
    return InferenceProviderResolver(
        plugin_manager=_FakePluginManager(plugin),  # type: ignore[arg-type]
        state_service=_FakeState(trigger_by_flow),
    )


def _resolver_cases() -> None:
    print("Resolver discriminator:")

    # R1 — role resolves to a live provider; stale instance tag ignored.
    live = _FakeProvider("agi-current")
    res = _resolver(
        plugin=_FakePlugin(
            role_map={"Claude-B": "agi-current"},
            providers={"agi-current": live},
        ),
        trigger_by_flow={
            "f1": {"inference_vertex_role": "Claude-B", "inference_vertex_session_id": "agi-stale"},
        },
    ).resolve({"flow_id": "f1"})
    _check(
        res.routing is VertexRouting.PROVIDER and cast("object", res.provider) is live and res.agent_instance_id == "agi-current",
        "R1 role→live provider (role wins over stale instance tag)",
    )

    # R2 — instance-only tag, live provider → PROVIDER (3a).
    p2 = _FakeProvider("agi-2")
    res = _resolver(
        plugin=_FakePlugin(providers={"agi-2": p2}),
        trigger_by_flow={"f2": {"inference_vertex_session_id": "agi-2"}},
    ).resolve({"flow_id": "f2"})
    _check(
        res.routing is VertexRouting.PROVIDER and cast("object", res.provider) is p2,
        "R2 instance-only→live provider (3a)",
    )

    # R3 — role resolvable, holder absent → DEFER (2).
    res = _resolver(
        plugin=_FakePlugin(role_map={"Claude-B": "agi-3"}, providers={}),
        trigger_by_flow={
            "f3": {"inference_vertex_role": "Claude-B", "inference_vertex_session_id": "agi-old"},
        },
    ).resolve({"flow_id": "f3"})
    _check(
        res.routing is VertexRouting.DEFER and res.agent_instance_id == "agi-3",
        "R3 role holder absent→DEFER (never Qwen)",
    )

    # R4 — role tag, binding vacant → DEFER (role-tagged never defaults).
    res = _resolver(
        plugin=_FakePlugin(role_map={}, providers={}),
        trigger_by_flow={
            "f4": {"inference_vertex_role": "Ghost", "inference_vertex_session_id": "agi-4"},
        },
    ).resolve({"flow_id": "f4"})
    _check(
        res.routing is VertexRouting.DEFER and res.role == "Ghost",
        "R4 role tag vacant binding→DEFER (not default)",
    )

    # R5 — instance-only, no provider, tombstoned → DEFER (3b).
    res = _resolver(
        plugin=_FakePlugin(providers={}, tombstones={"agi-5"}),
        trigger_by_flow={"f5": {"inference_vertex_session_id": "agi-5"}},
    ).resolve({"flow_id": "f5"})
    _check(
        res.routing is VertexRouting.DEFER and res.agent_instance_id == "agi-5",
        "R5 instance bound-then-gone (tombstone)→DEFER (3b)",
    )

    # R6 — instance-only, no provider, never bound → DEFAULT (3c / streamable).
    res = _resolver(
        plugin=_FakePlugin(providers={}, tombstones=set()),
        trigger_by_flow={"f6": {"inference_vertex_session_id": "agi-6"}},
    ).resolve({"flow_id": "f6"})
    _check(
        res.routing is VertexRouting.DEFAULT,
        "R6 instance never-bound-this-lifetime→DEFAULT (3c, v4 §8 streamable)",
    )

    # R7 — no vertex tags → DEFAULT (3d).
    res = _resolver(
        plugin=_FakePlugin(),
        trigger_by_flow={"f7": {"source_namespace": "agent_messaging_plugin"}},
    ).resolve({"flow_id": "f7"})
    _check(res.routing is VertexRouting.DEFAULT, "R7 untagged flow→DEFAULT (3d)")

    # R8 — no flow_id in state → DEFAULT.
    res = _resolver(plugin=_FakePlugin(), trigger_by_flow={}).resolve({})
    _check(res.routing is VertexRouting.DEFAULT, "R8 no flow_id→DEFAULT")

    # R9 — flow row absent → DEFAULT.
    res = _resolver(plugin=_FakePlugin(), trigger_by_flow={}).resolve(
        {"flow_id": "missing"},
    )
    _check(res.routing is VertexRouting.DEFAULT, "R9 flow row absent→DEFAULT")

    # R10 — messaging plugin unavailable → DEFAULT (degrade, not black-hole).
    res = _resolver(
        plugin=None,
        trigger_by_flow={"f10": {"inference_vertex_role": "Claude-B"}},
    ).resolve({"flow_id": "f10"})
    _check(
        res.routing is VertexRouting.DEFAULT,
        "R10 messaging plugin unavailable→DEFAULT",
    )

    # R11 — trigger_data stored as a JSON string parses and resolves.
    p11 = _FakeProvider("agi-11")
    res = _resolver(
        plugin=_FakePlugin(providers={"agi-11": p11}),
        trigger_by_flow={
            "f11": json.dumps({"inference_vertex_session_id": "agi-11"}),
        },
    ).resolve({"flow_id": "f11"})
    _check(
        res.routing is VertexRouting.PROVIDER and cast("object", res.provider) is p11,
        "R11 JSON-string trigger_data parses→PROVIDER",
    )

    # R12 — N3: role-tagged flow, role→instance lookup RAISES → DEFER (loud),
    # never crash/default (role-bound path).
    res = _resolver(
        plugin=_FakePlugin(raise_role=True),
        trigger_by_flow={"f12": {"inference_vertex_role": "Claude-B"}},
    ).resolve({"flow_id": "f12"})
    _check(
        res.routing is VertexRouting.DEFER and res.role == "Claude-B",
        "R12 role lookup raises→DEFER (N3, role-bound never crashes/defaults)",
    )

    # R13 — N3: instance-only flow, provider lookup RAISES → DEFAULT (loud),
    # binding unconfirmable for a roleless instance.
    res = _resolver(
        plugin=_FakePlugin(raise_provider=True),
        trigger_by_flow={"f13": {"inference_vertex_session_id": "agi-13"}},
    ).resolve({"flow_id": "f13"})
    _check(
        res.routing is VertexRouting.DEFAULT,
        "R13 instance lookup raises→DEFAULT (N3, roleless unconfirmable)",
    )


def _inference_service(
    *,
    plugin: object | None,
    trigger_by_flow: dict[str, object],
) -> InferenceService:
    svc = InferenceService(
        plugin_manager=_FakePluginManager(plugin),  # type: ignore[arg-type]
        inference_plugin_name="fake_inference_plugin",
        state_service=_FakeState(trigger_by_flow),
    )
    return svc


def _routing_case_is1_provider_error() -> None:
    prov = _FakeProvider("agi-a")
    svc = _inference_service(
        plugin=_FakePlugin(
            role_map={"Claude-B": "agi-a"},
            providers={"agi-a": prov},
        ),
        trigger_by_flow={"e1": {"inference_vertex_role": "Claude-B"}},
    )
    out = svc.process_error({"model": {}}, {"flow_id": "e1"})
    data1 = out.get("data")
    delivered = data1.get("delivered_to_vertex") if isinstance(data1, dict) else None
    _check(
        prov.error_calls == 1 and delivered == "agi-a",
        "IS1 process_error PROVIDER→provider.process_error, delivered_to_vertex",
    )


def _routing_case_is2_provider_results() -> None:
    prov2 = _FakeProvider("agi-b")
    svc = _inference_service(
        plugin=_FakePlugin(providers={"agi-b": prov2}),
        trigger_by_flow={"r1": {"inference_vertex_session_id": "agi-b"}},
    )
    out = svc.process_results({"model": {}}, {"flow_id": "r1"})
    data2 = out.get("data")
    delivered = data2.get("delivered_to_vertex") if isinstance(data2, dict) else None
    _check(
        prov2.result_calls == 1 and delivered == "agi-b",
        "IS2 process_results PROVIDER→provider.process_results",
    )


def _unreachable_directory_case() -> None:
    svc = _inference_service(
        plugin=None,
        trigger_by_flow={"local": {"source_namespace": "agent_messaging_plugin"}},
    )
    local_result = {"action_status": "completed", "data": {"served_by": "local"}}
    with (
        patch.object(svc, "_ensure_ready") as ready,
        patch.object(svc, "_execute_transaction", return_value=local_result) as local,
    ):
        result = svc.process_error({}, {"flow_id": "local"})
    _check(
        result is local_result and ready.call_count == local.call_count == 1,
        "T2 unbound flow without a messaging directory reaches the local provider",
    )


def _unserved_vertex_cases() -> None:
    for trigger in ({"source_namespace": "agent_messaging_plugin"}, {"inference_vertex_role": "absent-role"}):
        state = _FakeState({"unserved": trigger})
        service = InferenceService(
            plugin_manager=_FakePluginManager(_FakePlugin()),  # type: ignore[arg-type]
            inference_plugin_name="default-must-not-run",
            state_service=state,
        )
        response = service.process_results({}, {"flow_id": "unserved"})
        data = response.get("data")
        _check(
            response.get("action_status") == "completed" and response.get("actions") == [] and isinstance(data, dict) and data.get("vertex_unserved") is True,
            f"T2 {trigger} ends as vertex_unserved",
        )
        _check(not state.writes, f"T2 {trigger} writes no state")


def main() -> int:
    print("=== inference vertex resolver + routing smoke ===")
    _resolver_cases()
    _routing_case_is1_provider_error()
    _routing_case_is2_provider_results()
    _unreachable_directory_case()
    _unserved_vertex_cases()
    total = _passed + len(_failed)
    print(f"\n{_passed}/{total} checks passed")
    if _failed:
        print("FAILED:")
        for label in _failed:
            print(f"  - {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
