"""Services shared by the parts of ActionProcessor."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ananta.core.plugins.plugin_manager import PluginManager
from ananta.services.state_service import StateService

if TYPE_CHECKING:
    from ananta.core.actions.action_processor import IOInterfaceRegistryProtocol, OrchestratorProtocol
    from ananta.core.orchestration.execution_context import ExecutionContextManager


@dataclass
class ActionServices:
    """Parts read a field at each use and keep no copy;
    ArgumentPreparation's template registry keeps the ones it was built with.
    """

    plugin_manager: PluginManager
    state_service: StateService | None
    action_factory: object | None
    discovery_service: object | None
    execution_context_manager: "ExecutionContextManager | None"
    blob_storage_service: object | None
    orchestrator: "OrchestratorProtocol | None"
    process_registry: dict[str, object]
    app_home: str | None
    io_interface_registry: "IOInterfaceRegistryProtocol | None"
