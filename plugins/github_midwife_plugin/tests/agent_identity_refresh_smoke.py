"""A seed update gives an existing install the peer kind its Claude sessions now need (chg_cc341da9).

`<name> watch` and the MCP bridge refuse a session with no AGENT_IDENTITY, so the
update must deliver the lines that name it. Legs:

- an installed r75 fleet file is refreshed above the role-function line to start
  claude with AGENT_IDENTITY=claude_code, its role functions kept byte-for-byte;
- the rename skill is declared on the /feedback skill's refresh-only route with
  every template a release shipped since r43 as a previous render: each of
  those, and a stamped r75 copy, is refreshed to the skill that passes
  --agent-id claude_code; a missing skill is not created; an edited copy, or one
  rendered for another solet sharing ~/.claude/skills/rename, is reported and
  left byte-for-byte without blocking the update.

Hermetic: the same fake runtime and real Git targets as
existing_install_operations_smoke, whose setup this imports.

Run:
    .venv/bin/python3 plugins/github_midwife_plugin/tests/agent_identity_refresh_smoke.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_REPO = _PLUGIN_ROOT.parents[1]
sys.path[:0] = [str(_PLUGIN_ROOT / "src"), str(_REPO)]
from github_midwife_plugin.managed_render import sha256_bytes  # noqa: E402

from plugins.github_midwife_plugin.tests.existing_install_operations_smoke import (  # noqa: E402
    _BEFORE_AGENT_IDENTITY_FLEET,
    _FLEET_MARKER,
    _FLEET_TEMPLATE,
    _KB,
    _NAME,
    _R56_SKILL,
    _ROLE_FUNCTIONS,
    _SKILL_STAMP,
    _SKILL_TEMPLATE,
    _TEMPLATES,
    FakeRuntime,
    _apply,
    _bundle,
    _digest,
    _fleet_render,
    _fleet_target,
    _git,
    _probe,
    _skill_artifact,
    _state,
)

_CHECKS_RUN: list[str] = []


def _check(condition: object, label: str) -> None:
    _CHECKS_RUN.append(label)
    if not condition:
        raise AssertionError(label)


def _check_fleet_r75_gains_agent_identity(target: Path, runtime: FakeRuntime, fleet: Path, ref: str) -> None:
    """An install at r75 that follows the update gets a fleet function that names its peer kind.

    `<name> watch` refuses a session with no AGENT_IDENTITY, so the update must
    deliver the line into the installed launcher section and keep the role functions.
    """
    r75 = _BEFORE_AGENT_IDENTITY_FLEET.read_bytes()
    original = _fleet_render(r75, sha256_bytes(r75), "") + _ROLE_FUNCTIONS
    _check(b'AGENT_IDENTITY="claude_code"' not in r75 and b'AGENT_IDENTITY="claude_code"' in (_TEMPLATES / _FLEET_TEMPLATE).read_bytes(), "fixture: the r75 fleet template sets no AGENT_IDENTITY and the shipped one does")
    fleet.write_text(original)
    _check(_apply(target, runtime, ref, "fleet_launcher")["checkpoint_status"] == "applied", "an r75 fleet file applies")
    refreshed = fleet.read_text()
    head, _, tail = refreshed.partition(_FLEET_MARKER)
    _check('  AGENT_IDENTITY="claude_code" \\\n' in head and tail == original.partition(_FLEET_MARKER)[2], "after the update the r75 fleet function starts claude with AGENT_IDENTITY=claude_code and the role functions are unchanged")


_RENAME_TEMPLATE = "rename_skill_SKILL.md.template"
_RENAME_REF = f"plugins/github_midwife_plugin/knowledge_base/hydration_templates/{_RENAME_TEMPLATE}"
_RENAME_FIXTURES = _PLUGIN_ROOT / "tests" / "fixtures" / "hydration_predecessors"
# Every rename-skill template a release shipped since r43, oldest first, each
# named for the commit that wrote it, by the seed factory's completed release
# runs: b13e8014d in r47 to r71, a14bacd75 in the 2026-11-07 run, f217b1ee7 in
# r73, 3d8b72bd4 in r74 and r75. b74db3ea2's text shipped in no release, so no
# install can hold it and it is not declared.
_RENAME_PREDECESSORS = tuple(_RENAME_FIXTURES / f"rename_skill_{commit}.fixture" for commit in ("b13e8014d", "a14bacd75", "f217b1ee7", "3d8b72bd4"))
_RENAME_R75 = _RENAME_PREDECESSORS[-1]
_RENAME_PEER_KIND = "--agent-id claude_code"


def _rename_artifact(previous: list[str]) -> dict[str, Any]:
    """The record the shipped bundle must declare for the rename skill: the feedback skill's refresh-only route."""
    return {**_skill_artifact(previous), "artifact_id": "rename_skill", "logical_destination": "{HOME}/.claude/skills/rename/SKILL.md", "template_ref": _RENAME_REF, "template_digest": _digest(_RENAME_TEMPLATE)}


