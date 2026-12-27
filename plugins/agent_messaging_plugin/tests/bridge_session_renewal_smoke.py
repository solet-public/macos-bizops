#!/usr/bin/env python3
"""Smoke: a bridge whose session was deleted gets a new one and its call goes through.

Runs on a private PostgreSQL with the real flow, session and bridge managers:
    .venv/bin/python3 quality_gates/provision_test_pg.py --exec .venv/bin/python3 plugins/agent_messaging_plugin/tests/bridge_session_renewal_smoke.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / "ananta" / "src"), *(str(REPO_ROOT / "plugins" / name / "src") for name in ("agent_messaging_plugin", "postgres_state_management_plugin"))]

from ananta.config.core_schemas import CoreSchemaDefinitions  # noqa: E402
from ananta.core.orchestration.managers.flow_manager import FlowManager  # noqa: E402
from ananta.core.orchestration.managers.session_manager import SessionManager  # noqa: E402
from ananta.services.schema_manager import SchemaManager  # noqa: E402

from agent_messaging_plugin.bridge_sessions import BridgeSessionManager  # noqa: E402
from agent_messaging_plugin.models import BridgeSessionState  # noqa: E402
from agent_messaging_plugin.platform_surface import PlatformSurface  # noqa: E402
from agent_messaging_plugin.process_exposure import ProcessExportPolicy  # noqa: E402
from quality_gates.private_test_pg import MANIFEST_ENV, ledger_fixture, skip_fixture  # noqa: E402

_failed: list[str] = []


def _check(condition: bool, label: str) -> None:
    print(f"  {'PASS' if condition else 'FAIL'}  {label}")
    if not condition:
        _failed.append(label)


class _Actions:
    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []

    def submit_action_definition(self, *, action_definition: dict[str, Any], context: object) -> str:
        del context
        self.submitted.append(action_definition)
        return f"ae-{len(self.submitted)}"


def _run(state: Any) -> None:
    sessions = SessionManager(state)

    def mint(_solet_name: str) -> str:
        return sessions.create_session(namespace="agent_messaging_plugin", context_type="bridge")

    bridges = BridgeSessionManager(session_id_factory=mint, idle_timeout_s=3600, max_pending_events=10, long_poll_timeout_s=1)
    deleted = "sess-deleted-by-the-cleanup"
    bridge = BridgeSessionState(bridge_id="agc-renewal", session_id=deleted)
    actions = _Actions()
    surface = PlatformSurface(
        action_factory=cast("Any", actions),
        flow_manager=FlowManager(state),
        compilation_context_builder=cast("Any", SimpleNamespace(build_context=lambda **_kwargs: {})),
        bridge_manager=bridges,
        export_policy=ProcessExportPolicy(allow_patterns=("service_interface::*",)),
    )
    result = surface.submission.submit_process_call(bridge=bridge, process_key="service_interface::knowledge_service::search", arguments={}, reason="renewal", deliver_to_bridge=False)
    owners = state.query_ordered("core", {"table": "flows", "filters": {}, "order_by": [["id", "asc"], ["created_at", "asc"]], "limit": 10})["data"]["records"]
    _check(bridge.session_id != deleted, "the bridge holds a new session")
    _check([(row["id"], row["core__sessions_id"]) for row in owners] == [(result["flow_id"], bridge.session_id)], "one flow, on the new session")
    _check([(a["session_id"], a["flow_id"]) for a in actions.submitted] == [(bridge.session_id, result["flow_id"])], "the action carries the new session and flow")
    held = bridge.session_id
    surface.submission.submit_process_call(bridge=bridge, process_key="service_interface::knowledge_service::search", arguments={}, reason="again", deliver_to_bridge=False)
    _check(bridge.session_id == held and bridges.renew_session(bridge, deleted) == held, "a live session is kept, and a late caller shares the replacement")


def main() -> int:
    print("=== bridge_session_renewal_smoke ===")
    if not os.environ.get(MANIFEST_ENV):
        return skip_fixture()
    with ledger_fixture("ledger_ingest", schema="bridge_renewal_" + uuid4().hex[:12]) as fixture:
        schemas = SchemaManager(fixture.state, fixture.plugin)  # type: ignore[arg-type]
        schemas.initialize_schemas([CoreSchemaDefinitions.get_sessions_schema(), CoreSchemaDefinitions.get_flows_schema()])
        fixture.state.fields.set_schema_manager(schemas)
        _run(fixture.state)
    print(f"\n{len(_failed)} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
