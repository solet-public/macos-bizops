#!/usr/bin/env python3
"""Hermetic contract test for the generated Claude launcher and its renewal at an update.

The launcher runs with stand-in ``claude`` and ``<name>`` programs. The update
cases run the shipped launcher artifact rows through the real adapter against a
Git target whose history holds the earlier templates.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

sys.dont_write_bytecode = True

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_REPO = _PLUGIN_ROOT.parents[1]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(_PLUGIN_ROOT / "src"), str(_REPO)]

from controller_setting_retirement_smoke import _before_watcher, _legacy_controller_template  # noqa: E402
from existing_install_operations_smoke import _bundle, _git, _request, _state  # noqa: E402
from github_midwife_plugin.existing_install_operations import _retire_controller_assignments  # noqa: E402
from github_midwife_plugin.managed_render import sha256_bytes  # noqa: E402
from github_midwife_plugin.setup_adapter import dispatch_request  # noqa: E402

from plugins.github_midwife_plugin.tests.installation_hook_ownership_smoke import FakeRuntime  # noqa: E402

_TEMPLATES = _PLUGIN_ROOT / "knowledge_base" / "hydration_templates"
_TEMPLATE_REF = "plugins/github_midwife_plugin/knowledge_base/hydration_templates"
_LAUNCHERS = (
    ("retired_controller_claude_launcher", "claude_launcher.template", "claude-iris"),
    ("retired_controller_codex_launcher", "codex_launcher.template", "codex-iris"),
)
_INSTANCE_ID = re.compile(r"agi-[0-9a-f]{32}")
_CHECKS: list[str] = []

_WATCHER = """#!/bin/zsh
print -r -- "$@" >"$WATCH_MARKER"
print -r -- "session=$AGENT_SESSION_ID" >>"$WATCH_MARKER"
print -r -- "instance=$AGENT_INSTANCE_ID" >>"$WATCH_MARKER"
print -r -- "pid=$$" >>"$WATCH_MARKER"
case "$WATCH_MODE" in
  arm) print -r -- '{"watch": "armed"}' ;;
  silent) exec sleep 60 ;;
  *) print -u2 -- 'synthetic watcher refusal'; exit 7 ;;
esac
"""

_CLAUDE = """#!/bin/zsh
print -r -- "argv=$*" >"$CLAUDE_MARKER"
for name in SOLET_NAME AGENT_IDENTITY AGENT_SESSION_LABEL AGENT_SESSION_ID AGENT_INSTANCE_ID AGENT_WAKE_CLI SHELL; do
  print -r -- "$name=${(P)name}" >>"$CLAUDE_MARKER"
