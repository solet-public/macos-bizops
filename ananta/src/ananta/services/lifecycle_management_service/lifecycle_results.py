"""Common lifecycle service result envelopes."""

from typing import Any

from ananta.core.domain.enums import ActionStatus


def error_result(error_msg: str) -> dict[str, Any]:
    """Build standard error result."""
    return {
        "action_status": ActionStatus.ERROR.value,
        "error": error_msg,
        "data": None,
        "actions": [],
    }
