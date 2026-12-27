"""HTTP transport and shared state for a session's bridge connection."""

from __future__ import annotations

import re
import sys
from typing import TYPE_CHECKING, Any, Final

import httpx
from ananta.core.runtime.port_manager import ClientIOExecutor

if TYPE_CHECKING:
    from ..bridge_diagnostics import BridgeDiagnostics, Category, ClientReason, Event


CLIENT_IO = ClientIOExecutor("bridge-client-io")

# Long-poll timeout for /events. The route holds the connection open
# until an event arrives or this elapses; on timeout we reconnect with
# the same cursor and continue.
EVENTS_POLL_TIMEOUT_S: Final[float] = 25.0


# Backoff between bridge open/reconnect attempts when the solet is unreachable.
BRIDGE_CONNECT_RETRY_S: Final[float] = 3.0

# Consecutive poll failures tolerated before we attempt to reopen the bridge.
CONSECUTIVE_POLL_FAILURES_BEFORE_RECONNECT: Final[int] = 3


# Per-request timeout for non-long-poll calls.
DEFAULT_REQUEST_TIMEOUT_S: Final[float] = 30.0


def log(msg: str) -> None:
    """Write to stderr; stdout is reserved for MCP JSON-RPC framing."""
    print(f"[solet-bridge] {msg}", file=sys.stderr, flush=True)


# Path pattern for a route addressed at a specific bridge_id (Bridge id
# prefix is ``agc-`` per agent_messaging_plugin/01_bridge_overview.md). A
# 404 against such a path means the solet doesn't know this bridge anymore —
# typically because the solet restarted and minted a fresh bridge_id pool, so
# the subprocess's cached id is stale. Anything matching this regex with
# status 404 should trigger a reconnect.
_BRIDGE_ID_ROUTE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^/api/v1/bridge/agc-[^/]+(?:/|$)",
)
_BRIDGE_NOT_FOUND_CODE: Final[str] = "bridge_not_found"


def is_bridge_gone(exc: BaseException) -> bool:
    """True if an HTTP error indicates the bridge session no longer exists.

    This deliberately fails closed.  A route under the caller's ``agc-``
    prefix can return ``peer_unreachable`` when its *recipient* disappeared;
    that must not reconnect the healthy caller bridge.  Only the server's
    affirmative own-bridge shape (404 + ``bridge_not_found``) is actionable.
    """
    status_code = getattr(exc, "status_code", None)
    path = getattr(exc, "path", None)
    if status_code == 404 and isinstance(path, str) and _BRIDGE_ID_ROUTE_PATTERN.match(path) and getattr(exc, "response_code", None) == _BRIDGE_NOT_FOUND_CODE:
        return True
    return False


class BridgeHTTPError(RuntimeError):
    """HTTP call to the solet bridge surface failed.

    Carries the parsed response code with ``status_code`` and ``path`` so
    :func:`is_bridge_gone` can distinguish the caller's missing bridge from
    a recipient-scoped 404 on the same caller-addressed route.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        path: str | None = None,
        response_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.path = path
        self.response_code = response_code


class BridgeTransport:
    """Own the HTTP client and the state of its current bridge."""

    def __init__(self, base_url: str, agent_instance_id: str, diagnostics: BridgeDiagnostics | None) -> None:
        self._agent_instance_id = agent_instance_id
        self.client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=DEFAULT_REQUEST_TIMEOUT_S)
        self.bridge_id: str | None = None
        self.cursor = -1
        # Each open resets the cursor. The generation fences late work from the previous bridge.
        self.generation = 0
        self._diagnostics = diagnostics
        self.server_lifecycle_id: str | None = None

    async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = await self.client.post(path, json=body)
        return await CLIENT_IO.run(self._unwrap, response, path)

    async def get(self, path: str) -> dict[str, Any]:
        response = await self.client.get(path)
        return await CLIENT_IO.run(self._unwrap, response, path)

    async def fetch_events(self, bridge_id: str, after: int) -> dict[str, Any]:
        """GET /events with long-poll timeout; returns parsed JSON body."""
        path = f"/api/v1/bridge/{bridge_id}/events"
        params = {"after": str(after)}
        response = await self.client.get(
            path,
            params=params,
            timeout=EVENTS_POLL_TIMEOUT_S + 5.0,
        )
        return await CLIENT_IO.run(self._unwrap, response, path)

    @staticmethod
    def _unwrap(response: httpx.Response, path: str) -> dict[str, Any]:
        """Parse JSON body; raise BridgeHTTPError on non-2xx.

        On the error path, attaches ``status_code``, ``path``, and parsed
        response ``code`` so :func:`is_bridge_gone` can require the
        affirmative caller-bridge-missing shape.
        """
        try:
            parsed = response.json() if response.content else {}
        except ValueError:
            parsed = {"raw": response.text}
        if not response.is_success:
            message = ""
            response_code: str | None = None
            if isinstance(parsed, dict):
                message = str(parsed.get("message") or "")
                code = parsed.get("code")
                if isinstance(code, str):
                    response_code = code
            if not message:
                message = response.text or response.reason_phrase
            msg = f"Solet {path} failed ({response.status_code}): {message}"
            raise BridgeHTTPError(
                msg,
                status_code=response.status_code,
                path=path,
                response_code=response_code,
            )
        if not isinstance(parsed, dict):
            return {"result": parsed}
        return parsed

    def require_bridge(self) -> str:
        """Return current bridge_id or raise a clear error."""
        if self.bridge_id is None:
            msg = "Bridge not ready yet -- waiting for solet bridge API to come online."
            raise BridgeHTTPError(msg)
        return self.bridge_id

    def bridge_path(self, suffix: str) -> str:
        """Build a bridge-scoped path from the current bridge id."""
        return f"/api/v1/bridge/{self.require_bridge()}{suffix}"

    def advance_cursor(self, event: dict[str, Any], emit_generation: int) -> None:
        cursor = event.get("cursor")
        if isinstance(cursor, int):
            if self.generation != emit_generation:
                log(
                    f"skipping stale event cursor update (generation={emit_generation}, current_generation={self.generation})",
                )
                return
            self.cursor = max(self.cursor, cursor)

    def diagnostic(self, event: Event, *, exc: BaseException | None = None, count: int | None = None, attempt: int | None = None, request_bridge_id: str | None = None, request_generation: int | None = None, request_lifecycle_id: str | None = None, client_reported_reason: ClientReason | None = None) -> None:
        if self._diagnostics is None:
            return
        category: Category | None = None
        if exc is not None:
            category = "other"
            if isinstance(exc, BridgeHTTPError):
                category = "http"
            elif isinstance(exc, httpx.TimeoutException):
                category = "timeout"
            elif isinstance(exc, httpx.NetworkError):
                category = "connection"
        status = exc.status_code if isinstance(exc, BridgeHTTPError) else None
        self._diagnostics.emit(
            event,
            source="client",
            server_lifecycle_id=self.server_lifecycle_id,
            bridge_id=self.bridge_id,
            agent_instance_id=self._agent_instance_id,
            generation=self.generation,
            category=category,
            status=status,
            count=count,
            attempt=attempt,
            threshold=CONSECUTIVE_POLL_FAILURES_BEFORE_RECONNECT,
            request_bridge_id=request_bridge_id,
            request_generation=request_generation,
            request_lifecycle_id=request_lifecycle_id,
            client_reported_reason=client_reported_reason,
        )
