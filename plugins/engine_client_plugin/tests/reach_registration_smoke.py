#!/usr/bin/env python3
"""Run the developer service against an authenticated fixture REACH peer."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import secrets
import ssl
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import ANY, Mock, ThreadingMock, call, patch
from uuid import uuid4

from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.http11 import Response
from websockets.sync.server import ServerConnection, serve
from websockets.typing import Subprotocol

if TYPE_CHECKING:
    from websockets.http11 import Request

from ananta.core.config.config_manager import ConfigManager
from ananta.core.state.async_job_manager import AsyncJobManager
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph
from ananta.logging_setup import setup_logging
from engine_client_plugin import lane_workspace, reach_registration
from engine_client_plugin.plugin import EngineClientPlugin
from engine_client_plugin.reach_registration import DeveloperRegistration, ReachWireError, _pinned_provenance
from lane_start_smoke import FIRST_MESSAGE, FakeMessaging
from lane_workspace_journal_smoke import _JournalCase

from agent_messaging_plugin.plugin import AgentMessagingPlugin

ROOT = Path(__file__).resolve().parents[3]


def load_test_helper(name: str, directory: Path) -> ModuleType:
    """Load a helper that lives in another test directory, without editing sys.path."""
    spec = importlib.util.spec_from_file_location(name, directory / f"{name}.py")
    if spec is None or spec.loader is None:
        raise ImportError(f"test helper {name} not found in {directory}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


JobState = load_test_helper("async_job_fixture_support", ROOT / "ananta/tests/core/actions").JobState
cells = load_test_helper("model_cell_enablement_smoke", ROOT / "plugins/agent_messaging_plugin/tests")

PEER = "reach-diagnostic-engine"
CLAIM = {"claim_id": "Q1", "instance_id": "agi-worker"}
START = {"transmission_id": "T1", "grant_id": "E1", "invocation_digest": "a" * 64}


def receive(socket: ServerConnection) -> dict[str, Any]:
    return json.loads(socket.recv(timeout=5))


def observe(direction: str, frame: dict[str, Any]) -> None:
    print("REACH", json.dumps({"peer": PEER, "direction": direction, "frame": frame}, sort_keys=True))


class ReachRegistrationSmoke(unittest.TestCase):
    def setUp(self) -> None:
        self.messaging = AgentMessagingPlugin()
        self.plugin = EngineClientPlugin()
        self.plugin.set_orchestrator_ref(Mock(plugin_manager=Mock(get_plugin=Mock(return_value=self.messaging))))
        processes = self.plugin.get_edge_process_definitions()
        self.assertTrue("read_developer_registration" in processes, "missing REACH registration process")
        self.assertTrue("read_my_start_ownership" in processes, "missing REACH ownership process")
        self.assertEqual(self.plugin.read_developer_registration({}, {})["data"]["state"], "disabled")

        db = cells.fixture()
        self.database = db
        db.write_state(cells.NS, {"table": cells.CELLS, "record": cells.cell("diagnostic-model")})
        cells.change(db, enabled=False, words="local operator terms")
        self.rule = cells.change(db, kind="author", enabled=True, words="private /developer/catalog")["rule_id"]
        self.enterContext(patch.object(self.messaging, "_get_state_service", return_value=cells.typed(db)))
        self.launch = self.enterContext(patch.object(self.messaging, "ensure_session", side_effect=AssertionError("unexpected native start")))
        self.enterContext(patch.object(reach_registration, "_retry_delay", return_value=0.05))
        self.token = secrets.token_urlsafe(32)
        self.vault = Mock()
        self.vault.retrieve.return_value = {"action_status": "completed", "data": {"value": self.token}}
        self.plugin.set_vault_service(self.vault)

        directory = Path(self.enterContext(TemporaryDirectory()))
        self.home = directory / "home"
        self.journal_root = self.home / "data" / "plugin_data" / "engine_client_plugin"
        self.enterContext(patch.dict(os.environ, {"APP_HOME": str(self.home)}))
        cert, key = directory / "peer.crt", directory / "peer.key"
        config = directory / "tls.cnf"
        config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=server\n[dn]\n[server]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n", encoding="utf-8")
        subprocess.run(
            ["openssl", "req", "-config", str(config), "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert)],
            check=True,
            capture_output=True,
        )
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        self.enterContext(patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}))
        self.connections: Queue[ServerConnection] = Queue()
        self.auth_refused = threading.Event()
        self.handlers_done = threading.Event()
        server = self.enterContext(serve(self.accept, "127.0.0.1", 0, ssl=tls, subprotocols=[Subprotocol("reach.v1")], process_request=self._authenticate))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.handlers_done.set)
        self.addCleanup(self.stop)
        self.endpoint = f"wss://127.0.0.1:{server.socket.getsockname()[1]}/register"
        self.start("D1")

    def _authenticate(self, connection: ServerConnection, request: Request) -> Response | None:
        if request.headers.get("Authorization") != f"Bearer {self.token}" or request.path != "/register":
            self.auth_refused.set()
            return connection.respond(HTTPStatus.UNAUTHORIZED, "refused")
        return None

    def accept(self, socket: ServerConnection) -> None:
        self.connections.put(socket)
        self.handlers_done.wait()

    def start(self, store: str) -> None:
        self.plugin.initialize({"reach_registration": {"supplier_id": "supplier-1", "store_id": store, "endpoint": self.endpoint}})
        asyncio.run(self.plugin.start_services())
        self.register(store)

    def register(self, store: str) -> None:
        self.socket = self.connections.get(timeout=15)
        self.assertEqual(self.socket.subprotocol, "reach.v1")
        frame = receive(self.socket)
        observe("developer_to_engine", frame)
        self.assertEqual(frame.pop("type"), "register")
        self.assertEqual(frame, {"supplier_id": "supplier-1", "store_id": store, "generation": frame["generation"]})
        self.assertRegex(frame["generation"], "^[a-f0-9]{32}$")
        self.address = frame
        response = {"type": "registered", **frame}
        self.socket.send(json.dumps(response))
        observe("engine_to_developer", response)
        self.assertEqual(self.call("status", {"grant_id": "Ereadiness", "keyed": True})["error"]["code"], "grant_unknown")
        current = self.plugin.read_developer_registration({}, {})["data"]
        self.assertEqual(current, {"protocol": "reach.v1", "state": "registered", "reason": None, **self.address})

    def stop(self) -> None:
        asyncio.run(self.plugin.stop_services())

    def _assert_cold_boot_reads_config_manager(self) -> None:
        self.stop()
        manager = ConfigManager(str(self.home))
        manager.initialize()
        self.assertTrue(manager.save_plugin_config("engine_client_plugin", {"reach_registration": {"supplier_id": "supplier-1", "store_id": "D1", "endpoint": self.endpoint}}))
        self.plugin = EngineClientPlugin()
        self.plugin.set_orchestrator_ref(cast(Any, SimpleNamespace(config_manager=manager, plugin_manager=Mock(get_plugin=Mock(return_value=self.messaging)))))
        self.plugin.set_vault_service(self.vault)
        result = asyncio.run(self.plugin.start_services())
        self.assertEqual(result.get("action_status"), "completed")
        self.assertIsNotNone(self.plugin.config_provider)
        self.register("D1")

    def test_refused_credential_and_wrong_registration_echo(self) -> None:
        self._assert_cold_boot_reads_config_manager()
        self.stop()
        self.vault.retrieve.return_value = {"action_status": "completed", "data": {"value": "wrong-token"}}
        asyncio.run(self.plugin.start_services())
        self.assertTrue(self.auth_refused.wait(timeout=15))
        self.assertTrue(self.connections.empty())
        self.assertNotEqual(self.plugin.read_developer_registration({}, {})["data"]["state"], "registered")
        self.vault.retrieve.return_value = {"action_status": "completed", "data": {"value": self.token}}
        socket = self.connections.get(timeout=15)
        register = receive(socket)
        socket.send(json.dumps({**register, "type": "registered", "store_id": "wrong-store"}))
        with self.assertRaises(ConnectionClosed):
            receive(socket)
        self.register("D1")
        self.assertNotEqual(register["generation"], self.address["generation"])
        self.launch.assert_not_called()

    def test_token_never_reaches_root_debug_log(self) -> None:
        root = logging.getLogger()
        saved_handlers, saved_level = root.handlers[:], root.level

        def restore_root() -> None:
            root.handlers[:] = saved_handlers
            root.setLevel(saved_level)

        self.addCleanup(restore_root)
        records: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(self.format(record))

        with TemporaryDirectory() as app_home:
            setup_logging(app_home=app_home, log_level="debug", add_console_handler=False, _add_file_handler=False)
        root.addHandler(Capture(logging.DEBUG))
        self.stop()
        asyncio.run(self.plugin.start_services())
        self.register("D1")
        self.assertNotIn(self.token, "\n".join(records))

    def call(self, op: str, params: dict[str, Any], *, trace: bool = True, **edits: object) -> dict[str, Any]:
        header = {"op": op, "call_id": uuid4().hex, "request_id": "R1", **self.address, **edits}
        request = {"type": "call", **header, "params": params}
        self.socket.send(json.dumps(request))
        result = receive(self.socket)
        self.assertEqual({key: result[key] for key in header}, header)
        self.assertNotIn(self.token, json.dumps(result))
        if trace:
            observe("engine_to_developer", request)
            observe("developer_to_engine", result)
        return result

    def _start_fields(self, **changes: object) -> dict[str, Any]:
        return {
            **START,
            "invocation_digest": hashlib.sha256(FIRST_MESSAGE.encode("utf-8")).hexdigest(),
            "first_message": FIRST_MESSAGE,
            "repository_id": "repo-fixture",
            "approved_https": "https://fixture.invalid/source.git",
            "commit": "a" * 40,
            "wire_pin": lane_workspace.wire_pin(),
            "asker": "fixture",
            "label": "lane-wire",
            "agent_runtime": "codex",
            "model": "fixture.model",
            "effort": "high",
            **changes,
        }

    def _journal_files(self) -> dict[Path, bytes | None]:
        return {path: path.read_bytes() if path.is_file() else None for path in self.journal_root.rglob("*")}

    def _check_private_and_oversize_replies(self, tombstone: dict[str, Any]) -> None:
        header = {"type": "call", "op": "status", "call_id": "Cprivate", **self.address}
        params = {"grant_id": tombstone["grant_id"], "keyed": True}
        for call_id in ("Cprivate", "bad/id"):
            self.socket.send(json.dumps({**header, "call_id": call_id, "request_id": f"R-{self.token}", "params": params}))
            refusal = receive(self.socket)
            self.assertEqual(refusal["error"]["code"], "private_wire_value")
            self.assertNotIn("request_id", refusal)
            self.assertNotIn(self.token, json.dumps(refusal))

        for claim_ids, code in (
            ([f"Q-{self.token}"], "private_wire_value"),
            ([f"Q{index:0120d}" for index in range(500)], "frame_too_large"),
        ):
            projected = {**tombstone, "state": "applied", "reason": None, "transmission_id": "T1", "workspace_id": "w_" + "a" * 32, "commit": "a" * 40}
            projected["claims"] = [{"claim_id": claim_id, "state": "open"} for claim_id in claim_ids]
            reply = {"action_status": "completed", "data": {"receipt": projected}}
            with patch.object(lane_workspace, "lane_process", return_value=reply):
                refusal = self.call("status", params)["error"]
            self.assertEqual(refusal, {"code": code, "owner": "supplier-1", "stage": "status"})

    def _settle_fixture(self, receipt: dict[str, Any], request_id: str, original_generation: str) -> None:
        grant_id, claim_id = receipt["grant_id"], receipt["claim_id"]
        params = {"grant_id": grant_id, "keyed": True}
        pending = self.call("settle", params, request_id=request_id)["result"]
        self.assertEqual(pending["state"], "settling")
        self.assertEqual(pending["claims"], [{"claim_id": claim_id, "state": "open"}])
        reconciled = self.plugin.report_lane_effect({"grant_id": grant_id, "claim_id": claim_id, "state": "reconciled"}, {})
        self.assertEqual(reconciled["action_status"], "completed", reconciled)
        settled = self.call("settle", params, request_id=request_id)["result"]
        self.assertEqual((settled["state"], settled["generation"], settled["transmission_id"]), ("settled", original_generation, receipt["transmission_id"]))
        self.assertEqual(settled["resources"], [{"kind": "workspace", "origin": "created", "state": "removed"}])
        self.assertEqual(self.call("status", params, request_id=request_id)["result"], settled)

    def test_keyed_start_status_settle_and_recover_use_the_bound_local_operations(self) -> None:
        self.addCleanup(_JournalCase.doClassCleanups)
        _JournalCase.setUpClass()
        messaging = FakeMessaging()
        self.launch.side_effect = messaging.ensure_session
        self.enterContext(patch.object(self.messaging, "read_accepted_user_turn", side_effect=messaging.read_accepted_user_turn))
        start = self._start_fields(approved_https=_JournalCase.url, commit=_JournalCase.commit)
        status = {"grant_id": start["grant_id"], "keyed": True}
        self.assertEqual(self.call("status", status).get("error", {}).get("code"), "grant_unknown")
        self.assertFalse(self.journal_root.exists())
        original = self.address["generation"]
        first = self.call("start", start)["result"]
        self.assertEqual((first["state"], first["commit"], first["transmission_id"]), ("accepted", start["commit"], start["transmission_id"]))
        self.assertRegex(first["workspace_id"], r"^w_[0-9a-f]{32}$")
        self.assertRegex(first["claim_id"], r"^lane-start-[0-9a-f]{40}$")
        self.assertEqual(first["agent_instance_id"], messaging.session_ref())
        self.assertEqual(first["turn"], messaging.turn)
        launch = self.launch.call_args.args[0]
        self.assertEqual(self.launch.call_args.args[1]["supplier_workspace"], Path(launch["workspace"]).resolve())
        self.assertNotIn("supplier_workspace", launch)
        expected_launch = {name: start[name] for name in ("asker", "label", "invocation_digest", "agent_runtime", "model", "effort")}
        self.assertEqual({key: launch[key] for key in expected_launch}, expected_launch)
        self.assertEqual(launch["first_message"].encode("utf-8"), FIRST_MESSAGE.encode("utf-8"))
        self.assertEqual(messaging.launches, 1)

        self.socket.close()
        self.register("D1")
        self.assertNotEqual(self.address["generation"], original)
        self.assertEqual(self.call("start", start)["result"], {**first, "already_started": True})
        files = self._journal_files()
        receipt = self.call("status", status)["result"]
        self.assertEqual((receipt["generation"], receipt["transmission_id"]), (original, start["transmission_id"]))
        self.assertEqual((receipt["workspace_id"], receipt["commit"]), (first["workspace_id"], first["commit"]))
        self.assertEqual(self._journal_files(), files)
        conflict = self.call("start", {**start, "transmission_id": "Tnew"})["result"]
        self.assertEqual((conflict["state"], conflict["code"]), ("refused", "grant_conflict"))
        self.assertIsNone(conflict["request_id"])
        self.assertIsNone(conflict["transmission_id"])
        self.assertEqual(self.call("status", status)["result"], receipt)
        self.assertEqual(self._journal_files(), files)
        self.assertEqual(messaging.launches, 1)
        self.assertEqual(len(messaging.decisions), 1)
        for private in (FIRST_MESSAGE.strip(), self.token, self.endpoint, messaging.workspace, start["approved_https"], "workspace_path", "action_status", "git -c"):
            self.assertNotIn(private, json.dumps([first, receipt], ensure_ascii=False))

        self._settle_fixture(first, "R1", original)
        fenced = self.call("start", start)["result"]
        self.assertEqual((fenced["state"], fenced["code"]), ("refused", "grant_settled"))
        self.assertEqual(messaging.launches, 1)
        fresh = {**start, "grant_id": "E2", "transmission_id": "Tnew", "label": "lane-wire-safe"}
        self.assertEqual(self.call("status", {"grant_id": "E2", "keyed": True}, request_id="R2")["error"]["code"], "grant_unknown")
        accepted = self.call("start", fresh, request_id="R2")["result"]
        self.assertEqual((accepted["state"], accepted["transmission_id"], messaging.launches), ("accepted", "Tnew", 2))
        self._settle_fixture(accepted, "R2", self.address["generation"])

        public = {**start, **self.address, "request_id": "R3", "grant_id": "E3", "transmission_id": "Tpublic", "label": "lane-public"}
        ordinary = self.plugin.start_lane_effect(public, {})["data"]
        self.assertEqual((ordinary["state"], ordinary["transmission_id"], messaging.launches), ("accepted", "Tpublic", 3))
        self.assertNotIn("supplier_workspace", self.launch.call_args.args[1])
        self._settle_fixture(ordinary, "R3", self.address["generation"])

    def test_keyed_route_and_legacy_probes_refuse_before_effect(self) -> None:
        start = self._start_fields()
        status = {"grant_id": start["grant_id"], "keyed": True}
        initial = self.call("settle", status)
        self.assertEqual(initial.get("result", {}).get("reason"), "settled_before_apply")
        entries = self._journal_files()
        routes: tuple[tuple[dict[str, Any], str], ...] = (
            ({"supplier_id": "other"}, "wrong_supplier"),
            ({"store_id": "other"}, "wrong_store"),
            ({"generation": "old"}, "stale_generation"),
            ({"request_id": "Rforeign"}, "request_binding_conflict"),
        )
        for edit, code in routes:
            with self.subTest(edit=edit):
                for op in ("status", "settle"):
                    self.assertEqual(self.call(op, status, **edit)["error"]["code"], code)
        for op, params, code in (
            ("start", START, "unexpected_fields"),
            ("status", {"grant_id": "E2"}, "unexpected_fields"),
            ("settle", {"grant_id": "E2"}, "unexpected_fields"),
            ("settle", {**status, "keyed": 1}, "unexpected_fields"),
            ("status", {**status, "grant_id": ["E2"]}, "invalid_identifier"),
            ("start", {**start, "workspace": {"path": str(self.home)}}, "unexpected_fields"),
            ("start", {**start, "first_message": self.token}, "private_wire_value"),
            ("start", {**start, "approved_https": "https://user:private@fixture.invalid/root"}, "unapproved_source"),
            ("start", {**start, "commit": "short"}, "invalid_commit"),
            ("start", {**start, "wire_pin": "short"}, "invalid_wire_pin"),
        ):
            with self.subTest(op=op, code=code):
                self.assertEqual(self.call(op, params, trace=False)["error"]["code"], code)
        wrong_pin = self.call("start", {**start, "wire_pin": "f" * 40})["result"]
        self.assertEqual((wrong_pin["state"], wrong_pin["code"]), ("refused", "changed_pin"))
        foreign = self.call("start", start, request_id="Rforeign")["result"]
        self.assertEqual((foreign["state"], foreign["code"], foreign["grant_id"]), ("refused", "request_binding_conflict", None))
        self.assertEqual(self.call("status", status)["result"], initial["result"])
        self._check_private_and_oversize_replies(initial["result"])
        self.assertEqual(self._journal_files(), entries)
        self.launch.assert_not_called()
        self.assertEqual(self.database.rows(cells.NS, "session_supply_claim"), [])
        self.assertEqual(self.database.rows(cells.NS, "managed_session"), [])

    def test_policy_diagnostics_replay_and_store_replacement(self) -> None:
        native = self.call("policy", {"kind": "author", "required_score": 60, "runtime": "codex"})
        self.assertEqual(
            native["result"],
            {
                "kind": "author",
                "required_score": 60,
                "capability_score": 50,
                "accepted": True,
                "enabled": True,
                "runtime": "codex",
                "model": "diagnostic-model",
                "effort": "medium",
                "outcome": "selected",
                "selection_mode": "strongest_available",
                "rule_id": self.rule,
            },
        )
        refusal = self.call("policy", {"kind": "review", "required_score": 60})
        self.assertEqual(refusal["error"], {"code": "no_rule_serves", "owner": "supplier-1", "stage": "policy"})
        self.assertEqual(self.call("start", START, call_id="C-start")["error"]["code"], "unexpected_fields")
        self.assertEqual(self.call("settle", {"grant_id": "E1"})["error"]["code"], "unexpected_fields")
        self.assertEqual(self.call("ownership", CLAIM)["result"], {"diagnostic": True, "state": "unbound", **CLAIM})
        generation = self.address["generation"]
        self.socket.close()
        self.register("D1")
        self.assertNotEqual(generation, self.address["generation"])
        self.assertEqual(self.call("start", START, generation=generation)["error"]["code"], "stale_generation")
        self.assertEqual(self.call("start", START, call_id="C-start")["error"]["code"], "unexpected_fields")
        self.stop()
        self.start("D2")
        self.assertEqual(self.call("start", START, store_id="D1")["error"]["code"], "wrong_store")
        self.assertEqual(self.call("policy", {}, supplier_id="other")["error"]["code"], "wrong_supplier")
        self.launch.assert_not_called()
        self.assertEqual(self.database.rows(cells.NS, "session_supply_claim"), [])
        self.assertEqual(self.database.rows(cells.NS, "managed_session"), [])

    def test_portable_pin_provenance(self) -> None:
        pin = {"runtime": "codex", "model": "diagnostic-model", "effort": "medium"}
        params = {"kind": "author", "required_score": 60, "pin": pin}
        first_turn_host = self.enterContext(patch("agent_messaging_plugin.session_lifecycle_verbs._launch_spawned_host", autospec=True))
        for basis in (
            "owner words",
            "Selected for gpt-6.2-astra experience",
            "Selected for credential rotation experience",
            "Selected for experience with the official python:3.13 image.",
            "Compare /fixtures/reach/caller to https://example.invalid/model; git status",
            "  Chosen for Git experience,  at the owner's request.  ",
            "Run coordination, TCP/IP, and password rotation at 10:30 — 工程.",
        ):
            with self.subTest(basis=basis):
                request = {**params, "pin_basis": basis}
                native = self.messaging.select_model_cell_for_kind(request, {})
                self.assertEqual((native["data"]["selection_mode"], native["data"]["pin_basis"]), ("pinned", basis))
                self.assertEqual(native["actions"], [])
                projected = _pinned_provenance(request, native["data"])
                self.assertEqual(projected, {"pin_basis": basis})
                with patch.object(self.messaging, "select_model_cell_for_kind", wraps=self.messaging.select_model_cell_for_kind) as select:
                    answer = self.call("policy", request)
                    print("REACH provenance", json.dumps({"basis": basis, "native_output": projected["pin_basis"], "selector_calls": select.call_count, "wire": answer.get("result", answer.get("error"))}))
                    self.assertEqual(answer["type"], "result", answer.get("error"))
                    select.assert_called_once_with(request, {})
                result = answer["result"]
                self.assertEqual({key: result[key] for key in pin}, pin)
                self.assertEqual((result["selection_mode"], result["pin_basis"]), ("pinned", basis))
        self.launch.assert_not_called()
        first_turn_host.assert_not_called()
        self.assertEqual(self.database.rows(cells.NS, "managed_session"), [])

    def test_invalid_pin_basis_and_substituted_reply(self) -> None:
        request = {"kind": "author", "required_score": 60, "pin": {"runtime": "codex", "model": "diagnostic-model", "effort": "medium"}, "pin_basis": "owner words"}
        native = self.messaging.select_model_cell_for_kind(request, {})
        for label, basis in (
            ("empty", ""),
            ("blank", "  "),
            ("non-string", 17),
            ("embedded credential", f"selected with {self.token} by owner"),
        ):
            with self.subTest(case=label):
                with patch.object(self.messaging, "select_model_cell_for_kind", wraps=self.messaging.select_model_cell_for_kind) as select:
                    refusal = self.call("policy", {**request, "pin_basis": basis}, trace=False)
                    self.assertEqual(refusal["error"], {"code": "invalid_pin_basis", "owner": "supplier-1", "stage": "policy"})
                    select.assert_not_called()
                print(f"REACH pin input {label} refused before selection")
        for basis in ("developer local words", "owner words "):
            with self.subTest(substituted=basis):
                substituted = {**native, "data": {**native["data"], "pin_basis": basis}}
                with patch.object(self.messaging, "select_model_cell_for_kind", return_value=substituted):
                    refusal = self.call("policy", request, trace=False)
                    self.assertEqual(refusal["error"], {"code": "policy_mismatch", "owner": "supplier-1", "stage": "policy"})
                    self.assertNotIn(basis, json.dumps(refusal))
                print(f"REACH pin output {basis!r} refused as policy_mismatch")

    def test_local_catalog_refresh(self) -> None:
        params = {"kind": "author", "required_score": 60}
        fresh = self.call("policy", params)["result"]
        self.database.rows(cells.NS, cells.CELLS)[0]["measured_at"] = (datetime.now(UTC) - timedelta(days=8)).isoformat()
        jobs = JobState()
        manager = AsyncJobManager(jobs, FlowRuntimeGraph(jobs))
        self.messaging.set_orchestrator_ref(Mock(async_job_manager=manager))
        request = {"trigger": "selector_stale"}
        terminal = ThreadingMock(wraps=manager.update_job, timeout=5)
        with (
            patch("agent_messaging_plugin.fleet_qualification.catalog_refresh", return_value={"source": "/developer/local"}) as refresh,
            patch.object(manager, "update_job", terminal),
            patch.object(manager, "create_job", wraps=manager.create_job) as admit,
        ):
            for case, count in (("stale eligible", 1), ("recently refreshed", 0)):
                with self.subTest(case=case):
                    if count == 0:
                        cells.store.open_refresh_run(cells.typed(self.database), trigger="cron")
                    actions = self.messaging.select_model_cell_for_kind(params, {})["actions"]
                    self.assertEqual([action["arguments"] for action in actions], [request] * count)
                    before = admit.call_count
                    self.assertEqual(self.call("policy", params)["result"], fresh)
                    admissions = admit.call_count - before
                    print(f"REACH refresh {case}: native={len(actions)} developer_jobs={admissions}")
                    self.assertEqual(admissions, count)
                    if count:
                        self.assertEqual(admit.call_args.kwargs["action_name"], "refresh_model_capability_catalog")
                        terminal.wait_until_any_call_with(ANY, {"status": "completed", "result": ANY})
                        refresh.assert_called_once_with(self.database, trigger="selector_stale", api_key=ANY)

    def test_private_fields_and_reverse_ownership(self) -> None:
        private = "/developer/private/credential"
        refusal = self.call("policy", {"kind": "author", "required_score": 10, "nested": {"cmd": private}}, trace=False)
        self.assertEqual(refusal["error"]["code"], "unexpected_fields")
        self.assertNotIn(private, json.dumps(refusal))
        local = {"request_id": "R1", "store_id": "D1", "claim_id": "Q1"}
        caller = {"caller_attribution_instance_id": CLAIM["instance_id"]}
        spoof = self.plugin.read_my_start_ownership({**local, "instance_id": "other"}, caller)
        self.assertEqual(spoof["error"]["code"], "unexpected_fields")
        native_failure = {"action_status": "failed", "error": {"code": private, "message": private}, "data": {"nested": {"endpoint": private}}}
        with patch.object(self.messaging, "select_model_cell_for_kind", return_value=native_failure):
            refusal = self.call("policy", {"kind": "author", "required_score": 60})
            self.assertEqual(refusal["error"], {"code": "policy_unavailable", "owner": "supplier-1", "stage": "policy"})
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.plugin.read_my_start_ownership, local, caller)
            reverse = receive(self.socket)
            observe("developer_to_engine", reverse)
            self.assertEqual(reverse.pop("params"), CLAIM)
            self.assertEqual(reverse.pop("type"), "call")
            result = {"diagnostic": True, "state": "pending", **CLAIM}
            response = {"type": "result", **reverse, "result": result}
            for edit in ({"request_id": "other"}, {"call_id": "other"}, {"generation": "old"}, {"store_id": "other"}, {"supplier_id": "other"}):
                self.socket.send(json.dumps({**response, "result": {**result, "state": "denied"}, **edit}))
            self.socket.send(json.dumps(response))
            observe("engine_to_developer", response)
            self.assertEqual(future.result(timeout=6)["data"], {**reverse, **result})
            for decision in ({"state": "bound"}, {"state": "denied", "reason": "different_owner"}):
                with self.subTest(decision=decision):
                    settled = pool.submit(self.plugin.read_my_start_ownership, local, caller)
                    outgoing = receive(self.socket)
                    observe("developer_to_engine", outgoing)
                    self.assertEqual(outgoing.pop("params"), CLAIM)
                    header = {key: value for key, value in outgoing.items() if key != "type"}
                    answer = {"type": "result", **header, "result": {**result, **decision}}
                    self.socket.send(json.dumps(answer))
                    observe("engine_to_developer", answer)
                    self.assertEqual(settled.result(timeout=6)["data"], {**header, **result, **decision})
            for invalid in ({"nested": {"path": private}}, {"state": "bound", "instance_id": "other"}, {"state": "denied"}):
                with self.subTest(invalid=invalid):
                    malformed = pool.submit(self.plugin.read_my_start_ownership, local, caller)
                    request = receive(self.socket)
                    request.pop("params")
                    self.socket.send(json.dumps({**request, "type": "result", "result": {**result, **invalid}}))
                    refused = malformed.result(timeout=6)
                    self.assertEqual(refused["error"]["code"], "ownership_reply_refused")
                    self.assertNotIn(private, json.dumps(refused))
            rejected = pool.submit(self.plugin.read_my_start_ownership, local, caller)
            request = receive(self.socket)
            observe("developer_to_engine", request)
            request.pop("params")
            error = {"code": "different_owner", "stage": "ownership", "owner": PEER}
            response = {**request, "type": "error", "error": error}
            self.socket.send(json.dumps(response))
            observe("engine_to_developer", response)
            failure = rejected.result(timeout=6)
            self.assertEqual(failure["error"]["code"], "different_owner")
            self.assertEqual(failure["data"], {key: value for key, value in response.items() if key != "type"})
            interrupted = pool.submit(self.plugin.read_my_start_ownership, local, caller)
            receive(self.socket)
            self.socket.close()
            self.assertEqual(interrupted.result(timeout=6)["error"]["code"], "connection_closed")


def refusal(status: int) -> InvalidStatus:
    return InvalidStatus(Response(status, HTTPStatus(status).phrase, Headers(), b""))


class RetryDelaySmoke(unittest.TestCase):
    def test_backoff_doubles_caps_at_sixty_and_scales_with_jitter(self) -> None:
        delay = reach_registration._retry_delay
        self.assertEqual([delay(n, 1.0) for n in range(9)], [1, 2, 4, 8, 16, 32, 60, 60, 60])
        self.assertAlmostEqual(delay(3, 0.8), 6.4)
        self.assertAlmostEqual(delay(3, 1.2), 9.6)
        self.assertAlmostEqual(delay(8, 1.2), 72.0)
        self.assertEqual(delay(2000, 1.0), 60.0)  # a long outage must not overflow


class RegistrationFailureSmoke(unittest.TestCase):
    def drive(self, failures: list[Exception]) -> tuple[Mock, DeveloperRegistration]:
        """Run the real retry loop; each scripted failure is one attempt, and the last one stops it."""
        registration = DeveloperRegistration.for_lane_operations(Mock(side_effect=AssertionError("unexpected lane operation")))
        attempts = 0

        def connect(*_: object) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == len(failures):
                registration._stop.set()
            raise failures[attempts - 1]

        log = Mock()
        settings = reach_registration.ReachSettings("wss://127.0.0.1/register", "supplier-1", "D1")
        with (
            patch.object(registration, "_connect", side_effect=connect),
            patch.object(reach_registration, "_retry_delay", return_value=0.0, create=True),
            patch.object(reach_registration, "logger", log),
        ):
            registration._run(settings, lambda: "token", lambda params: {})
        return log, registration

    def test_first_failure_logs_then_repeats_stay_silent_until_the_reason_changes(self) -> None:
        log, registration = self.drive([RuntimeError("down"), RuntimeError("down"), RuntimeError("down"), refusal(401)])
        self.assertEqual(log.exception.call_count, 2)
        self.assertEqual(log.warning.call_count, 0)
        self.assertEqual(registration.snapshot()["reason"], "registration_refused")

    def test_refusal_is_typed_by_status_and_other_failures_stay_connection_failed(self) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                _, registration = self.drive([refusal(status)])
                self.assertEqual(registration.snapshot()["reason"], "registration_refused")
        for failure in (refusal(500), RuntimeError("down")):
            with self.subTest(failure=failure):
                _, registration = self.drive([failure])
                self.assertEqual(registration.snapshot()["reason"], "connection_failed")

    def test_reachwire_reason_warns_once_per_change_without_traceback(self) -> None:
        log, _ = self.drive(
            [
                ReachWireError("registration_credential_unavailable"),
                ReachWireError("registration_credential_unavailable"),
                RuntimeError("down"),
            ]
        )
        self.assertEqual(log.warning.call_args_list, [call("REACH developer registration unavailable: %s", "registration_credential_unavailable")])
        self.assertEqual(log.exception.call_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
