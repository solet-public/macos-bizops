#!/usr/bin/env python3
"""A kept client reaches the new color when a stuck old color exits."""

import asyncio
import http.server
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import router_smoke


def color_process() -> None:
    from ananta.core import process_end
    from ananta.core.runtime.stack_dump import install_stack_dump_handler

    color, port, busy, home = sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), Path(sys.argv[5])
    install_stack_dump_handler(home)
    process_end.is_draining = lambda: True

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            body = color.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    class Orchestrator:
        def __init__(self) -> None:
            self.event = asyncio.Event()
            self.shutdown_event = asyncio.Event()

        async def shutdown(self) -> None:
            pass

        async def cleanup(self) -> None:
            pass

    async def run() -> process_end.ProcessEnd:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        obj = Orchestrator()
        end = process_end.ProcessEnd(obj)
        end.install_sigterm_handler()
        asyncio.get_running_loop().run_in_executor(None, time.sleep, busy)
        print("READY", flush=True)
        await obj.shutdown_event.wait()
        await end.graceful_teardown()
        return end

    sys.exit(asyncio.run(run()).exit_code)


async def check_clients(management: router_smoke._Mgmt, public: int, blue: asyncio.subprocess.Process) -> None:
    await management.call("activate", {"color": "blue", "instance_id": "i-blue"})
    url = f"http://127.0.0.1:{public}/x"
    async with httpx.AsyncClient(timeout=1) as kept:
        assert (await kept.get(url)).text == "blue"
        await management.call("activate", {"color": "green", "instance_id": "i-green"})
        start = time.monotonic()
        blue.send_signal(signal.SIGTERM)
        async with httpx.AsyncClient(timeout=1) as fresh:
            assert (await fresh.get(url)).text == "green"
        while time.monotonic() - start < 8:
            try:
                if (await kept.get(url)).text == "green":
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("kept client did not reach green within eight seconds")
        elapsed = time.monotonic() - start
        assert elapsed < 8, elapsed
        assert await asyncio.wait_for(blue.wait(), 1) == 0
        print(f"kept client reached green and blue exited 0 in {elapsed:.3f}s")


async def check() -> None:
    with tempfile.TemporaryDirectory(prefix="kept-client-") as directory:
        root = Path(directory)
        socket = root / "router.sock"
        public, blue_port, green_port = (router_smoke._pick_free_port() for _ in range(3))
        children = []
        try:
            for color, port, busy in (("blue", blue_port, 22), ("green", green_port, 0)):
                child = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-B",
                    __file__,
                    "color",
                    color,
                    str(port),
                    str(busy),
                    str(root / color),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                children.append(child)
                assert child.stdout is not None
                assert await asyncio.wait_for(child.stdout.readline(), 10) == b"READY\n"
            blue = children[0]
            async with router_smoke._router_running(socket, public, root):
                management = router_smoke._Mgmt(socket)
                for color, port in (("blue", blue_port), ("green", green_port)):
                    await management.call("register_color", {"port": port, "color": color, "instance_id": "i-" + color})
                await check_clients(management, public, blue)
        finally:
            for child in children:
                if child.returncode is None:
                    child.kill()
                    await child.wait()


if __name__ == "__main__":
    if sys.argv[1:2] == ["color"]:
        color_process()
    else:
        asyncio.run(check())
