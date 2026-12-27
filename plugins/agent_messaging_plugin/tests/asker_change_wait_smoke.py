#!/usr/bin/env python3
"""Exercise the identity-free asker wait through the shipped bridge and CLI."""

from __future__ import annotations

import asyncio
import json
import unittest
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from time import monotonic
from typing import cast
from unittest.mock import Mock, patch

import httpx
from _real_state_fake import RealShapeState
from ananta.interfaces.state_management_interface import StateManagementInterface
from ananta.services.inference_service import InferenceService
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient
from session_start_supply_smoke import _LIMIT_WORDS, _limit, _operation, _refusal, _supply_fixture
from starlette.types import Message, Receive, Scope, Send

from agent_messaging_plugin import asker_change_signal as signal_module
from agent_messaging_plugin import http_routes, session_limits
from agent_messaging_plugin.asker_change_signal import AskerChangeSignal, ChangeToken, asker_change_signal
from agent_messaging_plugin.bridge_sessions import BridgeSessionManager
from agent_messaging_plugin.local_cli import cli as bridge_cli
from agent_messaging_plugin.local_cli.client import BridgeClient
from agent_messaging_plugin.peer_registry import PeerRegistry
from agent_messaging_plugin.platform_surface import PlatformSurface
from agent_messaging_plugin.route_activity import make_model_activity_middleware
from agent_messaging_plugin.schema import LIFECYCLE_LIVE, LIFECYCLE_SPAWNING
from agent_messaging_plugin.session_end import end_reported_session
from agent_messaging_plugin.session_lifecycle_store import ManagedSessionSpec, insert_managed_session, transition_lifecycle_state
from agent_messaging_plugin.session_lifecycle_verbs import list_sessions

_WAIT_PATH = "/api/v1/bridge/wait-asker-change"
_ROOT = Path(__file__).resolve().parents[3]


def _app(state: StateManagementInterface, *, with_model_activity: bool = False) -> FastAPI:
    app = FastAPI()
    manager = BridgeSessionManager(session_id_factory=lambda _: "unused", idle_timeout_s=600, max_pending_events=10, long_poll_timeout_s=25)
    registry = Mock(spec=PeerRegistry)
    if with_model_activity:
        app.middleware("http")(make_model_activity_middleware(manager, registry))
    http_routes.register_routes(
        app,
        bridge_manager=manager,
        peer_registry=registry,
        platform_surface=Mock(spec=PlatformSurface),
        agent_messaging_service=Mock(),
        config={},
        state_service=state,
    )
    return app


@contextmanager
def _condition_entered() -> Generator[Event]:
    condition = asker_change_signal._condition  # noqa: SLF001 -- observe the real blocking wait
    wait = condition.wait
    entered = Event()

    def observe(timeout: float | None = None) -> bool:
        entered.set()
        return wait(timeout)

    with patch.object(condition, "wait", observe):
        yield entered


class _IdleClock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def read(self) -> float:
        return self.seconds

    def wait(self, seconds: float) -> bool:
        self.seconds += seconds
        return False


