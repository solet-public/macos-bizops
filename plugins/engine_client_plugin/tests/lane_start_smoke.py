#!/usr/bin/env python3
"""T1: the engine client's local start path over the lane workspace journal and messaging.

start_lane_effect applies a grant through the real lane workspace journal, reserves the claim of
one launch identity, starts the session through messaging's ensure_session and reads the accepted
first turn through read_accepted_user_turn. Messaging is a fake here: it answers only the reply
kinds of its contract, keeps one stored decision per (asker, label), counts host launches, and can
raise or fail with a fault that carries the workspace path and the first message, as a real host
fault can. The journal fetches its commit from the HTTPS source that lane_workspace_journal_smoke
serves, so this file imports that fixture. No PostgreSQL is needed.

The leak checks walk the decoded strings of each reply. A string that carries the first message or
a local path, in any of its forms, fails the test; the logical workspace_id is the one exempt key.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

from ananta.error_handling import PluginError
from engine_client_plugin import lane_start, lane_workspace
from engine_client_plugin.messaging_calls import MessagingProcesses, resolve_messaging
from engine_client_plugin.plugin import EngineClientPlugin
from lane_workspace_journal_smoke import _JournalCase

# A multi-line first message with non-ASCII text: its newlines and accents are where a leak hides.
FIRST_MESSAGE = "Start the lane: read the grant and report.\nRéponse: ñandú — ok, report back in one line.\n"
OTHER_MESSAGE = "A second first message, different in every byte.\n"
REPLY_KEYS = {"state", "code", "request_id", "grant_id", "transmission_id", "claim_id", "workspace_id", "commit", "agent_instance_id", "turn", "already_started"}
READ_KEYS = {"asker", "label", "invocation_digest", "agent_instance_id"}
FOREIGN_CLAIM = "lane-start-foreign"
START_BOUND_SECONDS = 30


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"action_status": "completed", "data": data, "actions": [], "error": None, "timestamp": "2026-12-19T00:00:00+00:00"}


def _failed(code: str, message: str = "refused") -> dict[str, Any]:
    error = {"type": "agent_messaging_error", "code": code, "message": message, "details": {}, "severity": "error", "timestamp": "2026-12-19T00:00:00+00:00"}
    return {"action_status": "failed", "data": {}, "actions": [], "error": error, "timestamp": "2026-12-19T00:00:00+00:00"}


def _first_message_forms() -> set[str]:
    """The first message as it could show in a decoded string: whole, stripped, JSON-escaped, and each line of 8 or more characters."""
    forms = {FIRST_MESSAGE, FIRST_MESSAGE.strip(), json.dumps(FIRST_MESSAGE)[1:-1]}
    for line in FIRST_MESSAGE.splitlines():
        if len(line) >= 8:
            forms.update({line, line.strip(), json.dumps(line)[1:-1]})
    return forms


def _decoded_strings(value: object, skip: frozenset[str] = frozenset()) -> list[str]:
    """Every string a reply carries, decoded, with its keys. A key named in skip is a logical identifier and is exempt."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        found: list[str] = []
        for key, item in cast("dict[str, object]", value).items():
            if key not in skip:
                found.extend([key, *_decoded_strings(item)])
        return found
    if isinstance(value, list):
        return [text for item in cast("list[object]", value) for text in _decoded_strings(item)]
    return []


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class FakeMessaging:
    """The two messaging processes, answered in the reply kinds of their contracts, and their faults.

    A first decision for (asker, label) counts one host launch; every later presentation returns
    the stored decision with already_started true. ensure_kind and read_kind select the reply or
    the fault; a fault carries the workspace path and the first message. session_override and
    already_started_value replace one field of an acknowledged reply, to pin the reply's guards.
    """

    on_ensure: Callable[[dict[str, Any]], object] = staticmethod(lambda params: None)

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.decisions: dict[tuple[str, str], dict[str, Any]] = {}
        self.launches = 0
        self.ensure_calls = 0
        self.supplier_workspaces: list[Path | None] = []
        self.read_calls = 0
        self.workspace = ""
        self.ensure_kind = "acknowledged"
        self.refusal_code = "model_off"
        self.refusal_payload: str | None = None
        self.lost_reply = False
        self.read_kind = "accepted"
        self.session_override: str | None = None
        self.already_started_value: object = None
        self.turn = {"turn_id": "turn_first", "sequence": 1, "byte_count": len(FIRST_MESSAGE.encode("utf-8")), "sha256": _digest(FIRST_MESSAGE)}

    def select_model_cell_for_kind(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del params, state
        raise AssertionError("the start path makes no REACH policy read")

    def refresh_model_capability_catalog(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del params, state
        raise AssertionError("the start path makes no catalog refresh")

    def ensure_session(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        self.on_ensure(params)
        with self.lock:
            self.ensure_calls += 1
            self.supplier_workspaces.append(state.get("supplier_workspace"))
            self.workspace = str(params["workspace"])
            if self.ensure_kind == "raise":
                raise RuntimeError(self._carrier())
            replies = {
                "failed": _failed("session_supply_failed", self._carrier()),
                "pending": _ok({"kind": "pending", "reason": "launch_busy", "detail": {}}),
                "malformed": _ok({"kind": "acknowledged", "already_started": False}),
            }
            if self.ensure_kind in replies:
                return replies[self.ensure_kind]
            key = (str(params["asker"]).strip(), str(params["label"]))
            stored = self.decisions.get(key)
            already = stored is not None
            if stored is None:
                stored = self.decisions[key] = self._decide(params)
            if self.lost_reply:
                self.lost_reply = False
                raise RuntimeError("the reply was lost after the decision")
            already_value: object = already if self.already_started_value is None else self.already_started_value
            return _ok({**stored, "already_started": already_value})

    def read_accepted_user_turn(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del state
        with self.lock:
            self.read_calls += 1
            if set(params) != READ_KEYS:
                return _failed("unexpected_fields")
            if self.read_kind == "raise":
                raise RuntimeError(self._carrier())
            accepted = _ok({"state": "accepted", **self.turn})
            replies = {
                "failed": _failed("session_supply_failed", self._carrier()),
                "conflicting": _failed("conflicting"),
                "pending": _ok({"state": "pending"}),
                "unavailable": _ok({"state": "unavailable"}),
                "malformed_turn": _ok({"state": "accepted", **self.turn, "turn_id": f"{self.workspace}/turn"}),
            }
            return replies.get(self.read_kind, accepted)

    def session_ref(self) -> str:
        """The instance the fake admitted for the first key."""
        for stored in self.decisions.values():
            committed = stored.get("committed")
            if isinstance(committed, dict) and committed.get("session_ref"):
                return str(committed["session_ref"])
        raise AssertionError("no session was admitted")

    def _carrier(self) -> str:
        """A host fault's text: it names the workspace path and carries the first message, as a real fault can."""
        return f"host fault at {self.workspace}: {FIRST_MESSAGE}"

    def _decide(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = {"asker": params["asker"], "label": params["label"], "invocation_digest": params["invocation_digest"]}
        if self.ensure_kind == "refused":
            payload = self.refusal_payload or json.dumps({"code": self.refusal_code, "message": "refused", "data": {}}, sort_keys=True, separators=(",", ":"))
            return {"kind": "refused", "requested": requested, "committed": {"decision": "refused", "session_ref": None}, "fact": {"kind": "refused", "payload_canonical": payload}}
        if self.ensure_kind == "conflicting":
            return {"kind": "conflicting", "requested": requested, "committed": {"decision": "started", "session_ref": None}, "field": "invocation_digest"}
        self.launches += 1
        session = self.session_override or f"agi-{uuid4().hex}"
        committed = {"asker": params["asker"], "label": params["label"], "invocation_digest": params["invocation_digest"], "decision": "started", "session_ref": session}
        return {"kind": "acknowledged", "requested": requested, "committed": committed}


class LaneStartCase(_JournalCase):
    """The journal's HTTPS fixture, with the journal rooted in a fresh APP_HOME for this test."""

    def setUp(self) -> None:
        super().setUp()
        self.home = self.case / "home"
        self.base = self.home / "data" / "plugin_data" / "engine_client_plugin"
        self.enterContext(patch.dict(os.environ, {"APP_HOME": str(self.home)}))
        self.messaging = FakeMessaging()
        self.address: dict[str, object] = {"supplier_id": "S1", "store_id": "D1", "generation": self.generation}

    def _params(self, **changes: object) -> dict[str, Any]:
        """Seventeen fields: the ten grant fields of the journal and the seven launch fields. Each call mints a new grant."""
        fields: dict[str, Any] = self._grant()
        fields.update({"asker": "lane-owner", "label": "lane-create", "invocation_digest": _digest(FIRST_MESSAGE), "first_message": FIRST_MESSAGE, "agent_runtime": "claude", "model": "claude-haiku-5-5", "effort": "xhigh"})
        fields.update(changes)
        return fields

    def _bounded(self, call: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
        """One start call on a daemon worker with a bound: a hang fails the test and does not stall the gate."""
        outcome: list[dict[str, Any]] = []
        worker = threading.Thread(target=lambda: outcome.append(call(*args)), daemon=True)
        worker.start()
        worker.join(timeout=START_BOUND_SECONDS)
        if worker.is_alive():
            self.fail(f"{call.__name__} did not return within {START_BOUND_SECONDS} seconds: a lock is held or a call is stuck")
        if not outcome:
            self.fail(f"{call.__name__} raised instead of answering")
        return outcome[0]

    def _start(self, params: dict[str, Any]) -> dict[str, Any]:
        envelope = self._bounded(lane_start.start_lane_effect, params, self.address, MessagingProcesses(self.messaging))
        self.assertEqual(envelope["action_status"], "completed")
        return dict(envelope["data"])

    def _assert_no_leak(self, reply: dict[str, Any]) -> None:
        """No decoded string of the reply carries the first message, a local path, or the basename of the workspace."""
        workspace = self.messaging.workspace
        fragments = _first_message_forms()
        for path in (str(self.home), str(self.base), workspace):
            if path:
                fragments.add(path)
                fragments.add(str(Path(path).parent))
        if workspace:
            fragments.add(Path(workspace).name)
        for text in _decoded_strings(reply, skip=frozenset({"workspace_id"})):
            for fragment in sorted(fragments):
                self.assertNotIn(fragment, text)

    def _receipt(self, params: dict[str, Any]) -> dict[str, Any]:
        envelope = lane_workspace.lane_process("read_lane_receipt", {"grant_id": params["grant_id"]}, self.address)
        self.assertEqual(envelope["action_status"], "completed")
        return dict(envelope["data"]["receipt"])

    def _claim_states(self, params: dict[str, Any]) -> list[str]:
        """The states of every claim of the grant, sorted."""
        return sorted(claim["state"] for claim in self._receipt(params)["claims"])

    def _store_files(self) -> list[Path]:
        return [path for path in self.base.rglob("*") if path.is_file()] if self.base.exists() else []

    def _workspace_dirs(self) -> list[Path]:
        root = self.base / "lane_workspaces"
        return sorted(root.iterdir()) if root.exists() else []

    def _settle(self, params: dict[str, Any]) -> dict[str, Any]:
        envelope = lane_workspace.lane_process("settle_lane_grant", self._route(params), self.address)
        self.assertEqual(envelope["action_status"], "completed")
        return dict(envelope["data"]["receipt"])


class StartPathSmoke(LaneStartCase):
    def test_accepts_with_logical_identifiers_and_no_path_or_text(self) -> None:
        params = self._params()
        reply = self._start(params)
        self.assertEqual(set(reply), REPLY_KEYS)
        self.assertEqual((reply["state"], reply["code"]), ("accepted", None))
        self.assertEqual(reply["agent_instance_id"], self.messaging.session_ref())
        self.assertEqual(reply["turn"], self.messaging.turn)
        self.assertFalse(reply["already_started"])
        self.assertRegex(str(reply["claim_id"]), r"^lane-start-[0-9a-f]{40}$")
        self.assertEqual(reply["commit"], self.commit)
        self.assertTrue(str(reply["workspace_id"]).startswith("w_"))
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self.messaging.supplier_workspaces, [None])
        self.assertTrue(Path(self.messaging.workspace).is_dir())
        self._assert_no_leak(reply)

    def test_ordinary_start_omits_supplier_provenance_without_changing_the_launch_identity(self) -> None:
        params = self._params(agent_runtime="codex", model="codex-fixture-model")
        refused = self._start({**params, "supplier_workspace": self.messaging.workspace})
        self.assertEqual((refused["state"], refused["code"]), ("refused", "unexpected_fields"))
        self.assertEqual(self.messaging.launches, 0)
        first, replay = self._start(params), self._start(params)
        self.assertEqual(first["state"], "accepted")
        self.assertEqual(first["claim_id"], lane_start._claim_id(params))
        self.assertEqual(replay, {**first, "already_started": True})
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self.messaging.supplier_workspaces, [None, None])

    def test_replays_return_the_stored_reply_and_never_launch_twice(self) -> None:
        params = self._params()
        first = self._start(params)
        sequential = [self._start(params) for _ in range(2)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            concurrent = list(pool.map(lambda _: self._start(params), range(4)))
        for replay in (*sequential, *concurrent):
            self.assertTrue(replay["already_started"])
            self.assertEqual({**replay, "already_started": False}, first)
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(len(self._workspace_dirs()), 1)
        self.assertEqual(self._claim_states(params), ["open"])

    def test_one_claim_and_one_report_across_a_sequential_replay(self) -> None:
        params = self._params()
        calls: list[str] = []
        real = lane_workspace.lane_process

        def spy(name: str, call_params: dict[str, Any], address: dict[str, object]) -> dict[str, Any]:
            calls.append(name)
            return real(name, call_params, address)

        with patch.object(lane_workspace, "lane_process", side_effect=spy):
            self._start(params)
            self._start(params)
            self._start(params)
        self.assertEqual(calls.count("reserve_lane_effect"), 1)
        self.assertEqual(calls.count("report_lane_effect"), 1)

    def test_settled_grant_is_refused_before_any_messaging_call(self) -> None:
        params = self._params()
        self._settle(params)
        reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("refused", "grant_settled"))
        self.assertEqual(self.messaging.ensure_calls, 0)
        self.assertEqual(self.messaging.read_calls, 0)

    def test_refused_launch_reconciles_the_claim_and_a_settle_completes(self) -> None:
        self.messaging.ensure_kind = "refused"
        params = self._params()
        reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("refused", "model_off"))
        self.assertEqual(self._claim_states(params), ["reconciled"])
        self.assertEqual(self.messaging.launches, 0)
        settled = self._settle(params)
        self.assertEqual(settled["state"], "settled")
        self.assertFalse(Path(self.messaging.workspace).exists())

    def test_a_refused_identity_is_reconciled_and_another_label_may_start(self) -> None:
        self.messaging.ensure_kind = "refused"
        params = self._params()
        first = self._start(params)
        self.assertEqual((first["state"], first["code"]), ("refused", "model_off"))
        self.messaging.ensure_kind = "acknowledged"
        second = self._start(dict(params, label="lane-next"))
        self.assertEqual((second["state"], second["code"]), ("accepted", None))
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self._claim_states(params), ["open", "reconciled"])

    def test_pending_launch_keeps_the_claim_reserved_and_settle_answers_settling(self) -> None:
        self.messaging.ensure_kind = "pending"
        params = self._params()
        reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("pending", "launch_busy"))
        self.assertEqual(self._claim_states(params), ["reserved"])
        self.assertEqual(self._settle(params)["state"], "settling")

    def test_effect_unknown_keeps_the_claim_reserved_and_a_replay_stores_one_launch(self) -> None:
        self.messaging.lost_reply = True
        params = self._params()
        reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "launch_unknown"))
        self.assertEqual(self._claim_states(params), ["reserved"])
        replay = self._start(params)
        self.assertEqual((replay["state"], replay["code"], replay["already_started"]), ("accepted", None, True))
        self.assertEqual(self._claim_states(params), ["open"])
        self.assertEqual(self.messaging.launches, 1)

    def test_another_label_of_one_grant_is_refused_while_the_first_claim_is_open(self) -> None:
        params = self._params()
        self.assertEqual(self._start(params)["state"], "accepted")
        second = self._start(dict(params, label="lane-second"))
        self.assertEqual((second["state"], second["code"]), ("refused", "claim_conflict"))
        self.assertEqual(self.messaging.ensure_calls, 1)
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self._claim_states(params), ["open"])

    def test_another_asker_of_one_grant_is_refused_while_the_first_claim_is_open(self) -> None:
        params = self._params()
        self.assertEqual(self._start(params)["state"], "accepted")
        second = self._start(dict(params, asker="another-owner"))
        self.assertEqual((second["state"], second["code"]), ("refused", "claim_conflict"))
        self.assertEqual(self.messaging.ensure_calls, 1)
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self._claim_states(params), ["open"])

    def test_four_concurrent_first_starts_of_one_grant_launch_once(self) -> None:
        base = self._params()
        variants = [dict(base, label=f"lane-{number}") for number in range(4)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(self._start, variants))
        outcomes = sorted((reply["state"], reply["code"]) for reply in replies)
        self.assertEqual(outcomes, [("accepted", None), ("refused", "claim_conflict"), ("refused", "claim_conflict"), ("refused", "claim_conflict")])
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self._claim_states(base), ["open"])

    def test_a_different_launch_identity_is_refused_while_the_first_claim_is_reserved(self) -> None:
        self.messaging.lost_reply = True
        params = self._params()
        first = self._start(params)
        self.assertEqual((first["state"], first["code"]), ("effect_unknown", "launch_unknown"))
        variants = {
            "first_message": dict(params, first_message=OTHER_MESSAGE, invocation_digest=_digest(OTHER_MESSAGE)),
            "model": dict(params, model="claude-sonnet-5-5"),
            "label": dict(params, label="lane-other"),
        }
        for change, variant in variants.items():
            with self.subTest(change=change):
                reply = self._start(variant)
                self.assertEqual((reply["state"], reply["code"]), ("refused", "claim_conflict"))
                self.assertEqual(self.messaging.ensure_calls, 1)
                self.assertEqual(self._claim_states(params), ["reserved"])
        settled = self._settle(params)
        self.assertEqual((settled["state"], settled["reason"]), ("settling", "claim_unreconciled"))
        self.assertTrue(Path(self.messaging.workspace).is_dir())

    def test_a_foreign_claim_between_reserve_and_reread_refuses_with_zero_messaging_calls(self) -> None:
        real = lane_workspace.lane_process

        def inject(name: str, call_params: dict[str, Any], address: dict[str, object]) -> dict[str, Any]:
            envelope = real(name, call_params, address)
            if name == "reserve_lane_effect" and call_params["claim_id"] != FOREIGN_CLAIM:
                real(name, {"grant_id": call_params["grant_id"], "claim_id": FOREIGN_CLAIM}, address)
            return envelope

        params = self._params()
        with patch.object(lane_workspace, "lane_process", side_effect=inject):
            reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("refused", "claim_conflict"))
        self.assertEqual(self.messaging.ensure_calls, 0)
        self.assertEqual(self._claim_states(params), ["reserved", "reserved"])


