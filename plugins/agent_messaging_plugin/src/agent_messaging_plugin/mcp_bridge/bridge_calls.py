"""Forward MCP tools to the bridge HTTP routes."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from .bridge_transport import CLIENT_IO, DEFAULT_REQUEST_TIMEOUT_S, BridgeHTTPError

if TYPE_CHECKING:
    from .bridge_connection import BridgeConnection
    from .bridge_identity import BridgeIdentity
    from .bridge_transport import BridgeTransport


class BridgeCalls:
    """Execute tools using the current bridge and session identity."""

    def __init__(self, transport: BridgeTransport, identity: BridgeIdentity, connection: BridgeConnection, solet_name: str) -> None:
        self._transport = transport
        self._identity = identity
        self._connection = connection
        self._solet_name = solet_name

    async def current_identity(self) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            return await self._transport.get(self._transport.bridge_path("/current_identity"))

        payload = await self._connection.call_with_reconnect("current_identity", call)
        self._identity.cache_effective_agent_session_id(payload)
        payload.update(
            {
                "transport": "stdio",
                "solet_name": self._solet_name,
                "agent_session_id": self._identity.agent_session_id,
                "mcp_session_id": "",
                "identity_trust": "stdio_bridge",
                "streamable_no_auth": False,
            },
        )
        return payload

    async def process_search(
        self,
        *,
        query: str,
        max_results: int = 10,
    ) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            return await self._transport.post(
                self._transport.bridge_path("/process/search"),
                {"query": query, "max_results": max_results},
            )

        return await self._connection.call_with_reconnect("process_search", call)

    async def process_schema(self, *, process_key: str) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            return await self._transport.post(
                self._transport.bridge_path("/process/schema"),
                {"process_key": process_key},
            )

        return await self._connection.call_with_reconnect("process_schema", call)

    async def process_call(
        self,
        *,
        process_key: str,
        arguments: dict[str, Any],
        reason: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "process_key": process_key,
            "arguments": arguments,
        }
        if reason is not None:
            body["reason"] = reason

        async def call() -> dict[str, Any]:
            return await self._transport.post(
                self._transport.bridge_path("/process/call"),
                body,
            )

        return await self._connection.call_with_reconnect("process_call", call)

    async def process_result(self, *, action_id: str) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            path = self._transport.bridge_path(
                f"/process/result/{quote(action_id, safe='')}?follow_job=true",
            )
            return await self._transport.get(path)

        return await self._connection.call_with_reconnect("process_result", call)

    async def download(self, *, blob_id: str, output_path: str) -> dict[str, Any]:
        """Stream a blob to a local file; mirrors the Node bridge's shape."""

        async def call() -> dict[str, Any]:
            path = self._transport.bridge_path(f"/download/{quote(blob_id, safe='')}")
            response = await self._transport.client.get(
                path,
                timeout=DEFAULT_REQUEST_TIMEOUT_S * 4,
            )
            if not response.is_success:
                msg = f"Download failed ({response.status_code}): {response.text}"
                raise BridgeHTTPError(
                    msg,
                    status_code=response.status_code,
                    path=path,
                )
            body = response.content
            target = Path(output_path)
            await CLIENT_IO.run(target.write_bytes, body)
            filename = blob_id
            disposition = response.headers.get("content-disposition", "")
            if "filename=" in disposition:
                raw = disposition.split("filename=", 1)[1].strip()
                filename = raw.strip('";')
            return {
                "status": "downloaded",
                "filename": filename,
                "size": len(body),
                "path": output_path,
            }

        return await self._connection.call_with_reconnect("download", call)

    async def peer_register(
        self,
        *,
        agent_id: str,
        session_label: str | None = None,
    ) -> dict[str, Any]:
        body = {
            "agent_id": agent_id,
            "agent_instance_id": self._identity.agent_instance_id,
            "agent_session_id": self._identity.agent_session_id,
            "session_label": session_label or self._identity.session_label,
            "parent_pid": self._identity.parent_pid,
            "provides_inference": self._identity.provides_inference,
            "wake_capable": self._identity.wake_capable,
        }

        async def call() -> dict[str, Any]:
            payload = await self._transport.post(self._transport.bridge_path("/peer/register"), body)
            self._identity.cache_effective_agent_session_id(payload)
            return payload

        return await self._connection.call_with_reconnect("peer_register", call)

    async def peer_list(self) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            return await self._transport.get(self._transport.bridge_path("/peer/list"))

        return await self._connection.call_with_reconnect("peer_list", call)

    async def peer_send(
        self,
        *,
        peer_id: str,
        content: list[dict[str, Any]],
        peer_agent_instance_id: str | None = None,
        peer_agent_session_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"peer_id": peer_id, "content": content}
        if peer_agent_instance_id is not None:
            body["peer_agent_instance_id"] = peer_agent_instance_id
        if peer_agent_session_id is not None:
            body["peer_agent_session_id"] = peer_agent_session_id

        async def call() -> dict[str, Any]:
            return await self._transport.post(self._transport.bridge_path("/peer/send"), body)

        return await self._connection.call_with_reconnect("peer_send", call)

    async def peer_send_by_name(self, *, name: str, content: str) -> dict[str, Any]:
        body = {"name": name, "content": content}

        async def call() -> dict[str, Any]:
            return await self._transport.post(self._transport.bridge_path("/peer/send_by_name"), body)

        return await self._connection.call_with_reconnect("peer_send_by_name", call)

    async def peer_inbox(
        self,
        *,
        after: str | None = None,
        since: str | None = None,
        since_cursor: str | None = None,
        limit: int | None = None,
        include_important: bool = True,
        role_after: str | None = None,
        observer: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if after is not None:
            params["after"] = after
        if since is not None:
            params["since"] = since
        if since_cursor is not None:
            params["since_cursor"] = since_cursor
        if limit is not None:
            params["limit"] = str(limit)
        if not include_important:
            params["include_important"] = "false"
        if role_after is not None:
            params["role_after"] = role_after
        if observer:
            params["observer"] = "true"
        query = f"?{urlencode(params)}" if params else ""

        async def call() -> dict[str, Any]:
            return await self._transport.get(self._transport.bridge_path(f"/peer/inbox{query}"))

        return await self._connection.call_with_reconnect("peer_inbox", call)
