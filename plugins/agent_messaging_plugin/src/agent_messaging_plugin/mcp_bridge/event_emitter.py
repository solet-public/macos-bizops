"""Emit events in the client runtime's MCP notification format."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage, JSONRPCNotification

from ..client_runtimes import CLAUDE_CHANNEL_NOTIFICATION_METHOD, SOLET_PEER_MESSAGE_NOTIFICATION_METHOD, client_runtime
from .bridge_transport import log

if TYPE_CHECKING:
    from anyio.streams.memory import MemoryObjectSendStream

    from .bridge_transport import BridgeTransport


class EventEmitter:
    """Translate bridge events for the registered MCP write stream."""

    def __init__(self, transport: BridgeTransport, agent_id: str, agent_instance_id: str) -> None:
        self._transport = transport
        self._agent_id = agent_id
        self._agent_instance_id = agent_instance_id
        # The wire cursor belongs to the MCP stream and survives bridge opens.
        self._claude_wire_cursor = 0
        self._write_stream: MemoryObjectSendStream[SessionMessage] | None = None

    def bind_write_stream(
        self,
        write_stream: MemoryObjectSendStream[SessionMessage],
    ) -> None:
        """Attach the MCP write stream so the poll loop can emit notifications."""
        self._write_stream = write_stream

    async def emit_event(
        self,
        event: dict[str, Any],
        generation: int | None = None,
    ) -> None:
        """Push one bridge event as a transport-specific MCP notification."""
        if self._write_stream is None:
            return
        emit_generation = self._transport.generation if generation is None else generation
        source_event_type = str(event.get("event_type") or "post_message")
        content_raw = event.get("content")
        content = "" if content_raw is None else str(content_raw)
        if source_event_type != "post_message":
            # Preserve the original event_type as a discriminator the
            # consumer can string-match on, matching the Node bridge.
            content = f"[{source_event_type}] {content}"
        method = self._notification_method_for(source_event_type)
        if method is None:
            # A runtime with no client declaration has no session to surface into.
            self._transport.advance_cursor(event, emit_generation)
            return
        meta = self._notification_meta_for(event, source_event_type, method)
        if method == SOLET_PEER_MESSAGE_NOTIFICATION_METHOD:
            content = self._solet_peer_message_content(
                content,
                source_event_type,
                meta,
            )
        notification = JSONRPCNotification(
            jsonrpc="2.0",
            method=method,
            params={"content": content, "meta": meta},
        )
        message = SessionMessage(message=JSONRPCMessage(notification))
        # The poll loop runs outside any request context; the captured
        # write stream is the same one ServerSession writes to.
        await self._write_stream.send(message)
        self._transport.advance_cursor(event, emit_generation)

    async def announce_reconnect(self, effective_label: str) -> None:
        """Emit a channel_message announcing the successful reconnect.

        Best-effort: the announcement is operator UX, not load-bearing
        for correctness. A missing write stream (very early-startup
        race) or a send failure both fall through silently with a
        stderr log — they MUST NOT cause the reconnect itself to
        retry, since the reconnect already succeeded by the time we
        get here.
        """
        if self._write_stream is None:
            return
        suffix = f"peer_registry restored as {effective_label}" if effective_label else "no prior label found"
        content = f"Solet reconnected -- {suffix}"
        # Wire-meta shape MUST match the 5-key contract Claude Code accepts
        # (see ``_claude_channel_meta`` — empty ``flow_id`` is silently
        # rejected at the client renderer). The announcement is locally
        # minted, not a passthrough of a server event, so we synthesize
        # a stable flow_id token from the bridge_id.
        bridge_token = self._transport.bridge_id or "no-bridge"
        meta: dict[str, Any] = {
            "source": "homunculus",
            "event_type": "post_message",
            "source_event_type": "post_message",
            "flow_id": f"bridge-reconnect-{bridge_token}",
            "cursor": "",
        }
        notification = JSONRPCNotification(
            jsonrpc="2.0",
            method=CLAUDE_CHANNEL_NOTIFICATION_METHOD,
            params={"content": content, "meta": meta},
        )
        message = SessionMessage(message=JSONRPCMessage(notification))
        try:
            await self._write_stream.send(message)
        except Exception as exc:  # noqa: BLE001
            log(f"reconnect announcement send failed: {exc}")

    def _notification_method_for(self, source_event_type: str) -> str | None:
        """The MCP notification method this bridge's runtime declares, or None."""
        return client_runtime(self._agent_id).notification_method(source_event_type)

    def _notification_meta_for(
        self,
        event: dict[str, Any],
        source_event_type: str,
        method: str,
    ) -> dict[str, Any]:
        """Build wire meta for the selected notification method."""
        raw_meta = event.get("meta")
        event_meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        if method == SOLET_PEER_MESSAGE_NOTIFICATION_METHOD:
            return self._solet_peer_message_meta(event, source_event_type, event_meta)
        return self._claude_channel_meta(event, source_event_type, event_meta)

    def _claude_channel_meta(
        self,
        event: dict[str, Any],
        source_event_type: str,
        event_meta: dict[str, Any],
    ) -> dict[str, Any]:
        # Wire meta is restricted to the canonical 5-key shape Claude Code
        # accepts on `notifications/claude/channel` (matches the legacy
        # Node bridge byte-for-byte).  Extra keys (e.g. thread_id /
        # message_id from the wake adapter) get silently dropped by the
        # MCP client renderer — verified during Phase 4 cutover when our
        # initial 7-key meta caused every wake notification to vanish at
        # the client.  Bridge-internal metadata (thread_id, message_id)
        # lives in the channel content envelope itself if a receiver
        # needs it, not in the wire meta.
        #
        # ``flow_id`` lookup order: top-level event field (legacy shape)
        # → event.meta["flow_id"] (Python QueuedEvent puts it in meta) →
        # empty string.  Without the meta fallback every wake-adapter
        # event ships flow_id="" which Claude Code silently rejects.
        flow_id = self._flow_id_for(event, event_meta)
        wire_cursor = self._claude_wire_cursor
        self._claude_wire_cursor += 1
        return {
            "source": "homunculus",
            "event_type": "post_message",
            "source_event_type": source_event_type,
            "flow_id": flow_id,
            "cursor": str(wire_cursor),
        }

    def _solet_peer_message_meta(
        self,
        event: dict[str, Any],
        source_event_type: str,
        event_meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Preserve full bridge metadata for Codex's native peer-message sink."""
        cursor = event.get("cursor", "")
        meta: dict[str, Any] = dict(event_meta)
        meta.update(
            {
                "source": "homunculus",
                "event_type": source_event_type,
                "source_event_type": source_event_type,
                "flow_id": self._flow_id_for(event, event_meta),
                "cursor": cursor,
                "bridge_cursor": cursor,
                "recipient_agent_id": event_meta.get("to_agent_id") or self._agent_id,
                "recipient_agent_instance_id": (event_meta.get("to_agent_instance_id") or self._agent_instance_id),
                "trigger_turn": True,
            },
        )
        return meta

    @staticmethod
    def _flow_id_for(event: dict[str, Any], event_meta: dict[str, Any]) -> str:
        flow_id_raw = event.get("flow_id")
        if flow_id_raw is None:
            flow_id_raw = event_meta.get("flow_id")
        return "" if flow_id_raw is None else str(flow_id_raw)

    @staticmethod
    def _solet_peer_message_content(
        content: str,
        source_event_type: str,
        meta: dict[str, Any],
    ) -> str:
        """Make Codex peer-message content readable without JSON parsing."""
        if source_event_type != "peer_message":
            return content
        prose = content.removeprefix("[peer_message] ").removeprefix("[peer_message]")
        sender_agent_id = str(meta.get("from_agent_id") or "unknown")
        sender_label = meta.get("from_session_label")
        sender_instance = meta.get("from_agent_instance_id")
        label_part = f' "{sender_label}"' if sender_label else ""
        instance_part = f" instance={sender_instance}" if sender_instance else ""
        return f"[peer:{sender_agent_id}{label_part}{instance_part}] {prose}"
