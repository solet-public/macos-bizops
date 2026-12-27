"""What a worker runtime's own bridge client does, declared by one module per runtime.

A runtime's module is ``client_runtimes/<agent_id>.py`` and holds ``CLIENT_RUNTIME``.
The bridge, the forwarder and the CLI read it by the ``agent_id`` their caller
already gives, so shared client code tests no runtime name. A runtime with no
module here gets no client behaviour and is not refused: whether a runtime exists
is the solet's answer, given at registration.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from ..env_contract import AGENT_SESSION_ID_ENV

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from ..env_contract import SessionIdentity

CLAUDE_CHANNEL_NOTIFICATION_METHOD: Final[str] = "notifications/claude/channel"
SOLET_PEER_MESSAGE_NOTIFICATION_METHOD: Final[str] = "notifications/homunculus/peer_message"


def _not_wake_capable(env: Mapping[str, str]) -> bool:
    del env
    return False


def _no_notification(source_event_type: str) -> str | None:
    del source_event_type
    return None


@dataclass(frozen=True, slots=True)
class ClientRuntime:
    """One runtime's bridge-client behaviour; every default is "none"."""

    session_id_env_vars: tuple[str, ...] = (AGENT_SESSION_ID_ENV,)
    """Carriers of the stable logical-session key, highest precedence first."""
    env_less_identity: Callable[..., SessionIdentity | None] | None = None
    """The persisted identity of a session no launcher exported one for."""
    provides_inference: bool = False
    """Whether the session renders forwarded vertex and completion requests."""
    wake_capable: Callable[[Mapping[str, str]], bool] = _not_wake_capable
    """Whether a delivery on the bridge wakes the session, judged from its environment."""
    notification_method: Callable[[str], str | None] = _no_notification
    """The MCP notification method for an event type; None emits nothing."""
    reports_working_from_parent_pane: bool = False
    """Whether ``watch`` reports the session working from its parent's pane."""


_NONE: Final = ClientRuntime()


def client_runtime(agent_id: str) -> ClientRuntime:
    """The declaration for ``agent_id``; the empty one when it ships no module."""
    if not agent_id.isidentifier():
        return _NONE
    name = f"{__name__}.{agent_id}"
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return _NONE
    declared: ClientRuntime = module.CLIENT_RUNTIME
    return declared


__all__ = [
    "CLAUDE_CHANNEL_NOTIFICATION_METHOD",
    "SOLET_PEER_MESSAGE_NOTIFICATION_METHOD",
    "ClientRuntime",
    "client_runtime",
]
