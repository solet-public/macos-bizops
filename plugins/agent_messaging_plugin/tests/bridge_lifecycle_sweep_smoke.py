#!/usr/bin/env python3
"""REL-09 — bridge-lifecycle full-cleanup smoke (no pytest).

Kills the class where an idle-dead bridge diverges from a cleanly-closed
one. Pre-REL-09, ``sweep_idle`` had NO driver, and even a driven sweep
would only have popped the bridge — leaving the inference-provider sidecar,
the ◆R2 tombstone, and the durable peer_binding row behind (silent-Qwen on
the roleless lane + the 40+ zombie-row class). Cases:

  A  run_full_bridge_cleanup: sidecar clear before unregister. Unregister
     runs when the sidecar callback raises or is absent.
  B  BridgeLifecycleSweeper over a REAL BridgeSessionManager: an idle
     bridge is expired + fully cleaned, a fresh one untouched; the daemon
     thread ticks, stops, and stop() is idempotent.
  D  purge_preboot_bindings: every persisted row (all pre-restart by
     construction at boot) is unregistered per source bridge.
  E  close-route convergence (TestClient): POST /close runs the SAME
     cleanup sequence — swept and closed are indistinguishable.
  F  Codex pickup and D1 session lifecycle sweeps both run. A fault in
     either sweep does not escape the tick or prevent the other from running.

Run:
    SOLET_NAME=<name>-test .venv/bin/python3 \
        plugins/agent_messaging_plugin/tests/bridge_lifecycle_sweep_smoke.py
"""

from __future__ import annotations

import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_messaging_plugin import plugin_startup  # noqa: E402
from agent_messaging_plugin.bridge_lifecycle import (  # noqa: E402
    BridgeLifecycleSweeper,
    purge_preboot_bindings,
    run_full_bridge_cleanup,
)
from agent_messaging_plugin.bridge_sessions import BridgeSessionManager  # noqa: E402
from agent_messaging_plugin.http_routes import register_routes  # noqa: E402
from agent_messaging_plugin.models import BridgeBinding  # noqa: E402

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


def _manager(idle_timeout_s: int = 3600) -> BridgeSessionManager:
    return BridgeSessionManager(
        session_id_factory=lambda _name: "ses-smoke",
        idle_timeout_s=idle_timeout_s,
        max_pending_events=50,
        long_poll_timeout_s=1,
    )


def _binding(bridge_id: str, agi: str, sid: str) -> BridgeBinding:
    return BridgeBinding(
        bridge_id=bridge_id,
        agent_id="claude_code",
        agent_instance_id=agi,
        session_label=agi,
        parent_pid=None,
        agent_session_id=sid,
    )


def _cleanup_order_cases() -> None:
    print("A — run_full_bridge_cleanup sequence:")

    calls: list[str] = []
    removed = run_full_bridge_cleanup(
        "br-1",
        inference_provider_clear=lambda _b: (calls.append("clear"), 1)[1],
        unregister=lambda _b: (calls.append("unregister"), 2)[1],
    )
    _check(
        calls == ["clear", "unregister"] and removed == 2,
        "A1 order: sidecar clear before unregister (count returned)",
    )

    def _boom(_bridge_id: str) -> int:
        raise RuntimeError("simulated fault")

    calls2: list[str] = []
    removed = run_full_bridge_cleanup(
        "br-2",
        inference_provider_clear=_boom,
        unregister=lambda _b: (calls2.append("unregister"), 1)[1],
    )
    _check(
        calls2 == ["unregister"] and removed == 1,
        "A2 best-effort: unregister still runs when sidecar clear raises",
    )

    removed = run_full_bridge_cleanup(
        "br-3",
        inference_provider_clear=None,
        unregister=lambda _b: 0,
    )
    _check(removed == 0, "A3 None hooks tolerated (unregister-only path)")


