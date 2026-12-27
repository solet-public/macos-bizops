"""Isolated launch boundaries for the serial-dispatch regression proofs."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from ananta.core.actions.action_attachments import ActionAttachments
from ananta.core.actions.action_completion import ActionCompletion  # noqa: E402
from ananta.core.actions.action_execution import ActionExecution  # noqa: E402
from ananta.core.actions.action_failure import ActionFailure  # noqa: E402
from ananta.core.actions.action_processor import ActionProcessor
from ananta.core.actions.action_queue_poller import ActionQueuePoller
from ananta.core.actions.action_queue_types import QueuedAction
from ananta.core.actions.flow_error_routing import FlowErrorRouting  # noqa: E402
from ananta.core.plugins.plugin_manager import PluginManager
from ananta.core.state.async_job_manager import AsyncJobManager
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph

# The caller inserts this core fixture directory before importing this module.
from async_job_fixture_support import JobState

import agent_messaging_plugin.plugin as plugin_module
from agent_messaging_plugin import fleet_qualification, session_spawn_params
from agent_messaging_plugin.plugin import AgentMessagingPlugin
from agent_messaging_plugin.session_hosts import QUALIFICATION_HOST
from agent_messaging_plugin.verb_results import _success_result


@dataclass
class FixtureAction(QueuedAction):
    source_plugin: str | None = None


def action(verb: str) -> FixtureAction:
    return FixtureAction(
        id=f"action-{verb}",
        process_key=f"plugin::agent_messaging_plugin::{verb}",
        parameters="{}",
        notes="launch fixture",
        created_at="2026-10-03T00:00:00Z",
        session_id="session-fixture",
        flow_id="flow-fixture",
    )


def parameters(verb: str) -> dict[str, Any]:
    """The generic arguments of one launch verb: qualify_fleet takes none."""
    if verb == "qualify_fleet":
        return {}
    return {
        # Qualification is its own runtime: (qualification, qualification) is the one row
        # its host serves, so a launch on it states that runtime (chg_cc341da9).
        "agent_runtime": QUALIFICATION_HOST,
        "model": "fixture-model",
        "effort": "medium",
        "workspace": str(Path(__file__).resolve().parents[3]),
        "first_message": "fixture first message",
        "host": "qualification",
        "visibility": "headless",
        "local_name": "fixture-worker",
        "permission_mode": "fixture",
        "transport": "mcp",
    }


def plugin_fixture(state: JobState) -> Any:
    plugin: Any = AgentMessagingPlugin()
    plugin._get_state_service = lambda: state
    plugin._try_acquire_async_job_manager = lambda: AsyncJobManager(cast(Any, state), FlowRuntimeGraph(cast(Any, state)))
    state.rows.setdefault("flows", [{"id": "flow-fixture", "trigger_type": "bridge_process_call", "status": "active"}])
    return plugin


def finish_fixture(plugin: Any) -> None:
    worker = getattr(plugin, "_launch_jobs", None)
    if worker is not None:
        if worker.future is not None:
            worker.future.result(timeout=5)
        worker.stop()


def dispatch(verb: str, plugin: Any, params: dict[str, Any] | None = None) -> dict[str, Any]:
    processor = ActionProcessor(PluginManager())
    return cast(dict[str, Any], processor.plugin_calls.execute_plugin_method(plugin, verb, params or parameters(verb), action(verb)))


def run_qualification(plugin: AgentMessagingPlugin, params: dict[str, Any] | None = None, state: dict[str, Any] | None = None) -> dict[str, Any]:
    return fleet_qualification.qualify_fleet(
        {} if params is None else params,
        {} if state is None else state,
        get_state_service=plugin._get_state_service,
        get_peer_registry=lambda: plugin._peer_registry,
        get_bridge_manager=lambda: plugin._bridge_manager,
        get_handover_service=lambda: plugin._peer_delivery()._handover_service(),
        peer_send_by_name=plugin.peer_send_by_name,
        peer_release_role=plugin.peer_release_role,
    )


def effect_patch(verb: str, _plugin: Any, operation: Callable[..., dict[str, Any]]) -> Any:
    if verb == "qualify_fleet":
        return patch.object(fleet_qualification, "qualify_fleet", lambda *args, **kwargs: _success_result(data=operation(*args, **kwargs)))
    target = {"spawn_session": "lifecycle_spawn_session"}[verb]
    return patch.object(session_spawn_params, target, operation)


async def serial_pair(verb: str, plugin: Any, cheap: threading.Event, results: list[dict[str, Any]]) -> None:
    def execute(queued: QueuedAction) -> dict[str, Any]:
        result = dispatch(queued.process_key.rsplit("::", 1)[1], plugin)
        result["success"] = result.get("action_status") == "completed"
        results.append(result)
        return result

    def completed(action_id: str, _result: object, _token: object, **_kwargs: object) -> None:
        if action_id == "action-list_sessions":
            cheap.set()

    def failed(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"dispatch failed: {args!r} {kwargs!r}")

    poller: Any = ActionQueuePoller.__new__(ActionQueuePoller)
    poller.execution = object.__new__(ActionExecution)
    poller.execution.attachments = object.__new__(ActionAttachments)
    poller.execution.completion = object.__new__(ActionCompletion)
    poller.execution.flow_errors = object.__new__(FlowErrorRouting)
    poller.failure = object.__new__(ActionFailure)
    poller.execution.failure = poller.failure
    poller.execution.completion.attachments = poller.execution.attachments
    poller.execution.completion.failure = poller.failure
    poller.execution.completion.flow_errors = poller.execution.flow_errors
    poller.failure.flow_errors = poller.execution.flow_errors
    poller.execution.action_processor = SimpleNamespace(execute_action=execute)
    poller.execution.flow_errors.is_terminated_flow_sibling = lambda _action: False
    poller.execution._prepare_action_for_execution = lambda _action: True
    poller.execution.attachments.resolve_io_context = lambda _action: None
    poller.execution.completion.mark_action_completed = completed
    poller.failure.mark_action_failed = failed
    await poller.execution.process_action(action(verb))
    await poller.execution.process_action(action("list_sessions"))


def authority_patches() -> Any:
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch.object(plugin_module, "holds_role", return_value=True))
    return stack
