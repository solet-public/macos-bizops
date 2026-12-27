"""Advisory whole-suite timing estimates from physical receipts and calibration."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from quality_gates.smoke_budgets import load_budgets

_CALIBRATION_ROWS = Path(__file__).with_name("smoke_budgets.json")


def estimate_suite_budget(directory: Path, *, registered_count: int, per_smoke_seconds: int = 120, entries: Sequence[str] = ()) -> dict[str, Any]:
    """Use physical whole-battery timings, or disclose a conservative bound.

    Three times a measured maximum matches the existing smoke-budget policy.
    An uncalibrated initial run sums per-entry historical estimates: an
    entry's retained calibration row in smoke_budgets.json, else the runner's
    retained historical row, else ``per_smoke_seconds``. Those rows are
    evidence for this advisory estimate only; the runner applies no execution
    deadline. The bound is not mislabeled a measured duration or limited by
    the obsolete 900s suite cap.
    """
    measurements: list[tuple[float, str]] = []
    for path in sorted(directory.glob("*.json"))[-100:]:
        try:
            row = json.loads(path.read_bytes())
            start, end = datetime.fromisoformat(row["started_at"]), datetime.fromisoformat(row["finished_at"])
            seconds = (end - start).total_seconds()
            if seconds > 0 and row.get("result") == "passed" and row.get("summary", {}).get("total") == registered_count:
                measurements.append((seconds, str(path)))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if measurements:
        seconds, path = max(measurements)
        return {"seconds": math.ceil(seconds * 3), "basis": "3x measured full battery wall", "evidence": path, "advisory": None}
    from quality_gates.run_smokes import _HISTORICAL_ENTRY_BUDGETS_SECONDS

    estimates = {**_HISTORICAL_ENTRY_BUDGETS_SECONDS, **load_budgets(_CALIBRATION_ROWS)}
    bound = sum(max(per_smoke_seconds, estimates.get(entry, per_smoke_seconds)) for entry in entries) if entries else max(1, registered_count) * max([per_smoke_seconds, *estimates.values()])
    return {"seconds": bound * 3, "basis": "conservative serial per-entry bounds plus setup headroom", "evidence": None, "advisory": "whole-battery timing UNKNOWN; calibrate after a physical whole-suite run"}
