#!/usr/bin/env python3
"""Smoke for the one-shot backfill that marks the existing capped role messages.

The poll skips a role message emitted ``cap`` times by its ``emit_count`` filter,
and the confirm that reaches the cap now writes the terminal mark (``escalated``,
``escalated_at``, ``escalation_reason='cap_reached'``) in the same update. Rows
capped before that change carry no mark. The backfill marks them once, in one
``update_state`` call, gated by a durable marker; nothing is deleted and
``consumed`` is never written.

T4 (backfill semantics) against the real ActionResult shapes:

  - exactly ONE ``update_state`` call on the first run;
  - only important, unconsumed, unescalated rows at or over the cap change,
    across every role;
  - a changed row keeps ``consumed=False`` and gets ``escalation_reason='cap_reached'``
    and ``escalated_at`` equal to the marker's ``at``;
  - the row count and every ``is_deleted`` cell are unchanged;
  - a second run makes no update; the predicate itself matches 0 rows again;
  - the marker records ``at``, ``rows``, ``cap`` and the plan id.

T5 (boot wiring): ``_run_startup_backfills`` runs the backfill once, with the
configured cap, and a failure logs and does not stop boot; the marker stays
unset so the next boot marks the rows.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/role_message_capped_backfill_smoke.py
"""

from __future__ import annotations

import logging
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface

from _real_state_fake import RealShapeState  # noqa: E402
from ananta.llm.agent_messaging.schema import (  # noqa: E402
    COL_CONSUMED,
    COL_EMIT_COUNT,
    COL_ESCALATED,
    COL_ESCALATED_AT,
    COL_ESCALATION_REASON,
    ESCALATION_REASON_CAP,
    ESCALATION_REASON_GONE,
    NAMESPACE,
    TABLE_AGENT_ROLE_MESSAGE,
)
from ananta.llm.agent_messaging.service import escalate_capped_role_messages  # noqa: E402

from agent_messaging_plugin import plugin as plugin_module  # noqa: E402
from agent_messaging_plugin.plugin import AgentMessagingPlugin  # noqa: E402
from agent_messaging_plugin.role_message_capped_backfill import (  # noqa: E402
    MARKER_KEY,
    PLAN_ID,
    STATUS_ALREADY_DONE,
    STATUS_COMPLETED,
    backfill_role_message_capped,
)

_passed = 0
_failed: list[str] = []

_CAP = 3
# A configured cap other than the default, so T5 proves boot passes the setting.
_BOOT_CAP = 4
_CONSUMED_BACKFILL_MARKER = "agent_role_message_consumed_backfill_v1_complete"
_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


