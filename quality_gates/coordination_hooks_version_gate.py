"""Check that the coordination-hooks version identifies its shipped bytes."""

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

_PLUGIN = Path("plugins/github_midwife_plugin/claude_plugin/coordination-hooks")
_BASELINE = Path("quality_gates/coordination_hooks_version_baseline.txt")
_REPO_ROOT = Path(__file__).resolve().parents[1]
_GENERATED = frozenset(
    {
        "__pycache__",
        ".DS_Store",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)


@dataclass(frozen=True)
class BaselineRow:
    version: str
    digest: str
    state: str
    review: str
    note: str


@dataclass(frozen=True)
class GateResult:
    refusals: tuple[str, ...] = ()
    advisories: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.refusals


def tree_digest(plugin_dir: Path) -> str:
    """Hash file paths and contents, excluding generated artifacts."""
    paths = (path.relative_to(plugin_dir).as_posix() for path in plugin_dir.rglob("*") if path.is_file() and not _GENERATED.intersection(path.relative_to(plugin_dir).parts) and path.suffix != ".pyc")
    digest = hashlib.sha256()
    for relative in sorted(paths):
        content_digest = hashlib.sha256((plugin_dir / relative).read_bytes()).hexdigest()
        digest.update(f"{relative}\0{content_digest}\n".encode())
    return digest.hexdigest()


def _parse_row(line: str, number: int) -> BaselineRow:
    fields = [field.strip() for field in line.split("|", 4)]
    if len(fields) != 5 or not all(fields):
        raise ValueError(f"baseline line {number}: expected five non-empty fields")
    row = BaselineRow(*fields)
    if not re.fullmatch(r"[0-9a-f]{64}", row.digest) or row.state not in {"bound", "drift"}:
        raise ValueError(f"baseline line {number}: invalid digest or state")
    return row


def parse_baseline(text: str) -> tuple[BaselineRow, ...]:
    """Read the baseline or raise a line-numbered error."""
    rows: list[BaselineRow] = []
    bound_versions: set[str] = set()
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        row = _parse_row(line, number)
        if row.state == "bound":
            if row.version in bound_versions:
                raise ValueError(f"baseline line {number}: duplicate bound row for {row.version}")
            bound_versions.add(row.version)
        rows.append(row)
    return tuple(rows)


def _version(plugin_dir: Path) -> str:
    manifest: object = json.loads((plugin_dir / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    match manifest:
        case {"version": str() as version} if re.fullmatch(r"[^\s|]+", version):
            return version
        case _:
            raise ValueError("missing or invalid version")


def _format_row(version: str, digest: str) -> str:
    return f"{version} | {digest} | bound | none | record the reason for this version"


def _evaluate_rows(rows: tuple[BaselineRow, ...], version: str, digest: str) -> GateResult:
    recorded = [row for row in rows if row.version == version]
    # Prefer the bound row when a duplicate digest is present.
    for row in sorted(recorded, key=lambda item: item.state):
        if row.digest != digest:
            continue
        if row.state == "drift":
            return GateResult(advisories=(f"version {version} matches a drift row: {row.note}",))
        if row.review == "none":
            return GateResult(advisories=(f"version {version} has no recorded review",))
        return GateResult()
    if recorded:
        return GateResult(refusals=(f"version {version} is recorded with other bytes: bump plugin.json and add a row",))
    return GateResult(refusals=(f"version {version} has no row. Add:\n{_format_row(version, digest)}",))


def evaluate_repository(repo_root: Path, baseline_text: str | None = None) -> GateResult:
    """Evaluate a candidate tree against its checked-in version baseline."""
    plugin_dir = repo_root / _PLUGIN
    if not plugin_dir.exists():
        return GateResult(advisories=("skip: coordination-hooks plugin directory is absent",))
    try:
        version = _version(plugin_dir)
    except (OSError, ValueError) as error:
        return GateResult(refusals=(f"plugin.json: {error}",))
    try:
        text = baseline_text if baseline_text is not None else (repo_root / _BASELINE).read_text(encoding="utf-8")
        rows = parse_baseline(text)
        digest = tree_digest(plugin_dir)
    except (OSError, ValueError) as error:
        return GateResult(refusals=(str(error),))
    return _evaluate_rows(rows, version, digest)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--print-digest", type=Path, metavar="DIR")
    action.add_argument("--print-row", type=Path, metavar="REPO_ROOT")
    args = parser.parse_args()
    print_digest: Path | None = args.print_digest
    print_row: Path | None = args.print_row
    try:
        if print_digest is not None:
            if not print_digest.is_dir():
                raise ValueError(f"plugin directory is unavailable: {print_digest}")
            print(tree_digest(print_digest))
            return 0
        if print_row is not None:
            plugin_dir = print_row / _PLUGIN
            print(_format_row(_version(plugin_dir), tree_digest(plugin_dir)))
            return 0
    except (OSError, ValueError) as error:
        print(f"REFUSAL: {error}")
        return 2

    result = evaluate_repository(_REPO_ROOT)
    for advisory in result.advisories:
        print(f"ADVISORY: {advisory}")
    for refusal in result.refusals:
        print(f"REFUSAL: {refusal}")
    return 0 if result.ok else 2


if __name__ == "__main__":
    sys.exit(main())
