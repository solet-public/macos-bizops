"""The Codex bridge client.

Codex consumes only the solet's peer-message notification for peer events; it
does not serve the inference lane and a delivery does not wake it through the
bridge. A Codex bridge prefers its own thread id as the stable session key: it is
this Codex conversation, never stale for a Codex child. No other runtime adopts
it, because role bindings re-point on the session key alone.
"""

from __future__ import annotations

from typing import Final

from ..env_contract import AGENT_SESSION_ID_ENV
from . import CLAUDE_CHANNEL_NOTIFICATION_METHOD, SOLET_PEER_MESSAGE_NOTIFICATION_METHOD, ClientRuntime

CODEX_NATIVE_PEER_EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {"peer_message", "post_message"},
)


def _notification_method(source_event_type: str) -> str:
    if source_event_type in CODEX_NATIVE_PEER_EVENT_TYPES:
        return SOLET_PEER_MESSAGE_NOTIFICATION_METHOD
    return CLAUDE_CHANNEL_NOTIFICATION_METHOD


CLIENT_RUNTIME = ClientRuntime(
    session_id_env_vars=("CODEX_THREAD_ID", AGENT_SESSION_ID_ENV),
    notification_method=_notification_method,
    reports_working_from_parent_pane=True,
)
