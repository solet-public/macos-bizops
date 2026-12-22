"""The solet manager starts the real ``security`` tool from exactly one function, and a test process cannot reach it (prb_36ad91b4).

At 2026-11-23 05:57:44 a scoped check-in's smoke made ``/usr/bin/security`` read the Keychain item
``<solet>.postgres_state_management_plugin``; the item trusts only the Homebrew Pythons, so macOS asked the user for the
login password.  Both manager probes (the doctor's ``_keychain`` through ``RuntimeSeams.run_security`` and the credential
copy census through ``_read_keychain_attributes``) now go through ``keychain_metadata_probe.read_keychain_metadata``,
which refuses -- before any process -- when its own process is a test run.

Every case replaces ``subprocess.run`` with a recording stand-in BEFORE it calls anything, so a case that is red on the
base is red because the stand-in was called (or the module is missing), never because ``security`` ran.

- K1 ``run_security_metadata`` refuses in a test run and names the stubs; K2 the census reader refuses too, and an
  injected ``attribute_reader`` still answers; K3 the doctor does not turn the refusal into an "unknown" check;
- K4 ``SOLET_MANAGER_KEYCHAIN_PROBE=unqueryable`` answers OSError in a child process; K5 production is unchanged
  (the closed vector and the argument check); K6 the real CLI never imports ``unittest``;
- K7 only the probe module starts ``security``; K8 only ``manager_subprocess`` starts a solet-manager child, and it passes
  the variable; K9 importing the probe in a test run arms the variable, and the refusal still comes first.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
sys.path.insert(0, str(_SRC))
sys.path.insert(0, str(_TESTS))

from _step5_support import build_fixture, db_spy  # noqa: E402
from solet_manager import doctor_credential_copy_census as census  # noqa: E402
from solet_manager import existing_install_adapters as adapters  # noqa: E402
from solet_manager.errors import StateConflictError  # noqa: E402
from solet_manager.existing_install_doctor import run_doctor  # noqa: E402
from solet_manager.models import InstanceRecord  # noqa: E402

ENV_NAME = "SOLET_MANAGER_KEYCHAIN_PROBE"
SERVICE = "guard-smoke.postgres_state_management_plugin"
ACCOUNT = "db_password"
_CONSUMER = Path("plugins") / "default_knowledge_plugin" / "tools" / "_pg_credentials.py"
_SPAWNERS = frozenset({"run", "Popen", "call", "check_call", "check_output"})
_COUNT = {"checks": 0}


def _check(condition: object, label: str) -> None:
    _COUNT["checks"] += 1
    if not condition:
        raise AssertionError(label)


class _Recorder:
    """Stands in for ``subprocess.run``: a ``security`` argv is recorded and answered 44; anything else runs for real."""

    def __init__(self) -> None:
        self.calls: list[tuple[object, dict[str, Any]]] = []
        self._real = subprocess.run

    def __call__(self, args: Any, **kwargs: Any) -> Any:
        first = args[0] if isinstance(args, (list, tuple)) and args else args
        if Path(str(first)).name != "security":
            return self._real(args, **kwargs)
        self.calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 44, "", "")


@contextmanager
def _recording() -> Generator[_Recorder]:
    recorder = _Recorder()
    saved = subprocess.run
    subprocess.run = cast(Any, recorder)
    try:
        yield recorder
    finally:
        subprocess.run = saved


def _raised(action: Callable[[], object]) -> Exception | None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001 - the case inspects whatever the guard raised
        return exc
    return None


def _is_refusal(error: Exception | None) -> bool:
    return error is not None and type(error).__name__ == "KeychainProbeRefused" and type(error).__module__.endswith("keychain_metadata_probe")


class _Record:
    name = "guard-smoke"

    def __init__(self, target: Path) -> None:
        self.target = str(target)


def _target_with_consumer(root: Path) -> Path:
    consumer = root / _CONSUMER
    consumer.parent.mkdir(parents=True)
    consumer.write_text("# fixture: the offline reader this target ships\n", encoding="utf-8")
    return root


_PRELUDE = """
import json, subprocess, sys
calls = []
def stand_in(args, **kwargs):
    calls.append([list(args), kwargs.get("stdin") is subprocess.DEVNULL])
    return subprocess.CompletedProcess(args, 44, "", "")
