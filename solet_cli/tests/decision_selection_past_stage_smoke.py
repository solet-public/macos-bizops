"""Exercise recorded decision selections at the setup resolution frontier."""

from __future__ import annotations

# ruff: noqa: E402
import sys
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "solet_cli" / "src"))

from solet_manager import host_option_binding
from solet_manager.config import CreateConfig
from solet_manager.contracts import ContractBundle
from solet_manager.errors import StateConflictError
from solet_manager.host_platform import HostPlatform
from solet_manager.models import JsonValue
from solet_manager.plan_builder import SetupPlan, build_setup_plan
from solet_manager.release_lock import SeedLock

_CONTRACTS = _ROOT / "plugins" / "github_midwife_plugin" / "knowledge_base"
_REVISION = "a" * 40
_SEED = SeedLock(
    repository="example/seed",
    release_tag="v1.0.0",
    commit=_REVISION,
    tree_hash="b" * 40,
    archive_sha256="c" * 64,
    profile="macos-bizops",
)
_DECISION = "session_sources"
_RECORDED = ("codex_local", "claude_code_local")
_REQUESTED = ("claude_code_local",)


def _plan(
    bundle: ContractBundle,
    frontier: set[str] | None,
    choices: tuple[str, ...] | None = None,
    recorded: dict[str, JsonValue] | None = None,
) -> SetupPlan:
    selections: dict[str, JsonValue] | None = None if choices is None else {_DECISION: list(choices)}
    with patch.object(host_option_binding, "read_host_platform", return_value=HostPlatform("26.4", "arm64")):
        return build_setup_plan(
            bundle=bundle,
            config=CreateConfig(name="fixture", target=Path("/fixture"), autostart=True),
            seed=_SEED,
            journal_path=Path("/fixture/setup.json"),
            decision_selections=selections,
            recorded_answers=recorded,
            resolution_stage_ids=frontier,
            operation_stage_ids=set(),
        )


def _selection(plan: SetupPlan) -> JsonValue:
    decisions = plan.answers["decisions"]
    assert isinstance(decisions, dict), decisions
    return decisions.get(_DECISION)


def _check_changed_selection(bundle: ContractBundle, recorded: dict[str, JsonValue]) -> None:
    try:
        _plan(bundle, {"system_dependencies"}, _REQUESTED, recorded)
    except StateConflictError as error:
        message = str(error)
        for expected in (_DECISION, repr(list(_RECORDED)), repr(list(_REQUESTED)), "decision_review"):
            assert expected in message, (expected, message)
        assert error.repair is not None and "omit the selection" in error.repair, error.repair
    else:
        raise AssertionError("T1: changed selection after decision_review should raise StateConflictError")


def main() -> int:
    bundle = ContractBundle.load(source_revision=_REVISION, directory=_CONTRACTS)
    reviewed = _plan(bundle, {"decision_review"}, _RECORDED)
    assert _selection(reviewed) == list(_RECORDED), reviewed.answers

    deferred = _plan(bundle, {"preflight"}, _REQUESTED)
    assert _selection(deferred) is None, "T2: selection waits for decision_review"
    _check_changed_selection(bundle, reviewed.answers)

    repeated = _plan(bundle, {"system_dependencies"}, _RECORDED[::-1], reviewed.answers)
    assert repeated.answers == reviewed.answers, "T3: an equivalent unordered choice preserves the recorded answers"

    first_create = _plan(bundle, None, _REQUESTED)
    assert _selection(first_create) == list(_REQUESTED), "T4: first create applies the selection"
    rebuilt = _plan(bundle, set(), recorded=reviewed.answers)
    assert rebuilt.answers == reviewed.answers, "T4: rebuilding with empty frontier and no selections preserves the answers"
    print("decision_selection_past_stage_smoke OK: T1–T4 passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
