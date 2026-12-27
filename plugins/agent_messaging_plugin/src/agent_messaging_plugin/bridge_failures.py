"""Bridge errors and MCP failure diagnostics."""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from typing import TYPE_CHECKING, Final

from ananta.core.actions.process_arguments import UNKNOWN_ARGUMENTS_ERROR_CODE

from .process_exposure import is_valid_process_key_shape

if TYPE_CHECKING:
    from collections.abc import Generator


# Bridge-namespace error tokens.  Mapped to HTTP status codes by the
# http_routes layer; surfaced verbatim to MCP clients on the error path.
ERR_BRIDGE_DISABLED: Final[str] = "bridge.process_export_disabled"
ERR_INVALID_PROCESS_KEY: Final[str] = "bridge.invalid_process_key"
ERR_PROCESS_NOT_ALLOWED: Final[str] = "bridge.process_not_allowed"
ERR_NO_BRIDGE: Final[str] = "bridge.no_active_bridge"
ERR_DISCOVERY_UNAVAILABLE: Final[str] = "bridge.discovery_unavailable"
ERR_STATE_UNAVAILABLE: Final[str] = "bridge.state_service_unavailable"
ERR_BLOB_UNAVAILABLE: Final[str] = "bridge.blob_storage_unavailable"
ERR_BLOB_NOT_FOUND: Final[str] = "bridge.blob_not_found"
ERR_PROCESS_CALL_FAILED: Final[str] = "bridge.process_call_failed"
ERR_ACTION_RESULT_NOT_FOUND: Final[str] = "bridge.action_result_not_found"
ERR_DEPENDENCIES_NOT_READY: Final[str] = "bridge.dependencies_not_ready"
ERR_ATTACHMENT_MISSING: Final[str] = "bridge.attachment_missing"

# The core code for a call that omits a required argument; it keeps the generic
# bridge code but is answered with a 4xx by ProcessSubmission._caller_error_status.
MISSING_ARGUMENTS_ERROR_CODE: Final[str] = "action.missing_required_arguments"

# Stable caller-input failures retain their public code across submission.
ARGUMENT_ERROR_PASSTHROUGH_CODES: Final[frozenset[str]] = frozenset(
    {
        UNKNOWN_ARGUMENTS_ERROR_CODE,
        "retired_session_ttl_argument",
    }
)


class BridgeError(Exception):
    """Failure raised by :class:`PlatformSurface` methods.

    The ``code`` attribute carries a stable bridge or preserved argument token so
    the HTTP layer can map the failure to a status code (and the MCP
    client receives the same token verbatim).

    ``status`` is set only when one code covers both a caller's mistake and a
    server fault, so the code alone cannot say which; the HTTP layer then
    answers with this status and leaves the body (code and message) as it was.
    """

    def __init__(self, code: str, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.code: str = code
        self.message: str = message
        self.status: int | None = status


_MCP_FAILURE_CONTEXT: ContextVar[tuple[str, str]] = ContextVar(
    "mcp_failure_context",
    default=("unknown", "unknown"),
)
_DIAGNOSTIC_BRIDGE_CODES: Final[frozenset[str]] = frozenset(
    {
        ERR_BRIDGE_DISABLED,
        ERR_INVALID_PROCESS_KEY,
        ERR_PROCESS_NOT_ALLOWED,
        ERR_NO_BRIDGE,
        ERR_DISCOVERY_UNAVAILABLE,
        ERR_STATE_UNAVAILABLE,
        ERR_BLOB_UNAVAILABLE,
        ERR_BLOB_NOT_FOUND,
        ERR_PROCESS_CALL_FAILED,
        ERR_ACTION_RESULT_NOT_FOUND,
        ERR_DEPENDENCIES_NOT_READY,
        ERR_ATTACHMENT_MISSING,
        *ARGUMENT_ERROR_PASSTHROUGH_CODES,
    }
)


@contextmanager
def mcp_failure_scope(transport: str, request_id: object = None) -> Generator[None]:
    """Carry local transport provenance; never infer it across HTTP hops."""
    digest = "unknown"
    if type(request_id) is str or (type(request_id) is int and request_id.bit_length() <= 1024):
        value = str(request_id)
        if len(value) <= 4096:
            digest = sha256(value.encode("utf-8", errors="replace")).hexdigest()
    token = _MCP_FAILURE_CONTEXT.set((transport, digest))
    try:
        yield
    finally:
        _MCP_FAILURE_CONTEXT.reset(token)


def _diagnostic_process_key(arguments: object) -> str:
    key = arguments.get("process_key") if type(arguments) is dict else None
    if type(key) is str and len(key) <= 256 and key == key.strip() and is_valid_process_key_shape(key):
        return key
    return "unknown"


def _diagnostic_error_codes(error: Exception) -> tuple[str | int, str]:
    code = getattr(error, "code", None)
    safe_code = code if type(code) is int or (type(code) is str and code in _DIAGNOSTIC_BRIDGE_CODES) else "unknown"
    cause = error.__cause__
    bridge_code = cause.code if isinstance(cause, BridgeError) else safe_code
    safe_bridge = bridge_code if type(bridge_code) is str and bridge_code in _DIAGNOSTIC_BRIDGE_CODES else "unknown"
    return safe_code, str(safe_bridge)


def log_mcp_failure(
    target: logging.Logger,
    *,
    tool: object,
    arguments: object,
    recognized_tools: tuple[str, ...],
    stage: str,
    error: Exception,
    bridge_id: object = None,
) -> None:
    """Failure-only, allowlisted observations; logging cannot replace a failure.

    Inputs are deliberately objects: malformed wire data must never acquire a
    new indexing/coercion failure in this diagnostic path. No exception text,
    traceback, raw request id or arguments enter the structured fields.
    """
    try:
        safe_tool = tool if type(tool) is str and tool in recognized_tools else "unknown"
        safe_key = _diagnostic_process_key(arguments)
        safe_code, bridge_code = _diagnostic_error_codes(error)
        transport, request_digest = _MCP_FAILURE_CONTEXT.get()
        fields = {
            "tool": safe_tool,
            "process_key": safe_key,
            "transport": transport,
            "stage": stage,
            "exception_type": type(error).__name__,
            "code": safe_code,
            "bridge_code": bridge_code,
            "bridge_id": bridge_id if type(bridge_id) is str and re.fullmatch(r"agc-[A-Za-z0-9_-]{1,128}", bridge_id) else "unknown",
            "request_id_digest": request_digest,
        }
        target.warning("MCP failure attribution: %s", fields, extra={"mcp_failure": fields})
    except Exception:  # noqa: BLE001 — observations never replace the original error
        return
