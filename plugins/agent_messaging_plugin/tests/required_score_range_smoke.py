#!/usr/bin/env python3
"""Refuse nonsensical required scores through both selector verbs; answer a rubric score."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ananta" / "src"))
sys.path.insert(0, str(ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dispatch_pin_smoke import NOW, state  # noqa: E402

from agent_messaging_plugin import model_capability_verbs as verbs  # noqa: E402
from agent_messaging_plugin.dispatch_tier_selection import TierSelectionError  # noqa: E402
from agent_messaging_plugin.model_capability_store import CatalogError  # noqa: E402
from agent_messaging_plugin.model_kind_rule_layer import select_model_cell_for_kind  # noqa: E402

RUBRIC_SCORE = 47
REFUSED = (None, "", 0, 100)


def check(condition: object, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    print(f"PASS {label}")


def _refusal_code(select: Any, score: object) -> str:
    try:
        select(state(), {"required_score": score, "max_staleness_hours": 72}, now=NOW)
    except (CatalogError, TierSelectionError) as exc:
        return exc.code
    return ""


def main() -> int:
    for label, select in (("select_dispatch_tier", verbs.select_dispatch_tier), ("select_model_cell_for_kind", select_model_cell_for_kind)):
        answer = select(state(), {"required_score": RUBRIC_SCORE, "max_staleness_hours": 72}, now=NOW)
        check(answer["selected"] is not None, f"{label} answers a rubric score of {RUBRIC_SCORE}")
        for score in REFUSED:
            code = _refusal_code(select, score)
            check(code == "parameter_invalid", f"{label} refuses required_score {score!r} with parameter_invalid (got {code!r})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