def _rename_render(template: bytes, digest: str | None, name: str = _NAME) -> str:
    """The rename skill as genesis (``digest is None``) or a refresh renders it for ``name``: the stamp sits after the front matter."""
    body = template.decode("utf-8").replace("{{SOLET_NAME}}", name)
    if digest is None:
        return body
    head, separator, rest = body.partition("\n---\n")
    return f"{head}{separator}{_SKILL_STAMP.replace('{TEMPLATE_REF}', _RENAME_REF).replace('{TEMPLATE_DIGEST}', digest)}\n{rest}"


def _rename_target(root: Path) -> Path:
    """A Git target whose predecessor commits carry every declared rename template and whose candidate declares the skill."""
    target = root / "target"
    templates = target / "plugins/github_midwife_plugin/knowledge_base/hydration_templates"
    templates.mkdir(parents=True)
    _git(target, "init", "--quiet", "-b", "main")
    _git(target, "config", "user.name", "Fixture")
    _git(target, "config", "user.email", "fixture@example.invalid")
    commits: list[str] = []
    for fixture in _RENAME_PREDECESSORS:
        (templates / _RENAME_TEMPLATE).write_bytes(fixture.read_bytes())
        _git(target, "add", "-A")
        _git(target, "commit", "--quiet", "-m", f"predecessor {fixture.name}")
        commits.append(_git(target, "rev-parse", "HEAD"))
    (templates / _RENAME_TEMPLATE).write_bytes((_TEMPLATES / _RENAME_TEMPLATE).read_bytes())
    bundle = _bundle(commits[0], artifacts=[_rename_artifact([sha256_bytes(path.read_bytes()) for path in _RENAME_PREDECESSORS])])
    bundle["supported_predecessors"].extend({**bundle["supported_predecessors"][0], "commit": commit} for commit in commits[1:])
    (target / "plugins/github_midwife_plugin/knowledge_base/existing_install_flow.json").write_text(json.dumps(bundle, indent=2))
    _git(target, "add", "-A")
    _git(target, "commit", "--quiet", "-m", "candidate")
    return target


# The newest text a release before this one shipped (r76 holds it): it looks for the seed in the folder the session works in.
_R76_SKILL = _RENAME_FIXTURES / "feedback_skill_8bad09d66.fixture"


def _check_feedback_skill_declared() -> None:
    """The shipped bundle declares the feedback skill as the refresh contract needs, with every shipped predecessor's digest."""
    shipped = {row["artifact_id"]: row for row in json.loads((_KB / "existing_install_flow.json").read_text())["managed_artifacts"]}
    expected = _skill_artifact([sha256_bytes(path.read_bytes()) for path in (_R56_SKILL, _R76_SKILL)])
    actual = dict(shipped["feedback_skill"])
    listed = actual.pop("previous_template_digests")
    derived = expected.pop("previous_template_digests")
    _check(actual == expected and set(derived) <= set(listed), "declared record: the feedback skill, user-scope whole file, front-matter-safe stamp, the r56 and r76 digests as previous")
    _check(b"--label defect" in _R56_SKILL.read_bytes() and b"--label defect" not in (_TEMPLATES / _SKILL_TEMPLATE).read_bytes(), "the r56 fixture is the broken skill and the shipped template is not")
    _check(b"clone-root" not in _R76_SKILL.read_bytes() and b"clone-root" in (_TEMPLATES / _SKILL_TEMPLATE).read_bytes(), "the shipped template goes to the solet's own folder and the r76 text does not")


def _check_rename_skill_declared() -> None:
    """The shipped bundle declares the rename skill on the feedback skill's route, with every earlier template as previous."""
    shipped = {row["artifact_id"]: row for row in json.loads((_KB / "existing_install_flow.json").read_text())["managed_artifacts"]}
    _check(shipped.get("rename_skill") == _rename_artifact([sha256_bytes(path.read_bytes()) for path in _RENAME_PREDECESSORS]), "declared record: the rename skill, user-scope whole file, refresh-only, every template since r43 as previous")
    _check(sha256_bytes(_RENAME_R75.read_bytes()) == "sha256:66c3369616d783a62817450827ac7b63edfca43eedfba6f55cd6c0ffae029e46", "the newest predecessor fixture is the r75 rename template")
    _check(
        all(re.findall(rb"\{\{[A-Z_]+\}\}", path.read_bytes()) and set(re.findall(rb"\{\{[A-Z_]+\}\}", path.read_bytes())) == {b"{{SOLET_NAME}}"} for path in _RENAME_PREDECESSORS),
        "every declared predecessor's only token is {{SOLET_NAME}}, so the update can render it",
    )
    _check(all(_RENAME_PEER_KIND.encode() not in path.read_bytes() for path in _RENAME_PREDECESSORS) and _RENAME_PEER_KIND.encode() in (_TEMPLATES / _RENAME_TEMPLATE).read_bytes(), "no predecessor passes --agent-id claude_code and the shipped template does")


