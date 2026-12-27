#!/usr/bin/env python3
"""Exercise production wiring of job completion dependencies after construction."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

if not __package__:
    test_path = Path(__file__).resolve()
    sys.path.insert(0, str(test_path.parents[3] / "src"))
    sys.path.insert(0, str(test_path.parents[2]))
    __package__ = "core.state"

from ananta.core.actions.action_factory import ActionFactory  # noqa: E402
from ananta.core.orchestration.service_manager import ServiceManager  # noqa: E402
from ananta.core.state.async_job_manager import AsyncJobManager  # noqa: E402
from ananta.core.state.execution_token_context import action_execution_context  # noqa: E402
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph, TokenOwnerType, TokenState  # noqa: E402
from ananta.services.state_service import StateService  # noqa: E402

from ..actions.async_job_fixture_support import JobState  # noqa: E402

COMPLETION_PROCESS = "service_interface::inference_service::process_results"


class RecordingActionFactory:
    def __init__(self) -> None:
        self.actions: list[dict[str, object]] = []

    def submit_action_definition(self, action: dict[str, object]) -> str:
        self.actions.append(action)
        return "completion-action"


def create_waiting_job(manager: AsyncJobManager, graph: FlowRuntimeGraph) -> str:
    token = graph.create_token("flow", TokenOwnerType.PROCESS, "action")
    graph.update_token_state(token, TokenState.WAITING_JOB)
    with action_execution_context(token):
        receipt = manager.create_job(
            "fixture",
            "operation",
            {"notes": "late wiring fixture"},
            job_metadata={
                "flow_id": "flow",
                "session_id": "session",
                "completion_handlers": {"result": {"process_key": COMPLETION_PROCESS, "notes": "fixture completion"}},
            },
        )
    data = receipt.get("data")
    assert receipt["action_status"] == "completed" and isinstance(data, dict), receipt
    return str(data["job_id"])


def test_late_wiring() -> None:
    for job_status, token_status in (("completed", "completed"), ("error", "failed")):
        state = JobState()
        state.rows["flows"] = [{"id": "flow", "status": "active", "trigger_type": "operator_message"}]
        services = ServiceManager()
        services.foundation.state_service = cast("StateService", state)
        manager = AsyncJobManager(services.foundation.state_service)
        services.foundation.async_job_manager = manager
        services._initialize_correlation_managers()
        graph = services.correlation.flow_runtime_graph
        assert graph is not None
        job_id = create_waiting_job(manager, graph)
        factory = RecordingActionFactory()
        manager.set_action_factory(cast("ActionFactory", factory))

        outcome = manager.update_job(job_id, {"status": job_status})
        assert outcome["action_status"] == "completed", outcome
        assert state.rows["flow_tokens"][0]["state"] == token_status
        if job_status == "completed":
            assert [action["process_key"] for action in factory.actions] == [COMPLETION_PROCESS]


def test_missing_graph() -> None:
    state = JobState()
    state.rows["flows"] = [{"id": "flow", "status": "active", "trigger_type": "operator_message"}]
    state_service = cast("StateService", state)
    manager = AsyncJobManager(state_service)
    job_id = create_waiting_job(manager, FlowRuntimeGraph(state_service))
    outcome = manager.update_job(job_id, {"status": "completed"})
    assert outcome["action_status"] == "error", outcome
    error, data = outcome.get("error"), outcome.get("data")
    assert isinstance(error, dict) and "FlowRuntimeGraph not initialized" in str(error["message"]), outcome
    assert isinstance(data, dict) and data["outcome_committed"] is True, outcome
    assert state.rows["job"][0]["status"] == "completed"
    assert state.rows["flow_tokens"][0]["state"] == "waiting_job"


if __name__ == "__main__":
    test_late_wiring()
    test_missing_graph()
    print("PASS delayed graph, failed token, missing graph, and delayed action factory")