class StartRaceSmoke(LaneStartCase):
    """The claim states a second identity meets: a reserved claim beside a live one, a stale read, a refused identity and a recorded one beside another claim, and the faults that leave a claim or a lock."""

    def test_a_recorded_reserved_identity_refuses_beside_a_live_claim_with_zero_ensure(self) -> None:
        real = lane_workspace.lane_process
        params = self._params()
        other = dict(params, label="lane-b")
        other_claim = lane_start._claim_id(other)

        def inject(name: str, call_params: dict[str, Any], address: dict[str, object]) -> dict[str, Any]:
            envelope = real(name, call_params, address)
            if name == "reserve_lane_effect" and call_params["claim_id"] != other_claim:
                real(name, {"grant_id": call_params["grant_id"], "claim_id": other_claim}, address)
            return envelope

        with patch.object(lane_workspace, "lane_process", side_effect=inject):
            reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("refused", "claim_conflict"))
        self.assertEqual(self._claim_states(params), ["reserved", "reserved"])
        for presented in (params, other):
            with self.subTest(label=presented["label"]):
                again = self._start(presented)
                self.assertEqual((again["state"], again["code"]), ("refused", "claim_conflict"))
        self.assertEqual(self.messaging.ensure_calls, 0)
        self.assertEqual(self.messaging.launches, 0)
        self.assertEqual(self._claim_states(params), ["reserved", "reserved"])

    def test_the_asymmetric_race_refuses_the_second_identity_and_then_refuses_its_replay(self) -> None:
        params = self._params()
        second = dict(params, label="lane-second")
        self.assertEqual(self._start(params)["state"], "accepted")
        real = lane_workspace.lane_process
        stale = {"pending": True}

        def stale_precheck(name: str, call_params: dict[str, Any], address: dict[str, object]) -> dict[str, Any]:
            if name == "read_lane_receipt" and stale["pending"]:
                stale["pending"] = False
                return _ok({"receipt": {"claims": []}})
            return real(name, call_params, address)

        with patch.object(lane_workspace, "lane_process", side_effect=stale_precheck):
            refused = self._start(second)
        self.assertEqual((refused["state"], refused["code"]), ("refused", "claim_conflict"))
        self.assertEqual(self._claim_states(params), ["open", "reserved"])
        self.assertEqual(self.messaging.launches, 1)
        again = self._start(second)
        self.assertEqual((again["state"], again["code"]), ("refused", "claim_conflict"))
        self.assertEqual(self.messaging.ensure_calls, 1)
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self._claim_states(params), ["open", "reserved"])

    def test_a_refused_identity_replays_its_refusal_beside_an_open_claim(self) -> None:
        self.messaging.ensure_kind = "refused"
        params = self._params()
        first = self._start(params)
        self.assertEqual((first["state"], first["code"]), ("refused", "model_off"))
        self.messaging.ensure_kind = "acknowledged"
        self.assertEqual(self._start(dict(params, label="lane-next"))["state"], "accepted")
        replay = self._start(params)
        self.assertEqual((replay["state"], replay["code"]), ("refused", "model_off"))
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self._claim_states(params), ["open", "reconciled"])

    def test_a_back_off_settled_before_a_hand_report_refuses_the_reported_claim_with_grant_settled(self) -> None:
        """The hand route the text prescribes: settle first (settling, claim_unreconciled, workspace kept), then report the back-off reconciled; a presentation then answers grant_settled with no ensure call."""
        real = lane_workspace.lane_process
        params = self._params()
        other = dict(params, label="lane-b")
        other_claim = lane_start._claim_id(other)
        self.assertEqual(self._start(params)["state"], "accepted")
        stale = {"pending": True}

        def stale_precheck(name: str, call_params: dict[str, Any], address: dict[str, object]) -> dict[str, Any]:
            if name == "read_lane_receipt" and stale["pending"]:
                stale["pending"] = False
                return _ok({"receipt": {"claims": []}})
            return real(name, call_params, address)

        with patch.object(lane_workspace, "lane_process", side_effect=stale_precheck):
            backed = self._start(other)
        self.assertEqual((backed["state"], backed["code"]), ("refused", "claim_conflict"))
        self.assertEqual(self._claim_states(params), ["open", "reserved"])
        settled = self._settle(params)
        self.assertEqual((settled["state"], settled["reason"]), ("settling", "claim_unreconciled"))
        self.assertTrue(Path(self.messaging.workspace).is_dir())
        reported = real("report_lane_effect", {"grant_id": params["grant_id"], "claim_id": other_claim, "state": "reconciled"}, self.address)
        self.assertEqual(reported["action_status"], "completed")
        calls_before = self.messaging.ensure_calls
        again = self._start(other)
        self.assertEqual((again["state"], again["code"]), ("refused", "grant_settled"))
        self.assertEqual(self.messaging.ensure_calls, calls_before)
        self.assertEqual(self.messaging.launches, 1)
        self.assertTrue(Path(self.messaging.workspace).is_dir())

    def test_a_recorded_open_identity_replays_beside_a_reserved_claim(self) -> None:
        params = self._params()
        self.assertEqual(self._start(params)["state"], "accepted")
        other_claim = lane_start._claim_id(dict(params, label="lane-b"))
        lane_workspace.lane_process("reserve_lane_effect", {"grant_id": params["grant_id"], "claim_id": other_claim}, self.address)
        replay = self._start(params)
        self.assertEqual((replay["state"], replay["code"], replay["already_started"]), ("accepted", None, True))
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self.messaging.ensure_calls, 2)
        self.assertEqual(self._claim_states(params), ["open", "reserved"])

    def test_a_fault_inside_the_locked_section_releases_the_grant_lock(self) -> None:
        params = self._params()
        carrier = f"host fault at {self.home}: {FIRST_MESSAGE}"
        with patch.object(lane_start._Run, "_claim", side_effect=RuntimeError(carrier)):
            reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "start_unexpected"))
        self._assert_no_leak(reply)
        lock = lane_start._grant_lock(str(params["grant_id"]))
        self.assertTrue(lock.acquire(blocking=False))
        lock.release()
        self.assertEqual(self._start(params)["state"], "accepted")
        self.assertEqual(self.messaging.launches, 1)

    def test_a_receipt_read_failing_after_a_launch_leaves_the_claim_reserved_and_a_replay_settles_it(self) -> None:
        real = lane_workspace.lane_process
        params = self._params()

        def failing_read(name: str, call_params: dict[str, Any], address: dict[str, object]) -> dict[str, Any]:
            if name == "read_lane_receipt" and self.messaging.ensure_calls == 1:
                return {"action_status": "failed", "data": {}, "actions": [], "error": {"code": "journal_unavailable"}, "timestamp": "2026-12-19T00:00:00+00:00"}
            return real(name, call_params, address)

        with patch.object(lane_workspace, "lane_process", side_effect=failing_read):
            reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "journal_unavailable"))
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self._claim_states(params), ["reserved"])
        replay = self._start(params)
        self.assertEqual((replay["state"], replay["code"], replay["already_started"]), ("accepted", None, True))
        self.assertEqual(self.messaging.launches, 1)
        self.assertEqual(self._claim_states(params), ["open"])


