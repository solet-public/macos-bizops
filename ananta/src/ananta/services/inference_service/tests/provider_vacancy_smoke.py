#!/usr/bin/env python3
"""Provider vacancy, vertex routing and boot behavior smoke."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from ananta.error_handling import FrameworkError  # noqa: E402
from ananta.services.inference_service import (  # noqa: E402
    VACANT_PROVIDER_TOKEN,
    InferenceService,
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


class _FakeVertexProvider:
    """Live-session VertexProvider stand-in; counts routed calls."""

    def __init__(self) -> None:
        self.error_calls = 0

    def process_error(
        self,
        params: dict[str, object],
        state: dict[str, object],
    ) -> dict[str, object]:
        del params, state
        self.error_calls += 1
        return {
            "action_status": "completed",
            "data": {"delivered_to_vertex": "live-instance"},
            "actions": [],
            "error": None,
            "timestamp": "",
        }

    def process_results(
        self,
        params: dict[str, object],
        state: dict[str, object],
    ) -> dict[str, object]:
        return self.process_error(params, state)


class _FakePlugin:
    """Expose the live session provider and the role binding."""

    def __init__(self, provider: _FakeVertexProvider | None = None) -> None:
        self._provider = provider

    @property
    def session_inference(self) -> _FakePlugin:
        return self

    def resolve_role_to_instance(self, role: str) -> str | None:
        return "live-instance" if role == "live-role" else None

    def get_inference_provider(self, agent_instance_id: str) -> _FakeVertexProvider | None:
        return self._provider if agent_instance_id == "live-instance" else None

    def was_inference_provider_bound(self, agent_instance_id: str) -> bool:
        return self.get_inference_provider(agent_instance_id) is not None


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
        return {"data": {"records": [{"trigger_data": self._trigger_by_flow[flow_id]}]}}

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


def _vacant_service(
    *,
    plugin: object | None,
    trigger_by_flow: dict[str, object],
) -> tuple[InferenceService, _FakeState]:
    state = _FakeState(trigger_by_flow)
    svc = InferenceService(
        plugin_manager=_FakePluginManager(plugin),  # type: ignore[arg-type]
        inference_plugin_name=None,
        state_service=state,
    )
    return svc, state


_UNTAGGED = {"source_namespace": "anything"}


def _construction_cases() -> None:
    print("V1 — declared-vacant construction:")
    try:
        svc, _ = _vacant_service(plugin=_FakePlugin(), trigger_by_flow={})
    except (ValueError, FrameworkError) as exc:
        _check(False, f"V1 vacant construction must not raise (got {exc!r})")
        return
    _check(True, "V1 constructs with no binding and no env override")
    _check(
        svc.get_inference_provider() is None,
        "V1b no provider is resolved on a vacant service",
    )


def _typed_touch_cases() -> None:
    print("V2 — provider touch raises the TYPED vacancy error:")
    svc, _ = _vacant_service(plugin=_FakePlugin(), trigger_by_flow={})
    try:
        svc._ensure_provider_ready()  # noqa: SLF001 — the funnel every provider op uses
    except FrameworkError as exc:
        _check(
            VACANT_PROVIDER_TOKEN in str(exc),
            "V2 _ensure_provider_ready raises FrameworkError carrying the vacancy token",
        )
    except Exception as exc:  # noqa: BLE001
        _check(False, f"V2 wrong exception type on vacant provider touch: {exc!r}")
    else:
        _check(False, "V2 vacant provider touch must raise")


def _vertex_routing_cases() -> None:
    for trigger in (_UNTAGGED, {"inference_vertex_role": "absent-role"}):
        svc, state = _vacant_service(plugin=_FakePlugin(), trigger_by_flow={"fv": trigger})
        out = svc.process_error({}, {"flow_id": "fv"})
        data = out.get("data")
        _check(
            isinstance(data, dict) and data.get("vertex_unserved") is True and out.get("action_status") == "completed" and out.get("actions") == [],
            f"V3 {trigger} ends as vertex_unserved",
        )
        _check(not state.writes, f"V3b {trigger} writes no state")


def _structural_fault_cases() -> None:
    print("V4 — structural fault edge is LOUD-typed under vacancy, never silent:")
    svc, _ = _vacant_service(
        plugin=None,
        trigger_by_flow={"ff": _UNTAGGED},
    )
    try:
        svc.process_error({"model": {}}, {"flow_id": "ff"})
    except FrameworkError as exc:
        _check(
            VACANT_PROVIDER_TOKEN in str(exc),
            "V4 fault-edge turn on VACANT provider raises the typed vacancy error",
        )
    except Exception as exc:  # noqa: BLE001
        _check(False, f"V4 wrong exception type on fault edge: {exc!r}")
    else:
        _check(False, "V4 fault edge on VACANT provider must raise (silence forbidden)")


def _bound_behavior_cases() -> None:
    print("V5 — bound-name and env-override behavior unchanged:")
    svc = InferenceService(
        plugin_manager=_FakePluginManager(_FakePlugin()),  # type: ignore[arg-type]
        inference_plugin_name="fake_inference_plugin",
        state_service=_FakeState({}),
    )
    _check(
        svc._inference_plugin_name == "fake_inference_plugin",  # noqa: SLF001
        "V5 explicit binding is stored verbatim",
    )
    os.environ["ANANTA_INFERENCE_PROVIDER"] = "env_named_plugin"
    try:
        svc_env = InferenceService(
            plugin_manager=_FakePluginManager(_FakePlugin()),  # type: ignore[arg-type]
            inference_plugin_name=None,
            state_service=_FakeState({}),
        )
        _check(
            svc_env._inference_plugin_name == "env_named_plugin",  # noqa: SLF001
            "V5b ANANTA_INFERENCE_PROVIDER fallback still wins over vacancy",
        )
    finally:
        del os.environ["ANANTA_INFERENCE_PROVIDER"]


def _goal_state_cases() -> None:
    print("V6 — a bound session handles its flow while the local provider is vacant:")
    holder = _FakeVertexProvider()
    svc, state = _vacant_service(
        plugin=_FakePlugin(holder),
        trigger_by_flow={"fg": {"inference_vertex_role": "live-role"}},
    )
    out = svc.process_error({"model": {}}, {"flow_id": "fg"})
    data = out.get("data")
    _check(
        isinstance(data, dict) and data.get("delivered_to_vertex") == "live-instance",
        "V6 a bound flow reaches its live session",
    )
    _check(holder.error_calls == 1 and not state.writes, "V6b one routed call and no state writes")


def _vacant_config_cases() -> None:
    print("V7 — get_context_management_config serves the vacant-state constant (B1 pin):")
    from ananta.services.context_management.config import (
        VACANT_PROVIDER_CONTEXT_CONFIG,
    )

    svc, _ = _vacant_service(plugin=_FakePlugin(), trigger_by_flow={})
    try:
        cfg = svc.get_context_management_config()
    except Exception as exc:  # noqa: BLE001
        _check(False, f"V7 config fetch must not raise under vacancy (got {exc!r})")
        return
    _check(
        cfg is VACANT_PROVIDER_CONTEXT_CONFIG,
        "V7 the boot call (:1015 class) receives the ONE vacant-state constant",
    )
    _check(
        cfg.discovery_min_similarity_threshold == 0.5 and cfg.supports_compaction is False and cfg.warming_enabled is False,
        "V7b constant carries the platform threshold + honest capability flags",
    )


def _warn_once_cases() -> None:
    print("V8 — the loud vacancy warning fires ONCE across construction sites:")
    import ananta.services.inference_service as inference_module

    inference_module._vacancy_warning_emitted = False  # noqa: SLF001 — test isolation
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture(level=logging.WARNING)
    inference_module.logger.addHandler(handler)
    try:
        _vacant_service(plugin=_FakePlugin(), trigger_by_flow={})
        _vacant_service(plugin=_FakePlugin(), trigger_by_flow={})
    finally:
        inference_module.logger.removeHandler(handler)
    vacancy_warnings = [r for r in records if r.levelno == logging.WARNING and "VACANT" in r.getMessage()]
    _check(
        len(vacancy_warnings) == 1,
        f"V8 exactly one vacancy WARNING across two constructions (got {len(vacancy_warnings)})",
    )


def main() -> int:
    os.environ.pop("ANANTA_INFERENCE_PROVIDER", None)
    _construction_cases()
    _typed_touch_cases()
    _vertex_routing_cases()
    _structural_fault_cases()
    _bound_behavior_cases()
    _goal_state_cases()
    _vacant_config_cases()
    _warn_once_cases()
    print(f"\nprovider_vacancy_smoke: {_passed} passed, {len(_failed)} failed")
    if _failed:
        for label in _failed:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
