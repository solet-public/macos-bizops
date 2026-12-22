#!/usr/bin/env python3
"""A start may name who is asking (``asker``) and the kind of work (``kind``).

Both are plain text: the start stores them on the session record and reports
them, nothing parses them, and nothing grants or refuses on them. An arbitrary
or blank asker starts exactly as an omitted one does.

The spawn fixture lives in generic_spawn_smoke; the case that the declared
parameters are the generic set stays there.

Checks:
  (p1-a) asker and kind are declared as optional strings.
  (p1-b) a start naming asker and kind records both and the default admission
         on the row, and the result names both.
  (p1-c) a start naming neither keeps both values empty and records the default admission.
  (p1-d) an arbitrary or blank asker starts with the same lifecycle_state and
         advisories as the omitted start, and the row stores the asker stripped.
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))

from generic_spawn_smoke import _CALLER, _MODEL, _declared_parameters, _Fixture, _fixture  # noqa: E402

from agent_messaging_plugin.schema import TABLE_MANAGED_SESSION  # noqa: E402

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _ledger_row(fx: _Fixture, instance: object) -> dict[str, Any]:
    rows: dict[object, dict[str, Any]] = {row.get("agent_instance_id"): row for row in fx.rows(TABLE_MANAGED_SESSION)}
    return rows.get(instance, {})


def case_p1_a_asker_and_kind_are_optional_strings() -> None:
    print("(p1-a) asker and kind are declared as optional strings")
    declared = _declared_parameters()
    for name in ("asker", "kind"):
        entry = cast(dict[str, Any], declared.get(name, {}))
        _check((entry.get("type"), entry.get("required")) == ("string", False), f"(p1-a) {name} is declared, optional and a string (got {entry!r})")


def case_p1_b_row_records_asker_kind_and_default_admission() -> None:
    print("(p1-b) a start naming asker and kind records both and the default admission")
    with _fixture() as fx:
        fx.seed_cell(_MODEL)
        receipt, envelope = fx.spawn(fx.generic_params(asker="ana", kind="review"), caller=_CALLER)
        data = cast(dict[str, Any], envelope.get("data", {}))
        row = _ledger_row(fx, data.get("agent_instance_id"))
        _check((receipt.get("action_status"), envelope.get("action_status")) == ("completed", "completed"), f"(p1-b) the start naming asker and kind completes (got {receipt.get('action_status')}, {envelope.get('action_status')})")
        _check((row.get("asker"), row.get("kind"), row.get("admitted_by")) == ("ana", "review", {"rule": "default_on", "limits": []}), f"(p1-b) the row holds asker, kind and the default admission (got {(row.get('asker'), row.get('kind'), row.get('admitted_by'))!r})")
        _check((data.get("asker"), data.get("kind")) == ("ana", "review"), f"(p1-b) the result names asker and kind (got {(data.get('asker'), data.get('kind'))!r})")


def case_p1_c_omitted_values_start_as_today() -> None:
    print("(p1-c) a start naming neither asker nor kind keeps both values empty and records the default admission")
    with _fixture() as fx:
        fx.seed_cell(_MODEL)
        receipt, envelope = fx.spawn(fx.generic_params(), caller=_CALLER)
        data = cast(dict[str, Any], envelope.get("data", {}))
        row = _ledger_row(fx, data.get("agent_instance_id"))
        _check((receipt.get("action_status"), envelope.get("action_status")) == ("completed", "completed"), f"(p1-c) the start naming neither completes (got {receipt.get('action_status')}, {envelope.get('action_status')})")
        _check((row.get("asker"), row.get("kind"), row.get("admitted_by")) == ("", "", {"rule": "default_on", "limits": []}), f"(p1-c) the row holds empty asker and kind and the default admission (got {(row.get('asker'), row.get('kind'), row.get('admitted_by'))!r})")
        _check((data.get("asker"), data.get("kind")) == ("", ""), f"(p1-c) the result holds empty asker and kind (got {(data.get('asker'), data.get('kind'))!r})")


def _check_asker_start(asker: str, expected: tuple[object, object]) -> None:
    with _fixture() as fx:
        fx.seed_cell(_MODEL)
        receipt, envelope = fx.spawn(fx.generic_params(asker=asker), caller=_CALLER)
        data = cast(dict[str, Any], envelope.get("data", {}))
        row = _ledger_row(fx, data.get("agent_instance_id"))
        _check((receipt.get("action_status"), envelope.get("action_status")) == ("completed", "completed"), f"(p1-d) asker {asker!r} starts (got {receipt.get('action_status')}, {envelope.get('action_status')})")
        _check((data.get("lifecycle_state"), data.get("advisories")) == expected, f"(p1-d) asker {asker!r} gives the same lifecycle_state and advisories as the omitted start (got {(data.get('lifecycle_state'), data.get('advisories'))!r}, expected {expected!r})")
        _check(row.get("asker") == asker.strip(), f"(p1-d) asker {asker!r} is stored as {asker.strip()!r} (got {row.get('asker')!r})")


def case_p1_d_arbitrary_and_blank_asker_grant_nothing() -> None:
    print("(p1-d) an arbitrary or blank asker starts exactly as the omitted start does")
    with _fixture() as fx:
        fx.seed_cell(_MODEL)
        _, envelope = fx.spawn(fx.generic_params(), caller=_CALLER)
        baseline = cast(dict[str, Any], envelope.get("data", {}))
    expected = (baseline.get("lifecycle_state"), baseline.get("advisories"))
    for asker in ("root", "Operator", "   "):
        _check_asker_start(asker, expected)


def main() -> int:
    for case in (
        case_p1_a_asker_and_kind_are_optional_strings,
        case_p1_b_row_records_asker_kind_and_default_admission,
        case_p1_c_omitted_values_start_as_today,
        case_p1_d_arbitrary_and_blank_asker_grant_nothing,
    ):
        try:
            case()
        except Exception:  # noqa: BLE001 -- one case's crash must not hide the others
            traceback.print_exc()
            _failed.append(f"{case.__name__} raised")
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
