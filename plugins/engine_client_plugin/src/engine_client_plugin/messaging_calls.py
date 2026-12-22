"""The four agent_messaging_plugin processes the engine client calls, and nothing else.

The REACH policy reads call select_model_cell_for_kind and refresh_model_capability_catalog. The
local start path calls ensure_session and read_accepted_user_turn. This module never imports
agent_messaging_plugin. The loaded plugin is found through the plugin manager, and only its
published processes are called. When messaging is not loaded, a policy read raises a named
RuntimeError; nothing falls back to a default.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any, Protocol, cast

from ananta.error_handling import PluginError

logger = logging.getLogger(__name__)

MESSAGING_PLUGIN = "agent_messaging_plugin"
REFRESH_PROCESS_KEY = "plugin::agent_messaging_plugin::refresh_model_capability_catalog"


class _MessagingPlugin(Protocol):
    def select_model_cell_for_kind(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]: ...

    def refresh_model_capability_catalog(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]: ...

    def ensure_session(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]: ...

    def read_accepted_user_turn(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]: ...


class MessagingProcesses:
    """Delegates to the four published messaging processes. Holds no state of its own."""

    def __init__(self, plugin: _MessagingPlugin) -> None:
        self._plugin = plugin

    def select_model_cell_for_kind(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        return self._plugin.select_model_cell_for_kind(params, state)

    def refresh_model_capability_catalog(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        return self._plugin.refresh_model_capability_catalog(params, state)

    def ensure_session(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        return self._plugin.ensure_session(params, state)

    def read_accepted_user_turn(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        return self._plugin.read_accepted_user_turn(params, state)


def resolve_messaging(orchestrator: object) -> MessagingProcesses:
    """Find the loaded messaging plugin. Fails with a named RuntimeError when it is absent."""
    plugin_manager = getattr(orchestrator, "plugin_manager", None)
    if plugin_manager is None:
        raise RuntimeError("engine_client_plugin: orchestrator has no plugin_manager; cannot reach agent_messaging_plugin")
    try:
        plugin = plugin_manager.get_plugin(MESSAGING_PLUGIN)
    except PluginError as exc:
        raise RuntimeError("engine_client_plugin: agent_messaging_plugin is not loaded; messaging calls cannot run") from exc
    return MessagingProcesses(cast("_MessagingPlugin", plugin))


def select_reach_policy(messaging: MessagingProcesses, params: dict[str, Any]) -> dict[str, Any]:
    """Answer one policy read. The developer owns the selector's due catalog refresh and its job receipt."""
    selection = messaging.select_model_cell_for_kind(params, {})
    for action in selection.get("actions", []):
        if action["process_key"] == REFRESH_PROCESS_KEY:
            context = {"session_id": "reach-registration", "flow_id": f"reach-policy-{secrets.token_hex(16)}"}
            try:
                receipt = messaging.refresh_model_capability_catalog(action["arguments"], context)
                if receipt["action_status"] != "completed":
                    logger.warning("REACH policy catalog refresh admission failed: %s", receipt.get("error"))
            except Exception:
                logger.exception("REACH policy catalog refresh admission failed")
    return selection
