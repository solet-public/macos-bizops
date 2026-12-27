from __future__ import annotations

import logging

from ananta.constants import (
    CONTEXT_KEY_PROCESS_KEY,
)
from ananta.error_handling import FrameworkError

logger = logging.getLogger(__name__)
UNKNOWN_ARGUMENTS_ERROR_CODE = "action.unknown_arguments"
_SESSION_START_PROCESSES = frozenset(f"plugin::agent_messaging_plugin::{name}" for name in ("spawn_session",))


def reject_retired_session_arguments(
    process_key: str,
    arguments: dict[str, object],
) -> None:
    """Reject retired session lifetime inputs before generic schema validation."""
    if process_key not in _SESSION_START_PROCESSES:
        return
    retired = sorted({"ttl_seconds", "expires_at"}.intersection(arguments))
    if retired:
        raise FrameworkError(
            message=f"Session lifetime arguments have been retired: {retired}",
            error_code="retired_session_ttl_argument",
            details={CONTEXT_KEY_PROCESS_KEY: process_key, "retired_arguments": retired},
        )


def validate_process_arguments(
    process_key: str,
    parameters: dict[str, object],
    arguments: dict[str, object],
) -> None:
    """Reject missing required or undeclared arguments for a registered process."""
    reject_retired_session_arguments(process_key, arguments)
    declared = list(parameters.keys())
    unknown = [name for name in arguments if name not in parameters]
    if unknown:
        raise FrameworkError(
            message=f"Unknown arguments: {unknown}. Declared arguments: {declared}",
            error_code=UNKNOWN_ARGUMENTS_ERROR_CODE,
            details={
                CONTEXT_KEY_PROCESS_KEY: process_key,
                "unknown_arguments": unknown,
                "declared_arguments": declared,
                "provided_arguments": list(arguments.keys()),
            },
        )

    required = [name for name, meta in parameters.items() if isinstance(meta, dict) and meta.get("required")]
    missing = [name for name in required if name not in arguments]
    if missing:
        raise FrameworkError(
            message=f"Missing required arguments: {missing}",
            error_code="action.missing_required_arguments",
            details={
                CONTEXT_KEY_PROCESS_KEY: process_key,
                "missing_arguments": missing,
                "required_arguments": required,
                "provided_arguments": list(arguments.keys()),
            },
        )
