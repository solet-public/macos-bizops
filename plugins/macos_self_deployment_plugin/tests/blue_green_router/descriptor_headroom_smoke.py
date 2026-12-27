"""Router descriptor budget smoke — standalone, no pytest, no solet needed.

Each proxied connection costs the router two descriptors (client and
upstream). launchd's default soft limit is 256, so about 125 long-lived
sidecar connections exhaust it. This smoke reads the budget the shipped
service templates grant (a template with no limit key counts as 256),
starts a real router subprocess under that soft limit, and holds 150
concurrent proxied connections through it.

It never calls launchctl or systemd: the templates are only rendered and
parsed, and the router runs as a plain child process on a scratch runtime
directory and a free port.

Run: .venv/bin/python plugins/macos_self_deployment_plugin/tests/blue_green_router/descriptor_headroom_smoke.py
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import plistlib
import re
import resource
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import cast
from unittest.mock import patch

PLUGIN_SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(PLUGIN_SRC))

from macos_self_deployment_plugin.blue_green_router.service_install import (  # noqa: E402
    LAUNCHD_TEMPLATE_NAME,
    SYSTEMD_TEMPLATE_NAME,
    render_template,
)

EXPECTED_BUDGET = 10240
UNSET_BUDGET = 256
CONNECTIONS = 150
BATCH = 15
TEST_PROCESS_LIMIT = 4096
IO_TIMEOUT_SECONDS = 5.0
READY_MARKER = b"data: ready\n\n"


def _stamp(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
    return ok


def _render(template_name: str) -> str:
    keys = ("LAUNCHD_LABEL", "PYTHON_BIN", "SOLET_NAME", "PUBLIC_PORT", "SOCKET_PATH", "RUNTIME_DIR", "WORKING_DIR", "LOG_DIR")
    return render_template(template_name, dict.fromkeys(keys, "x"))


def _launchd_budget(limits_key: str) -> int:
    plist = cast("dict[str, object]", plistlib.loads(_render(LAUNCHD_TEMPLATE_NAME).encode()))
    limits = cast("dict[str, int]", plist.get(limits_key, {}))
    return limits.get("NumberOfFiles", UNSET_BUDGET)


def _systemd_budget() -> int:
    match = re.search(r"^LimitNOFILE=(\d+)$", _render(SYSTEMD_TEMPLATE_NAME), re.MULTILINE)
    return int(match.group(1)) if match else UNSET_BUDGET


def _case_templates() -> bool:
    ok = True
    for label, budget in (
        ("launchd soft limit", _launchd_budget("SoftResourceLimits")),
        ("launchd hard limit", _launchd_budget("HardResourceLimits")),
        ("systemd LimitNOFILE", _systemd_budget()),
    ):
        ok &= _stamp(f"{label} is {EXPECTED_BUDGET}", budget == EXPECTED_BUDGET, f"got {budget}")
    return ok


def _case_snapshot() -> bool:
    try:
        from macos_self_deployment_plugin.blue_green_router.router_descriptors import descriptor_snapshot
    except ImportError as exc:
        return _stamp("router_descriptors importable", False, str(exc))
    with patch("resource.getrlimit", return_value=(4, 4)):
        small = descriptor_snapshot()
    with patch("resource.getrlimit", return_value=(EXPECTED_BUDGET, EXPECTED_BUDGET)):
        roomy = descriptor_snapshot()
    with patch("os.listdir", side_effect=OSError(errno.EMFILE, "Too many open files")):
        unlistable = descriptor_snapshot()
    ok = _stamp("warning true under a small soft limit", small.warning and small.advisory is not None, str(small))
    ok &= _stamp(f"warning false under {EXPECTED_BUDGET}", not roomy.warning and roomy.advisory is None, str(roomy))
    ok &= _stamp(
        "unlistable descriptors report open null and warning true",
        unlistable.open is None and unlistable.warning and unlistable.advisory is not None,
        str(unlistable),
    )
    return ok


async def _case_watch_logs() -> bool:
    try:
        from macos_self_deployment_plugin.blue_green_router.router_descriptors import watch_descriptors
    except ImportError as exc:
        return _stamp("descriptor watch importable", False, str(exc))
    with patch("resource.getrlimit", return_value=(4, 4)), patch("logging.Logger.warning") as warned:
        task = asyncio.create_task(watch_descriptors(interval=0.01))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return _stamp("watch keeps logging while warning is true", warned.call_count >= 2, f"calls={warned.call_count}")


async def _upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Answer like an SSE endpoint and hold the connection until the router closes it."""
    try:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n" + READY_MARKER)
        await writer.drain()
        await reader.read()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        writer.close()


async def _mgmt(socket_path: Path, verb: str, args: dict[str, object]) -> dict[str, object] | None:
    """One management RPC; ``None`` when the router cannot answer."""
    try:
        async with asyncio.timeout(IO_TIMEOUT_SECONDS):
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
            try:
                writer.write(json.dumps({"verb": verb, "args": args}).encode() + b"\n")
                await writer.drain()
                line = await reader.readline()
            finally:
                writer.close()
    except (OSError, TimeoutError):
        return None
    return cast("dict[str, object]", json.loads(line)) if line else None


