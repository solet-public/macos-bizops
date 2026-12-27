"""The source scan of bootstrap_stdlib_only_smoke: bootstrap.py imports only the standard library."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

type Check = Callable[[str, bool, str], None]

_AST_SCAN_SCRIPT = """
import ast, sys
mods = set()
for path in sys.argv[1:]:
    tree = ast.parse(open(path).read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.level == 0:
                mods.add(node.module.split(".")[0])
allowed_local = {"bootstrap_adapter"}
non_stdlib = sorted(m for m in mods if m not in sys.stdlib_module_names | allowed_local)
if non_stdlib:
    print("NON_STDLIB:" + ",".join(non_stdlib))
    sys.exit(1)
print("STDLIB_ONLY")
sys.exit(0)
"""


def check_bootstrap_is_stdlib_only(check: Check, bootstrap_path: Path, adapter_paths: Sequence[Path]) -> None:
    expected = {
        "__init__.py",
        "models.py",
        "protocol.py",
        "dependency.py",
        "homebrew.py",
        "lm_studio.py",
        "postgres.py",
        "postgres_choice.py",
        "postgres_choice_text.py",
        "postgres_compatibility.py",
        "postgres_hba.py",
        "postgres_install.py",
        "postgres_server_port.py",
        "routes.py",
    }
    check(
        "stdlib scan covers the complete authorized bootstrap_adapter package",
        {path.name for path in adapter_paths} == expected,
        f"scanned={[path.name for path in adapter_paths]!r}",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _AST_SCAN_SCRIPT,
            str(bootstrap_path),
            *(str(path) for path in adapter_paths),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    check(
        "bootstrap.py imports only stdlib modules",
        result.returncode == 0 and "STDLIB_ONLY" in result.stdout,
        f"stdout={result.stdout!r} stderr={result.stderr!r}",
    )


def check_ast_scan_catches_a_real_third_party_import(root: Path, check: Check, bootstrap_path: Path, adapter_paths: Sequence[Path]) -> None:
    """Negative control: prove the scan script actually flags a
    non-stdlib import, so check 1's pass isn't vacuous.
    """
    poisoned = root / "poisoned_bootstrap.py"
    poisoned.write_text(bootstrap_path.read_text() + "\nimport requests\n")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _AST_SCAN_SCRIPT,
            str(poisoned),
            *(str(path) for path in adapter_paths),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    check(
        "the AST scan flags a fabricated third-party import (negative control)",
        result.returncode == 1 and "requests" in result.stdout,
        f"stdout={result.stdout!r} stderr={result.stderr!r}",
    )