class AskerChangeWaitSmoke(unittest.TestCase):
    def setUp(self) -> None:
        self.state = RealShapeState()
        self.state_service = cast(StateManagementInterface, self.state)
        self.app = _app(self.state_service)
        self.http = TestClient(self.app)
        self.addCleanup(self.http.close)

    def _wait(self, asker: str, token: ChangeToken) -> httpx.Response:
        return self.http.post(_WAIT_PATH, json={"asker": asker, "token": token})

    def _assert_change(self, name: str, response: httpx.Response, asker: str, started: float) -> None:
        elapsed = monotonic() - started
        self.assertLess(elapsed, 2.0, f"{name} took {elapsed:.3f}s")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"token": asker_change_signal.read_token(asker), "changed": True})
        print(f"{name}: {elapsed:.3f}s", flush=True)

    def _wait_across(self, name: str, asker: str, token: ChangeToken, advance: Callable[[], None]) -> None:
        with _condition_entered() as entered, ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self._wait, asker, token)
            self.assertTrue(entered.wait(2), "request failed to enter the signal's held wait")
            self.assertFalse(pending.done())
            started = monotonic()
            advance()
            self._assert_change(name, pending.result(timeout=2), asker, started)

    def test_list_to_wait_race(self) -> None:
        asker = "route-asker"
        before = list_sessions(self.state_service, {"asker": asker})["change_token"]
        insert_managed_session(self.state_service, ManagedSessionSpec(agent_instance_id="agi-wait-race", host="tmux", asker=asker, agent_runtime="claude_code"))
        with _condition_entered() as entered:
            started = monotonic()
            self._assert_change("list-to-wait race", self._wait(asker, before), asker, started)
            self.assertFalse(entered.is_set(), "the advanced token entered a held wait")

    def test_session_end_wakes_the_held_request(self) -> None:
        asker, instance = "ending-asker", "agi-wait-ending"
        insert_managed_session(self.state_service, ManagedSessionSpec(agent_instance_id=instance, host="tmux", asker=asker, agent_runtime="claude_code"))
        transition_lifecycle_state(self.state_service, agent_instance_id=instance, from_state=LIFECYCLE_SPAWNING, to_state=LIFECYCLE_LIVE, directed_by="fixture")
        token = list_sessions(self.state_service, {"asker": asker})["change_token"]

        def end() -> None:
            result = end_reported_session(self.state_service, agent_instance_id=instance, reason="finished", directed_by="fixture")
            self.assertTrue(result["ended"], result)

        self._wait_across("session end to response", asker, token, end)

    def test_limit_raise_wakes_a_refused_asker(self) -> None:
        asker = "refused-asker"
        with _supply_fixture() as fixture:
            limit = _limit(fixture, sessions=0)
            refused = _refusal(_operation(fixture, asker=asker), "limit_reached")
            self.assertEqual(refused["limit"], limit)
            state = cast(StateManagementInterface, fixture.state)
            token = list_sessions(state, {"asker": asker})["change_token"]

            def raise_limit() -> None:
                updated = session_limits.set_limit(
                    state,
                    {"action": "correct", "limit_id": limit, "expected_revision": 1, "selector": {}, "sessions": 1, "words": _LIMIT_WORDS, "reason": "fixture"},
                    actor="fixture",
                    now=datetime.now(UTC),
                )
                self.assertEqual(updated["limit"]["revision"], 2)

            self._wait_across("limit raise to response", asker, token, raise_limit)

    def test_restart_epoch_is_changed_once(self) -> None:
        asker = "restart-asker"
        previous = asker_change_signal.read_token(asker)
        restarted = AskerChangeSignal()
        current = restarted.read_token(asker)
        self.assertNotEqual(current["epoch"], previous["epoch"])
        with patch.object(http_routes, "asker_change_signal", restarted):
            started = monotonic()
            self.assertEqual(self._wait(asker, previous).json(), {"token": current, "changed": True})
            elapsed = monotonic() - started
            self.assertLess(elapsed, 2.0)
            print(f"restart epoch to response: {elapsed:.3f}s", flush=True)
            with patch.object(http_routes, "_ASKER_WAIT_SECONDS", 0.05):
                self.assertEqual(self._wait(asker, current).json(), {"token": current, "changed": False})

    def test_unrelated_asker_and_unchanged_timeout(self) -> None:
        asker = "isolated-asker"
        token = asker_change_signal.read_token(asker)
        with patch.object(http_routes, "_ASKER_WAIT_SECONDS", 0.5), _condition_entered() as entered, ThreadPoolExecutor(max_workers=1) as pool:
            started = monotonic()
            pending = pool.submit(self._wait, asker, token)
            self.assertTrue(entered.wait(2))
            asker_change_signal.mark_changed("different-asker")
            response = pending.result(timeout=2)
            elapsed = monotonic() - started
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"token": token, "changed": False})
        self.assertGreaterEqual(elapsed, 0.5)
        self.assertLess(elapsed, 2.0)
        print(f"unchanged wait after unrelated notification: {elapsed:.3f}s (0.5s fixture hold)", flush=True)

    def test_idle_clock_counts_zero_writes_and_model_calls(self) -> None:
        clock = _IdleClock()
        asker = "idle-asker"
        token = asker_change_signal.read_token(asker)
        with ExitStack() as stack:
            stack.enter_context(patch.object(http_routes, "monotonic", clock.read))
            stack.enter_context(patch.object(signal_module, "monotonic", clock.read))
            stack.enter_context(patch.object(asker_change_signal._condition, "wait", clock.wait))  # noqa: SLF001 -- fixture clock
            writes = [stack.enter_context(patch.object(self.state, method, wraps=getattr(self.state, method))) for method in ("write_state", "update_state", "upsert_state", "delete_records", "set_key_value", "transactional")]
            model = stack.enter_context(patch.object(InferenceService, "generate_completion", autospec=True))
            for hold in range(1, 41):
                response = self._wait(asker, token)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {"token": token, "changed": False})
                self.assertEqual(clock.seconds, hold * 25.0)
        counts = (sum(write.call_count for write in writes), model.call_count)
        self.assertEqual(counts, (0, 0))
        print(f"idle: {clock.seconds:.0f} fixture seconds across 40 holds, state writes={counts[0]}, model calls={counts[1]}", flush=True)

    def test_rejects_malformed_asker_and_token(self) -> None:
        token = asker_change_signal.read_token("input-asker")
        bodies = [
            {"asker": " ", "token": token},
            {"asker": 7, "token": token},
            {"asker": "input-asker"},
            {"asker": "input-asker", "token": [token]},
            {"asker": "input-asker", "token": {"epoch": ""}},
            {"asker": "input-asker", "token": {**token, "epoch": " "}},
            {"asker": "input-asker", "token": {**token, "extra": 0}},
            *({"asker": "input-asker", "token": {**token, "counter": bad}} for bad in (True, -1, 0.0, "0")),
        ]
        with _condition_entered() as entered:
            for body in bodies:
                with self.subTest(body=body):
                    self.assertEqual(self.http.post(_WAIT_PATH, json=body).status_code, 422)
            self.assertFalse(entered.is_set())

    def test_cli_uses_identity_free_route(self) -> None:
        self.assertTrue(Path(bridge_cli.__file__).resolve().is_relative_to(_ROOT), bridge_cli.__file__)
        asker = "cli-asker"
        before = asker_change_signal.read_token(asker)
        asker_change_signal.mark_changed(asker)
        requests: list[str] = []

        def forward(request: httpx.Request) -> httpx.Response:
            requests.append(request.url.path)
            self.assertEqual(request.extensions["timeout"]["read"], 35.0)
            return self.http.post(request.url.path, content=request.content, headers={"content-type": "application/json"})

        client = BridgeClient("http://fixture", transport=httpx.MockTransport(forward))
        with (
            patch.object(bridge_cli, "resolve_base_url", return_value="http://fixture"),
            patch.object(bridge_cli, "BridgeClient", return_value=client),
            patch.object(bridge_cli, "_caller_agent_session_id", side_effect=AssertionError("wait looked up a caller identity")),
        ):
            invocation = CliRunner().invoke(bridge_cli.cli, ["wait-asker-change", asker, json.dumps(before)])
        self.assertEqual(invocation.exit_code, 0, invocation.output)
        self.assertEqual(requests, [_WAIT_PATH])
        self.assertEqual(json.loads(invocation.output), {"token": asker_change_signal.read_token(asker), "changed": True})


