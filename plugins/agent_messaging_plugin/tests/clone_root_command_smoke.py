#!/usr/bin/env python3
"""`clone-root` names the solet's own folder from another project's folder, and refuses a broken manifest."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from agent_messaging_plugin.local_cli import cli, client


def _check(condition: object, label: str) -> None:
    print(f"{'PASS' if condition else 'FAIL'} {label}")
    if not condition:
        raise SystemExit(1)


def main() -> int:
    here = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        project = Path(folder)
        try:
            os.chdir(project)
            printed = CliRunner().invoke(cli.cli, ["clone-root"])
        finally:
            os.chdir(here)
        root = client.resolve_clone_root()
        _check((root / client.MANIFEST_FILENAME).is_file(), "the folder is the one that carries the solet's manifest")
        _check((printed.exit_code, printed.stdout) == (0, f"{root}\n"), f"from another project's folder it prints that folder: {printed.output!r}")
        with patch.object(client, "__file__", str(project / "outside" / "client.py")):
            missing = CliRunner().invoke(cli.cli, ["clone-root"])
        _check(missing.exit_code != 0 and not missing.stdout and "refusing to guess" in missing.stderr, "outside a clone it refuses and prints no folder")
        (project / client.MANIFEST_FILENAME).write_text("solet_name: [unclosed\n", encoding="utf-8")
        with patch.object(client, "__file__", str(project / "inside" / "client.py")):
            broken = CliRunner().invoke(cli.cli, ["clone-root"])
        _check(broken.exit_code != 0 and not broken.stdout and "ambiguous" in broken.stderr, "a real broken manifest is refused and no folder is printed")
    print("clone_root_command_smoke OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
