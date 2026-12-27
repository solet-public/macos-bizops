#!/usr/bin/env python3
"""A fault on a session start's path leaves its class and number, never its text.

Each case raises (or answers) something that carries a secret, a path and a first
turn, then looks for the three in what the start stored, replied, raised and
logged. In-memory state and fake processes only. Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/start_path_fault_text_smoke.py
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator
from functools import partial
from pathlib import Path
from subprocess import CompletedProcess
from threading import Lock
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
for _path in (ROOT / "ananta/src", ROOT / "plugins/agent_messaging_plugin/src", ROOT / "ananta/tests/core/actions", Path(__file__).resolve().parent):
    sys.path.insert(0, str(_path))

from ananta.core.state.async_job_manager import AsyncJobManager  # noqa: E402
from async_job_fixture_support import JobState  # noqa: E402
from codex_managed_session_smoke import _codex_home, _executable  # noqa: E402
from headless_adapter_smoke import _configured_driver  # noqa: E402
from session_launch_fixture_support import dispatch, effect_patch, finish_fixture, plugin_fixture  # noqa: E402
from session_start_supply_smoke import _limit, _model_policy, _seed_counted, _start, _supply_fixture  # noqa: E402
from session_supply_start_smoke import _claims, _data, _ensure, _params  # noqa: E402

from agent_messaging_plugin import host_end_notice, operator_codex_launcher, session_hosts, session_lifecycle_verbs, session_limits, session_supply_result, session_supply_start  # noqa: E402
from agent_messaging_plugin.codex_app_client import _CodexAppServerClient  # noqa: E402
from agent_messaging_plugin.codex_app_server import CodexAppServerHostDriver  # noqa: E402
from agent_messaging_plugin.codex_tmux import CodexTmuxHostDriver  # noqa: E402
from agent_messaging_plugin.model_capability_store import CatalogError  # noqa: E402
from agent_messaging_plugin.session_end import observe_host  # noqa: E402
from agent_messaging_plugin.session_lifecycle_control import _probe_host_liveness  # noqa: E402
from agent_messaging_plugin.session_workspace import resolve_workspace  # noqa: E402
from agent_messaging_plugin.tmux_adapter import TmuxHostDriver  # noqa: E402

SECRET = "FAULTSECRET-5d0c71aa"
FAULT_PATH = "/FAULTPATH-88e2b1/leaf"
FAULT_TURN = "FAULTTURN-c3f9d042"
LEAK = f"{SECRET} {FAULT_PATH} {FAULT_TURN}"
MARKERS = (("secret", SECRET), ("path", "FAULTPATH-88e2b1"), ("turn", FAULT_TURN))

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _clean(label: str, **surfaces: object) -> None:
    """None of the three markers is in any surface."""
    for name, value in surfaces.items():
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        found = [marker_name for marker_name, marker in MARKERS if marker in text]
        _check(not found, f"{label}: {name} holds no {'/'.join(found) if found else 'marker'}")


def _names(label: str, value: object, expected: str) -> None:
    _check(expected in str(value), f"{label}: names {expected!r} (got {str(value)[:160]!r})")


@contextlib.contextmanager
def _logs() -> Generator[list[str]]:
    """Every record the plugin logs, rendered as a log file shows it, with any traceback."""
    texts: list[str] = []
    formatter = logging.Formatter()

    class _Sink(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            texts.append(formatter.format(record))

    target = logging.getLogger("agent_messaging_plugin")
    previous = target.level
    sink = _Sink(level=logging.DEBUG)
    target.addHandler(sink)
    target.setLevel(logging.DEBUG)
    try:
        yield texts
    finally:
        target.removeHandler(sink)
        target.setLevel(previous)


def _raise(error: BaseException) -> Callable[..., Any]:
    def raiser(*_args: object, **_kwargs: object) -> Any:
        raise error

    return raiser


def _raised(call: Callable[[], object]) -> Exception | None:
    try:
        call()
    except Exception as exc:  # noqa: BLE001 -- the raised error is the observation
        return exc
    return None


def _job_payload(plugin: Any, state: JobState, kind: str) -> Any:
    manager = plugin._try_acquire_async_job_manager()
    return manager.get_job_payload(state.rows["job"][0]["id"], kind)["data"]["payload"]


def case_launch_operation_raises() -> None:
    state = JobState()
    plugin = plugin_fixture(state)
    with _logs() as logs, effect_patch("spawn_session", plugin, _raise(RuntimeError(LEAK))):
        reply = dispatch("spawn_session", plugin)
        finish_fixture(plugin)
    error = _job_payload(plugin, state, "error")
    _check(error["code"] == "launch_operation_failed", f"operation: the code stays (got {error['code']})")
    _names("operation", error["message"], "RuntimeError")
    _clean("operation", rows=state.rows, reply=reply, logs="".join(logs))


def case_launch_admission_raises() -> None:
    state = JobState()
    plugin = plugin_fixture(state)
    with _logs() as logs, patch.object(plugin._launch_jobs._executor, "submit", side_effect=RuntimeError(LEAK)):
        reply = dispatch("spawn_session", plugin)
        finish_fixture(plugin)
    error = _job_payload(plugin, state, "error")
    _check(error["code"] == "launch_admission_failed", f"admission: the code stays (got {error['code']})")
    _names("admission", error["message"], "RuntimeError")
    _names("admission reply", reply["error"]["message"], "RuntimeError")
    _clean("admission", rows=state.rows, reply=reply, logs="".join(logs))


def case_job_persistence_fault() -> None:
    state = JobState()
    plugin = plugin_fixture(state)
    failed = {"action_status": "failed", "error": {"message": LEAK}}
    with _logs() as logs, patch.object(AsyncJobManager, "create_job", return_value=failed):
        reply = dispatch("spawn_session", plugin)
    finish_fixture(plugin)
    _check(reply["error"]["code"] == "launch_submission_failed", f"persistence: the code stays (got {reply['error']['code']})")
    _names("persistence", reply["error"]["message"], "failed")
    _clean("persistence", rows=state.rows, reply=reply, logs="".join(logs))


class _FailingChannel:
    def send(self, _text: str) -> None:
        raise RuntimeError(LEAK)


def case_first_turn() -> None:
    with _supply_fixture() as fx, _logs() as logs:
        fx.driver.channel = _FailingChannel()  # type: ignore[assignment]
        result = _start(fx, asker="requester")
        status = fx.call("session_status", {"agent_instance_id": result["agent_instance_id"]}, caller=None)
        _check(result["first_turn_delivered"] is False and result["first_turn_error"], "first turn: the failure is visible")
        _names("first turn", result["first_turn_error"], "RuntimeError")
        _names("first turn warning", "".join(logs), "RuntimeError")
        _clean("first turn", result=result, status=status, state=fx.state.rows, logs="".join(logs))


def case_codex_app_server_send() -> None:
    client = object.__new__(_CodexAppServerClient)
    client._pending_driver_text = "hello"  # noqa: SLF001
    client._dispatch_lock = Lock()  # noqa: SLF001
    with patch.object(_CodexAppServerClient, "_send_turn", _raise(OSError(LEAK))):
        raised = _raised(client.submit)
    _check(isinstance(raised, session_hosts.DriverChannelSendError), "app-server send: the channel error is raised")
    _names("app-server send", raised, "OSError")
    _clean("app-server send", error=str(raised))


def case_admission_advisories() -> None:
    with _supply_fixture() as fx, _logs() as logs:
        _model_policy(fx)
        with patch.object(session_lifecycle_verbs, "read_cell_policy", _raise(CatalogError("catalog_invalid", LEAK))):
            policy = _start(fx)
        _names("cell policy advisory", policy["advisories"], "model_cell_policy_unreadable: CatalogError")
        _clean("cell policy", result=policy, state=fx.state.rows, logs="".join(logs))
    with _supply_fixture() as fx, _logs() as logs:
        with patch.object(session_lifecycle_verbs, "_read_room_and_rows", _raise(session_limits.LimitError("test", LEAK))):
            limits = _start(fx)
        _names("limits advisory", limits["advisories"], "session_limits_unreadable: LimitError")
        _clean("limits", result=limits, state=fx.state.rows, logs="".join(logs))


def case_supply_unexpected_fault() -> None:
    with _supply_fixture() as fx, _logs() as logs:
        with patch.object(session_supply_start, "read_claim", _raise(RuntimeError(LEAK))):
            start = fx.call("ensure_session", _params(fx), caller=None)
        with patch.object(session_supply_result, "read_claim", _raise(RuntimeError(LEAK))):
            keys = {key: _params(fx)[key] for key in ("asker", "label", "invocation_digest")}
            read = fx.call("read_session_supply", keys | {"agent_instance_id": "agi-none"}, caller=None)
        _names("supply start fault", start["error"]["message"], "RuntimeError")
        _names("supply read fault", read["error"]["message"], "RuntimeError")
        _names("supply fault log", "".join(logs), "RuntimeError")
        _clean("supply fault", start=start, read=read, state=fx.state.rows, logs="".join(logs))


def _probe_case(label: str, run: Callable[..., Any], expected: str) -> None:
    with _supply_fixture() as fx, _logs() as logs:
        _limit(fx)
        _seed_counted(fx, "tmux", "counted-probe")
        with patch.object(host_end_notice, "_run", run):
            observed = host_end_notice.observe_tmux_session("counted-probe")
            first = _ensure(fx)
            again = _ensure(fx)
            read = fx.call("read_session_supply", {key: _params(fx)[key] for key in ("asker", "label", "invocation_digest")} | {"agent_instance_id": "agi-none"}, caller=None)
        data = _data(first, "refused")
        _check(_claims(fx) and "host_unverified" in json.dumps(_claims(fx), default=str), f"{label}: the refusal is stored with its host_unverified advisory")
        _check(observed.state == "unknown", f"{label}: the observation stays unknown")
        _names(label, observed.detail, expected)
        _clean(label, observation=observed.detail, first=data, again=again, read=read, claims=_claims(fx), state=fx.state.rows, logs="".join(logs))


def case_host_probe_raises() -> None:
    _probe_case("probe raises", _raise(OSError(2, LEAK)), "errno 2")


def case_host_probe_error_output() -> None:
    _probe_case("probe error output", lambda argv, **_kwargs: CompletedProcess(argv, 1, "", LEAK), "has-session exited 1")


def case_other_probes() -> None:
    driver = type("_Driver", (), {"alive": _raise(RuntimeError(LEAK))})()
    with patch("agent_messaging_plugin.session_end.resolve_host_driver", return_value=(driver, "headless")):
        headless = observe_host({"host": "headless", "host_ref": "123", "agent_runtime": "claude_code"})
    with patch("agent_messaging_plugin.session_lifecycle_control.resolve_host_driver", return_value=(driver, "headless")):
        liveness = _probe_host_liveness({"host": "headless", "host_ref": "123", "agent_runtime": "claude_code"})
    with patch.object(host_end_notice.os, "kill", _raise(OSError(22, LEAK))), patch("agent_messaging_plugin.session_end.os.kill", _raise(OSError(22, LEAK))):
        pid = observe_host({"host": "operator", "host_ref": "4242"})
    for label, detail in (("headless probe", headless.detail), ("liveness probe", liveness[1]), ("harness pid probe", pid.detail)):
        _names(label, detail, "Error")
        _clean(label, detail=detail)


def _headless_start(popen_fn: Callable[..., Any]) -> None:
    with tempfile.TemporaryDirectory() as tmp, _supply_fixture() as fx, _logs() as logs:
        root = Path(tmp)
        driver = _configured_driver(root, popen_fn=popen_fn)
        spec = {"agent_instance_id": "agi-headless-fault", "workspace": str(root)}
        raised = _raised(partial(driver.spawn, spec))
        key = (session_hosts.AGENT_RUNTIME_CLAUDE_CODE, "headless")
        with patch.dict(session_hosts._REGISTRY, {key: driver}):  # noqa: SLF001 -- replace the real host
            receipt = fx.call("spawn_session", fx.generic_params(host="headless", workspace=str(root)), caller=None)
            fx.plugin._launch_jobs.future.result(timeout=5)
        _check(isinstance(raised, session_hosts.HostCannotSpawnError), f"headless: HostCannotSpawnError is raised (got {raised!r})")
        _names("headless", raised, "PermissionError errno 13")
        _check("host_cannot_spawn" in json.dumps(fx.state.rows, default=str), "headless: the transition records the refusal")
        _clean("headless", error=str(raised), receipt=receipt, state=fx.state.rows, logs="".join(logs))


def case_headless_popen_raises() -> None:
    _headless_start(_raise(OSError(13, LEAK)))


class _FailingClient:
    def __init__(self, **_kwargs: Any) -> None:
        self.pid = 4242

    def start(self) -> None:
        raise OSError(LEAK)

    def close(self, _grace: float) -> None:
        return None


class _StartingClient(_FailingClient):
    def start(self) -> None:
        return None


def _codex_app_driver(root: Path, client: type, popen_fn: Callable[..., Any] | None = None) -> CodexAppServerHostDriver:
    kwargs: dict[str, Any] = {
        "codex_bin": _executable(root, "codex"),
        "solet_bin": _executable(root / "venv" / "bin", "solet-bridge"),
        "solet_name": "testhom",
        "codex_home": _codex_home(root),
        "cwd": root,
        "python_executable": str(root / "venv" / "bin" / "python3"),
        "client_factory": client,
    }
    if popen_fn is not None:
        kwargs["popen_fn"] = popen_fn
    return CodexAppServerHostDriver(**kwargs)


def case_codex_app_server_boot() -> None:
    for label, client, popen_fn, transport in (
        ("codex boot", _FailingClient, None, "mcp"),
        ("codex watch sidecar", _StartingClient, _raise(OSError(2, LEAK)), "watch"),
    ):
        with tempfile.TemporaryDirectory() as tmp, _logs() as logs:
            root = Path(tmp)
            driver = _codex_app_driver(root, client, popen_fn)
            spec = {"agent_instance_id": "agi-codex-fault", "label": "fixture", "workspace": str(root), "transport": transport}
            raised = _raised(partial(driver.spawn, spec))
            _check(isinstance(raised, session_hosts.HostCannotSpawnError), f"{label}: HostCannotSpawnError is raised (got {raised!r})")
            _names(label, raised, "Error")
            _clean(label, error=str(raised), logs="".join(logs))


def _launcher_fails(label: str, run: Callable[..., Any], expected: str) -> None:
    out, err = io.StringIO(), io.StringIO()

    def arm(*_args: object) -> None:
        operator_codex_launcher._checked([FAULT_PATH, LEAK])  # noqa: SLF001

    with tempfile.TemporaryDirectory() as tmp, _logs() as logs:
        with (
            patch.object(operator_codex_launcher, "_preflight", return_value=("tmux", "gpt-5.6-sol", "low")),
            patch.object(operator_codex_launcher, "_launch_environment", return_value={"AGENT_INSTANCE_ID": "agi-x"}),
            patch.object(operator_codex_launcher, "_new_host_command", return_value=["tmux"]),
            patch.object(operator_codex_launcher, "_stop_failed_host"),
            patch.object(operator_codex_launcher, "_wait_for_arm", arm),
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.object(operator_codex_launcher.subprocess, "run", run),
            patch.object(sys, "argv", ["launcher", "--role", "r", "--solet", "s", "--cwd", str(ROOT), "--bridge-cli", "/bin/b", "--codex-binary", "/bin/c"]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = operator_codex_launcher.main()
        receipts = [path.read_text() for path in Path(tmp).rglob("failure.json")]
    _check(code == 1 and len(receipts) == 1, f"{label}: the launcher refuses and writes failure.json (code={code}, receipts={len(receipts)})")
    _names(label, "".join(receipts), expected)
    _names(f"{label} printed", err.getvalue(), expected)
    _clean(label, printed=out.getvalue() + err.getvalue(), receipt="".join(receipts), logs="".join(logs))


def case_launcher_command_fails() -> None:
    def run(argv: list[str], **_kwargs: object) -> CompletedProcess[str]:
        # The first call is the duplicate-host check, which must find none.
        if "has-session" in argv:
            return CompletedProcess(argv, 1, "", "")
        return CompletedProcess(argv, 7, "", LEAK) if argv and argv[0] == FAULT_PATH else CompletedProcess(argv, 0, "", "")

    _launcher_fails("launcher command fails", run, "exit 7")


def case_launcher_command_times_out() -> None:
    def run(argv: list[str], **_kwargs: object) -> CompletedProcess[str]:
        if "has-session" in argv:
            return CompletedProcess(argv, 1, "", "")
        if argv and argv[0] == FAULT_PATH:
            raise subprocess.TimeoutExpired(argv, 10, output=LEAK, stderr=LEAK)
        return CompletedProcess(argv, 0, "", "")

    _launcher_fails("launcher command times out", run, "TimeoutExpired after 10s")


def _tmux_driver(root: Path, run_fn: Callable[..., Any]) -> TmuxHostDriver:
    mcp_config = root / ".mcp.json"
    mcp_config.write_text("{}")
    _configured_driver(root)  # writes the worker hook stubs
    return TmuxHostDriver(
        tmux_bin=_executable(root, "fake-tmux"),
        claude_bin=_executable(root, "fake-claude"),
        solet_name="testhom",
        solet_bin=_executable(root / "venv" / "bin", "solet-bridge"),
        permission_mode="bypassPermissions",
        mcp_config_path=mcp_config,
        cwd=root,
        python_executable=str(root / "venv" / "bin" / "python3"),
        sleep_fn=lambda _seconds: None,
        run_fn=run_fn,
    )


def case_tmux_ends_with_a_code() -> None:
    for label, verb in (("tmux new-session", "new-session"), ("tmux capability setup", "set")):

        def run_fn(cmd: list[str], *, _verb: str = verb, **_kwargs: Any) -> CompletedProcess[str]:
            if _verb in cmd:
                return CompletedProcess(cmd, 5, "", LEAK)
            return CompletedProcess(cmd, 0, "tmux 3.7b\n", "")

        with tempfile.TemporaryDirectory() as tmp, _logs() as logs:
            root = Path(tmp)
            raised = _raised(partial(_tmux_driver(root, run_fn).spawn, {"agent_instance_id": "agi-tmux-exit", "workspace": str(root)}))
            _check(isinstance(raised, session_hosts.HostCannotSpawnError), f"{label}: HostCannotSpawnError is raised (got {raised!r})")
            _names(label, raised, "exit 5")
            _clean(label, error=str(raised), logs="".join(logs))


def case_our_sentences_carry_no_path_or_output() -> None:
    raised = _raised(partial(resolve_workspace, FAULT_PATH, ROOT))
    _clean("missing workspace", error=str(raised))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        driver = _tmux_driver(root, lambda cmd, **_kwargs: CompletedProcess(cmd, 0, f"tmux 2.0 {LEAK}\n", ""))
        remedies = "; ".join(driver.verify_config(permission_mode="default", transport="watch"))
        _check("tmux" in remedies, f"version remedy: an old tmux is refused (got {remedies[:120]!r})")
        _clean("version remedy", remedies=remedies)
        codex = CodexTmuxHostDriver(codex_bin=FAULT_PATH, tmux_bin=_executable(root, "tmux"), solet_bin=_executable(root / "venv" / "bin", "solet-bridge"), solet_name="testhom", codex_home=root / "home", cwd=root, run_fn=_raise(OSError(LEAK)))
        codex_remedies = "; ".join(codex.verify_config(transport="watch"))
        _names("codex tmux -V", codex_remedies, "OSError")
        _clean("codex remedies", remedies=codex_remedies)
        live = CodexTmuxHostDriver(codex_bin=FAULT_PATH, tmux_bin=_executable(root, "tmux2"), solet_name="testhom", codex_home=root / "home", cwd=root, run_fn=lambda cmd, **_kwargs: CompletedProcess(cmd, 0, "", ""))
        channel = live.driver_channel("fleet-testhom-codex")
        detail = channel._not_ready_detail(busy_reason=LEAK, saw_composer=True, saw_prompt=True, captured_any=True)  # type: ignore[union-attr]  # noqa: SLF001
        _clean("busy pane", detail=detail)


def main() -> int:
    cases = (
        case_launch_operation_raises,
        case_launch_admission_raises,
        case_job_persistence_fault,
        case_first_turn,
        case_codex_app_server_send,
        case_admission_advisories,
        case_supply_unexpected_fault,
        case_host_probe_raises,
        case_host_probe_error_output,
        case_other_probes,
        case_headless_popen_raises,
        case_codex_app_server_boot,
        case_launcher_command_fails,
        case_launcher_command_times_out,
        case_tmux_ends_with_a_code,
        case_our_sentences_carry_no_path_or_output,
    )
    for case in cases:
        print(f"CASE {case.__name__}")
        try:
            case()
        except Exception as exc:  # noqa: BLE001 -- one broken case must not hide the others
            _check(False, f"{case.__name__}: the case ran (raised {type(exc).__name__}: {exc})")
    print()
    print(f"PASSED: {_passed}")
    print(f"FAILED: {len(_failed)}")
    for label in _failed:
        print(f"  - {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
