"""Per-session inference vertex backed by an MCP-connected coding-agent.

Implements the `InferenceServiceAPI` ABC (Pattern B per
`workbench/2026-06-13_coding_agent_inference_interface_design_v4.md` §2).
Routes the two vertex-routed methods (`process_error`, `process_results`)
to a `bridge_delivery_*` event on the bound bridge so the coding-agent
session can act on the error/result context.

The provider is constructed once per stdio peer_register where the
caller passes `provides_inference=True`. It is owned by the
`SessionInferenceDirectory._inference_providers` sidecar keyed by
`agent_instance_id` (v4 §4); the wrapper resolves it via
`AgentMessagingPlugin.session_inference.get_inference_provider(agent_instance_id)` (v4 §5).
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from ananta.core.domain.enums import ActionStatus
from ananta.services.inference_service.interfaces.public import InferenceServiceAPI

if TYPE_CHECKING:
    from ananta.core.domain.types import ActionResult

    from .bridge_sessions import BridgeSessionManager


logger = logging.getLogger(__name__)


# Module-level RELOAD_SAFE marker — pure class adapter, no module-level
# mutable state, no background threads.
RELOAD_SAFE = True


_EVENT_TYPE_RESULT = "bridge_delivery_result"
_EVENT_TYPE_ERROR = "bridge_delivery_error"


class SessionInferenceProvider(InferenceServiceAPI):
    """Inference vertex backed by an MCP-connected coding-agent session.

    Implements 2 vertex-routed methods (process_error, process_results)
    per ``vertex_methods`` in ServiceCalls (service_calls.py).
    """

    __slots__ = (
        "_bridge_id",
        "_agent_instance_id",
        "_agent_id",
        "_session_label",
        "_bridge_manager",
    )

    def __init__(
        self,
        *,
        bridge_id: str,
        agent_instance_id: str,
        agent_id: str,
        session_label: str | None,
        bridge_manager: BridgeSessionManager,
    ) -> None:
        self._bridge_id = bridge_id
        self._agent_instance_id = agent_instance_id
        self._agent_id = agent_id
        self._session_label = session_label
        self._bridge_manager = bridge_manager

    @property
    def bridge_id(self) -> str:
        return self._bridge_id

    @property
    def agent_instance_id(self) -> str:
        return self._agent_instance_id

    def process_error(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> ActionResult:
        """Forward the error context to the bound bridge as a delivery event."""
        return self._emit_bridge_event(
            event_type=_EVENT_TYPE_ERROR,
            params=params,
            state=state,
        )

    def process_results(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> ActionResult:
        """Forward the result context to the bound bridge as a delivery event."""
        return self._emit_bridge_event(
            event_type=_EVENT_TYPE_RESULT,
            params=params,
            state=state,
        )

    def _emit_bridge_event(
        self,
        *,
        event_type: str,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> ActionResult:
        content_payload: dict[str, Any] = {
            "params": params,
            "state": state,
        }
        meta: dict[str, object] = {
            "source": "agent_messaging_plugin",
            "event_type": event_type,
            "delivered_to_vertex": self._agent_instance_id,
            "agent_id": self._agent_id,
            "session_label": self._session_label,
        }
        self._bridge_manager.append_event(
            self._bridge_id,
            event_type,
            json.dumps(content_payload, default=str),
            meta,
        )
        result: ActionResult = {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "delivered_to_vertex": self._agent_instance_id,
                "event_type": event_type,
                "bridge_id": self._bridge_id,
            },
            "actions": [],
            "error": None,
            "timestamp": "",
        }
        return result


__all__ = ["SessionInferenceProvider"]