def _sweeper_cases() -> None:
    print("B — sweeper over a real BridgeSessionManager:")

    manager = _manager(idle_timeout_s=3600)
    fresh = manager.open(solet_name="example-test")
    stale = manager.open(solet_name="example-test")
    stale.last_seen_at = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    cleaned: list[str] = []
    sweeper = BridgeLifecycleSweeper(
        bridge_manager=manager,
        cleanup=lambda bid: (cleaned.append(bid), 1)[1],
        interval_seconds=3600,
    )
    expired = sweeper.sweep_once()
    live_ids = {b.bridge_id for b in manager.list_active()}
    _check(
        expired == [stale.bridge_id] and cleaned == [stale.bridge_id] and live_ids == {fresh.bridge_id},
        "B1 idle bridge expired + fully cleaned; fresh bridge untouched",
    )

    manager2 = _manager(idle_timeout_s=0)
    manager2.open(solet_name="example-test").last_seen_at = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    ticked = threading.Event()
    sweeper2 = BridgeLifecycleSweeper(
        bridge_manager=manager2,
        cleanup=lambda _bid: (ticked.set(), 0)[1],
        interval_seconds=0,  # Event.wait(0) → immediate ticks until stop()
    )
    sweeper2.start()
    tick_seen = ticked.wait(timeout=2.0)
    sweeper2.stop()
    sweeper2.stop()  # idempotent
    thread_dead = sweeper2._thread is None  # noqa: SLF001 — smoke asserts lifecycle
    _check(
        tick_seen and thread_dead,
        "B2 daemon thread ticks, stop() joins and is idempotent",
    )


def _purge_cases() -> None:
    print("D — startup reconciliation purge:")

    class _Registry:
        def __init__(self) -> None:
            self.rows = {
                "br-a": [_binding("br-a", "agi-1", "sid-1")],
                "br-b": [
                    _binding("br-b", "agi-2", "sid-2"),
                    _binding("br-b", "agi-3", "sid-3"),
                ],
            }
            self.unregistered: list[str] = []

        def list_agent_ids(self) -> dict[str, list[BridgeBinding]]:
            return {"claude_code": [b for rows in self.rows.values() for b in rows]}

        def unregister(self, bridge_id: str) -> int:
            self.unregistered.append(bridge_id)
            return len(self.rows.pop(bridge_id, []))

    registry = _Registry()
    removed = purge_preboot_bindings(registry)
    _check(
        removed == 3 and sorted(registry.unregistered) == ["br-a", "br-b"] and registry.rows == {},
        "D1 every pre-boot row purged, per source bridge",
    )

    empty = _Registry()
    empty.rows = {}
    _check(
        purge_preboot_bindings(empty) == 0,
        "D2 empty registry → zero purged (quiet no-op)",
    )


def _close_route_convergence_cases() -> None:
    print("E — close route runs the same cleanup (TestClient):")

    manager = _manager()
    calls: list[str] = []

    class _Registry:
        def unregister(self, bridge_id: str) -> int:
            del bridge_id
            calls.append("unregister")
            return 1

    app = FastAPI()
    stub = object()
    register_routes(
        app,
        bridge_manager=manager,
        peer_registry=cast("Any", _Registry()),
        platform_surface=cast("Any", stub),
        agent_messaging_service=stub,
        config={"long_poll_timeout_seconds": 1},
        inference_provider_clear=lambda _b: (calls.append("clear"), 1)[1],
    )
    with TestClient(app) as client:
        opened = client.post("/api/v1/bridge/open", json={})
        bridge_id = opened.json()["bridge_id"]
        closed = client.post(f"/api/v1/bridge/{bridge_id}/close", json={})
    _check(
        closed.status_code == 200 and calls == ["clear", "unregister"] and manager.get(bridge_id) is None,
        "E1 POST /close → identical cleanup sequence + bridge closed",
    )


def _sweep_tick_rider_cases() -> None:
    print("F — Codex pickup and session lifecycle sweep wiring:")
    calls: list[str] = []

    def _pickup(_state: object) -> None:
        calls.append("pickup")

    def _sessions() -> None:
        calls.append("sessions")

    def _pickup_fault(state: object) -> None:
        _pickup(state)
        raise RuntimeError("pickup fault")

    def _sessions_fault() -> None:
        _sessions()
        raise RuntimeError("session sweep fault")

    for label, pickup, sessions in (
        ("F1 both sweep riders run in order", _pickup, _sessions),
        ("F2 session sweep still runs after a pickup fault", _pickup_fault, _sessions),
        ("F3 a session sweep fault does not escape the tick", _pickup, _sessions_fault),
    ):
        calls.clear()
        with patch.object(plugin_startup, "sweep_codex_pickups", side_effect=pickup):
            plugin_startup._on_sweep_tick(lambda: None, sessions)
        _check(calls == ["pickup", "sessions"], label)


def main() -> int:
    print("=== REL-09 bridge-lifecycle full-cleanup smoke ===")
    _cleanup_order_cases()
    _sweeper_cases()
    _purge_cases()
    _close_route_convergence_cases()
    _sweep_tick_rider_cases()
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
