"""The correlation managers: sessions, flows, the action recorder and the flow runtime graph."""

import logging

from ananta.core.orchestration.managers.action_event_recorder import ActionEventRecorder
from ananta.core.orchestration.managers.flow_manager import FlowManager
from ananta.core.orchestration.managers.session_manager import SessionManager
from ananta.core.state.async_job_manager import AsyncJobManager
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph
from ananta.services.state_service import StateService

logger = logging.getLogger(__name__)


class CorrelationManagers:
    """Filled by the service manager once the state service is there."""

    def __init__(self) -> None:
        self.session_manager: SessionManager | None = None
        self.flow_manager: FlowManager | None = None
        self.action_recorder: ActionEventRecorder | None = None
        self.flow_runtime_graph: FlowRuntimeGraph | None = None

    def initialize(
        self,
        state_service: StateService,
        async_job_manager: AsyncJobManager | None,
        session_timeout_hours: int,
    ) -> None:
        """Make the managers, and give the job manager the flow runtime graph."""
        # Convert hours to minutes for backward compatibility with existing config
        # Default is 1 hour (60 minutes) but can be overridden
        timeout_minutes = session_timeout_hours * 60
        self.session_manager = SessionManager(state_service, session_timeout_minutes=timeout_minutes)
        self.flow_manager = FlowManager(state_service)

        # Initialize FlowRuntimeGraph for FRG token management
        self.flow_runtime_graph = FlowRuntimeGraph(state_service)
        logger.debug("ServiceManager: FlowRuntimeGraph initialized")

        # Wire FlowRuntimeGraph to AsyncJobManager for job token resolution
        if async_job_manager:
            async_job_manager.set_flow_runtime_graph(self.flow_runtime_graph)

        # ActionEventRecorder now requires FlowRuntimeGraph for token creation
        self.action_recorder = ActionEventRecorder(state_service, self.flow_manager, self.flow_runtime_graph)
