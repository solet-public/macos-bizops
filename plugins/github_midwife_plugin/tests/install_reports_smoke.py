"""Install faults reported from outside: the admin role, a long health answer, an unnamed timeout.

The PostgreSQL cases run against a real cluster made in a scratch folder. The health and
session cases run the production readers against a stand-in command or runtime.
"""

from __future__ import annotations

import getpass
import json
import os
import pwd
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "plugins/github_midwife_plugin/src"))
os.environ.setdefault("SOLET_NAME", "installreports")

from github_midwife_plugin import (  # noqa: E402
    credential_seed,
    installation_doctor,
    setup_operations,
    setup_session_operations,
)
from github_midwife_plugin.setup_adapter_contract import AdapterRequest  # noqa: E402
from github_midwife_plugin.setup_adapter_runtime import (  # noqa: E402
    CommandOutcome,
    SystemRuntime,
    bounded_command_outcome,
)

import bootstrap  # noqa: E402
from bootstrap_adapter import postgres, postgres_compatibility, postgres_install  # noqa: E402
from bootstrap_adapter.models import AdapterRuntime, PostgresObservation  # noqa: E402

_PG_BIN = Path("/opt/homebrew/opt/postgresql@17/bin")
_UNMEASURED = 77
_DOMAIN = "@example.invalid"
_PASSES: list[bool] = []
_FAILURES: list[str] = []


def _check(condition: object, label: str) -> None:
    _PASSES.append(bool(condition))
    if not condition:
        _FAILURES.append(label)
        print(f"FAIL: {label}")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _start(control: list[str], log: Path, environment: dict[str, str]) -> str:
    """Start the scratch server and return its port; a failed start prints the server log."""

    port = str(_free_port())
    options = f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories=''"
    started = subprocess.run([*control, "-o", options, "-l", str(log), "start"], check=False, capture_output=True, text=True, env=environment)
    if started.returncode:
        server = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else "(no server.log)"
        print(f"pg_ctl start on port {port} returned {started.returncode}: {started.stderr}\n{server}")
        raise RuntimeError("the scratch PostgreSQL server did not start")
    return port


@contextmanager
def _cluster(root: Path, superuser: str) -> Generator[None]:
    """A running cluster whose only superuser is ``superuser``; psql reaches it through PG*."""

    data = root / f"data-{superuser}"
    # Without a locale in the environment the macOS server refuses to start.
    environment = {**os.environ, "LC_ALL": "C"}
    subprocess.run([str(_PG_BIN / "initdb"), "-D", str(data), "-U", superuser, "--auth=trust"], check=True, capture_output=True, env=environment)
    control = [str(_PG_BIN / "pg_ctl"), "-D", str(data), "-w"]
    port = _start(control, data / "server.log", environment)
    try:
        scratch = {**os.environ, "PGHOST": "127.0.0.1", "PGPORT": port}
        with patch.dict(os.environ, scratch), patch.object(credential_seed, "_postgres_env", return_value=scratch.copy()), patch.object(postgres, "client_env", return_value=scratch), patch.object(bootstrap, "client_env", return_value=scratch):
            yield
    finally:
        subprocess.run([*control, "-m", "immediate", "stop"], check=True, capture_output=True)


def _host_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Real psql against the scratch cluster; Homebrew and pg_isready are stood in."""

    program = Path(command[0]).name
    if program == "brew":
        stdout = "postgresql@17\n" if command[1] == "list" else "/opt/homebrew/opt/postgresql@17\n"
        return subprocess.CompletedProcess(command, 0, stdout, "")
    if program == "nc":
        return subprocess.CompletedProcess(command, 0, stderr="", stdout="\n")
    if program == "lsof":
        return subprocess.CompletedProcess(command, 0, stderr="", stdout="p321\n")
    if program == "launchctl":
        return subprocess.CompletedProcess(command, 0, stderr="", stdout="pid = 321\n")
    if program == "pg_isready":
        return subprocess.CompletedProcess(command, 0, "", "")
    return subprocess.run(command, **kwargs)


def _adapter_runtime(root: Path) -> AdapterRuntime:
    return AdapterRuntime(
        run=_host_run,
        which=lambda name: str(_PG_BIN / Path(name).name) if Path(name).name != "brew" else "/opt/homebrew/bin/brew",
        now=lambda: datetime.now(UTC),
        name="installreports",
        target=root,
    )


def _bootstrap_context() -> Any:
    return SimpleNamespace(run=_host_run)


def _observe(root: Path, login: str) -> tuple[Any, list[str], str | None]:
    with patch.object(postgres, "_ADMIN_ROLE", login):
        observed = postgres.postgres_observation(_adapter_runtime(root))
        actions = [item["id"] for item in postgres.postgres_install_actions(observed)]
        return observed, actions, postgres_compatibility.postgres_incompatibility(observed)


def _bootstrap_pgvector(login: str) -> tuple[str, dict[str, Any] | None]:
    """Layer 0's probe state, and its step report when it must not build."""

    executables = {"psql": str(_PG_BIN / "psql")}
    with (
        patch.object(bootstrap, "_ADMIN_ROLE", login),
        patch.object(bootstrap, "_postgres_executables", lambda _ctx: executables),
    ):
        state = bootstrap.probe_pgvector(_bootstrap_context())
        if state.value != "connection_failed":
            return state.value, None
        return state.value, bootstrap.ensure_pgvector(_bootstrap_context())


