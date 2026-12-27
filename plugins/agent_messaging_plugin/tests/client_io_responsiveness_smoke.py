"""Offline concurrent-loop checks for the standalone bridge and seat helpers."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import unittest
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
from mcp.types import CallToolRequest, CallToolRequestParams

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))


from agent_messaging_plugin.mcp_bridge import __main__ as bridge  # noqa: E402
from agent_messaging_plugin.mcp_bridge.bridge_transport import BridgeHTTPError  # noqa: E402
from agent_messaging_plugin.mcp_bridge.forwarder import Forwarder  # noqa: E402


class ClientResponsivenessTests(unittest.IsolatedAsyncioTestCase):
    async def test_pool_capacity_cancellation_and_close(self) -> None:
        from ananta.core.runtime.port_manager import ClientIOExecutor

        pool = ClientIOExecutor("test-client-io", workers=1, pending=1)
        release = threading.Event()
        entered = threading.Event()
        order: list[int] = []

        def work(value: int) -> int:
            if value == 1:
                entered.set()
                release.wait()
            order.append(value)
            return value

        first = asyncio.create_task(pool.run(work, 1))
        while not entered.is_set():
            await asyncio.sleep(0.005)
        second = asyncio.create_task(pool.run(work, 2))
        third = asyncio.create_task(pool.run(work, 3))
        withdrawn = asyncio.create_task(pool.run(work, 4))
        await asyncio.sleep(0.01)
        second.cancel()
        withdrawn.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        with self.assertRaises(asyncio.CancelledError):
            await withdrawn
        pool.close()
        try:
            self.assertEqual(order, [])
            with self.assertRaisesRegex(RuntimeError, "closed"):
                await pool.run(work, 5)
        finally:
            release.set()
        self.assertEqual(await first, 1)
        self.assertEqual(await third, 3)
        self.assertEqual(order, [1, 2, 3])

    async def test_pool_backend_failure_releases_capacity(self) -> None:
        from ananta.core.runtime.port_manager import ClientIOExecutor

        pool = ClientIOExecutor("test-client-failure", workers=1, pending=0)

        def fail() -> None:
            raise OSError("backend failed")

        try:
            with self.assertRaisesRegex(OSError, "backend failed"):
                await pool.run(fail)
            self.assertEqual(await pool.run(lambda: "next"), "next")
        finally:
            pool.close()

    async def responsive[T](self, action: Callable[[], Awaitable[T]]) -> T:
        stop = asyncio.Event()
        self.parked, self.ticked, self.stalled = threading.Event(), threading.Event(), False

        async def ticker() -> None:
            while not stop.is_set():
                await asyncio.sleep(0.005)
                if self.parked.is_set():
                    self.ticked.set()

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        try:
            return await action()
        finally:
            stop.set()
            await task
            self.assertFalse(self.stalled, "slow backend blocked the same-loop ticker")

    def park(self) -> None:
        self.parked.set()
        self.stalled |= not self.ticked.wait(10)

    async def test_port_discovery(self) -> None:
        for slow in (False, True):

            def read(*_args: object, slow: bool = slow) -> int:
                if slow:
                    self.park()
                return 8123

            with self.subTest(slow=slow), patch.object(bridge, "read_port_file", read):
                self.assertEqual(await self.responsive(lambda: bridge._discover_port("stub")), 8123)
        with patch.object(bridge, "read_port_file", side_effect=OSError("port read failed")):
            with self.assertRaisesRegex(OSError, "port read failed"):
                await self.responsive(lambda: bridge._discover_port("stub"))

    def forwarder(self) -> Forwarder:
        return Forwarder(
            base_url="http://stub.invalid",
            solet_name="stub",
            agent_id="codex",
            agent_instance_id="agi-test",
            session_label="test",
            parent_pid=1,
            provides_inference=False,
        )

    async def test_tool_serialization(self) -> None:
        for mode in ("fast", "slow", "failure"):
            fw: Any = SimpleNamespace(calls=SimpleNamespace(peer_list=AsyncMock(return_value={"peers": ["stub"]})))
            server = bridge._build_server(fw)
            handler = server.request_handlers[CallToolRequest]
            request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name="peer_list", arguments={}))
            original = bridge._json_dumps

            def encode(value: Any, mode: str = mode, original: Callable[..., str] = original) -> str:
                if mode != "fast":
                    self.park()
                if mode == "failure":
                    raise ValueError("encode failed")
                return original(value)

            with self.subTest(mode=mode), patch.object(bridge, "_json_dumps", encode):
                result: Any = await self.responsive(lambda handler=handler, request=request: handler(request))
                self.assertEqual(result.root.isError, mode == "failure")
                self.assertEqual(result.root.content[0].text, "encode failed" if mode == "failure" else '{"peers": ["stub"]}')

    async def test_response_decoding(self) -> None:
        for method in ("get", "post", "fetch_events"):
            for mode in ("fast", "slow", "failure"):
                fw = self.forwarder()
                response = httpx.Response(404 if mode == "failure" else 200, json={"code": "stub", "result": [1, 2]})
                original = response.json

                def decode(mode: str = mode, original: Callable[..., Any] = original) -> Any:
                    if mode != "fast":
                        self.park()
                    return original()

                async def call(method: str = method, fw: Forwarder = fw) -> dict[str, Any]:
                    if method == "get":
                        return await fw._transport.get("/stub")
                    if method == "post":
                        return await fw._transport.post("/stub", {"key": "value"})
                    return await fw._transport.fetch_events("agc-stub", 7)

                try:
                    with self.subTest(method=method, mode=mode), patch.object(response, "json", decode), patch.object(fw._transport.client, "get", AsyncMock(return_value=response)), patch.object(fw._transport.client, "post", AsyncMock(return_value=response)):
                        if mode == "failure":
                            with self.assertRaises(BridgeHTTPError) as raised:
                                await self.responsive(call)
                            self.assertEqual(raised.exception.response_code, "stub")
                        else:
                            self.assertEqual((await self.responsive(call))["result"], [1, 2])
                finally:
                    await fw._transport.client.aclose()

    async def test_download(self) -> None:
        for mode in ("fast", "slow", "failure"):
            fw = self.forwarder()
            fw._transport.bridge_id = "agc-stub"
            response = httpx.Response(200, content=b"blob", headers={"content-disposition": 'attachment; filename="sample.txt"'})
            original = Path.write_bytes

            def write(target: Path, body: bytes, mode: str = mode, original: Callable[..., int] = original) -> int:
                if mode != "fast":
                    self.park()
                if mode == "failure":
                    raise OSError("disk failed")
                return original(target, body)

            try:
                with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory, patch.object(Path, "write_bytes", write), patch.object(fw._transport.client, "get", AsyncMock(return_value=response)):
                    target = str(Path(directory) / "blob")

                    async def action(fw: Forwarder = fw, target: str = target) -> dict[str, Any]:
                        return await fw.calls.download(blob_id="bmd-stub", output_path=target)

                    if mode == "failure":
                        with self.assertRaisesRegex(OSError, "disk failed"):
                            await self.responsive(action)
                    else:
                        result = await self.responsive(action)
                        self.assertEqual(result, {"status": "downloaded", "filename": "sample.txt", "size": 4, "path": target})
                        self.assertEqual(Path(target).read_bytes(), b"blob")
            finally:
                await fw._transport.client.aclose()


if __name__ == "__main__":
    unittest.main()
