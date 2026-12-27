"""The ``bind`` cases of ``plugin_transition_smoke``, which runs them: only a missing binding of a listed plugin is added."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from plugin_transition_smoke import _BIND, _DEPLOY, _DEPLOY_PLUGIN, _EMBED, _INFER, FakeRuntime, World, _all_states, _bindings, _check, _roster, _run, _snapshot, _states, _target


def _bind_row(result: dict[str, Any]) -> tuple[str, str]:
    """The ``bind`` transition's state and owner sentence."""
    [summary] = [item["summary"] for item in result["evidence"] if item["id"] == f"plugin_transition.{_BIND}"]
    return _all_states(result)[_BIND], summary


def _migrated_without_deploy_binding(root: Path, world: World) -> Path:
    """A macos-bizops solet with both model transitions done, the deploy plugin listed and its service unbound."""
    target = _target(root, "macos-bizops", world)
    manifest = target / "profile/config/manifest.yaml"
    manifest.write_text(manifest.read_text().replace("- openai_embeddings_plugin\n", "- coreai_embeddings_plugin\n").replace("- default_inference_plugin\n", "- macos_inference_plugin\n"))
    bindings = _bindings(target)
    bindings.update({"embedding_service": "coreai_embeddings_plugin", "inference_service": "macos_inference_plugin"})
    del bindings[_DEPLOY]
    (target / "profile/config/service_bindings.json").write_text(json.dumps(bindings, indent=2) + "\n")
    _check(_DEPLOY_PLUGIN in _roster(target), "fixture: the deploy plugin is listed")
    return target


def _check_bind_missing_entry(root: Path) -> None:
    world = World()
    world.asset_present = True
    target = _migrated_without_deploy_binding(root, world)
    runtime = FakeRuntime(root / "home", world)
    before, bindings = _snapshot(target), _bindings(target)
    probe = _run(target, runtime)
    state, sentence = _bind_row(probe)
    _check(probe["checkpoint_status"] == "pending" and state == "eligible" and _states(probe) == {_EMBED: "done", _INFER: "done"}, f"missing deploy binding: eligible, the models done ({state})")
    [action] = probe["planned_actions"]
    _check(action["id"] == f"plugin_transition.{_BIND}.binding" and action["target"] == str(target / "profile/config/service_bindings.json"), "the preview names the one binding write")
    _check("will be connected" in sentence and "LM Studio" not in sentence, f"sentence before: {sentence!r}")
    _check(_snapshot(target) == before, "probe writes nothing")
    _check(_run(target, runtime, phase="apply", purpose=None)["checkpoint_status"] == "applied", "the bind applies")
    _check(_bindings(target) == {**bindings, _DEPLOY: _DEPLOY_PLUGIN}, "exactly the one entry is added")
    _check_bind_wrote_only_the_binding(target, runtime, before)
    _check_bind_second_run(target, runtime)


def _check_bind_wrote_only_the_binding(target: Path, runtime: FakeRuntime, before: dict[str, bytes]) -> None:
    changed = {path for path, content in _snapshot(target).items() if before.get(path) != content}
    _check(changed == {"profile/config/service_bindings.json"} and len(runtime.writes) == 1 and not [c for c in runtime.commands if c[1:3] == ("-I", "-c")], "no other file, no child process")


def _check_bind_second_run(target: Path, runtime: FakeRuntime) -> None:
    post = _run(target, runtime, purpose="post_apply")
    state, sentence = _bind_row(post)
    _check(post["checkpoint_status"] == "verified" and state == "done" and not post["planned_actions"], "a second run finds nothing to do")
    _check("is connected" in sentence and "LM Studio" not in sentence, f"sentence after: {sentence!r}")
    _check(_run(target, runtime, phase="apply", purpose=None)["checkpoint_status"] == "applied" and len(runtime.writes) == 1, "a repeat apply writes nothing")


def _check_bind_leaves_the_owner_choice(root: Path) -> None:
    for case, expected in (("another plugin", "done"), ("not listed", "not_applicable")):
        world = World()
        world.asset_present = True
        target = _migrated_without_deploy_binding(root, world)
        if case == "another plugin":
            (target / "profile/config/service_bindings.json").write_text(json.dumps({**_bindings(target), _DEPLOY: "my_deploy_plugin"}, indent=2) + "\n")
        else:
            manifest = target / "profile/config/manifest.yaml"
            manifest.write_text(manifest.read_text().replace(f"- {_DEPLOY_PLUGIN}\n", ""))
            _check(_DEPLOY_PLUGIN not in _roster(target), "fixture: the deploy plugin is not listed")
        runtime = FakeRuntime(root / "home", world)
        before = _snapshot(target)
        probe = _run(target, runtime)
        state, sentence = _bind_row(probe)
        _check(probe["checkpoint_status"] == "verified" and state == expected and not probe["planned_actions"], f"{case}: {expected}, no action ({state})")
        _check(("my_deploy_plugin" in sentence if case == "another plugin" else "does not use" in sentence) and "LM Studio" not in sentence, f"{case}: {sentence!r}")
        _check(_run(target, runtime, phase="apply", purpose=None)["checkpoint_status"] == "applied" and _snapshot(target) == before and not runtime.writes, f"{case}: nothing written")


def _check_bind_needs_no_profile(root: Path) -> None:
    world = World()
    world.asset_present = True
    target = _target(root, "macos-bizops", world)
    manifest = target / "profile/config/manifest.yaml"
    manifest.write_text("\n".join("profile_name: local" if line.startswith("profile_name:") else line for line in manifest.read_text().splitlines()) + "\n")
    bindings = _bindings(target)
    del bindings[_DEPLOY]
    (target / "profile/config/service_bindings.json").write_text(json.dumps(bindings, indent=2) + "\n")
    runtime = FakeRuntime(root / "home", world)
    probe = _run(target, runtime)
    _check(_states(probe) == {_EMBED: "conflict", _INFER: "conflict"} and _bind_row(probe)[0] == "eligible", "unidentified profile: the models refused, the bind eligible")
    applied = _run(target, runtime, phase="apply", purpose=None)
    _check(applied["checkpoint_status"] == "pending" and _bindings(target) == {**bindings, _DEPLOY: _DEPLOY_PLUGIN}, "unidentified profile: the entry is added, the result pending")


def run_bind_cases(root: Path) -> None:
    _check_bind_missing_entry(root)
    _check_bind_leaves_the_owner_choice(root)
    _check_bind_needs_no_profile(root)
