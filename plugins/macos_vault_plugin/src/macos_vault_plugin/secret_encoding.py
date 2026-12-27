from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime
from typing import Any

from ananta.core.domain.types import ActionResult, ErrorDetail
from ananta.core.plugins.plugin_contracts import ActionStatus

from .constants import (
    PLAINTEXT_FINGERPRINT_HEX_LEN,
    PLAINTEXT_FINGERPRINT_PREFIX,
    PLUGIN_NAME,
    PUBLIC_KEY_FINGERPRINT_HEX_LEN,
    PUBLIC_KEY_FINGERPRINT_PREFIX,
)


def now() -> str:
    """Get current timestamp as ISO string."""
    return datetime.now(UTC).isoformat()


def success(data: dict[str, Any]) -> ActionResult:
    """Build success response."""
    return {
        "action_status": ActionStatus.COMPLETED.value,
        "timestamp": now(),
        "data": data,
        "actions": [],
        "error": None,
    }


def not_found(key: str) -> ActionResult:
    """Build not-found response (business result, not an error).

    NOT_FOUND is a valid business outcome - the action executed successfully,
    it just didn't find the requested key. This should NOT trigger ERROR logs.
    """
    return {
        "action_status": ActionStatus.COMPLETED.value,
        "timestamp": now(),
        "data": {
            "found": False,
            "key": key,
            "message": f"Secret '{key}' not found",
        },
        "actions": [],
        "error": None,
    }


def auth_failed(reason: str) -> ActionResult:
    """Build authentication failure response (business result, not an error).

    Invalid passphrase is an expected business outcome - the action executed
    successfully, but authentication failed. This should NOT trigger ERROR logs.
    """
    return {
        "action_status": ActionStatus.COMPLETED.value,
        "timestamp": now(),
        "data": {
            "authenticated": False,
            "reason": reason,
            "message": "Authentication failed",
        },
        "actions": [],
        "error": None,
    }


def error(code: str, message: str) -> ActionResult:
    """Build error response."""
    error_detail: ErrorDetail = {
        "type": "VaultError",
        "code": code,
        "message": message,
        "details": {"plugin_name": PLUGIN_NAME},
        "severity": "error",
        "timestamp": now(),
    }
    return {
        "action_status": ActionStatus.ERROR.value,
        "timestamp": now(),
        "data": {},
        "actions": [],
        "error": error_detail,
    }


def b64encode_bytes(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64decode_str(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def plaintext_fingerprint(plaintext: bytes) -> str:
    digest = hashlib.sha256(plaintext).hexdigest()[:PLAINTEXT_FINGERPRINT_HEX_LEN]
    return f"{PLAINTEXT_FINGERPRINT_PREFIX}{digest}"


def pubkey_fingerprint(pub_bytes: bytes) -> str:
    digest = hashlib.sha256(pub_bytes).hexdigest()[:PUBLIC_KEY_FINGERPRINT_HEX_LEN]
    return f"{PUBLIC_KEY_FINGERPRINT_PREFIX}{digest}"