class StartGuardSmoke(LaneStartCase):
    """The field, reply, fault and plugin guards of the start path, each pinned by a case that fails without it."""

    def test_one_whitespace_byte_difference_is_refused_with_zero_effects(self) -> None:
        params = self._params(first_message=FIRST_MESSAGE + " ")
        reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("refused", "invocation_digest_mismatch"))
        self.assertEqual(self.messaging.ensure_calls, 0)
        self.assertEqual(self._store_files(), [])
        self._assert_no_leak(reply)

    def test_extra_or_missing_field_is_refused_with_zero_effects(self) -> None:
        extra = self._params(unplanned="value")
        missing = self._params()
        del missing["model"]
        for params in (extra, missing):
            reply = self._start(params)
            self.assertEqual((reply["state"], reply["code"]), ("refused", "unexpected_fields"))
            self._assert_no_leak(reply)
        self.assertEqual(self.messaging.ensure_calls, 0)
        self.assertEqual(self._store_files(), [])

    def test_parameters_that_are_not_a_mapping_are_refused_with_zero_effects(self) -> None:
        bad_wrappers: tuple[Any, ...] = ([self._params()], 5, None, "text")
        for bad in bad_wrappers:
            with self.subTest(parameters=type(bad).__name__):
                envelope = self._bounded(lane_start.start_lane_effect, {"parameters": bad}, self.address, MessagingProcesses(self.messaging))
                self.assertEqual((envelope["data"]["state"], envelope["data"]["code"]), ("refused", "unexpected_fields"))
        envelope = self._bounded(lane_start.start_lane_effect, cast("dict[str, Any]", ["not", "a", "mapping"]), self.address, MessagingProcesses(self.messaging))
        self.assertEqual((envelope["data"]["state"], envelope["data"]["code"]), ("refused", "unexpected_fields"))
        self.assertEqual(self.messaging.ensure_calls, 0)
        self.assertEqual(self._store_files(), [])

    def test_turn_states_map_to_their_replies(self) -> None:
        cases: tuple[tuple[str, tuple[str, str | None]], ...] = (
            ("pending", ("pending", "turn_pending")),
            ("unavailable", ("unavailable", "turn_unavailable")),
            ("conflicting", ("refused", "conflicting")),
            ("raise", ("pending", "turn_read_failed")),
        )
        for read_kind, expected in cases:
            with self.subTest(read_kind=read_kind):
                self.messaging.read_kind = read_kind
                reply = self._start(self._params(label=f"lane-{read_kind}"))
                self.assertEqual((reply["state"], reply["code"]), expected)
                self.assertIsNone(reply["turn"])
                self._assert_no_leak(reply)

    def test_a_conflicting_decision_reconciles_its_identity_and_starts_no_session(self) -> None:
        self.messaging.ensure_kind = "conflicting"
        params = self._params(label="lane-conflict")
        reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("refused", "conflicting"))
        self.assertIsNone(reply["agent_instance_id"])
        self.assertEqual(self.messaging.launches, 0)
        self.assertEqual(self._claim_states(params), ["reconciled"])

    def test_a_session_ref_that_is_not_a_portable_token_is_unknown_and_never_returned(self) -> None:
        bad_refs = ("/var/data/w_1", "relative/path", "../escape", "two words", "back\\slash", "sessão-ñ", FIRST_MESSAGE)
        for number, bad in enumerate(bad_refs):
            with self.subTest(session_ref=bad[:12]):
                self.messaging = FakeMessaging()
                self.messaging.session_override = bad
                params = self._params(label=f"lane-ref-{number}")
                reply = self._start(params)
                self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "launch_unknown"))
                self.assertIsNone(reply["agent_instance_id"])
                self.assertEqual(self._claim_states(params), ["reserved"])
                self._assert_no_leak(reply)

    def test_a_journal_error_code_that_is_not_portable_answers_start_unexpected_for_every_method(self) -> None:
        real = lane_workspace.lane_process
        for number, method in enumerate(("apply_lane_grant", "reserve_lane_effect", "report_lane_effect", "read_lane_receipt")):
            with self.subTest(method=method):
                self.messaging = FakeMessaging()
                params = self._params(label=f"lane-code-{number}")

                def faulty(name: str, call_params: dict[str, Any], address: dict[str, object], *, failing: str = method) -> dict[str, Any]:
                    if name == failing:
                        return {"action_status": "failed", "data": {}, "actions": [], "error": {"code": "Not Portable /x"}, "timestamp": "2026-12-19T00:00:00+00:00"}
                    return real(name, call_params, address)

                with patch.object(lane_workspace, "lane_process", side_effect=faulty):
                    reply = self._start(params)
                self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "start_unexpected"))
                self._assert_no_leak(reply)

    def test_an_already_started_that_is_not_a_boolean_is_unknown_and_leaves_the_claim_reserved(self) -> None:
        self.messaging.already_started_value = "yes"
        params = self._params(label="lane-bool")
        reply = self._start(params)
        self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "launch_unknown"))
        self.assertEqual(self._claim_states(params), ["reserved"])
        self._assert_no_leak(reply)

    def test_faults_put_no_exception_text_path_or_first_message_in_the_reply(self) -> None:
        """Every fault class, each with its own fresh fake: the reply names a fixed code and nothing of the fault."""
        carrier = f"{self.home} {FIRST_MESSAGE}"
        with self.subTest("journal apply raises"):
            self.messaging = FakeMessaging()
            with patch.object(lane_workspace.LaneJournal, "apply", side_effect=OSError(carrier)):
                reply = self._start(self._params(label="fault-apply"))
            self.assertEqual((reply["state"], reply["code"]), ("refused", "journal_unavailable"))
            self.assertEqual(self.messaging.ensure_calls, 0)
            self._assert_no_leak(reply)
        with self.subTest("journal reserve raises"):
            self.messaging = FakeMessaging()
            params = self._params(label="fault-reserve")
            with patch.object(lane_workspace.LaneJournal, "reserve", side_effect=OSError(carrier)):
                reply = self._start(params)
            self.assertEqual((reply["state"], reply["code"]), ("refused", "journal_unavailable"))
            self.assertEqual(self.messaging.ensure_calls, 0)
            self._assert_no_leak(reply)
        with self.subTest("ensure raises with the path and the message"):
            self.messaging = FakeMessaging()
            self.messaging.ensure_kind = "raise"
            params = self._params(label="fault-ensure-raise")
            reply = self._start(params)
            self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "launch_unknown"))
            self.assertEqual(self._claim_states(params), ["reserved"])
            self._assert_no_leak(reply)
        with self.subTest("ensure fails with a message"):
            self.messaging = FakeMessaging()
            self.messaging.ensure_kind = "failed"
            params = self._params(label="fault-ensure-failed")
            reply = self._start(params)
            self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "launch_unknown"))
            self.assertEqual(self._claim_states(params), ["reserved"])
            self._assert_no_leak(reply)
        with self.subTest("refusal payload is not JSON"):
            self.messaging = FakeMessaging()
            self.messaging.ensure_kind = "refused"
            self.messaging.refusal_payload = f"not json: {FIRST_MESSAGE}"
            params = self._params(label="fault-payload")
            reply = self._start(params)
            self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "launch_unknown"))
            self.assertEqual(self._claim_states(params), ["reserved"])
            self._assert_no_leak(reply)
        with self.subTest("acknowledged without its session"):
            self.messaging = FakeMessaging()
            self.messaging.ensure_kind = "malformed"
            params = self._params(label="fault-malformed")
            reply = self._start(params)
            self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "launch_unknown"))
            self.assertEqual(self._claim_states(params), ["reserved"])
            self._assert_no_leak(reply)
        with self.subTest("read raises with the path and the message"):
            self.messaging = FakeMessaging()
            self.messaging.read_kind = "raise"
            params = self._params(label="fault-read-raise")
            reply = self._start(params)
            self.assertEqual((reply["state"], reply["code"]), ("pending", "turn_read_failed"))
            self.assertEqual(self._claim_states(params), ["open"])
            self._assert_no_leak(reply)
        with self.subTest("read fails with a message"):
            self.messaging = FakeMessaging()
            self.messaging.read_kind = "failed"
            params = self._params(label="fault-read-failed")
            reply = self._start(params)
            self.assertEqual((reply["state"], reply["code"]), ("pending", "turn_read_failed"))
            self._assert_no_leak(reply)
        with self.subTest("accepted turn carries a path"):
            self.messaging = FakeMessaging()
            self.messaging.read_kind = "malformed_turn"
            params = self._params(label="fault-turn")
            reply = self._start(params)
            self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "turn_unknown"))
            self.assertIsNone(reply["turn"])
            self.assertEqual(self._claim_states(params), ["open"])
            self._assert_no_leak(reply)
        with self.subTest("unexpected failure in the start path"):
            self.messaging = FakeMessaging()
            with patch.object(lane_start._Run, "_check_fields", side_effect=RuntimeError(carrier)):
                reply = self._start(self._params(label="fault-unexpected"))
            self.assertEqual((reply["state"], reply["code"]), ("effect_unknown", "start_unexpected"))
            self._assert_no_leak(reply)

    def test_the_plugin_method_delegates_to_the_start_path(self) -> None:
        plugin = EngineClientPlugin()
        params = self._params()
        with (
            patch.object(plugin._developer_registration, "snapshot", return_value=self.address),
            patch("engine_client_plugin.plugin.resolve_messaging", return_value=MessagingProcesses(self.messaging)),
        ):
            envelope = self._bounded(plugin.start_lane_effect, params, {})
        self.assertEqual(envelope["data"]["state"], "accepted")
        self.assertEqual(self.messaging.launches, 1)

    def test_messaging_not_loaded_answers_a_typed_refusal_with_no_journal_effect(self) -> None:
        plugin = EngineClientPlugin()
        with (
            patch.object(plugin._developer_registration, "snapshot", return_value=self.address),
            patch("engine_client_plugin.plugin.resolve_messaging", side_effect=RuntimeError("engine_client_plugin: agent_messaging_plugin is not loaded")),
        ):
            envelope = self._bounded(plugin.start_lane_effect, self._params(), {})
        self.assertEqual(envelope["action_status"], "completed")
        self.assertEqual((envelope["data"]["state"], envelope["data"]["code"]), ("refused", "messaging_unavailable"))
        self.assertEqual(self._store_files(), [])

    def test_the_unloaded_messaging_message_names_no_policy_read(self) -> None:
        class _AbsentManager:
            def get_plugin(self, name: str) -> object:
                raise PluginError(f"{name} is not loaded")

        with self.assertRaises(RuntimeError) as raised:
            resolve_messaging(SimpleNamespace(plugin_manager=_AbsentManager()))
        self.assertNotIn("REACH", str(raised.exception))
        self.assertIn("not loaded", str(raised.exception))


