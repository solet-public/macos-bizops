"""LM Studio is offered only where the Mac already has it, and is never recommended (chg_467d33f2, prb_8ee21d00).

Drives the real Manager plan builder and the real wizard prompt renderer
(``static_decision_prompts``) over the shipped create-flow contract, with the host
measurement replaced by a fixed macOS 26, macOS 27 and macOS 27 without the Apple
model reading, each with and without LM Studio:

* without ``lms`` neither prompt lists ``lm_studio``, and an explicit
  ``--decision <decision>=lm_studio`` is refused with the reason and what to do;
* with ``lms`` it is offered, ranked past the recommendations, never a default,
  and an explicit choice is accepted;
* a recorded ``lm_studio`` answer plans in both cases, also when the same
  ``--decision`` is passed again;
* a macOS 27 Mac without the Apple model is recommended llama.cpp;
* ``lm_studio_cli_present`` accepts only an executable, non-symlink ``lms``.

Offline: no host command runs.  ``--contracts <dir>`` runs it against another contract
bundle.  Run from the repository root with
``.venv/bin/python3 solet_cli/tests/lm_studio_inference_not_recommended_wizard_smoke.py``.
"""

from __future__ import annotations

# ruff: noqa: E402
import argparse
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT / "solet_cli" / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "solet_cli" / "src"))

from solet_manager import host_option_binding
from solet_manager.config import CreateConfig
from solet_manager.contracts import ContractBundle
from solet_manager.decision_resolution import static_decision_prompts
from solet_manager.errors import ContractError
from solet_manager.host_platform import HostPlatform, ModelAvailability, lm_studio_cli_present
from solet_manager.models import JsonValue
from solet_manager.plan_builder import SetupPlan, build_setup_plan
from solet_manager.release_lock import SeedLock

_KB = _ROOT / "plugins" / "github_midwife_plugin" / "knowledge_base"
_REVISION = "a" * 40
_UNAVAILABLE = ModelAvailability(False, "DEVICE_NOT_ELIGIBLE")
_HOSTS = (
    ("macOS 26", HostPlatform("26.4", "arm64"), "llama_cpp", "llama_cpp"),
    ("macOS 27", HostPlatform("27.0", "arm64", ModelAvailability(True, "AVAILABLE")), "apple_foundation_models", "coreai"),
    ("macOS 27 without the Apple model", HostPlatform("27.0", "arm64", _UNAVAILABLE), "llama_cpp", "coreai"),
)
_DECISIONS = ("embeddings_implementation", "inference_implementation")
_CHECKS: list[str] = []


def _check(label: str, condition: bool, detail: object = "") -> None:
    if not condition:
        raise AssertionError(f"FAIL: {label}: {detail}")
    _CHECKS.append(label)


def _seed(profile: str = "macos-bizops") -> SeedLock:
    return SeedLock(
        repository="example/seed",
        release_tag="v1.0.0",
        commit=_REVISION,
        tree_hash="b" * 40,
        archive_sha256="c" * 64,
        profile=profile,
    )


def _reader(host: HostPlatform) -> Callable[[], HostPlatform]:
    return lambda: host


def _plan(
    bundle: ContractBundle,
    host: HostPlatform,
    selections: dict[str, JsonValue] | None = None,
    *,
    recorded: dict[str, JsonValue] | None = None,
    profile: str = "macos-bizops",
) -> SetupPlan:
    with patch.object(host_option_binding, "read_host_platform", _reader(host)):
        return build_setup_plan(
            bundle=bundle,
            config=CreateConfig(name="wizard", target=Path("/tmp/wizard"), autostart=True),
            seed=_seed(profile),
            journal_path=Path("/tmp/wizard.json"),
            prospective_consents=True,
            decision_selections=selections,
            recorded_answers=None if recorded is None else {"decisions": recorded, "public_inputs": {}, "resolution_evidence": []},
            operation_stage_ids={"genesis"},
        )


def _candidates(bundle: ContractBundle, host: HostPlatform, plan: SetupPlan, decision_id: str) -> list[str]:
    with patch.object(host_option_binding, "read_host_platform", _reader(host)):
        prompts = static_decision_prompts(bundle, plan)
    prompt = next(cast(dict[str, JsonValue], item) for item in prompts if cast(dict[str, JsonValue], item)["id"] == decision_id)
    return [str(item["value"]) for item in cast(list[dict[str, JsonValue]], prompt["candidates"])]


def _refusal(bundle: ContractBundle, host: HostPlatform, decision_id: str) -> ContractError | None:
    try:
        _plan(bundle, host, {decision_id: "lm_studio"})
    except ContractError as exc:
        return exc
    return None


