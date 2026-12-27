#!/usr/bin/env python3
"""Smoke for stop by session id or by asker with a label or a kind.

``terminate_session`` stops one session by id, or every live session whose
asker equals the named asker and whose label and/or kind equal the named ones.
A repeat stops nothing, invokes no host and reports the sessions as already
stopped. The ended record says who stopped it: ``stopped_by_asker`` when the
call names the record's own asker, else ``stopped_by_solet``.

Checks S0-S9, one test method each. Rows are operator-hosted (the degenerate
driver, so no host exists) and the host call ``_terminate_host`` is wrapped by a
mock that counts calls. State is in memory: nothing creates a file.

Run:
    SOLET_NAME=<name>-test PYTHONPATH=plugins/agent_messaging_plugin/src:ananta/src \
        .venv/bin/python3 plugins/agent_messaging_plugin/tests/session_stop_smoke.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface

from _real_state_fake import RealShapeState  # noqa: E402
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE  # noqa: E402

from agent_messaging_plugin import plugin as plugin_module  # noqa: E402  (loads first: breaks the control <-> verbs import cycle)
from agent_messaging_plugin import session_lifecycle_control as control  # noqa: E402
from agent_messaging_plugin import session_stop  # noqa: E402
from agent_messaging_plugin.schema import (  # noqa: E402
    LIFECYCLE_LIVE,
    LIFECYCLE_SPAWNING,
    LIFECYCLE_TERMINATED,
    TABLE_MANAGED_SESSION,
)
from agent_messaging_plugin.session_end_reason import (  # noqa: E402
    STOPPED_BY_ASKER,
    STOPPED_BY_SOLET,
    end_reason_of,
)
from agent_messaging_plugin.session_lifecycle_store import (  # noqa: E402
    ManagedSessionSpec,
    insert_managed_session,
    read_managed_session,
    transition_lifecycle_state,
)
from agent_messaging_plugin.session_stop import StopRequestError, select_for_stop, stop_sessions  # noqa: E402
from agent_messaging_plugin.verb_errors import VerbError  # noqa: E402

DIRECTED_BY = "smoke:session-stop"


class _Orchestrator:
    """Minimal state-service provider for the public verb fixture."""

    def __init__(self, state: StateManagementInterface) -> None:
        self._state = state

    def get_service(self, name: str) -> StateManagementInterface | None:
        return self._state if name == "state_service" else None


def _state() -> StateManagementInterface:
    return cast("StateManagementInterface", RealShapeState())


def _insert(state: StateManagementInterface, agent_instance_id: str, *, asker: str = "", label: str = "", kind: str = "") -> None:
    """An operator-hosted row carrying ``asker``, ``label`` and ``kind``, moved live."""
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id=agent_instance_id,
            label=label,
            session_origin="registered",
            host="operator",
            agent_runtime="claude_code",
        ),
    )
    state.update_state(
        AGENT_ROLE_BINDING_NAMESPACE,
        {"table": TABLE_MANAGED_SESSION, "filters": {"agent_instance_id": agent_instance_id}},
        {"asker": asker, "kind": kind},
    )
    transition_lifecycle_state(
        state,
        agent_instance_id=agent_instance_id,
        from_state=LIFECYCLE_SPAWNING,
        to_state=LIFECYCLE_LIVE,
        directed_by="fixture",
    )


def _row(state: StateManagementInterface, agent_instance_id: str) -> dict[str, Any]:
    return read_managed_session(state, agent_instance_id)


def _host_spy() -> Any:
    """Wrap the real host call so each test can count host invocations."""
    return mock.patch.object(control, "_terminate_host", wraps=control._terminate_host)  # noqa: SLF001


class SessionStopSmoke(unittest.TestCase):
    """S0-S9."""

    def test_s0_modules_load_from_this_tree(self) -> None:
        for module in (session_stop, control):
            self.assertTrue(Path(str(module.__file__)).resolve().is_relative_to(REPO_ROOT), module.__file__)

    def test_s1_id_without_asker_is_stopped_by_the_solet(self) -> None:
        state = _state()
        _insert(state, "agi-s1", asker="alice", label="L")
        result = control.terminate_session(state, agent_instance_id="agi-s1", directed_by=DIRECTED_BY)
        self.assertEqual(_row(state, "agi-s1")["lifecycle_state"], LIFECYCLE_TERMINATED)
        self.assertEqual(end_reason_of(_row(state, "agi-s1")), STOPPED_BY_SOLET)
        self.assertEqual(result["end_reason"], STOPPED_BY_SOLET)

    def test_s2_id_with_its_own_asker_is_stopped_by_the_asker(self) -> None:
        state = _state()
        _insert(state, "agi-s2", asker="alice", label="L")
        result = control.terminate_session(state, agent_instance_id="agi-s2", directed_by=DIRECTED_BY, asker="alice")
        self.assertEqual(end_reason_of(_row(state, "agi-s2")), STOPPED_BY_ASKER)
        self.assertEqual(result["end_reason"], STOPPED_BY_ASKER)

    def test_s3_id_with_another_asker_is_stopped_by_the_solet(self) -> None:
        state = _state()
        _insert(state, "agi-s3", asker="alice", label="L")
        result = control.terminate_session(state, agent_instance_id="agi-s3", directed_by=DIRECTED_BY, asker="bob")
        self.assertEqual(end_reason_of(_row(state, "agi-s3")), STOPPED_BY_SOLET)
        self.assertEqual(result["end_reason"], STOPPED_BY_SOLET)

    def _three(self) -> StateManagementInterface:
        state = _state()
        _insert(state, "agi-a-l", asker="alice", label="L", kind="review")
        _insert(state, "agi-a-m", asker="alice", label="M", kind="review")
        _insert(state, "agi-b-l", asker="bob", label="L", kind="review")
        return state

    def test_s4_selector_stops_only_the_askers_labelled_session(self) -> None:
        state = self._three()
        with _host_spy():
            outcome = stop_sessions(state, asker="alice", label="L", kind=None, directed_by=DIRECTED_BY)
        self.assertEqual(outcome["matched"], 1)
        self.assertEqual(outcome["stopped"], ["agi-a-l"])
        self.assertEqual(outcome["already_stopped"], [])
        self.assertEqual(outcome["failed"], [])
        self.assertEqual(end_reason_of(_row(state, "agi-a-l")), STOPPED_BY_ASKER)
        self.assertEqual(outcome["results"]["agi-a-l"]["end_reason"], STOPPED_BY_ASKER)
        for other in ("agi-a-m", "agi-b-l"):
            self.assertEqual(_row(state, other)["lifecycle_state"], LIFECYCLE_LIVE, other)

    def test_s5_a_repeat_stops_nothing_and_invokes_no_host(self) -> None:
        state = self._three()
        with _host_spy() as host:
            stop_sessions(state, asker="alice", label="L", kind=None, directed_by=DIRECTED_BY)
            again = stop_sessions(state, asker="alice", label="L", kind=None, directed_by=DIRECTED_BY)
        self.assertEqual(again["matched"], 1)
        self.assertEqual(again["stopped"], [])
        self.assertEqual(again["already_stopped"], ["agi-a-l"])
        self.assertEqual(again["already_stopped_total"], 1)
        self.assertEqual(end_reason_of(_row(state, "agi-a-l")), STOPPED_BY_ASKER)
        self.assertEqual(host.call_count, 1)

    def test_s6_asker_and_kind_stop_every_session_of_that_kind(self) -> None:
        state = self._three()
        _insert(state, "agi-a-x", asker="alice", label="L", kind="build")
        outcome = stop_sessions(state, asker="alice", label=None, kind="review", directed_by=DIRECTED_BY)
        self.assertEqual(outcome["stopped"], ["agi-a-l", "agi-a-m"])
        self.assertEqual(outcome["matched"], 2)
        for other in ("agi-a-x", "agi-b-l"):
            self.assertEqual(_row(state, other)["lifecycle_state"], LIFECYCLE_LIVE, other)

    def test_s7_no_call_stops_everything(self) -> None:
        state = self._three()
        for asker, label, kind in (("alice", None, None), (None, "L", None), (None, None, "review"), (None, None, None), ("  ", "L", None), ("alice", "", "")):
            with self.assertRaises(StopRequestError) as caught:
                select_for_stop(state, asker=asker, label=label, kind=kind)
            self.assertEqual(caught.exception.code, "parameter_invalid")
        plugin = plugin_module.AgentMessagingPlugin()
        plugin.orchestrator_ref = _Orchestrator(state)
        for params in ({"asker": "alice"}, {"label": "L"}, {"kind": "review"}, {}, {"agent_instance_id": "agi-a-l", "label": "L"}, {"agent_instance_id": "agi-a-l", "asker": "alice", "kind": "review"}):
            refused = plugin.terminate_session(params, {})
            self.assertEqual(refused["action_status"], "failed", params)
            self.assertEqual(refused["error"]["code"], "parameter_invalid", params)
        for agent_instance_id in ("agi-a-l", "agi-a-m", "agi-b-l"):
            self.assertEqual(_row(state, agent_instance_id)["lifecycle_state"], LIFECYCLE_LIVE, agent_instance_id)

    def test_s8_one_failure_does_not_stop_the_others(self) -> None:
        state = self._three()
        real = control._terminate_host  # noqa: SLF001

        def _host(*args: Any, **kwargs: Any) -> str | None:
            if kwargs["agent_instance_id"] == "agi-a-l":
                raise VerbError("host_unreachable", "patched failure")
            return real(*args, **kwargs)

        with mock.patch.object(control, "_terminate_host", side_effect=_host):
            outcome = stop_sessions(state, asker="alice", label=None, kind="review", directed_by=DIRECTED_BY)
        self.assertEqual(outcome["failed"], [{"agent_instance_id": "agi-a-l", "code": "host_unreachable", "message": "patched failure"}])
        self.assertEqual(outcome["stopped"], ["agi-a-m"])
        self.assertEqual(outcome["matched"], 2)
        self.assertEqual(_row(state, "agi-a-l")["lifecycle_state"], LIFECYCLE_LIVE)

    def test_s9_the_plugin_verb_in_both_modes(self) -> None:
        state = self._three()
        plugin = plugin_module.AgentMessagingPlugin()
        plugin.orchestrator_ref = _Orchestrator(state)
        by_id = plugin.terminate_session({"agent_instance_id": "agi-b-l", "asker": "bob"}, {})
        self.assertEqual(by_id["action_status"], "completed", by_id)
        self.assertEqual(by_id["data"]["end_reason"], STOPPED_BY_ASKER)
        for field in ("registry_checked", "teardown_complete", "not_done"):
            self.assertIn(field, by_id["data"])
        by_selector = plugin.terminate_session({"asker": "alice", "label": "L"}, {})
        self.assertEqual(by_selector["action_status"], "completed", by_selector)
        data = by_selector["data"]
        self.assertEqual(data["stopped"], ["agi-a-l"])
        for field in ("registry_checked", "teardown_complete", "not_done", "end_reason"):
            self.assertIn(field, data["results"]["agi-a-l"])
        self.assertEqual(_row(state, "agi-a-m")["lifecycle_state"], LIFECYCLE_LIVE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