class StartContractSmoke(LaneStartCase):
    """The refusals, the grant lock, the reply's guards and the log lines that the contract page names."""

    def _refused(self, params: dict[str, Any], code: str) -> None:
        data = self._bounded(lane_start.start_lane_effect, params, self.address, MessagingProcesses(self.messaging))["data"]
        self.assertEqual((data["state"], data["code"], self.messaging.ensure_calls, self._store_files()), ("refused", code, 0, []))

    def test_a_key_beside_the_parameters_wrapper_is_refused_with_zero_effects(self) -> None:
        self._refused({"parameters": self._params(), "extra": 1}, "unexpected_fields")
        self.assertEqual(self._start({"parameters": self._params()})["state"], "accepted")

    def test_blanks_around_asker_or_label_are_refused_with_zero_effects(self) -> None:
        values = (" lane-x", "lane-x ", "\tlane-x", "lane-x\t", "\nlane-x", "lane-x\n")
        for name, value in product(("asker", "label"), values):
            with self.subTest(field=name, value=value):
                self._refused(self._params(**{name: value}), "invalid_field")

    def test_no_lock_entry_stays_after_the_last_call_of_a_grant(self) -> None:
        params = self._params()
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(self._start, (self._params(), self._params(), self._params(), params, params, params, params)))
        self.assertEqual(([reply["state"] for reply in replies], lane_start._grant_locks), (["accepted"] * 7, {}))
        with patch.object(lane_start._Run, "_claim", side_effect=RuntimeError("fault")):
            self.assertEqual(self._start(self._params())["code"], "start_unexpected")
        self.assertEqual(lane_start._grant_locks, {})

    def test_a_call_from_inside_ensure_session_on_the_same_thread_is_refused_with_start_reentered(self) -> None:
        fields = self._params()
        inner: list[tuple[str, str]] = []

        def reenter(_: dict[str, Any]) -> None:
            data = lane_start.start_lane_effect(fields, self.address, MessagingProcesses(self.messaging))["data"]
            inner.append((data["state"], data["code"]))

        self.messaging.on_ensure = reenter
        outer = self._start(fields)
        self.assertEqual((inner, outer["state"], outer["code"]), ([("refused", "start_reentered")], "accepted", None))
        self.assertEqual((self.messaging.ensure_calls, self._claim_states(fields), lane_start._grant_locks), (1, ["open"], {}))

    def test_a_held_start_of_one_grant_does_not_hold_up_another_grant(self) -> None:
        entered, release = threading.Event(), threading.Event()
        self.messaging.on_ensure = lambda params: params["label"] == "lane-held" and (entered.set(), release.wait(timeout=2 * START_BOUND_SECONDS))
        with ThreadPoolExecutor(max_workers=1) as pool:
            held = pool.submit(self._start, self._params(label="lane-held"))
            self.addCleanup(release.set)
            self.assertTrue(entered.wait(timeout=START_BOUND_SECONDS))
            self.assertEqual((self._start(self._params(label="lane-free"))["state"], held.done()), ("accepted", False))
            release.set()
            self.assertEqual(held.result()["state"], "accepted")

    def test_a_refused_payloads_message_and_data_never_reach_the_reply(self) -> None:
        carrier = f"{self.home} {FIRST_MESSAGE}"
        self.messaging.ensure_kind = "refused"
        self.messaging.refusal_payload = json.dumps({"code": "model_off", "message": carrier, "data": {"detail": carrier}})
        reply = self._start(self._params())
        self._assert_no_leak(reply)
        self.assertEqual((reply["state"], reply["code"]), ("refused", "model_off"))

    def test_a_session_ref_that_is_a_part_of_the_workspace_path_is_unknown(self) -> None:
        for depth, part in enumerate(("folder", "parent")):
            with self.subTest(part=part):
                self.messaging = FakeMessaging()
                self.messaging.on_ensure = lambda params, at=-1 - depth: setattr(self.messaging, "session_override", Path(params["workspace"]).parts[at])
                params = self._params(label=f"lane-{part}")
                reply = self._start(params)
                self.assertEqual((reply["state"], reply["code"], reply["agent_instance_id"]), ("effect_unknown", "launch_unknown", None))
                self.assertEqual(self._claim_states(params), ["reserved"])
                self._assert_no_leak(reply)

    def test_an_exception_that_is_no_exception_passes_through_and_leaves_no_lock(self) -> None:
        error = GeneratorExit("stop")
        params = self._params()
        with patch.object(self.messaging, "ensure_session", side_effect=error), self.assertRaises(GeneratorExit) as raised:
            lane_start.start_lane_effect(params, self.address, MessagingProcesses(self.messaging))
        self.assertIs(raised.exception, error)
        self.assertEqual((self._claim_states(params), lane_start._grant_locks), (["reserved"], {}))

    def test_no_log_record_holds_the_text_of_a_fault(self) -> None:
        carrier = f"marker-of-the-fault {self.home} {FIRST_MESSAGE}"
        places: tuple[tuple[object, str, type[Exception]], ...] = (
            (lane_start._Run, "_check_fields", RuntimeError),
            (FakeMessaging, "ensure_session", OSError),
            (lane_start._Run, "_decided", ValueError),
            (FakeMessaging, "read_accepted_user_turn", OSError),
            (lane_start._Run, "_turn_state", KeyError),
        )
        for owner, name, fault in places:
            with self.subTest(place=name):
                self.messaging = FakeMessaging()
                with patch.object(owner, name, side_effect=fault(carrier)), self.assertLogs(lane_start.logger) as logs:
                    self._start(self._params(label=f"lane{name}"))
                [record] = logs.records
                self.assertIn(fault.__name__, record.getMessage())
                text = f"{record.getMessage()} {record.args!r} {logging.Formatter().format(record)}"
                for held in ("marker-of-the-fault", str(self.home), *_first_message_forms()):
                    self.assertNotIn(held, text)


if __name__ == "__main__":
    unittest.main()