class _CountingState:
    """Forwards to ``RealShapeState`` and counts the ``update_state`` calls."""

    def __init__(self, inner: RealShapeState) -> None:
        self._inner = inner
        self.updates: list[dict[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def update_state(self, namespace: str, query: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        self.updates.append(updates)
        return self._inner.update_state(namespace, query, updates)


# (id, role, important, consumed, escalated, emit_count, expected to be marked)
_SEEDS: list[tuple[str, str, bool, bool, bool, int, bool]] = [
    ("arm-_capped", "Role-A", True, False, False, 3, True),
    ("arm-_over_cap", "Role-A", True, False, False, 7, True),
    ("arm-_other_role", "Role-B", True, False, False, 3, True),
    ("arm-_capped_consumed", "Role-A", True, True, False, 3, False),
    ("arm-_below_cap", "Role-A", True, False, False, 2, False),
    ("arm-_already_escalated", "Role-B", True, False, True, 3, False),
    ("arm-_not_important", "Role-C", False, False, False, 3, False),
]


def _seed(state: RealShapeState) -> None:
    for n, (rid, role, important, consumed, escalated, emit_count, _) in enumerate(_SEEDS):
        record: dict[str, Any] = {
            "id": rid,
            "created_at": f"2026-11-29T00:00:00.{n:06d}",
            "recipient_kind": "role",
            "recipient_key": role,
            "message_id": f"msg-{n}",
            "important": important,
            "delivered": True,
            COL_CONSUMED: consumed,
            COL_ESCALATED: escalated,
            COL_EMIT_COUNT: emit_count,
        }
        if escalated:
            record[COL_ESCALATED_AT] = "2026-11-28T00:00:00+00:00"
            record[COL_ESCALATION_REASON] = ESCALATION_REASON_GONE
        state.upsert_state(
            NAMESPACE,
            {"table": TABLE_AGENT_ROLE_MESSAGE, "conflict_columns": ["id"], "record": record},
        )


def _snapshot(state: RealShapeState) -> dict[str, dict[str, Any]]:
    return {str(r["id"]): dict(r) for r in state.rows(NAMESPACE, TABLE_AGENT_ROLE_MESSAGE)}


def _marker(state: RealShapeState) -> object:
    data = cast("dict[str, Any]", state.get_key_value(NAMESPACE, MARKER_KEY)["data"])
    return data["value"] if data.get("found") else None


def _check_marked_rows(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
    expected: set[str],
) -> None:
    changed = {rid for rid in before if before[rid] != after[rid]}
    _check(changed == expected, f"only the expected rows change (changed={sorted(changed)})")
    _check(all(after[rid][COL_CONSUMED] is False for rid in expected), "a marked row keeps consumed=False")
    _check(all(after[rid][COL_ESCALATED] is True for rid in expected), "a marked row has escalated=True")
    _check(
        all(after[rid][COL_ESCALATION_REASON] == ESCALATION_REASON_CAP for rid in expected),
        "a marked row has escalation_reason='cap_reached'",
    )
    _check(len(after) == len(before), f"row count unchanged ({len(before)} -> {len(after)})")
    _check(
        all(after[rid].get("is_deleted") == before[rid].get("is_deleted") for rid in before),
        "is_deleted untouched on every row",
    )
    _check(
        after["arm-_already_escalated"][COL_ESCALATION_REASON] == ESCALATION_REASON_GONE,
        "an already-escalated row keeps its own reason",
    )


def _check_marker(marker: object, after: dict[str, dict[str, Any]], expected: set[str]) -> None:
    _check(isinstance(marker, dict), f"the marker is a dict (got {marker!r})")
    marker_d = cast("dict[str, Any]", marker) if isinstance(marker, dict) else {}
    _check(
        all(after[rid][COL_ESCALATED_AT] == marker_d.get("at") for rid in expected),
        "a marked row's escalated_at equals the marker's at (the undo key)",
    )
    _check(marker_d.get("at") == _NOW.isoformat(), f"marker at == now ({marker_d.get('at')})")
    _check(marker_d.get("rows") == len(expected), f"marker rows == {len(expected)} ({marker_d.get('rows')})")
    _check(marker_d.get("cap") == _CAP, f"marker cap == {_CAP} ({marker_d.get('cap')})")
    _check(marker_d.get("plan_id") == PLAN_ID, f"marker plan_id == {PLAN_ID} ({marker_d.get('plan_id')})")


def _t4_backfill_semantics() -> None:
    print("T4. the backfill marks only important, unconsumed, unescalated rows at or over the cap, once")
    inner = RealShapeState()
    _seed(inner)
    before = _snapshot(inner)
    counting = _CountingState(inner)
    state = cast("StateManagementInterface", counting)

    result = backfill_role_message_capped(state, cap=_CAP, now=_NOW)
    after = _snapshot(inner)
    expected = {rid for rid, *_, marked in _SEEDS if marked}

    _check(result.get("status") == STATUS_COMPLETED, f"first run completes (status={result.get('status')})")
    _check(len(counting.updates) == 1, f"exactly ONE update_state call (got {len(counting.updates)})")
    _check(result.get("rows") == len(expected), f"returns the rows affected ({result.get('rows')} == {len(expected)})")
    _check_marked_rows(before, after, expected)
    _check_marker(_marker(inner), after, expected)

    second = backfill_role_message_capped(state, cap=_CAP, now=_NOW)
    _check(second.get("status") == STATUS_ALREADY_DONE, f"second run is gated by the marker ({second.get('status')})")
    _check(len(counting.updates) == 1, "second run makes no update_state call")
    again = escalate_capped_role_messages(state, cap=_CAP, now=_NOW)
    _check(again == 0, f"the predicate matches 0 rows after the run (got {again})")


class _OrchStub:
    def __init__(self, state: Any) -> None:
        self._state = state

    def get_service(self, name: str) -> Any:
        return self._state if name == "state_service" else None


class _BootPlugin(AgentMessagingPlugin):
    def __init__(self, state: Any) -> None:
        self.orchestrator_ref = _OrchStub(state)
        self.name = "agent_messaging_plugin"

    def _build_bridge_runtime_config(self) -> Any:
        return replace(plugin_module._BridgeRuntimeConfig(), re_emit_cap=_BOOT_CAP)  # pyright: ignore[reportPrivateUsage]


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _capped_updates(counting: _CountingState) -> int:
    return sum(1 for u in counting.updates if u.get(COL_ESCALATION_REASON) == ESCALATION_REASON_CAP)


def _t5_boot_wiring() -> None:
    print(f"T5. boot runs the backfill once with the configured cap ({_BOOT_CAP}); a failure logs and boot continues")
    inner = RealShapeState()
    _seed(inner)
    # A live profile ran the consumed backfill long ago; without its marker it
    # would grandfather these seeded rows before the capped backfill sees them.
    inner.set_key_value(NAMESPACE, _CONSUMED_BACKFILL_MARKER, "true")
    counting = _CountingState(inner)
    plugin = _BootPlugin(counting)
    plugin_logger = logging.getLogger("agent_messaging_plugin.plugin")
    handler = _Records()
    plugin_logger.addHandler(handler)
    try:
        inner.fail_next("update")
        raised: BaseException | None = None
        try:
            plugin._run_startup_backfills()  # pyright: ignore[reportPrivateUsage]
        except Exception as error:  # noqa: BLE001 - the smoke records any escape
            raised = error
        _check(raised is None, f"a failing backfill does not stop boot (raised={raised!r})")
        _check(_marker(inner) is None, "after the failure the marker stays unset")
        _check(
            all(r[COL_ESCALATED] is False or r["id"] == "arm-_already_escalated" for r in inner.rows(NAMESPACE, TABLE_AGENT_ROLE_MESSAGE)),
            "after the failure no row is marked",
        )
        _check(
            any(r.levelno >= logging.ERROR and "capped backfill" in r.getMessage() for r in handler.records),
            "the failure is logged at ERROR",
        )

        counting.updates.clear()
        plugin._run_startup_backfills()  # pyright: ignore[reportPrivateUsage]
        _check(_capped_updates(counting) == 1, f"the next boot runs the backfill once ({_capped_updates(counting)})")
        marker = _marker(inner)
        marker_d = cast("dict[str, Any]", marker) if isinstance(marker, dict) else {}
        _check(marker_d.get("cap") == _BOOT_CAP, f"boot passes the configured cap ({marker_d.get('cap')})")
        _check(marker_d.get("rows") == 1, f"at cap {_BOOT_CAP} boot marks only the emit_count=7 row ({marker_d.get('rows')})")
        marked = {str(r["id"]) for r in inner.rows(NAMESPACE, TABLE_AGENT_ROLE_MESSAGE) if r.get(COL_ESCALATION_REASON) == ESCALATION_REASON_CAP}
        _check(marked == {"arm-_over_cap"}, f"the marked row is arm-_over_cap ({sorted(marked)})")

        counting.updates.clear()
        plugin._run_startup_backfills()  # pyright: ignore[reportPrivateUsage]
        _check(_capped_updates(counting) == 0, "a later boot does not mark again")
    finally:
        plugin_logger.removeHandler(handler)


def main() -> int:
    _t4_backfill_semantics()
    _t5_boot_wiring()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
