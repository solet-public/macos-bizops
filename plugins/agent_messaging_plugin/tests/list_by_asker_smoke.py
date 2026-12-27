#!/usr/bin/env python3
"""Smoke for listing sessions by asker, kind and label (engine-s5 l1).

``list_sessions`` filters by ``asker`` and ``kind`` as well as ``label``, ``host``
and ``lifecycle_state``. Each is an exact text match on the stored column of that
name and several are ANDed. ``asker`` alone is a fleet filter: it does not refuse
as ``filter_required``, and it returns that asker's sessions, ended ones included
unless ``live_only`` is true, paged by the existing cursor.

Checks L0-L9, one test method each. State is in memory: no test touches a real
database, a host or a file.

Fixture: asker A has three live rows (label x kind k1, label x kind k2, label y
kind k1) and one terminated row (label x kind k1); asker B has two rows; one row
has no asker.

Run:
    SOLET_NAME=<name>-test PYTHONPATH=plugins/agent_messaging_plugin/src:ananta/src \
        .venv/bin/python3 plugins/agent_messaging_plugin/tests/list_by_asker_smoke.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface

from _real_state_fake import RealShapeState  # noqa: E402

from agent_messaging_plugin import session_lifecycle_verbs, session_list  # noqa: E402
from agent_messaging_plugin.plugin import AgentMessagingPlugin  # noqa: E402
from agent_messaging_plugin.schema import LIFECYCLE_LIVE, LIFECYCLE_SPAWNING, LIFECYCLE_TERMINATED  # noqa: E402
from agent_messaging_plugin.session_end_reason import FINISHED  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import (  # noqa: E402
    ManagedSessionSpec,
    insert_managed_session,
    transition_lifecycle_state,
)
from agent_messaging_plugin.session_lifecycle_verbs import VerbError, list_sessions  # noqa: E402

# (agent_instance_id, asker, label, kind, ended)
_FIXTURE: tuple[tuple[str, str, str, str, bool], ...] = (
    ("agi-la-a1", "A", "x", "k1", False),
    ("agi-la-a2", "A", "x", "k2", False),
    ("agi-la-a3", "A", "y", "k1", False),
    ("agi-la-a4", "A", "x", "k1", True),
    ("agi-la-b1", "B", "x", "k1", False),
    ("agi-la-b2", "B", "y", "k2", False),
    ("agi-la-none", "", "x", "k1", False),
)
_A_IDS = ("agi-la-a1", "agi-la-a2", "agi-la-a3", "agi-la-a4")


class _Orchestrator:
    """Minimal state-service provider for the public verb fixture."""

    def __init__(self, state: StateManagementInterface) -> None:
        self._state = state

    def get_service(self, name: str) -> StateManagementInterface | None:
        return self._state if name == "state_service" else None


def _fixture_state() -> StateManagementInterface:
    state = cast("StateManagementInterface", RealShapeState())
    for agent_instance_id, asker, label, kind, ended in _FIXTURE:
        insert_managed_session(
            state,
            ManagedSessionSpec(
                agent_instance_id=agent_instance_id,
                host="tmux",
                label=label,
                asker=asker,
                kind=kind,
                agent_runtime="claude_code",
            ),
        )
        transition_lifecycle_state(
            state,
            agent_instance_id=agent_instance_id,
            from_state=LIFECYCLE_SPAWNING,
            to_state=LIFECYCLE_LIVE,
            directed_by="fixture",
        )
        if ended:
            transition_lifecycle_state(
                state,
                agent_instance_id=agent_instance_id,
                from_state=LIFECYCLE_LIVE,
                to_state=LIFECYCLE_TERMINATED,
                directed_by="fixture",
                end_reason=FINISHED,
            )
    return state


def _ids(result: dict[str, Any]) -> list[str]:
    return [str(row["agent_instance_id"]) for row in result["sessions"]]


class ListByAskerSmoke(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _fixture_state()

    def _list(self, filters: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return list_sessions(self.state, filters, **kwargs)

    def test_l0_modules_load_from_the_worktree(self) -> None:
        for module in (session_list, session_lifecycle_verbs):
            self.assertTrue(
                Path(str(module.__file__)).resolve().is_relative_to(REPO_ROOT),
                f"{module.__name__} loaded from {module.__file__}, outside {REPO_ROOT}",
            )

    def test_l1_asker_alone_returns_exactly_that_askers_sessions(self) -> None:
        result = self._list({"asker": "A"})
        self.assertEqual(sorted(_ids(result)), sorted(_A_IDS))
        self.assertEqual(result["returned"], 4)
        self.assertFalse(result["truncated"])

    def test_l2_asker_and_label_are_anded(self) -> None:
        self.assertEqual(sorted(_ids(self._list({"asker": "A", "label": "x"}))), ["agi-la-a1", "agi-la-a2", "agi-la-a4"])

    def test_l3_asker_and_kind_are_anded(self) -> None:
        self.assertEqual(sorted(_ids(self._list({"asker": "A", "kind": "k1"}))), ["agi-la-a1", "agi-la-a3", "agi-la-a4"])

    def test_l4_asker_label_and_kind_are_anded(self) -> None:
        self.assertEqual(sorted(_ids(self._list({"asker": "A", "label": "x", "kind": "k1"}))), ["agi-la-a1", "agi-la-a4"])

    def test_l5_an_asker_with_no_sessions_returns_none(self) -> None:
        result = self._list({"asker": "C"})
        self.assertEqual(result["returned"], 0)
        self.assertEqual(result["sessions"], [])

    def test_l6_the_match_is_exact_text(self) -> None:
        self.assertEqual(self._list({"asker": "A "})["sessions"], [])
        self.assertEqual(self._list({"asker": "a"})["sessions"], [])

    def test_l7_the_cursor_walks_one_askers_sessions_once_each_in_created_order(self) -> None:
        whole = self._list({"asker": "A"})
        expected = _ids(whole)
        self.assertEqual(sorted(expected), sorted(_A_IDS))
        self.assertEqual(
            expected,
            [str(row["agent_instance_id"]) for row in sorted(whole["sessions"], key=lambda row: (row["created_at"], row["id"]))],
            "the roster is ordered by created_at then id",
        )
        walked: list[str] = []
        cursor: dict[str, Any] | None = None
        for _ in range(len(_A_IDS) + 1):
            page = self._list(
                {"asker": "A"},
                limit=1,
                after_created_at=cursor["created_at"] if cursor else None,
                after_id=cursor["id"] if cursor else None,
            )
            walked.extend(_ids(page))
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertIsNone(cursor, "the walk ended inside its bound")
        self.assertEqual(walked, expected)

    def test_l8_live_only_leaves_the_ended_session_out(self) -> None:
        self.assertEqual(sorted(_ids(self._list({"asker": "A"}, live_only=True))), ["agi-la-a1", "agi-la-a2", "agi-la-a3"])

    def test_l9_the_public_verb_takes_asker_alone_and_rows_carry_asker_and_kind(self) -> None:
        plugin = AgentMessagingPlugin()
        plugin.orchestrator_ref = _Orchestrator(self.state)
        result = plugin.list_sessions({"asker": "A"}, {})
        self.assertEqual(result["action_status"], "completed", result)
        sessions = result["data"]["sessions"]
        self.assertEqual(sorted(str(row["agent_instance_id"]) for row in sessions), sorted(_A_IDS))
        stored_kinds = {agent_instance_id: kind for agent_instance_id, asker, _label, kind, _ended in _FIXTURE if asker == "A"}
        for row in sessions:
            self.assertEqual(row["asker"], "A")
            self.assertEqual(row["kind"], stored_kinds[str(row["agent_instance_id"])])
        with self.assertRaises(VerbError) as refused:
            list_sessions(self.state, {})
        self.assertEqual(refused.exception.code, "filter_required", "no filter at all still refuses")


if __name__ == "__main__":
    unittest.main()
