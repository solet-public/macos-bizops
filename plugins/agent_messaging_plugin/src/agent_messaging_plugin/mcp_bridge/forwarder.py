"""Wire the session's bridge connection, event poll and MCP tool calls."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from .bridge_calls import BridgeCalls
from .bridge_connection import BridgeConnection
from .bridge_identity import BridgeIdentity
from .bridge_transport import BridgeHTTPError, BridgeTransport, log
from .event_emitter import EventEmitter
from .event_poll import EventPoll

if TYPE_CHECKING:
    from collections.abc import Callable

    from anyio.streams.memory import MemoryObjectSendStream
    from mcp.shared.message import SessionMessage

    from ..bridge_diagnostics import BridgeDiagnostics, ClientReason


class Forwarder:
    """Own the lifecycle of the MCP session bridge."""

    def __init__(
        self,
        base_url: str,
        solet_name: str,
        *,
        agent_id: str,
        agent_instance_id: str,
        agent_session_id: str = "",
        session_label: str,
        parent_pid: int,
        provides_inference: bool,
        wake_capable: bool = True,
        session_role: str = "",
        monotonic_clock: Callable[[], float] = time.monotonic,
        diagnostics: BridgeDiagnostics | None = None,
    ) -> None:
        self._transport = BridgeTransport(base_url, agent_instance_id, diagnostics)
        self._identity = BridgeIdentity(
            self._transport,
            agent_id,
            agent_instance_id,
            agent_session_id,
            session_label,
            session_role,
            parent_pid,
            provides_inference,
            wake_capable,
        )
        self._emitter = EventEmitter(self._transport, agent_id, agent_instance_id)
        self._connection = BridgeConnection(self._transport, self._identity, self._emitter)
        self._poll = EventPoll(self._transport, self._identity, self._emitter, self._connection, monotonic_clock)
        self.calls = BridgeCalls(self._transport, self._identity, self._connection, solet_name)
        self._transport.diagnostic("start")

    def bind_write_stream(
        self,
        write_stream: MemoryObjectSendStream[SessionMessage],
    ) -> None:
        """Attach the MCP write stream so the poll loop can emit notifications."""
        self._emitter.bind_write_stream(write_stream)

    @property
    def bridge_id(self) -> str | None:
        return self._transport.bridge_id

    async def open_bridge(self) -> str:
        """Open a bridge session, register identity, start the poll loop."""
        await self._connection.open_with_retry()
        effective_label = await self._identity.register_identity()
        if effective_label is not None and self._identity.claim_needed():
            await self._identity.claim_session_role()
        self._poll.start()
        if self._transport.bridge_id is None:
            msg = "bridge_id missing after open_with_retry"
            raise BridgeHTTPError(msg)
        return self._transport.bridge_id

    async def close(self, *, client_reported_reason: ClientReason = "client_shutdown") -> None:
        """Stop the poll + repair loops, close the bridge, dispose the client."""
        await self._poll.stop()
        if self._transport.bridge_id is not None:
            try:
                await self._transport.post(f"/api/v1/bridge/{self._transport.bridge_id}/close", {"client_reported_reason": client_reported_reason})
            except Exception as exc:  # noqa: BLE001
                self._transport.diagnostic("close_failed", exc=exc)
                log(f"close (best-effort) failed: {exc}")
        self._transport.diagnostic("close", client_reported_reason=client_reported_reason)
        await self._transport.client.aclose()