def _check_without_lm_studio(bundle: ContractBundle, name: str, host: HostPlatform, decision_id: str, replacement: str) -> None:
    plan = _plan(bundle, host)
    if decision_id in plan.unresolved_decisions:
        values = _candidates(bundle, host, plan, decision_id)
        _check(f"{name}: the wizard does not offer lm_studio for {decision_id}", "lm_studio" not in values, values)
        _check(f"{name}: the wizard offers {replacement} for {decision_id}", replacement in values, values)
    else:
        chosen = cast(dict[str, JsonValue], plan.answers["decisions"])[decision_id]
        _check(f"{name}: {decision_id} defaults to {replacement}", chosen == replacement, chosen)
    refused = _refusal(bundle, host, decision_id)
    _check(f"{name}: an explicit lm_studio choice for {decision_id} is refused", refused is not None)
    assert refused is not None
    text = f"{refused} {refused.repair}"
    _check(f"{name}: the refusal for {decision_id} says why and what to do", "not found on this Mac" in str(refused) and replacement in text and "install LM Studio yourself" in text, text)


def _check_with_lm_studio(bundle: ContractBundle, name: str, host: HostPlatform, decision_id: str) -> None:
    present = replace(host, lm_studio=True)
    plan = _plan(bundle, present)
    decisions = cast(dict[str, JsonValue], plan.answers["decisions"])
    _check(f"{name}: lm_studio is never a default for {decision_id}", decisions.get(decision_id) != "lm_studio", decisions)
    recommended = cast(list[str], bundle.decisions[decision_id]["recommended_option_refs"])
    _check(f"{name}: lm_studio is never recommended for {decision_id}", "lm_studio" not in recommended, recommended)
    if decision_id in plan.unresolved_decisions:
        values = _candidates(bundle, present, plan, decision_id)
        _check(f"{name}: the wizard offers an installed lm_studio for {decision_id}, not first", "lm_studio" in values and values[0] != "lm_studio", values)
    chosen = _plan(bundle, present, {decision_id: "lm_studio"})
    _check(f"{name}: an explicit lm_studio choice for {decision_id} is accepted", cast(dict[str, JsonValue], chosen.answers["decisions"]).get(decision_id) == "lm_studio", chosen.answers["decisions"])


def _check_recorded(bundle: ContractBundle, name: str, host: HostPlatform) -> None:
    recorded: dict[str, JsonValue] = dict.fromkeys(_DECISIONS, "lm_studio")
    for selections in (None, dict(recorded)):
        decisions = cast(dict[str, JsonValue], _plan(bundle, host, selections, recorded=dict(recorded)).answers["decisions"])
        _check(
            f"{name}: a recorded lm_studio answer still plans (re-passed={selections is not None})",
            all(decisions[decision_id] == "lm_studio" for decision_id in _DECISIONS),
            decisions,
        )


def _check_no_other_option(bundle: ContractBundle) -> None:
    host = HostPlatform("26.4", "arm64")
    selection: dict[str, JsonValue] = {"embeddings_implementation": "lm_studio"}
    try:
        _plan(bundle, host, selection, profile="free")
    except ContractError as exc:
        _check("free profile below macOS 27 without lms: the refusal says to install LM Studio", "install LM Studio yourself first" in str(exc), exc)
    else:
        _check("free profile below macOS 27 without lms: lm_studio is refused", False)
    plan = _plan(bundle, replace(host, lm_studio=True), selection, profile="free")
    _check("free profile below macOS 27 with lms: lm_studio embeddings are accepted", cast(dict[str, JsonValue], plan.answers["decisions"]).get("embeddings_implementation") == "lm_studio")


def _check_presence() -> None:
    with TemporaryDirectory() as raw:
        home = Path(raw)
        cli = home / ".lmstudio/bin/lms"
        _check("no lms is not found", not lm_studio_cli_present(home))
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o644)
        _check("a non-executable lms is not found", not lm_studio_cli_present(home))
        cli.chmod(0o755)
        _check("an executable lms is found", lm_studio_cli_present(home))
        target = home / "elsewhere"
        cli.rename(target)
        cli.symlink_to(target)
        _check("a symlinked lms is not found", not lm_studio_cli_present(home))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--contracts", type=Path, default=_KB)
    bundle = ContractBundle.load(source_revision=_REVISION, directory=parser.parse_args().contracts)
    for name, host, inference, embeddings in _HOSTS:
        for decision_id, replacement in (("inference_implementation", inference), ("embeddings_implementation", embeddings)):
            _check_without_lm_studio(bundle, name, host, decision_id, replacement)
            _check_with_lm_studio(bundle, name, host, decision_id)
        _check_recorded(bundle, name, host)
        _check_recorded(bundle, f"{name} with lms", replace(host, lm_studio=True))
    host = _HOSTS[2][1]
    bound = host_option_binding.host_bound(bundle, {"setup_profile": "macos-bizops"}, {}, read=_reader(host))
    recommended = cast(list[str], bound.decisions["inference_implementation"]["recommended_option_refs"])
    _check("macOS 27 without the Apple model recommends llama_cpp", "llama_cpp" in recommended and "apple_foundation_models" not in recommended, recommended)
    _check_no_other_option(bundle)
    _check_presence()
    print(f"lm_studio_inference_not_recommended_wizard_smoke OK: {len(_CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