def _layer1_role_exists(login: str) -> bool | str:
    with (
        patch.object(credential_seed, "_ADMIN_ROLE", login),
        patch.object(credential_seed, "_resolve_psql_binary", lambda: str(_PG_BIN / "psql")),
    ):
        try:
            return credential_seed._default_role_exists()  # noqa: SLF001
        except credential_seed.CredentialSeedError as exc:
            return str(exc)


def _check_role_found(root: Path, superuser: str, login: str, case: str) -> None:
    with _cluster(root, superuser):
        observed, _actions, incompatibility = _observe(root, login)
        _check(observed.pgvector_available is not None, f"{case}: the adapter probe reaches the cluster")
        _check(incompatibility is None, f"{case}: no incompatibility is reported")
        _check(_bootstrap_pgvector(login)[0] != "connection_failed", f"{case}: Layer 0 reaches the cluster")
        _check(_layer1_role_exists(login) is False, f"{case}: Layer 1 reaches the cluster")


def _check_admin_role(root: Path) -> None:
    account = pwd.getpwuid(os.geteuid()).pw_name
    short = "shortname" + str(os.getpid())
    _check_role_found(root, account, account + _DOMAIN, "cluster owned by the account name")
    _check_role_found(root, short, short + _DOMAIN, "cluster owned by the name before the domain")
    login = getpass.getuser() + _DOMAIN
    with _cluster(root, "unrelated_owner"):
        observed, actions, incompatibility = _observe(root, login)
        _check(observed.pgvector_available is None, "unknown owner: pgvector is not reported absent")
        _check("postgres.install_pgvector_formula" not in actions, "unknown owner: the adapter plans no pgvector build")
        _check(incompatibility == "postgres_admin_connection_failed", "unknown owner: the adapter names the failed connection")
        summaries = [item["summary"] for item in postgres.postgres_evidence(_adapter_runtime(root), observed) if item["id"] == "postgres.pgvector_available"]
        _check(summaries and "connection" in summaries[0], "unknown owner: the evidence says the connection failed")
        state, report = _bootstrap_pgvector(login)
        _check(state == "connection_failed", "unknown owner: Layer 0 reports a failed connection")
        _check(report is not None and report["status"] == "needs_user_action", "unknown owner: Layer 0 plans no build")


def _check_unchanged_where_login_works() -> None:
    commands: list[list[str]] = []

    def record(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "1\n", "")

    account = pwd.getpwuid(os.geteuid()).pw_name
    runtime = AdapterRuntime(run=record, which=lambda name: name, now=lambda: datetime.now(UTC), name="installreports", target=_REPO)
    with patch.object(postgres, "_ADMIN_ROLE", account):
        postgres.psql_scalar(runtime, database="postgres", statement="SELECT 1", binaries={"psql": "psql"})
    _check(commands == [["psql", "-U", account, "-d", "postgres", "-tAc", "SELECT 1"]], "login name that is the account name adds no command")


_STAND_IN = """#!/bin/sh
cat "$(dirname "$0")/answer.json"
"""


def _stand_in(root: Path, answer: str) -> SimpleNamespace:
    bridge = root / ".venv/bin/solet-bridge"
    bridge.parent.mkdir(parents=True, exist_ok=True)
    bridge.write_text(_STAND_IN, encoding="utf-8")
    bridge.chmod(0o755)
    (bridge.parent / "answer.json").write_text(answer, encoding="utf-8")
    return SimpleNamespace(target=root, name="installreports")


