"""Check that the retained landing battery runs each command in one sweep."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from quality_gates.landing_wave_battery import run_wave_battery  # noqa: E402


def _check_one_physical_sweep() -> None:
    with TemporaryDirectory() as temporary:
        root = Path(temporary) / "candidate"
        root.mkdir()
        (root / "member-a.txt").write_text("frozen\n", encoding="utf-8")
        manifest = root.parent / "candidate.paths"
        manifest.write_text("member-a.txt\n", encoding="utf-8")
        calls: list[tuple[str, ...]] = []

        def runner(command: tuple[str, ...], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "ok", "")

        receipt = run_wave_battery(root, manifest, (("gate-a",), ("gate-b",)), runner=runner)
        assert receipt.physical_sweeps == 1
        assert receipt.command_count == 2
        assert calls == [("gate-a",), ("gate-b",)]


if __name__ == "__main__":
    _check_one_physical_sweep()
    print("landing_wave_battery_smoke OK: one physical sweep")