subprocess.run = stand_in
"""


def _child(code: str, *, variable: str | None, argv: tuple[str, ...] = ()) -> dict[str, Any]:
    """A fresh interpreter with its own environment (PATH, PYTHONPATH and, when given, the variable): no unittest, no smoke ``__main__``."""
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(_SRC)}
    if variable is not None:
        env[ENV_NAME] = variable
    completed = subprocess.run((sys.executable, "-c", _PRELUDE + code, *argv), capture_output=True, text=True, env=env, check=False, timeout=120)
    _check(completed.returncode == 0, f"the child process failed ({completed.returncode}): {completed.stderr.strip()[-600:]}")
    payload: dict[str, Any] = json.loads(completed.stdout.strip().splitlines()[-1])
    return payload


def _k1() -> None:
    with _recording() as recorder:
        error = _raised(lambda: adapters.run_security_metadata(SERVICE, ACCOUNT))
    _check(recorder.calls == [], f"K1: the stand-in was called {len(recorder.calls)} time(s) -- the real security tool would have run")
    _check(_is_refusal(error), f"K1: run_security_metadata did not raise KeychainProbeRefused: {error!r}")
    assert error is not None
    _check(isinstance(error, RuntimeError) and not isinstance(error, (OSError, subprocess.SubprocessError, StateConflictError)), "K1: the refusal must not be a type the callers turn into 'unknown'")
    message = str(error)
    _check(SERVICE in message and "run_security" in message and "attribute_reader" in message, f"K1: the message must hold the service and name both stubs: {message}")


def _k2() -> None:
    with TemporaryDirectory() as temporary, _recording() as recorder:
        record = cast(InstanceRecord, _Record(_target_with_consumer(Path(temporary))))
        direct = _raised(lambda: census._read_keychain_attributes(SERVICE, ACCOUNT))
        through_census = _raised(lambda: census.collect_credential_copy_advisories(record))
        answered = census.collect_credential_copy_advisories(record, attribute_reader=lambda _service, _account: None)
    _check(recorder.calls == [], f"K2: the stand-in was called {len(recorder.calls)} time(s)")
    _check(_is_refusal(direct), f"K2: _read_keychain_attributes did not raise KeychainProbeRefused: {direct!r}")
    _check(_is_refusal(through_census), f"K2: the census turned the refusal into an answer: {through_census!r}")
    entry = answered[0]
    _check(isinstance(entry, dict) and entry["reason_code"] == "offline_credential_copy_absent", f"K2: an injected attribute_reader must answer as before: {entry}")


def _k3() -> None:
    with TemporaryDirectory() as temporary, db_spy():
        fixture = build_fixture(Path(temporary).resolve() / "doctor")
        seams = fixture.request.runtime_seams
        assert seams is not None
        request = replace(fixture.request, runtime_seams=replace(seams, run_security=adapters.run_security_metadata))
        with _recording() as recorder:
            error = _raised(lambda: run_doctor(request))
    _check(recorder.calls == [], f"K3: the stand-in was called {len(recorder.calls)} time(s)")
    _check(_is_refusal(error), f"K3: the doctor must let KeychainProbeRefused leave as the exception, not answer keychain_item_present: {error!r}")


def _k4() -> None:
    with TemporaryDirectory() as temporary:
        target = _target_with_consumer(Path(temporary))
        out = _child(
            f"""
from solet_manager.keychain_metadata_probe import read_keychain_metadata
from solet_manager.doctor_credential_copy_census import collect_credential_copy_advisories
class R:
    name = "guard-smoke"
    target = sys.argv[1]
try:
    read_keychain_metadata({SERVICE!r}, {ACCOUNT!r})
    error = None
except OSError as exc:
    error = str(exc)
entry = collect_credential_copy_advisories(R())[0]
print(json.dumps({{"error": error, "calls": calls, "status": entry["status"], "reason": entry["reason_code"]}}))
""",
            variable="unqueryable",
            argv=(str(target),),
        )
    _check(out["calls"] == [], f"K4: the stand-in was called: {out['calls']}")
    _check(out["error"] is not None and ENV_NAME in out["error"], f"K4: the OSError must name the variable: {out['error']}")
    _check((out["status"], out["reason"]) == ("unknown", "keychain_attributes_unreadable"), f"K4: the census must answer unknown/keychain_attributes_unreadable: {out}")


def _k5() -> None:
    out = _child(
        """
from solet_manager.errors import StateConflictError
from solet_manager.existing_install_adapters import run_security_metadata
run_security_metadata("guard-control.invalid", "db_password")
try:
    run_security_metadata("-guard", "db_password")
    refused = None
except StateConflictError as exc:
    refused = type(exc).__name__
print(json.dumps({"calls": calls, "refused": refused}))
""",
        variable=None,
    )
    expected = [["/usr/bin/security", "find-generic-password", "-s", "guard-control.invalid", "-a", "db_password"], True]
    _check(out["calls"] == [expected], f"K5: a production call must start exactly the closed vector with stdin DEVNULL: {out['calls']}")
    _check(out["refused"] == "StateConflictError", f"K5: a dash-leading service must still be refused: {out['refused']}")


def _k6() -> None:
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(_SRC)}
    code = "import solet_manager.cli, solet_manager.manager_cli, sys; print('unittest' in sys.modules)"
    completed = subprocess.run((sys.executable, "-c", code), capture_output=True, text=True, env=env, check=False, timeout=120)
    _check(completed.returncode == 0 and completed.stdout.strip() == "False", f"K6: the real CLI import closure must not load unittest: {completed.stdout!r} {completed.stderr.strip()[-400:]}")


def _spawn_calls(tree: ast.Module) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _SPAWNERS and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"]


def _strings(node: ast.AST) -> set[str]:
    return {item.value for item in ast.walk(node) if isinstance(item, ast.Constant) and isinstance(item.value, str)}


def _module_strings(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "text"`` constants, so a spawn vector that names its program through a constant resolves."""
    names: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            names.update({target.id: node.value.value for target in node.targets if isinstance(target, ast.Name)})
    return names


