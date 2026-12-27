"""Read-only permission observations; never alter launch policy or lifecycle."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal, cast

from .session_hosts import (
    AgentRuntimeNotSupportedError,
    HostDriver,
    HostMechanismMissingError,
    HostNotDeclaredError,
    PermissionPromptHost,
    resolve_host_driver,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)
type PermissionPromptState = Literal["blocked", "not_detected", "unknown", "not_applicable"]


def permission_prompt_state(row: Mapping[str, object]) -> PermissionPromptState:
    """Observe the row's host, when its driver can see a permission prompt.

    A host that cannot observe one is ``not_applicable``; a host this build cannot
    resolve was not observed, so it is ``unknown``, never clear.
    """
    host = str(row.get("host") or "")
    agent_runtime = str(row.get("agent_runtime") or "")
    if not host or not agent_runtime:
        return "not_applicable"
    try:
        driver: HostDriver = resolve_host_driver(host, agent_runtime)[0]
    except (AgentRuntimeNotSupportedError, HostMechanismMissingError, HostNotDeclaredError):
        logger.warning("Permission prompt observation unavailable: no driver for runtime=%r host=%r", agent_runtime, host)
        return "unknown"
    if not isinstance(driver, PermissionPromptHost):
        return "not_applicable"
    host_ref = str(row.get("host_ref") or "")
    if not host_ref:
        return "unknown"
    return cast("PermissionPromptState", driver.permission_prompt_state(host_ref))
