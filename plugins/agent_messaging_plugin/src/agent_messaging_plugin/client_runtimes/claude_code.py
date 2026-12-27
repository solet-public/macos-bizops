"""The Claude Code bridge client.

Claude Code renders ``claude/channel`` notifications in its session, so it can
serve the inference lane and a delivery wakes it unless its provider ignores
development channels. An env-less session (desktop app, hand-started) has a
persisted identity keyed by the session id Claude Code exports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..channel_support import bridge_wake_capable
from ..env_contract import resolve_session_identity
from . import CLAUDE_CHANNEL_NOTIFICATION_METHOD, ClientRuntime

if TYPE_CHECKING:
    from collections.abc import Mapping


def _wake_capable(env: Mapping[str, str]) -> bool:
    return bridge_wake_capable(is_claude_code=True, env=env)


def _notification_method(source_event_type: str) -> str:
    del source_event_type
    return CLAUDE_CHANNEL_NOTIFICATION_METHOD


CLIENT_RUNTIME = ClientRuntime(
    env_less_identity=resolve_session_identity,
    provides_inference=True,
    wake_capable=_wake_capable,
    notification_method=_notification_method,
)