done
"""


def _check(condition: object, label: str) -> None:
    _CHECKS.append(label)
    if not condition:
        raise AssertionError(label)


def _values(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)


def _launch(work: Path, *args: str, watch_mode: str = "arm", transport: str | None = None) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    bin_dir = work / "bin"
    bin_dir.mkdir(parents=True)
    body = (_TEMPLATES / "claude_launcher.template").read_text(encoding="utf-8")
    for token, value in {"{{SOLET_NAME}}": "iris", "{{CLONE_DIR_ZSH}}": f"'{work}'", "{{CLONE_DIR}}": str(work)}.items():
        body = body.replace(token, value)
    for path, text in ((work / "claude-iris", body), (bin_dir / "iris", _WATCHER), (bin_dir / "claude", _CLAUDE)):
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_") and key != "FLEET_TRANSPORT"}
    watch_marker, claude_marker = work / "watch.marker", work / "claude.marker"
    env.update(
        {
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "HOME": str(work),
            "XDG_RUNTIME_DIR": str(work / "runtime"),
            "WATCH_MARKER": str(watch_marker),
            "WATCH_MODE": watch_mode,
            "CLAUDE_MARKER": str(claude_marker),
            "AGENT_INSTANCE_ID": "agi-inherited",
        }
    )
    if transport is not None:
        env["FLEET_TRANSPORT"] = transport
    proc = subprocess.run((str(work / "claude-iris"), *args), cwd=work, env=env, capture_output=True, text=True, timeout=40, check=False)  # noqa: S603
    return proc, watch_marker, claude_marker


def _check_named_and_unnamed(root: Path) -> None:
    ids: list[str] = []
    for index, args in enumerate((("Lead",), ())):
        proc, watch_marker, claude_marker = _launch(root / f"Folder{index}", *args)
        _check(proc.returncode == 0 and watch_marker.is_file() and claude_marker.is_file(), f"the watcher and claude both start: {proc.stderr}")
        argv = watch_marker.read_text(encoding="utf-8").splitlines()[0].split()
        watch, claude = _values(watch_marker), _values(claude_marker)
        claim = ["--role", "Lead"] if args else ["--no-claim"]
        _check(argv[: len(claim) + 1] == ["watch", *claim] and "--exit-with-parent" in argv, f"claim arguments: {argv}")
        _check("will not wake" not in proc.stderr and "not answering" not in proc.stderr, "an armed watcher is silent")
        _check(_INSTANCE_ID.fullmatch(claude["AGENT_INSTANCE_ID"]), f"a fresh instance id: {claude['AGENT_INSTANCE_ID']!r}")
        _check(watch["instance"] == claude["AGENT_INSTANCE_ID"] and watch["session"] == claude["AGENT_SESSION_ID"], "watcher and claude share the identity")
        _check((claude["AGENT_IDENTITY"], claude["SOLET_NAME"], claude["AGENT_WAKE_CLI"], claude["SHELL"]) == ("claude_code", "iris", "iris", "/bin/bash"), "claude receives the values")
        ids.append(claude["AGENT_INSTANCE_ID"])
    _check(ids[0] != ids[1], "each start mints its own instance id")


def _check_watcher_failures(root: Path) -> None:
    proc, _watch, claude_marker = _launch(root / "other", "Lead", transport="mcp")
    _check(proc.returncode == 0 and claude_marker.is_file() and not _watch.exists(), "another transport starts no watcher")
    proc, _watch, claude_marker = _launch(root / "stopped", "Lead", watch_mode="fail")
    _check(proc.returncode == 0 and claude_marker.is_file(), "a stopped watcher still starts claude")
    _check("messages will not wake this session" in proc.stderr and "synthetic watcher refusal" in proc.stderr, f"stopped watcher is said with its log: {proc.stderr}")
    proc, watch_marker, claude_marker = _launch(root / "silent", "Lead", watch_mode="silent")
    pid = int(_values(watch_marker)["pid"])
    try:
        _check(proc.returncode == 0 and claude_marker.is_file(), "a solet that does not answer still starts claude")
        _check("iris is not answering yet" in proc.stderr, f"the silence is said: {proc.stderr}")
        os.kill(pid, 0)
        _check(True, "the watcher is left running")
    finally:
        os.kill(pid, signal.SIGTERM)


def _render(template: bytes, root: Path, *, stamp_name: str | None) -> str:
    body = template.decode("utf-8").replace("{{SOLET_NAME}}", "iris").replace("{{CLONE_DIR_ZSH}}", f"'{root}'").replace("{{CLONE_DIR}}", str(root))
    if stamp_name is None:
        return body
    shebang, rest = body.split("\n", 1)
    return f"{shebang}\n# rendered-from: {_TEMPLATE_REF}/{stamp_name}@{sha256_bytes(template)}\n{rest}"


def _update_target(root: Path) -> Path:
    """A candidate tree whose history holds the oldest and the outgoing launcher templates."""
    target = root / "target"
    templates = target / _TEMPLATE_REF
    templates.mkdir(parents=True)
    _git(target, "init", "--quiet", "-b", "main")
    _git(target, "config", "user.name", "Fixture")
    _git(target, "config", "user.email", "fixture@example.invalid")
    commits: list[str] = []
    for older in (_legacy_controller_template, lambda name: _before_watcher(name, (_TEMPLATES / name).read_bytes())):
        for _artifact, name, _file in _LAUNCHERS:
            (templates / name).write_bytes(older(name))
        _git(target, "add", "-A")
        _git(target, "commit", "--quiet", "-m", "predecessor")
        commits.append(_git(target, "rev-parse", "HEAD"))
    for _artifact, name, _file in _LAUNCHERS:
        (templates / name).write_bytes((_TEMPLATES / name).read_bytes())
    shipped = json.loads((_PLUGIN_ROOT / "knowledge_base/existing_install_flow.json").read_text(encoding="utf-8"))
    rows = [row for row in shipped["managed_artifacts"] if row["artifact_id"] in {item[0] for item in _LAUNCHERS}]
    bundle = _bundle(commits[0], artifacts=rows)
    bundle["supported_predecessors"].append({**bundle["supported_predecessors"][0], "commit": commits[1]})
    (target / "plugins/github_midwife_plugin/knowledge_base/existing_install_flow.json").write_text(json.dumps(bundle), encoding="utf-8")
    _git(target, "add", "-A")
    _git(target, "commit", "--quiet", "-m", "candidate")
    return target


def _run(target: Path, runtime: FakeRuntime, artifact: str, destination: Path, phase: str) -> dict[str, Any]:
    inputs = {"artifact_ids": [artifact], "planned_destinations": [f"{artifact}={destination}"]}
    purpose = "pre_apply" if phase == "probe" else None
    return dispatch_request(_request(target, "existing::hydration.reconcile", phase=phase, purpose=purpose, inputs=inputs), runtime)


def _check_update(root: Path) -> None:
    target = _update_target(root)
    runtime = FakeRuntime(root / "home")
    for artifact, name, file_name in _LAUNCHERS:
        launcher = target / "client" / "bin" / file_name
        launcher.parent.mkdir(parents=True, exist_ok=True)
        current = (_TEMPLATES / name).read_bytes()
        outgoing = _before_watcher(name, current)
        renewed = _render(current, target, stamp_name=name)
        cleared = _retire_controller_assignments(_render(_legacy_controller_template(name), target, stamp_name=name))
        _check("unset GIT_CONTROLLER_NAME" in cleared and "GIT_CONTROLLER_NAME=" not in cleared, f"{name}: fixture has had its controller line taken out")
        for label, installed in (
            ("stamped", _render(outgoing, target, stamp_name=name)),
            ("unstamped", _render(outgoing, target, stamp_name=None)),
            ("controller line taken out", cleared),
        ):
            launcher.write_text(installed, encoding="utf-8")
            launcher.chmod(0o750)
            row = _state(_run(target, runtime, artifact, launcher, "probe"), artifact)
            _check(row["action"] == "render_whole" and launcher.read_text(encoding="utf-8") == installed, f"{name} {label}: planned, probe writes nothing: {row}")
            _run(target, runtime, artifact, launcher, "apply")
            _check(launcher.read_text(encoding="utf-8") == renewed, f"{name} {label}: an unedited earlier render is replaced")
            _check(launcher.stat().st_mode & 0o777 == 0o750, f"{name} {label}: the mode is kept")
            again = _state(_run(target, runtime, artifact, launcher, "probe"), artifact)
            _check((again["state"], again["action"]) == ("verified", "none"), f"{name} {label}: a second look changes nothing: {again}")
        edited = _render(outgoing, target, stamp_name=name) + "# the owner's line\n"
        launcher.write_text(edited, encoding="utf-8")
        row = _state(_run(target, runtime, artifact, launcher, "probe"), artifact)
        _run(target, runtime, artifact, launcher, "apply")
        _check(row["action"] == "none" and launcher.read_text(encoding="utf-8") == edited, f"{name}: an edited launcher is left: {row}")


def main() -> int:
    with TemporaryDirectory(prefix="claude-hydration-launcher-") as raw:
        root = Path(raw).resolve()
        _check_named_and_unnamed(root)
        _check_watcher_failures(root)
        _check_update(root / "update")
    print(f"claude_hydration_launcher_smoke OK: {len(_CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
