"""An EventOrchestrator made by its constructor holds every name that others read.

The constructor runs for real, with the start sequence's own steps for the event
system, the service manager and the action components. A stand-in step supplies
what the earlier steps of a start would have set.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from ananta.core.config.config_manager import get_config, initialize_config
from ananta.core.event_orchestrator import EventOrchestrator
from ananta.core.orchestration import initialization_manager, service_manager
from ananta.core.orchestration import startup_sequence as startup
from ananta.core.plugins.plugin_manager import PluginManager
from ananta.services.state_service import StateService

NAMES_THAT_STAY = (
    "APP_HOME",
    "config",
    "plugin_manager",
    "service_bindings",
    "service_manager",
    "action_coordinator",
    "state_service",
    "state_manager",
    "async_job_manager",
    "blob_storage_service",
    "unified_metadata_registry",
    "session_manager",
    "flow_manager",
    "action_recorder",
    "action_factory",
    "action_queue_poller",
    "event_processor",
    "event_queue",
    "event_handler_registry",
    "event_bus",
    "starting_prompt",
    "current_session_id",
    "current_flow_id",
    "event",
    "shutdown_event",
    "ready_event",
    "is_active_color",
    "claims_own_rows_only",
    "_process_registry",
    "_process_registry_manager",
    "sigterm_exit_code",
    "get_service",
    "get_process_registry",
    "apply_knowledge_base_updates",
    "initialize_database_after_schema_creation",
    "create_session",
    "create_flow",
    "process_actions",
    "run",
    "shutdown",
    "cleanup",
    "template_engine",
)
HELD_BY_SERVICE_MANAGER = (
    "config",
    "plugin_manager",
    "state_service",
    "state_manager",
    "async_job_manager",
    "blob_storage_service",
    "session_manager",
    "flow_manager",
    "action_recorder",
)
HELD_BY_COORDINATOR = (
    "action_factory",
    "action_queue_poller",
    "event_processor",
    "_process_registry",
    "_process_registry_manager",
)
MANAGER_SERVICES = (
    "inference_service",
    "job_service",
    "flow_service",
    "lifecycle_management_service",
    "scheduling_service",
    "context_management_service",
    "prompt_assembly_service",
    "plan_lifecycle_service",
    "wbs_lifecycle_service",
)
ASKED = (*MANAGER_SERVICES, "state_service", "blob_storage_service", "memory_service")
# What get_service answers while the service manager is being filled: the names
# that have an object at the moment the named service is being built.
EXPECTED_WHILE_FILLING = {
    "LifecycleManagementService": {"job_service", "state_service", "memory_service"},
    "InferenceService": {"job_service", "lifecycle_management_service", "state_service", "memory_service"},
    "ContextManagementService": {
        "job_service",
        "lifecycle_management_service",
        "inference_service",
        "prompt_assembly_service",
        "scheduling_service",
        "state_service",
        "memory_service",
    },
    "FlowService": {
        "job_service",
        "lifecycle_management_service",
        "inference_service",
        "prompt_assembly_service",
        "scheduling_service",
        "context_management_service",
        "state_service",
        "memory_service",
    },
}


class _Bindings:
    """Names a plugin for every service but the thinking one, which would be fetched at once."""

    def get_plugin_name(self, service_name: object) -> str | None:
        return None if getattr(service_name, "value", "") == "thinking_service" else "stand_in_plugin"


def _earlier_steps(app_home: str) -> Callable[[Any], None]:
    def run(orch: Any) -> None:
        state_service = MagicMock()
        state_service.__class__ = StateService
        orch.APP_HOME = app_home
        orch.config_manager = get_config()
        orch.plugin_manager = PluginManager()
        orch.service_bindings = _Bindings()
        orch.state_service = state_service
        orch.memory_service = MagicMock()
        orch.discovery_service = None
        orch.knowledge_service = None
        orch.io_interface_service = None

    return run


def _asking(name: str, seen: dict[str, set[str]], orchestrators: list[Any]) -> Callable[..., object]:
    real = getattr(service_manager, name)

    def build(*args: object, **kwargs: object) -> object:
        orch = orchestrators[0]
        seen[name] = {asked for asked in ASKED if orch.get_service(asked) is not None}
        return real(*args, **kwargs)

    return build


def _make(app_home: str, seen: dict[str, set[str]]) -> EventOrchestrator:
    orchestrators: list[Any] = []
    first = _earlier_steps(app_home)

    def remember(orch: Any) -> None:
        orchestrators.append(orch)
        first(orch)

    steps = [
        startup.StartupStep("stand_in", remember, []),
        startup.StartupStep("create_event_system", startup._create_event_system, ["stand_in"]),
        startup.StartupStep("init_service_manager", startup._init_service_manager, ["create_event_system"]),
        startup.StartupStep("init_actions", startup._init_actions, ["init_service_manager"]),
    ]
    spies = {name: _asking(name, seen, orchestrators) for name in EXPECTED_WHILE_FILLING}
    with contextlib.ExitStack() as patches:
        patches.enter_context(patch.object(initialization_manager, "STARTUP_SEQUENCE", steps))
        for name, spy in spies.items():
            patches.enter_context(patch.object(service_manager, name, spy))
        return EventOrchestrator(starting_prompt="names smoke")


def _held(manager: object, name: str) -> object:
    """The object of that name on the service manager or on a part of it."""
    for holder in (manager, getattr(manager, "foundation", None), getattr(manager, "correlation", None)):
        if holder is not None and hasattr(holder, name):
            return getattr(holder, name)
    raise AssertionError(f"the service manager holds no {name}")


def _check_names(orch: Any) -> None:
    missing = [name for name in NAMES_THAT_STAY if not hasattr(orch, name)]
    assert not missing, f"names that stay are missing: {missing}"
    declared = [name for name in EventOrchestrator.__annotations__ if not hasattr(orch, name)]
    assert not declared, f"declared and never set: {declared}"
    assert orch.starting_prompt == "names smoke"


def _check_identity(orch: Any) -> None:
    manager = orch.service_manager
    for name in HELD_BY_SERVICE_MANAGER:
        assert getattr(orch, name) is _held(manager, name), name
    assert orch.unified_metadata_registry is manager.platform_services_manager.unified_metadata_registry
    assert orch.unified_metadata_registry is not None
    assert orch.template_engine is orch.action_coordinator.template_engine
    assert orch.template_engine is not None
    _check_coordinator_identity(orch)
    _check_services(orch)


def _check_coordinator_identity(orch: Any) -> None:
    for name in HELD_BY_COORDINATOR:
        assert getattr(orch, name) is getattr(orch.action_coordinator, name), name


def _check_services(orch: Any) -> None:
    manager = orch.service_manager
    for name in MANAGER_SERVICES:
        assert orch.get_service(name) is getattr(manager, name), name
    for name in ("state_service", "blob_storage_service"):
        assert orch.get_service(name) is getattr(orch, name), name


def _check_poller(orch: Any) -> None:
    poller = orch.action_queue_poller
    for value in (False, True):
        orch.is_active_color = value
        assert poller._is_active_color_getter() is value
        orch.claims_own_rows_only = value
        assert poller.queue_reader._claims_own_rows_only() is value


def main() -> None:
    with tempfile.TemporaryDirectory() as app_home:
        (Path(app_home) / "config").mkdir()
        (Path(app_home) / "app").mkdir()
        initialize_config(app_home)
        seen: dict[str, set[str]] = {}
        with patch.dict(os.environ, {"APP_HOME": app_home}):
            orch = _make(app_home, seen)
        _check_names(orch)
        assert orch.is_active_color is True and orch.claims_own_rows_only is False
        _check_identity(orch)
        _check_poller(orch)
        assert seen == EXPECTED_WHILE_FILLING, seen
    print("PASS: the constructed orchestrator holds every name, each the holder's own object")


if __name__ == "__main__":
    main()
