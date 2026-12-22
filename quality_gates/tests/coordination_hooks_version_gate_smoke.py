"""Exercise the version binding with offline fixtures and the shipped tree."""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))

from quality_gates.coordination_hooks_version_gate import evaluate_repository, tree_digest  # noqa: E402

_PLUGIN = Path("plugins/github_midwife_plugin/claude_plugin/coordination-hooks")
_GATE = _REPO_ROOT / "quality_gates/coordination_hooks_version_gate.py"


def _row(version: str, plugin: Path, state: str = "bound") -> str:
    return f"{version} | {tree_digest(plugin)} | {state} | none | fixture"


def _manifest(plugin: Path, version: str) -> None:
    (plugin / ".claude-plugin/plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")


def _fixture_checks(root: Path) -> list[str]:
    failures: list[str] = []
    plugin = root / _PLUGIN
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "hooks").mkdir()
    (plugin / "tests").mkdir()
    hook = plugin / "hooks/example.py"
    test_file = plugin / "tests/example.py"
    hook.write_bytes(b"a")
    test_file.write_bytes(b"a")
    _manifest(plugin, "0.9.2")
    old = _row("0.9.2", plugin)
    hook.write_bytes(b"b")
    changed = evaluate_repository(root, old)
    if changed.ok or "recorded with other bytes" not in " ".join(changed.refusals):
        failures.append("T1: changed hook under the same version should be refused")

    _manifest(plugin, "0.9.3")
    printed = subprocess.check_output([sys.executable, str(_GATE), "--print-row", str(root)], text=True).strip()
    missing = evaluate_repository(root, old)
    if missing.ok or printed not in " ".join(missing.refusals):
        failures.append("T2: unrecorded version should be refused with the exact CLI row")
    if not evaluate_repository(root, f"{old}\n{printed}").ok:
        failures.append("T2: changed bytes with a bumped version and row should pass")

    _manifest(plugin, "0.9.2")
    hook.write_bytes(b"c")
    reused = evaluate_repository(root, old)
    if reused.ok or "recorded with other bytes" not in " ".join(reused.refusals):
        failures.append("T3: reused version with different bytes should be refused")

    return failures


def _advisory_checks(root: Path) -> list[str]:
    failures: list[str] = []
    plugin = root / _PLUGIN
    old = _row("0.9.2", plugin)
    (plugin / "hooks/example.py").write_bytes(b"d")
    drift = evaluate_repository(root, f"{old}\n{_row('0.9.2', plugin, 'drift')}")
    if not drift.ok or not any("version 0.9.2 matches a drift row" in item for item in drift.advisories):
        failures.append("T4: matching drift should pass with a versioned advisory")

    bound = evaluate_repository(root, _row("0.9.2", plugin))
    if not bound.ok or not any("review" in item for item in bound.advisories):
        failures.append("T5: missing review should produce an advisory")
    absent = evaluate_repository(root / "empty")
    if not absent.ok or not any("skip" in item for item in absent.advisories):
        failures.append("T5: absent plugin should pass with a skip advisory")

    return failures


def _digest_and_baseline_checks(plugin: Path, root: Path) -> list[str]:
    failures: list[str] = []
    old = _row("0.9.2", plugin)
    digest = tree_digest(plugin)
    (plugin / "__pycache__").mkdir()
    (plugin / "__pycache__/x.pyc").write_bytes(b"x")
    (plugin / ".DS_Store").write_bytes(b"x")
    if tree_digest(plugin) != digest:
        failures.append("T6: generated files changed the digest")
    (plugin / "tests/example.py").write_bytes(b"b")
    if tree_digest(plugin) == digest:
        failures.append("T6: changing a byte in tests/ should change the digest")

    for invalid in (f"{old}\nmalformed", f"{old}\n{_row('0.9.2', plugin)}"):
        malformed = evaluate_repository(root, invalid)
        if malformed.ok or not any("line 2" in item for item in malformed.refusals):
            failures.append("T8: invalid baseline should be refused with the line number")
    return failures


def _current_drift_checks(root: Path) -> list[str]:
    plugin = root / _PLUGIN
    (plugin / ".claude-plugin").mkdir(parents=True)
    _manifest(plugin, "0.10.1")
    hook = plugin / "example.py"
    hook.write_bytes(b"published")
    bound = _row("0.10.1", plugin)
    hook.write_bytes(b"unpublished")
    drift = evaluate_repository(root, f"{bound}\n{_row('0.10.1', plugin, 'drift')}")
    if not drift.ok or drift.advisories != ("version 0.10.1 matches a drift row: fixture",):
        return [f"T7: expected one 0.10.1 drift advisory, got {drift}"]
    return []


def main() -> int:
    with TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        failures = _fixture_checks(root)
        failures.extend(_advisory_checks(root))
        failures.extend(_digest_and_baseline_checks(root / _PLUGIN, root))
        failures.extend(_current_drift_checks(root / "current-drift"))
    real = evaluate_repository(_REPO_ROOT)
    if not real.ok:
        failures.append(f"T7: the real tree should pass the version gate, got {real.refusals}")
    for advisory in real.advisories:
        print(f"ADVISORY: {advisory}")
    for failure in failures:
        print(failure)
    if not failures:
        print("PASS: coordination-hooks version gate T1–T8")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
