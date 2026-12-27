"""Provide bridge HTTP and streamable MCP callers their platform surface."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .bridge_access import BridgeAccess
from .process_exposure import ProcessExportPolicy
from .process_lookup import PROCESS_SEARCH_DEFAULT_RESULTS, ProcessLookup
from .process_results import ProcessResults
from .process_submission import ProcessSubmission

if TYPE_CHECKING:
    from collections.abc import Callable

    from ananta.core.state.async_job_manager import AsyncJobManager

    from .bridge_sessions import BridgeSessionManager
    from .peer_registry import PeerRegistry
    from .process_results import DownloadedBlob


class PlatformSurface:
    """Wire the platform services used by bridge routes."""

    def __init__(
        self,
        *,
        action_factory: Any,
        flow_manager: Any,
        compilation_context_builder: Any,
        bridge_manager: BridgeSessionManager,
        peer_registry: PeerRegistry | None = None,
        discovery_service: Any | None = None,
        state_service: Any | None = None,
        blob_storage_service: Any | None = None,
        async_job_manager: AsyncJobManager | None = None,
        export_policy: ProcessExportPolicy | None = None,
    ) -> None:
        policy = export_policy or ProcessExportPolicy(enabled=False)
        self.access = BridgeAccess(bridge_manager, policy)
        self.lookup = ProcessLookup(discovery_service, policy, self.access)
        self.submission = ProcessSubmission(action_factory, flow_manager, compilation_context_builder, state_service, peer_registry, self.access)
        self.results = ProcessResults(state_service, async_job_manager, blob_storage_service, self.access)

    def process_search(
        self,
        query: str,
        max_results: int = PROCESS_SEARCH_DEFAULT_RESULTS,
        *,
        bridge_id: str | None = None,
    ) -> dict[str, Any]:
        return self.lookup.process_search(query, max_results, bridge_id=bridge_id)

    def process_schema(
        self,
        process_key: str,
        *,
        bridge_id: str | None = None,
    ) -> dict[str, Any]:
        return self.lookup.process_schema(process_key, bridge_id=bridge_id)

    def process_call(
        self,
        process_key: str,
        arguments: dict[str, Any],
        *,
        trigger_data: dict[str, Any] | None = None,
        deliver_to_bridge: bool = True,
    ) -> dict[str, Any]:
        return self.submission.process_call(process_key, arguments, trigger_data=trigger_data, deliver_to_bridge=deliver_to_bridge)

    def process_result(self, action_id: str, *, follow_job: bool = True) -> dict[str, Any]:
        return self.results.process_result(action_id, follow_job=follow_job)

    def release_job_waiter(self, *, job_id: str, bridge_id: str) -> dict[str, object]:
        return self.results.release_job_waiter(job_id=job_id, bridge_id=bridge_id)

    def download(self, blob_id: str) -> DownloadedBlob:
        return self.results.download(blob_id)

    def set_operator_equivalent_check(
        self,
        callback: Callable[[str], bool],
    ) -> None:
        self.submission.set_operator_equivalent_check(callback)

    def launch_directory_for_session(self, session_id: str) -> dict[str, str] | None:
        """Read an active bridge capture by the action's injected session id.

        The action pipeline already carries bridge.session_id. Lookup here
        avoids persisting a caller directory in flow trigger_data or a column.
        A closed/missing bridge has no capture; callers advise and use home.
        """
        for bridge in self.access.bridge_manager.list_active():
            if bridge.session_id == session_id:
                return dict(bridge.launch_directory) if bridge.launch_directory is not None else None
        return None