def _program_of(call: ast.Call, names: dict[str, str]) -> str | None:
    vector = call.args[0] if call.args else None
    first = vector.elts[0] if isinstance(vector, (ast.List, ast.Tuple)) and vector.elts else None
    if isinstance(first, ast.Constant):
        return first.value if isinstance(first.value, str) else None
    return names.get(first.id) if isinstance(first, ast.Name) else None


def _k7() -> None:
    found: list[str] = []
    for path in sorted((_SRC / "solet_manager").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = _module_strings(tree)
        found.extend(path.name for call in _spawn_calls(tree) if (_program_of(call, names) or "").endswith("security"))
    _check(found == ["keychain_metadata_probe.py"], f"K7: the one spawn site of the security tool must be keychain_metadata_probe.py, found {found}")


def _manager_child_spawns() -> tuple[list[str], list[str]]:
    """Test-helper spawns of a solet-manager child: (those that reach the probe, the ``--version`` ones that do not)."""
    reaching: list[str] = []
    allowed: list[str] = []
    for path in sorted(_TESTS.glob("*.py")):
        if path.name == Path(__file__).name:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owners = {id(inner): outer.name for outer in ast.walk(tree) if isinstance(outer, ast.FunctionDef) for inner in ast.walk(outer)}
        for call in _spawn_calls(tree):
            if not (_strings(call.args[0]) if call.args else set()) & {"solet-manager", "solet_manager.manager_cli", "solet_manager.cli"}:
                continue
            owner = f"{path.name}:{owners.get(id(call), '<module>')}"
            (allowed if "--version" in _strings(call) else reaching).append(owner)
    return reaching, allowed


def _manager_subprocess_stub() -> ast.expr | None:
    """The value ``manager_subprocess`` gives the probe variable in the environment it builds, or ``None``."""
    source = (_TESTS / "_step7_support.py").read_text(encoding="utf-8")
    function = next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.FunctionDef) and node.name == "manager_subprocess")
    keys = {(k.value if isinstance(k, ast.Constant) else getattr(k, "id", None)): v for d in ast.walk(function) if isinstance(d, ast.Dict) for k, v in zip(d.keys, d.values, strict=True) if k is not None}
    return keys.get(ENV_NAME) or keys.get("KEYCHAIN_PROBE_ENV")


def _k8() -> None:
    reaching, allowed = _manager_child_spawns()
    _check(reaching == ["_step7_support.py:manager_subprocess"], f"K8: manager_subprocess must be the only test helper that starts a solet-manager child (allowed --version calls: {allowed}); found {reaching}")
    value = _manager_subprocess_stub()
    _check(isinstance(value, ast.Constant) and value.value == "unqueryable", f"K8: manager_subprocess must put {ENV_NAME}=unqueryable in the child environment it builds")


def _k9() -> None:
    saved = os.environ.pop(ENV_NAME, None)
    try:
        probe = importlib.import_module("solet_manager.keychain_metadata_probe")
        os.environ.pop(ENV_NAME, None)
        importlib.reload(probe)
        _check(os.environ.get(ENV_NAME) == "unqueryable", f"K9: importing the probe in a test run must arm {ENV_NAME}=unqueryable: {os.environ.get(ENV_NAME)!r}")
        with _recording() as recorder:
            error = _raised(lambda: adapters.run_security_metadata(SERVICE, ACCOUNT))
        _check(recorder.calls == [] and _is_refusal(error), f"K9: with the variable armed the test-run refusal must still come first, not an OSError: {error!r}")
    finally:
        if saved is None:
            os.environ.pop(ENV_NAME, None)
        else:
            os.environ[ENV_NAME] = saved


def main() -> int:
    failures: list[str] = []
    for case in (_k1, _k2, _k3, _k4, _k5, _k6, _k7, _k8, _k9):
        try:
            case()
        except Exception as exc:  # noqa: BLE001 - every case is reported, not only the first red
            failures.append(f"{case.__name__.strip('_').upper()} FAILED: {type(exc).__name__}: {exc}")
    for line in failures:
        print(line)
    if failures:
        return 1
    print(f"keychain_probe_guard_smoke OK: {_COUNT['checks']} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