def _check_long_health_answer(root: Path) -> None:
    # Sorted keys put ``status`` near the end, as the real answer does.
    answer = json.dumps({"handler_entries": "x" * 60_000, "status": "healthy"})
    runtime = SystemRuntime(home=root)
    request = cast(AdapterRequest, _stand_in(root, answer))
    status = installation_doctor._probe_bridge_health(request, runtime, timeout_seconds=10)  # noqa: SLF001
    _check(status == "healthy", f"60 KB health answer reads healthy in the doctor, got {status}")
    clock = iter(range(0, 10_000, 30))
    waited = setup_operations.wait_for_target_health(request, runtime, budget_seconds=60, monotonic=lambda: float(next(clock)), sleep=lambda _seconds: None)
    _check(waited, "60 KB health answer ends the restart wait")
    broken = cast(AdapterRequest, _stand_in(root, answer[:-5]))
    status = installation_doctor._probe_bridge_health(broken, runtime, timeout_seconds=10)  # noqa: SLF001
    _check(status == "invalid_response", f"broken 60 KB answer is invalid_response, got {status}")


class _SessionRuntime:
    """Answers each bridge call of the session apply; one named step can time out."""

    def __init__(self, home: Path, *, stuck: str | None, seconds_per_call: int = 1) -> None:
        self.home = home
        self.stuck = stuck
        self.seconds_per_call = seconds_per_call
        self.now = 0.0
        self.timeouts: dict[str, list[int]] = {}

    def atomic_write(self, path: Path, content: str, *, mode: int) -> None:
        del path, content, mode

    def run(self, argv: tuple[str, ...], *, timeout_seconds: int, **_kwargs: object) -> CommandOutcome:
        step = "restart" if argv[0] == "/bin/launchctl" else argv[1] if argv[1] == "health" else argv[2].rsplit("::", 1)[1]
        self.timeouts.setdefault(step, []).append(timeout_seconds)
        timed_out = step == self.stuck
        self.now += timeout_seconds if timed_out else self.seconds_per_call
        sources = [
            {"source_kind": kind, "root_uri": setup_session_operations.canonicalize_root_uri_for_storage(str(self.home / relative)), "source_id": kind, "enabled": True}
            for kind, relative in setup_session_operations._SESSION_ROOTS[_CLAUDE_REF]  # noqa: SLF001
        ]
        payloads = {"health": {"status": "healthy"}, "list_sources": {"result": {"success": True, "data": {"sources": sources}}}}
        stdout = "" if timed_out else json.dumps(payloads.get(step, {"result": {"success": True, "error": None}}))
        return bounded_command_outcome(returncode=None if timed_out else 0, timed_out=timed_out, duration_ms=1, stdout=stdout, stderr="")


_CLAUDE_REF = "hydration::sessions.register_claude_filesystem"


def _session_apply(root: Path, runtime: _SessionRuntime) -> dict[str, Any]:
    request = cast(
        AdapterRequest,
        SimpleNamespace(
            operation_ref=_CLAUDE_REF,
            operation_id="register_claude_session_source",
            request_id="req-install-reports",
            phase="apply",
            probe_purpose=None,
            name="installreports",
            target=root,
            timeout_seconds=300,
            action_arrays_must_be_empty=True,
        ),
    )
    with patch.object(setup_session_operations.time, "monotonic", lambda: runtime.now):
        return setup_session_operations.session_source(request, cast(Any, runtime))


def _check_named_timeouts(root: Path) -> None:
    healthy = _SessionRuntime(root, stuck=None)
    _check(_session_apply(root, healthy)["checkpoint_status"] == "applied", "session apply completes")
    _check("poll_source" not in healthy.timeouts, "setup switches the sources on and starts no import")
    for stuck, words in (("restart", "restart"), ("list_sources", "list_sources")):
        response = _session_apply(root, _SessionRuntime(root, stuck=stuck))
        _check(response["error_kind"] == "adapter_timeout", f"{stuck} timeout keeps adapter_timeout")
        _check(words in str(response.get("repair")), f"{stuck} timeout names its step: {response.get('repair')}")
    slow = _SessionRuntime(root, stuck=None, seconds_per_call=145)
    response = _session_apply(root, slow)
    _check("list_sources" in str(response.get("repair")) and response["error_kind"] == "adapter_timeout", "a spent budget names the step it could not start")
    _check("list_sources" not in slow.timeouts, "no step starts after the budget is spent")