async def _wait_ready(socket_path: Path, router: subprocess.Popen[bytes]) -> bool:
    for _ in range(200):
        if router.poll() is not None:
            return False
        if await _mgmt(socket_path, "status", {}) is not None:
            return True
        await asyncio.sleep(0.05)
    return False


async def _open_held(port: int, held: list[asyncio.StreamWriter]) -> bool:
    """Open one client connection, keep it open, and report whether it was proxied."""
    try:
        async with asyncio.timeout(IO_TIMEOUT_SECONDS):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            held.append(writer)
            writer.write(b"GET /hold HTTP/1.1\r\nHost: smoke\r\n\r\n")
            response = await reader.readuntil(READY_MARKER)
    except (OSError, TimeoutError, asyncio.IncompleteReadError):
        return False
    return response.startswith(b"HTTP/1.1 200 ")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_router(workdir: Path, port: int, limit: int) -> subprocess.Popen[bytes]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(PLUGIN_SRC), env.get("PYTHONPATH"))))
    argv = [sys.executable, "-m", "macos_self_deployment_plugin.blue_green_router.router"]
    argv += ["--solet", "fdsmoke", "--public-port", str(port)]
    argv += ["--socket-path", str(workdir / "r.sock"), "--runtime-dir", str(workdir / "runtime")]
    with (workdir / "router.err").open("wb") as stderr:
        return subprocess.Popen(  # noqa: S603
            argv,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (limit, limit)),
        )


def _stop_router(router: subprocess.Popen[bytes]) -> None:
    router.terminate()
    try:
        router.wait(timeout=10)
    except subprocess.TimeoutExpired:
        router.kill()
        router.wait()


async def _hold_connections(workdir: Path, port: int, upstream_port: int) -> tuple[int, dict[str, object] | None]:
    """Return how many of ``CONNECTIONS`` were proxied and the status taken while holding them."""
    socket_path = workdir / "r.sock"
    color: dict[str, object] = {"color": "blue", "instance_id": "fdsmoke-blue"}
    await _mgmt(socket_path, "register_color", {**color, "port": upstream_port})
    await _mgmt(socket_path, "activate", color)
    held: list[asyncio.StreamWriter] = []
    proxied = 0
    try:
        for start in range(0, CONNECTIONS, BATCH):
            size = min(BATCH, CONNECTIONS - start)
            proxied += sum(await asyncio.gather(*(_open_held(port, held) for _ in range(size))))
        status = await _mgmt(socket_path, "status", {})
    finally:
        for writer in held:
            writer.close()
    return proxied, status


async def _case_load() -> bool:
    limit = _launchd_budget("SoftResourceLimits")
    workdir = Path(tempfile.mkdtemp(prefix="rfd-"))
    upstream = await asyncio.start_server(_upstream, host="127.0.0.1", port=0, backlog=128)
    upstream_port = upstream.sockets[0].getsockname()[1]
    port = _free_port()
    router = _start_router(workdir, port, limit)
    try:
        if not await _wait_ready(workdir / "r.sock", router):
            return _stamp("router started", False, (workdir / "router.err").read_text(errors="replace")[-2000:])
        proxied, status = await _hold_connections(workdir, port, upstream_port)
    finally:
        _stop_router(router)
        upstream.close()
    errors = (workdir / "router.err").read_text(errors="replace")
    exhausted = [line for line in errors.splitlines() if "Too many open files" in line or "EMFILE" in line]
    shutil.rmtree(workdir)

    print(f"  router soft limit under test: {limit}")
    ok = _stamp(f"all {CONNECTIONS} connections proxied", proxied == CONNECTIONS, f"proxied {proxied}")
    ok &= _stamp("router stderr has no EMFILE", not exhausted, exhausted[0][:200] if exhausted else "")
    descriptors = cast("dict[str, object]", (status or {}).get("descriptors") or {})
    open_count = descriptors.get("open")
    ok &= _stamp("status reports open > 256", isinstance(open_count, int) and open_count > UNSET_BUDGET, f"descriptors={descriptors}")
    ok &= _stamp(f"status reports soft_limit {EXPECTED_BUDGET}", descriptors.get("soft_limit") == EXPECTED_BUDGET)
    ok &= _stamp("status reports warning false", descriptors.get("warning") is False)
    return ok


async def _run() -> bool:
    ok = _case_templates()
    ok &= await _case_load()
    ok &= _case_snapshot()
    ok &= await _case_watch_logs()
    return ok


def main() -> int:
    # This process holds the client and the upstream side of every connection.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < TEST_PROCESS_LIMIT:
        resource.setrlimit(resource.RLIMIT_NOFILE, (TEST_PROCESS_LIMIT, hard))
    print("descriptor_headroom_smoke")
    ok = asyncio.run(_run())
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