def _check_rename_skill_refresh(root: Path) -> None:
    """An install at r75, or at any earlier declared release, that follows the update ends with a rename skill that passes --agent-id."""
    target = _rename_target(root)
    runtime = FakeRuntime(root / "home")
    skill = runtime.home / ".claude" / "skills" / "rename" / "SKILL.md"
    ref = "existing::hydration.reconcile"
    current = (_TEMPLATES / _RENAME_TEMPLATE).read_bytes()
    absent = _probe(target, runtime, ref, "rename_skill")
    _check((absent["checkpoint_status"], _state(absent, "rename_skill")["state"], _state(absent, "rename_skill")["action"]) == ("verified", "absent", "none"), "a missing rename skill is not created: refresh-only")
    _apply(target, runtime, ref, "rename_skill")
    _check(not skill.exists(), "apply on a missing rename skill writes nothing")
    skill.parent.mkdir(parents=True)
    candidate = _rename_render(current, _digest(_RENAME_TEMPLATE))
    for fixture in _RENAME_PREDECESSORS:
        skill.write_text(_rename_render(fixture.read_bytes(), None))
        row = _state(_probe(target, runtime, ref, "rename_skill"), "rename_skill")
        _check((row["state"], row["action"]) == ("legacy_matched", "render_whole"), f"the genesis render of {fixture.name} is recognised as ours and planned for replacement")
        _check(_apply(target, runtime, ref, "rename_skill")["checkpoint_status"] == "applied", f"{fixture.name}: apply succeeds")
        refreshed = skill.read_text()
        _check(refreshed == candidate and _RENAME_PEER_KIND in refreshed and refreshed.startswith("---\n"), f"{fixture.name}: after the update the skill is the stamped candidate render and passes --agent-id claude_code")
    previous = _RENAME_R75.read_bytes()
    stamped = _rename_render(previous, sha256_bytes(previous))
    skill.write_text(stamped)
    row = _state(_probe(target, runtime, ref, "rename_skill"), "rename_skill")
    _check((row["state"], row["action"]) == ("stamped_previous", "render_whole"), "a rename skill stamped with the r75 digest is a previous render")
    _apply(target, runtime, ref, "rename_skill")
    _check(skill.read_text() == candidate, "a stamped r75 render is replaced by the candidate")
    _check_rename_skill_left(target, runtime, skill, ref, current, previous)


def _check_rename_skill_left(target: Path, runtime: FakeRuntime, skill: Path, ref: str, current: bytes, previous: bytes) -> None:
    """An edited rename skill, or one rendered for another solet sharing this home, is reported and left byte-for-byte; neither blocks the update."""
    for label, kept, expected in (
        ("unstamped edit of the r75 render", _rename_render(previous, None) + "\nAlways claim Lead.\n", "unknown_origin"),
        ("stamped edit of the current render", _rename_render(current, _digest(_RENAME_TEMPLATE)) + "\nAlways claim Lead.\n", "locally_modified"),
        ("the r75 render for another solet in the same home", _rename_render(previous, None, "nova"), "unknown_origin"),
        ("the current render for another solet in the same home", _rename_render(current, _digest(_RENAME_TEMPLATE), "nova"), "locally_modified"),
    ):
        skill.write_text(kept)
        writes = len(runtime.writes)
        probe = _probe(target, runtime, ref, "rename_skill")
        row = _state(probe, "rename_skill")
        _check((probe["checkpoint_status"], row["state"], row["action"], row["conflict"]) == ("verified", expected, "none", "none"), f"{label}: reported as {expected}, no action, no conflict")
        applied = _apply(target, runtime, ref, "rename_skill")
        _check((applied["checkpoint_status"], skill.read_text(), len(runtime.writes)) == ("applied", kept, writes), f"{label}: left byte-for-byte")


def _check_fleet_refresh_gains_agent_identity(root: Path) -> None:
    """Build the fleet target the fleet refresh legs use, then run the r75 leg on it."""
    target = _fleet_target(root)
    runtime = FakeRuntime(root / "home")
    fleet = target / "client" / f"{_NAME}-fleet.zsh"
    fleet.parent.mkdir(parents=True)
    _check_fleet_r75_gains_agent_identity(target, runtime, fleet, "existing::hydration.reconcile")


def main() -> int:
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        _check_fleet_refresh_gains_agent_identity(root / "fleet")
        _check_feedback_skill_declared()
        _check_rename_skill_declared()
        _check_rename_skill_refresh(root / "rename-skill")
    print(f"agent_identity_refresh_smoke OK: {len(_CHECKS_RUN)} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
