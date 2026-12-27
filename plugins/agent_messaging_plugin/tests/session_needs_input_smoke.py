#!/usr/bin/env python3
"""Smoke for a session that is waiting on its own question (engine-s5 n1).

A session, or any asker, reports that the session is or is no longer waiting on
a question; list_sessions and session_status then read ``needs_input`` true
while the record has not ended and the report stands. An ended record never
reads needs input, and nothing is written at its end.

Checks N0-N9, one test method each. State is in memory: no test touches a host
or creates a file.

Run:
    SOLET_NAME=<name>-test PYTHONPATH=plugins/agent_messaging_plugin/src:ananta/src \
        .venv/bin/python3 plugins/agent_messaging_plugin/tests/session_needs_input_smoke.py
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
    from collections.abc import Callable

    from ananta.interfaces.state_management_interface import StateManagementInterface

from _real_state_fake import RealShapeState  # noqa: E402

from agent_messaging_plugin import session_input_state  # noqa: E402
from agent_messaging_plugin.plugin import AgentMessagingPlugin  # noqa: E402
from agent_messaging_plugin.schema import (  # noqa: E402
    LIFECYCLE_LIVE,
    LIFECYCLE_TERMINATED,
    TABLE_MANAGED_SESSION,
)
from agent_messaging_plugin.session_input_state import (  # noqa: E402
    InputStateError,
    needs_input_of,
    set_needs_input,
)
from agent_messaging_plugin.session_lifecycle_store import (  # noqa: E402
    ManagedSessionSpec,
    insert_managed_session,
    read_managed_session,
    transition_lifecycle_state,
)
from agent_messaging_plugin.session_lifecycle_verbs import list_sessions, session_status  # noqa: E402

_FIELD = "needs_input_since"
_LABEL = "needs-input-fixture"


class _Orchestrator:
    """Minimal state-service provider for the public verb fixture."""

    def __init__(self, state: StateManagementInterface) -> None:
        self._state = state

    def get_service(self, name: str) -> StateManagementInterface | None:
        return self._state if name == "state_service" else None


class _BeforeGuardedWrite(RealShapeState):
    """Runs ``hook`` once, just before the first guarded needs-input write lands."""

    def __init__(self) -> None:
        super().__init__()
        self.hook: Callable[[], None] | None = None

    def update_state(self, namespace: str, query: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        hook = self.hook
        if hook is not None and query.get("table") == TABLE_MANAGED_SESSION and set(updates) == {_FIELD}:
            self.hook = None
            hook()
        return super().update_state(namespace, query, updates)


def _state() -> StateManagementInterface:
    return cast("StateManagementInterface", RealShapeState())


def _insert(state: StateManagementInterface, agent_instance_id: str) -> None:
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id=agent_instance_id,
            label=_LABEL,
            session_origin="registered",
            host="operator",
            agent_runtime="claude_code",
        ),
    )
    transition_lifecycle_state(
        state,
        agent_instance_id=agent_instance_id,
        from_state="spawning",
        to_state=LIFECYCLE_LIVE,
        directed_by="fixture",
    )


def _end(state: StateManagementInterface, agent_instance_id: str) -> None:
    transition_lifecycle_state(
        state,
        agent_instance_id=agent_instance_id,
        from_state=LIFECYCLE_LIVE,
        to_state=LIFECYCLE_TERMINATED,
        directed_by="fixture",
    )


def _since(state: StateManagementInterface, agent_instance_id: str) -> str:
    return str(read_managed_session(state, agent_instance_id).get(_FIELD) or "")


def _set(state: StateManagementInterface, agent_instance_id: str, needs_input: object) -> dict[str, Any]:
    return set_needs_input(state, agent_instance_id=agent_instance_id, needs_input=needs_input, directed_by="test")


def _listed(state: StateManagementInterface, agent_instance_id: str) -> dict[str, Any]:
    listed = list_sessions(state, {"label": _LABEL})["sessions"]
    rows = [row for row in listed if row["agent_instance_id"] == agent_instance_id]
    if len(rows) != 1:
        raise AssertionError(f"expected one listed row for {agent_instance_id}, got {rows!r}")
    return rows[0]


class SessionNeedsInputSmoke(unittest.TestCase):
    def test_n0_module_loads_from_the_worktree(self) -> None:
        self.assertTrue(Path(session_input_state.__file__).resolve().is_relative_to(REPO_ROOT))

    def test_n1_true_on_a_live_record_reads_needs_input(self) -> None:
        state = _state()
        _insert(state, "agi-n1")
        result = _set(state, "agi-n1", needs_input=True)
        self.assertEqual(
            result,
            {"agent_instance_id": "agi-n1", "needs_input": True, "changed": True, "already_ended": False, "lifecycle_state": LIFECYCLE_LIVE},
        )
        self.assertNotEqual(_since(state, "agi-n1"), "")
        listed = _listed(state, "agi-n1")
        self.assertIs(listed["needs_input"], True)
        self.assertEqual(listed[_FIELD], _since(state, "agi-n1"))
        self.assertIs(session_status(state, "agi-n1")["needs_input"], True)

    def test_n2_true_again_keeps_the_first_time(self) -> None:
        state = _state()
        _insert(state, "agi-n2")
        _set(state, "agi-n2", needs_input=True)
        first = _since(state, "agi-n2")
        again = _set(state, "agi-n2", needs_input=True)
        self.assertIs(again["changed"], False)
        self.assertIs(again["needs_input"], True)
        self.assertEqual(_since(state, "agi-n2"), first)

    def test_n3_false_clears_the_report(self) -> None:
        state = _state()
        _insert(state, "agi-n3")
        _set(state, "agi-n3", needs_input=True)
        cleared = _set(state, "agi-n3", needs_input=False)
        self.assertIs(cleared["changed"], True)
        self.assertIs(cleared["needs_input"], False)
        self.assertEqual(_since(state, "agi-n3"), "")
        self.assertIs(_listed(state, "agi-n3")["needs_input"], False)
        self.assertIs(session_status(state, "agi-n3")["needs_input"], False)

    def test_n4_false_on_a_record_not_blocked_changes_nothing(self) -> None:
        state = _state()
        _insert(state, "agi-n4")
        result = _set(state, "agi-n4", needs_input=False)
        self.assertIs(result["changed"], False)
        self.assertIs(result["needs_input"], False)
        self.assertIs(result["already_ended"], False)

    def test_n5_an_ended_record_never_reads_needs_input(self) -> None:
        state = _state()
        _insert(state, "agi-n5")
        _set(state, "agi-n5", needs_input=True)
        since = _since(state, "agi-n5")
        _end(state, "agi-n5")
        self.assertEqual(_since(state, "agi-n5"), since, "the end writes nothing to the report")
        self.assertIs(needs_input_of(read_managed_session(state, "agi-n5")), False)
        self.assertIs(_listed(state, "agi-n5")["needs_input"], False)
        self.assertIs(session_status(state, "agi-n5")["needs_input"], False)
        for value in (True, False):
            result = _set(state, "agi-n5", needs_input=value)
            self.assertEqual(
                result,
                {"agent_instance_id": "agi-n5", "needs_input": False, "changed": False, "already_ended": True, "lifecycle_state": LIFECYCLE_TERMINATED},
            )
            self.assertEqual(_since(state, "agi-n5"), since, "a call on an ended record writes nothing")

    def test_n6_refusals_write_nothing(self) -> None:
        state = _state()
        _insert(state, "agi-n6")
        for instance, value in (("", True), ("   ", True), (None, True), ("agi-n6", "true"), ("agi-n6", 1), ("agi-n6", None)):
            with self.assertRaises(InputStateError, msg=repr((instance, value))) as caught:
                _set(state, cast("str", instance), needs_input=value)
            self.assertEqual(caught.exception.code, "parameter_invalid")
        self.assertEqual(_since(state, "agi-n6"), "")
        with self.assertRaises(InputStateError) as missing:
            _set(state, "agi-nobody", needs_input=True)
        self.assertEqual(missing.exception.code, "session_not_found")

    def test_n7_a_record_never_reported_reads_not_blocked(self) -> None:
        state = _state()
        _insert(state, "agi-n7")
        self.assertIs(needs_input_of(read_managed_session(state, "agi-n7")), False)
        self.assertIs(_listed(state, "agi-n7")["needs_input"], False)
        self.assertIs(session_status(state, "agi-n7")["needs_input"], False)

    def test_n8_the_plugin_verb_takes_a_call_with_no_call_context(self) -> None:
        state = _state()
        _insert(state, "agi-n8")
        plugin = AgentMessagingPlugin()
        plugin.orchestrator_ref = _Orchestrator(state)
        reported = plugin.session_needs_input({"agent_instance_id": "agi-n8", "needs_input": True}, {})
        self.assertEqual(reported["action_status"], "completed")
        self.assertIs(reported["data"]["changed"], True)
        self.assertIs(reported["data"]["needs_input"], True)
        answered = plugin.session_needs_input({"parameters": {"agent_instance_id": "agi-n8", "needs_input": False}}, {})
        self.assertEqual(answered["action_status"], "completed")
        self.assertIs(answered["data"]["needs_input"], False)
        missing = plugin.session_needs_input({"agent_instance_id": "agi-nobody", "needs_input": True}, {})
        self.assertEqual(missing["error"]["code"], "session_not_found")
        invalid = plugin.session_needs_input({"agent_instance_id": "agi-n8", "needs_input": "yes"}, {})
        self.assertEqual(invalid["error"]["code"], "parameter_invalid")

    def test_n9_a_write_that_loses_a_race_reads_back(self) -> None:
        raced = _BeforeGuardedWrite()
        state = cast("StateManagementInterface", raced)
        _insert(state, "agi-n9-end")
        raced.hook = lambda: _end(state, "agi-n9-end")
        ended = _set(state, "agi-n9-end", needs_input=True)
        self.assertIsNone(raced.hook, "the end ran between the read and the guarded write")
        self.assertIs(ended["already_ended"], True)
        self.assertIs(ended["changed"], False)
        self.assertEqual(_since(state, "agi-n9-end"), "", "the guarded write missed: no time on an ended record")

        _insert(state, "agi-n9-twice")
        firsts: list[str] = []

        def concurrent_true() -> None:
            inner = _set(state, "agi-n9-twice", needs_input=True)
            self.assertIs(inner["changed"], True)
            firsts.append(_since(state, "agi-n9-twice"))

        raced.hook = concurrent_true
        outer = _set(state, "agi-n9-twice", needs_input=True)
        self.assertEqual(len(firsts), 1, "the concurrent call ran between the read and the guarded write")
        self.assertIs(outer["changed"], False)
        self.assertIs(outer["needs_input"], True)
        self.assertEqual(_since(state, "agi-n9-twice"), firsts[0], "the first time stays")


if __name__ == "__main__":
    unittest.main()