class DisconnectSmoke(unittest.IsolatedAsyncioTestCase):
    async def test_asgi_disconnect_releases_the_held_request(self) -> None:
        asker = "disconnecting-asker"
        token = asker_change_signal.read_token(asker)
        app = _app(cast(StateManagementInterface, RealShapeState()), with_model_activity=True)
        disconnected = asyncio.Event()
        receiving_disconnect = asyncio.Event()
        released = Event()
        wait_slice = http_routes._wait_asker_slice  # noqa: SLF001 -- observe the native worker's lifetime

        def observe_slice(asker: str, current: ChangeToken, deadline: float) -> ChangeToken:
            released.clear()
            try:
                return wait_slice(asker, current, deadline)
            finally:
                released.set()

        async def crossing(scope: Scope, receive: Receive, send: Send) -> None:
            body_received = False

            async def caller_receive() -> Message:
                nonlocal body_received
                if body_received and scope["path"] == _WAIT_PATH:
                    receiving_disconnect.set()
                    await disconnected.wait()
                    return {"type": "http.disconnect"}
                message = await receive()
                body_received = message["type"] == "http.request" and not message.get("more_body", False)
                return message

            await app(scope, caller_receive, send)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=crossing), base_url="http://fixture") as client:
            with (
                _condition_entered() as entered,
                patch.object(http_routes, "_ASKER_WAIT_SECONDS", 2.0),
                patch.object(http_routes, "_wait_asker_slice", observe_slice),
            ):
                waiting = asyncio.create_task(client.post(_WAIT_PATH, json={"asker": asker, "token": token}))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    await asyncio.wait_for(receiving_disconnect.wait(), timeout=1)
                    self.assertEqual((await client.get("/api/v1/bridge/health")).status_code, 200)
                    self.assertFalse(waiting.done(), "the wait did not remain held while health answered")
                    started = monotonic()
                    disconnected.set()
                    response = await asyncio.wait_for(waiting, timeout=3)
                    elapsed = monotonic() - started
                    print(f"Installed middleware disconnect: status={response.status_code}, worker released={released.is_set()}, elapsed={elapsed:.3f}s", flush=True)
                    self.assertEqual(response.status_code, 499)
                    self.assertTrue(released.is_set(), "the condition worker was still active when the route returned")
                    self.assertLess(elapsed, 1.0)
                finally:
                    if not waiting.done():
                        waiting.cancel()
                        await asyncio.gather(waiting, return_exceptions=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
