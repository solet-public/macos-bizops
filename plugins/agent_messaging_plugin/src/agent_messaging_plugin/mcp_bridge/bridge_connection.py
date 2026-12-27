"""Open and recover a bridge connection."""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any

from .bridge_transport import BRIDGE_CONNECT_RETRY_S, BridgeHTTPError, is_bridge_gone, log

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .bridge_identity import BridgeIdentity
    from .bridge_transport import BridgeTransport
    from .event_emitter import EventEmitter


class BridgeConnection:
    """Open bridges and serialize reconnection."""

    def __init__(self, transport: BridgeTransport, identity: BridgeIdentity, emitter: EventEmitter) -> None:
        self._transport = transport
        self._identity = identity
        self._emitter = emitter
        self._reconnect_lock = asyncio.Lock()

    async def open_with_retry(self) -> None:
        """Retry POST /api/v1/bridge/open until the solet accepts the connection."""
        attempt = 0
        while True:
            attempt += 1
            try:
                # Main-seat R2 (2026-11-08) reverses the 2026-07-15
                # no-session-cwd ruling; this stays on in-memory bridge state.
                launch_directory = os.environ.get("SOLET_LAUNCH_DIRECTORY")
                payload = await self._transport.post(
                    "/api/v1/bridge/open",
                    {"parent_pid": self._identity.parent_pid, "caller_agent_session_id": self._identity.agent_session_id, "launch_directory": {"path": launch_directory if launch_directory is not None else os.getcwd(), "source": "launcher" if launch_directory is not None else "cwd_fallback"}},
                )
                bridge_id = payload.get("bridge_id")
                if not isinstance(bridge_id, str):
                    msg = f"bridge open returned no bridge_id: {payload!r}"
                    raise BridgeHTTPError(msg)
                self._transport.bridge_id = bridge_id
                self._transport.cursor = -1
                self._transport.generation += 1
                lifecycle = payload.get("server_lifecycle_id")
                self._transport.server_lifecycle_id = lifecycle if isinstance(lifecycle, str) else None
                self._transport.diagnostic("open", attempt=attempt)
                if self._transport.server_lifecycle_id is None:
                    self._transport.diagnostic("lifecycle_unknown")
                log(f"bridge opened (parent_pid={self._identity.parent_pid}): {bridge_id}")
                return
            except Exception as exc:  # noqa: BLE001
                log(f"waiting for solet bridge API (attempt {attempt}): {exc}")
                self._transport.diagnostic("open_failed", exc=exc, attempt=attempt)
                await asyncio.sleep(BRIDGE_CONNECT_RETRY_S)

    async def reconnect(self) -> None:
        """Reopen the bridge, re-register identity, announce reconnect.

        After a successful re-register, emit a channel_message so the
        operator sees ``Solet reconnected -- peer_registry restored as
        <label>`` (2026-06-01 reconnect-UX design §5.1). Slice A's
        server-side preserve-on-empty contract makes ``<label>`` the
        operator's last ``/rename`` value automatically; the prose
        falls back to ``no prior label found`` when no stored label
        was recovered (first-time peer or post-DB-wipe).
        """
        async with self._reconnect_lock:
            log("reconnecting bridge...")
            await self.open_with_retry()
            effective_label = await self._identity.register_identity()
            if effective_label is not None:
                if self._identity.claim_needed():
                    await self._identity.claim_session_role()
                await self._emitter.announce_reconnect(effective_label)
            self._transport.diagnostic("reconnected")

    async def call_with_reconnect(
        self,
        op: str,
        coroutine_factory: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """Run an HTTP coroutine; reconnect once if the bridge is gone."""
        try:
            return await coroutine_factory()
        except BridgeHTTPError as exc:
            if not is_bridge_gone(exc):
                raise
            log(f"{op}: bridge gone, reconnecting and retrying once")
            self._transport.diagnostic("reconnect_tool", exc=exc)
            await self.reconnect()
            return await coroutine_factory()