class _StartingRuntime:
    """A LaunchAgent install whose solet answers healthy from ``healthy_at`` seconds on."""

    def __init__(self, home: Path, *, healthy_at: float | None, install_code: int = 0) -> None:
        self.home = home
        self.healthy_at = healthy_at
        self.install_code = install_code
        self.now = 0.0
        self.health_calls = 0

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def run(self, argv: tuple[str, ...], **_kwargs: object) -> CommandOutcome:
        if argv[-1] != "health":
            self.now += 2
            return bounded_command_outcome(returncode=self.install_code, timed_out=False, duration_ms=2000, stdout="{}", stderr="")
        self.health_calls += 1
        healthy = self.healthy_at is not None and self.now >= self.healthy_at
        return bounded_command_outcome(returncode=0 if healthy else 1, timed_out=False, duration_ms=1, stdout=json.dumps({"status": "healthy"}) if healthy else "", stderr="")


def _launchagent_apply(root: Path, runtime: _StartingRuntime, *, deferral: str | None = None) -> dict[str, Any]:
    python = root / ".venv/bin/python3"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("stand-in", encoding="utf-8")
    request = AdapterRequest(
        request_id="req-install-reports",
        operation_id="install_launchagent",
        operation_ref="genesis::autostart.install",
        phase="apply",
        probe_purpose=None,
        attempt=1,
        name="installreports",
        target=root,
        flow_source_revision="a" * 40,
        answers_fingerprint="sha256:" + "b" * 64,
        approval_fingerprint="sha256:" + "c" * 64,
        dry_run=False,
        timeout_seconds=300,
        public_inputs={"autostart": "enabled", "setup_profile": "macos-bizops"},
    )
    with (
        patch.object(setup_operations.time, "monotonic", lambda: runtime.now),
        patch.object(setup_operations.time, "sleep", runtime.sleep),
        patch.object(setup_operations, "autostart_deferral", lambda *_args: deferral),
    ):
        return setup_operations.operation_handlers()[request.operation_ref](request, cast(Any, runtime))


def _check_start_waits(root: Path) -> None:
    starting = _StartingRuntime(root, healthy_at=17)
    response = _launchagent_apply(root, starting)
    _check(response["checkpoint_status"] == "applied" and starting.now >= 17, "a solet healthy after 15 s passes in the install step")
    _check(response.get("repair") is None, "a healthy start says nothing about starting")
    never = _StartingRuntime(root, healthy_at=None)
    response = _launchagent_apply(root, never)
    _check(response["checkpoint_status"] == "applied", "a solet still starting leaves the step applied")
    _check("still starting; run the same command again to go on" in str(response.get("repair")), f"and says so: {response.get('repair')}")
    _check(200 < never.now < 300, f"the wait ends inside the operation's limit, ended at {never.now}")
    deferred = _StartingRuntime(root, healthy_at=None)
    response = _launchagent_apply(root, deferred, deferral="asset pending")
    _check(deferred.health_calls == 0 and response["checkpoint_status"] == "blocked", "a deferred start does not wait")
    failing = _StartingRuntime(root, healthy_at=None, install_code=1)
    response = _launchagent_apply(root, failing)
    _check(failing.health_calls == 0 and response["error_kind"] == "genesis_failed", "a failing LaunchAgent install is reported, not waited on")


def _check_no_build_after_failed_start(root: Path) -> None:
    failed = PostgresObservation(True, "brew", True, True, 17, True, None)
    built: list[str] = []
    with (
        patch.object(postgres_install, "_start_service", lambda *_args: SimpleNamespace(ready=True, observation=failed)),
        patch.object(postgres_install, "install_pgvector_from_source", lambda *_args: built.append("build")),
    ):
        actions = [{"id": "postgres.start_homebrew_service"}, {"id": "postgres.install_pgvector_formula"}]
        postgres_install.apply_postgres_install_actions(_adapter_runtime(root), "brew", actions)
    _check(not built, "a failed connection after the service start builds nothing")


def main() -> int:
    if not (_PG_BIN / "initdb").is_file() or shutil.which("sh") is None:
        print("UNMEASURED: PostgreSQL 17 initdb is not installed")
        return _UNMEASURED
    with tempfile.TemporaryDirectory(prefix="install-reports-") as scratch:
        root = Path(scratch).resolve()
        cases = (
            lambda: _check_long_health_answer(root / "health"),
            lambda: _check_named_timeouts(root),
            _check_unchanged_where_login_works,
            lambda: _check_start_waits(root / "start"),
            lambda: _check_no_build_after_failed_start(root),
            lambda: _check_admin_role(root),
        )
        for case in cases:
            try:
                case()
            except Exception as exc:  # noqa: BLE001 - one missing seam must not hide the other cases
                _check(False, f"{type(exc).__name__}: {exc}")
    if _FAILURES:
        print(f"install_reports_smoke FAILED: {len(_FAILURES)} of {len(_PASSES)}")
        return 1
    print(f"install_reports_smoke OK: {len(_PASSES)} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
