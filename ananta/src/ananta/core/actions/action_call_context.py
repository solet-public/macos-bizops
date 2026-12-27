"""Caller identity and server-injected context for an action."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

from ananta.core.actions.process_arguments import validate_process_arguments
from ananta.core.services.call_context import CallContext

if TYPE_CHECKING:
    from ananta.core.actions.action_processor import QueuedActionProtocol
    from ananta.core.actions.action_services import ActionServices

# Routing identity, never an authenticated principal (REL-01 Fork 4, §34.6).
_CALLER_IDENTITY_KEYS: Final[tuple[str, ...]] = (
    "inference_vertex_role",
    "inference_vertex_session_id",
    "caller_attribution_agent_id",
    "caller_attribution_instance_id",
    "caller_attribution_label",
    "caller_attribution_role",
)


class ActionCallContext:
    """Builds what the server knows about an action's caller and flow."""

    def __init__(self, services: ActionServices) -> None:
        self._services = services

    def get_flow_trigger_data(self, flow_id: str) -> dict[str, Any] | None:
        """trigger_data of a flow, or None when no dict can be read; a string that is not JSON raises."""
        if not self._services.state_service:
            return None
        result = self._services.state_service.read_state(
            namespace="core",
            query={"table": "flows", "filters": {"id": flow_id}},
        )

        data = result.get("data", {})
        records = data.get("records", [])
        if not records or not isinstance(records, list):
            return None

        flow_record = records[0]
        if not isinstance(flow_record, dict):
            return None

        trigger_data_str = flow_record.get("trigger_data", "{}")
        trigger_data = json.loads(trigger_data_str) if isinstance(trigger_data_str, str) else trigger_data_str
        if not isinstance(trigger_data, dict):
            return None

        return trigger_data

    def build_call_context(self, action: QueuedActionProtocol) -> CallContext:
        """Server-built; ``calling_plugin`` is never inferred from the process key."""
        source_plugin = getattr(action, "source_plugin", None)
        if isinstance(source_plugin, str) and source_plugin:
            return CallContext.for_plugin(source_plugin)
        if not action.flow_id:
            return CallContext.for_operator()
        trigger_data = self.get_flow_trigger_data(action.flow_id)
        if not isinstance(trigger_data, dict):
            return CallContext.for_operator()
        principal = trigger_data.get("authenticated_principal")
        if not isinstance(principal, dict):
            return CallContext.for_operator()
        client_id = principal.get("client_id")
        client_id_str = client_id if isinstance(client_id, str) else None
        if principal.get("operator_equivalent"):
            return CallContext.for_operator_equivalent(client_id_str)
        return CallContext.for_external(client_id_str)

    def filter_and_inject_arguments(
        self,
        arguments: dict[str, object],
        parameters_schema: dict[str, object],
        action: QueuedActionProtocol,
        process_def: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Validate registered arguments and inject session/flow context.

        W-VAULT-INTERFACE-EXTEND: where ``process_def`` sets ``requires_call_context``,
        the server-built ``call_context`` overwrites the caller's.
        """
        validate_process_arguments(action.process_key, parameters_schema, arguments)
        filtered: dict[str, object] = dict(arguments)

        self.inject_session_context(filtered, parameters_schema, action)

        if process_def is not None:
            self.inject_call_context(filtered, process_def, action)

        return filtered

    def inject_call_context(
        self,
        filtered: dict[str, object],
        process_def: dict[str, object],
        action: QueuedActionProtocol,
    ) -> None:
        if not process_def.get("requires_call_context", False):
            return
        filtered["call_context"] = self.build_call_context(action)

    def inject_session_context(
        self,
        filtered: dict[str, object],
        parameters_schema: dict[str, object],
        action: QueuedActionProtocol,
    ) -> None:
        """M5 §14.8: a process that declares ``state`` gets the flow's
        ``authenticated_principal`` there when it has one, so handlers authorize on bridge
        identity and not on caller arguments.
        """
        if self._needs_injection("session_id", parameters_schema, filtered) and action.session_id:
            filtered["session_id"] = action.session_id

        if self._needs_injection("flow_id", parameters_schema, filtered) and action.flow_id:
            filtered["flow_id"] = action.flow_id

        # JOS-02 V-2: ``state`` is always overwritten, so a caller cannot spoof what it carries.
        if "state" in parameters_schema:
            state_dict: dict[str, object] = {
                "session_id": action.session_id,
                "flow_id": action.flow_id,
            }
            if action.context_id:
                state_dict["context_id"] = action.context_id
            if action.flow_id:
                trigger_data = self.get_flow_trigger_data(action.flow_id)
                if isinstance(trigger_data, dict):
                    principal = trigger_data.get("authenticated_principal")
                    if isinstance(principal, dict):
                        state_dict["authenticated_principal"] = principal
            filtered["state"] = state_dict

    def _needs_injection(
        self,
        param_name: str,
        parameters_schema: dict[str, object],
        filtered: dict[str, object],
    ) -> bool:
        return param_name in parameters_schema and param_name not in filtered

    def lift_inference_vertex_identity(
        self,
        state: dict[str, object],
        action: QueuedActionProtocol,
    ) -> None:
        """REL-01 Fork 4 / §34.6: lift server-stamped routing identity so a send can name its sender."""
        if not action.flow_id:
            return
        try:
            trigger_data = self.get_flow_trigger_data(action.flow_id)
        except Exception:  # noqa: BLE001 — a bad trigger_data or failed state read must never fail the action
            return
        if not isinstance(trigger_data, dict):
            return
        for key in _CALLER_IDENTITY_KEYS:
            value = trigger_data.get(key)
            if isinstance(value, str) and value:
                state[key] = value
