"""Errors, configuration and the enablement gate of agent messaging."""

from __future__ import annotations

from dataclasses import dataclass


class AgentMessagingError(Exception):
    """Base error for the service surface.

    ``code`` is a stable string suitable for inclusion in HTTP error
    payloads (e.g. ``"agent_thread_busy"``).  ``http_status`` is a
    suggestion to the calling HTTP layer; the layer is free to remap.
    """

    code: str = "agent_messaging_error"
    http_status: int = 400


class AgentMessagingDisabledError(AgentMessagingError):
    code = "agent_messaging_disabled"
    http_status = 503


class AgentRequestInvalidError(AgentMessagingError):
    code = "agent_request_invalid"
    http_status = 400


@dataclass(frozen=True, slots=True)
class AgentMessagingConfig:
    """Policy snapshot bound at service construction time."""

    enabled: bool = True
    allowed_backends: tuple[str, ...] = ("codex", "claude_code")
    allowed_working_directory_roots: tuple[str, ...] = ()
    max_message_bytes: int = 65_536
    max_thread_messages: int = 1_000
    default_timeout_seconds: int = 600
    max_timeout_seconds: int = 1_800


def require_enabled(config: AgentMessagingConfig) -> None:
    """Refuse when agent messaging is disabled in ``config``."""
    if not config.enabled:
        raise AgentMessagingDisabledError(
            "agent_messaging is disabled in plugin config",
        )


__all__ = [
    "AgentMessagingConfig",
    "AgentMessagingDisabledError",
    "AgentMessagingError",
    "AgentRequestInvalidError",
    "require_enabled",
]
