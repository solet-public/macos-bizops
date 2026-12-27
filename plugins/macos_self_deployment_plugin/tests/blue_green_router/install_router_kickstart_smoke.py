"""Smoke: a refused kickstart fails the router install only when launchd does not run our service (prb_eedbfb75).

``launchctl`` is a fake inside the installer module: no real launchctl, no service, no port.
Every path the installer writes lies in a temporary directory.
"""

from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from macos_self_deployment_plugin.blue_green_router import install_router


def _check(condition: object, label: str) -> None:
    if not condition:
        raise AssertionError(label)


def _install(*, kickstart: int, state: str, own_plist: bool, socket_up: bool = True) -> tuple[int, str]:
    """One ``main()`` run on a pretend Mac; returns its exit code and what it wrote to stderr."""
    with tempfile.TemporaryDirectory(prefix="router-kickstart-") as temporary:
        root = Path(temporary)
        plist = root / "router.plist"
        loaded = False

        def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal loaded
            _check(command[0] == "launchctl", f"unexpected program {command[0]}")
            if command[1] == "bootout":
                return subprocess.CompletedProcess(command, 3, "", "No such process")
            if command[1] == "bootstrap":
                loaded = True
                return subprocess.CompletedProcess(command, 0, "", "")
            if command[1] == "kickstart":
                return subprocess.CompletedProcess(command, kickstart, "", "Operation not permitted" if kickstart else "")
            path = plist if own_plist else root / "foreign.plist"
            return subprocess.CompletedProcess(command, 0 if loaded else 113, f"gui/501/x = {{\n\tpath = {path}\n\tstate = {state}\n}}\n", "")

        def fake_verify(_socket_path: Path) -> None:
            if not socket_up:
                raise install_router.InstallError("router did not become ready")

        stderr = io.StringIO()
        arguments = ["kickfix", "--public-port", "8999", "--plist-path", str(plist), "--socket-path", str(root / "s"), "--log-dir", str(root / "logs"), "--runtime-dir", str(root / "run")]
        with (
            patch.object(install_router.platform, "system", return_value="Darwin"),
            patch.object(install_router.subprocess, "run", fake_run),
            patch.object(install_router, "_verify_router_up", fake_verify),
            patch.object(install_router, "VERIFY_DEADLINE_SECONDS", 0.2),
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return install_router.main(arguments), stderr.getvalue()


def main() -> int:
    _check(_install(kickstart=0, state="running", own_plist=True) == (0, ""), "an ordinary install stays quiet and succeeds")
    code, text = _install(kickstart=1, state="running", own_plist=True)
    _check(code == 0 and "Operation not permitted" in text, "a refused kickstart over our running router installs and is reported")
    code, text = _install(kickstart=1, state="spawn scheduled", own_plist=True)
    _check(code == 1 and "Operation not permitted" in text, "a refused kickstart without a running service still fails, with launchd's words")
    _check(_install(kickstart=1, state="running", own_plist=False)[0] == 1, "a service loaded from another plist is not taken for ours")
    _check(_install(kickstart=1, state="running", own_plist=True, socket_up=False)[0] == 1, "a running service whose socket never answers still fails")
    print("install_router_kickstart_smoke OK: 5 checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
