#!/usr/bin/env python3
"""Each behaviour that differs by runtime comes from a driver or a client module (chg_cc341da9, Plan B).

The fixture runtime of ``tests/fixtures/third_driver_plugin`` declares none of the
optional protocols or capabilities, so every leg shows what shared code does for a
runtime that is neither Claude nor Codex, beside what the two declare.

Cases:
  (f1) capabilities: Claude and Codex declare their pickup model and generation
       witness; the fixture declares none, and only Claude declares provider_env.
  (f2) a fixture row's accepted turn reads unavailable, never a Claude transcript.
  (f3) doorbell: a Codex row with no drain channel stays pending; a Claude or
       fixture row's channel gets the plain notice; a drain channel is drained.
  (f4) the idle-only first attempt is the channel's to offer: a channel with it is
       restricted, one without it is not.
  (f5) membership is the registry: a fixture role holder is a managed recipient
       and no pickup row is stored for it.
  (f6) permission prompt and provider_env: the fixture row is not_applicable and
       its overlay is refused by name.
  (f7) end telemetry: the fixture runtime records nothing and reads no refusal.
  (f8) an operator tmux host for the fixture runtime is refused by name.
  (f9) bridge client: each runtime's own declaration; the fixture's bridge gets no
       inference lane, no wake, no file identity and emits no notification.
  (q)  ``watch --agent-id qualification`` with AGENT_INSTANCE_ID and
       AGENT_SESSION_ID registers through the real CLI, and qualify_fleet completes.

Hermetic: in-memory state, fake channels and drivers, a mock bridge. No database,
host, register or git is used.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/runtime_seam_behaviour_smoke.py
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
_TESTS = Path(__file__).resolve().parent
for _path in (ROOT / "ananta/src", ROOT / "plugins/agent_messaging_plugin/src", ROOT / "ananta/tests/core/actions", _TESTS):
    sys.path.insert(0, str(_path))

from ananta.core.plugins.plugin_manager import PluginManager  # noqa: E402
from click.testing import CliRunner  # noqa: E402
from desktop_session_identity_smoke import _arm, _cli_context, _sandbox  # noqa: E402
from fixtures.third_driver_plugin import FIXTURE_HOST, FIXTURE_RUNTIME, ThirdDriverPlugin  # noqa: E402
from runtime_missing_refusal_smoke import case_q1_qualify_fleet_row_carries_runtime_qualification  # noqa: E402

import agent_messaging_plugin  # noqa: E402
import agent_messaging_plugin.local_cli.cli as cli_mod  # noqa: E402
from agent_messaging_plugin import _permission_prompt_state, delivery_drive, http_routes, session_hosts, session_lifecycle_control, session_supply_result  # noqa: E402
from agent_messaging_plugin.client_runtimes import CLAUDE_CHANNEL_NOTIFICATION_METHOD, SOLET_PEER_MESSAGE_NOTIFICATION_METHOD, client_runtime  # noqa: E402
from agent_messaging_plugin.composer_preservation import DrainReceipt  # noqa: E402
from agent_messaging_plugin.http_routes import PeerRegisterBody  # noqa: E402
from agent_messaging_plugin.mcp_bridge.forwarder import Forwarder  # noqa: E402
from agent_messaging_plugin.spawn_provider_env import refuse_unapplied_provider_env  # noqa: E402
from agent_messaging_plugin.verb_errors import VerbError  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Generator

CLAUDE = "claude_code"
CODEX = "codex"


@contextmanager
def _fixture_registered() -> Generator[None]:
    """The built-in drivers plus the fixture plugin's, collected the way services start."""
    manager = PluginManager()
    plugin = ThirdDriverPlugin()
    manager.plugins[plugin.name] = plugin
    session_hosts.collect_harness_providers(manager)
    try:
        yield
    finally:
        session_hosts.collect_harness_providers(PluginManager())


class _PlainChannel:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def insert(self, text: str) -> None:
        self.sent.append(text)

    def submit(self) -> None:
        return None

    def send(self, text: str) -> None:
        self.sent.append(text)


class _DrainChannel(_PlainChannel):
    def __init__(self) -> None:
        super().__init__()
        self.restricted: list[bool] = []
        self._inside = False

    def send_drain_notice(self, text: str) -> DrainReceipt:
        self.sent.append(text)
        self.restricted.append(self._inside)
        return DrainReceipt("turn_observed", "not_read")


class _IdleOnlyChannel(_DrainChannel):
    @contextmanager
    def idle_only_delivery(self) -> Generator[None]:
        self._inside = True
        try:
            yield
        finally:
            self._inside = False


def _row(runtime: str, host: str = "tmux") -> dict[str, Any]:
    return {"agent_instance_id": "agi-seam", "agent_runtime": runtime, "host": host, "host_ref": "ref", "lifecycle_state": "live"}


def _drive(runtime: str, channel: _PlainChannel, *, idle_only: bool = False) -> str:
    target = session_lifecycle_control._DeliveryTarget(row=_row(runtime), channel=channel, parked=False)  # noqa: SLF001
    return session_lifecycle_control._drive_delivery_target(target, recipient_agent_instance_id="agi-seam", notice="delivery waiting", detail_sink=None, idle_only=idle_only)  # noqa: SLF001


def case_f1_declared_capabilities() -> None:
    declared = {runtime: tuple(session_hosts.runtime_capability(runtime, key) for key in (session_hosts.PICKUP_MODEL_CAPABILITY, session_hosts.GENERATION_WITNESS_CAPABILITY, session_hosts.PROVIDER_ENV_CAPABILITY)) for runtime in (CLAUDE, CODEX, FIXTURE_RUNTIME)}
    assert declared == {
        CLAUDE: (session_hosts.PICKUP_FIRST_DOORBELL, session_hosts.WITNESS_SESSION_MAPPING, True),
        CODEX: (session_hosts.PICKUP_SCHEDULED, session_hosts.WITNESS_CHANNEL_ACKNOWLEDGED, None),
        FIXTURE_RUNTIME: (None, None, None),
    }, declared


def case_f2_fixture_accepted_turn_is_unavailable() -> None:
    assert session_supply_result._turn_host(_row(FIXTURE_RUNTIME, FIXTURE_HOST)) is None  # noqa: SLF001
    for runtime in (CLAUDE, CODEX):
        assert session_supply_result._turn_host(_row(runtime)) is not None, runtime  # noqa: SLF001


def case_f3_doorbell_by_capability_and_channel() -> None:
    no_drain, claude, fixture, drained = _PlainChannel(), _PlainChannel(), _PlainChannel(), _DrainChannel()
    assert _drive(CODEX, no_drain) == session_lifecycle_control.DRIVE_DRIVER_UNAVAILABLE and no_drain.sent == [], no_drain.sent
    assert _drive(CODEX, drained) == session_lifecycle_control.DRIVE_DRIVER_TURN_OBSERVED, drained.sent
    assert drained.sent[0].startswith("Solet delivery doorbell (managed delivery)"), drained.sent
    for runtime, channel in ((CLAUDE, claude), (FIXTURE_RUNTIME, fixture)):
        assert _drive(runtime, channel) == session_lifecycle_control.DRIVE_DRIVER_SENT, runtime
        assert any("delivery waiting" in text for text in channel.sent), (runtime, channel.sent)
    declared_first_doorbell, third = _DrainChannel(), _DrainChannel()
    assert _drive(CLAUDE, declared_first_doorbell) == session_lifecycle_control.DRIVE_DRIVER_SENT and declared_first_doorbell.restricted == [], declared_first_doorbell.sent
    assert _drive(FIXTURE_RUNTIME, third) == session_lifecycle_control.DRIVE_DRIVER_TURN_OBSERVED and third.restricted == [False], third.sent


def case_f4_idle_only_is_the_channels_offer() -> None:
    offers, lacks = _IdleOnlyChannel(), _DrainChannel()
    for channel in (offers, lacks):
        _drive(CODEX, channel, idle_only=True)
    _drive(CODEX, offers)
    assert (offers.restricted, lacks.restricted) == ([True, False], [False]), (offers.restricted, lacks.restricted)
    imported = [name for name, value in vars(delivery_drive).items() if str(getattr(value, "__module__", "")).rsplit(".", 1)[-1].startswith("codex_")]
    assert imported == [], f"delivery_drive imports from a codex_* module: {imported}"


def case_f5_membership_is_the_registry() -> None:
    assert FIXTURE_RUNTIME in session_hosts.supported_agent_runtimes()
    drive = session_lifecycle_control.DeliveryDrive(state=cast("Any", None), recipient_agent_instance_id="", recipient_agent_session_id="", notice="", recipient_role_name="Fixture")
    holder = type("Holder", (), {"agent_id": FIXTURE_RUNTIME, "agent_instance_id": "agi-seam", "agent_session_id": "ases-seam"})()
    with patch("agent_messaging_plugin.role_binding_store.resolve_role_binding", lambda _state, _name: holder):
        assert session_lifecycle_control._current_delivery_recipient(drive) == ("agi-seam", "ases-seam")  # noqa: SLF001
    remember = delivery_drive._remember_delivery_pickup  # noqa: SLF001
    assert remember(cast("Any", None), "msg", "agi-seam", "ases-seam", "Fixture", FIXTURE_RUNTIME) is None


def case_f6_prompt_and_provider_env() -> None:
    assert _permission_prompt_state.permission_prompt_state(_row(FIXTURE_RUNTIME, FIXTURE_HOST)) == "not_applicable"
    assert _permission_prompt_state.permission_prompt_state(_row(CODEX)) == "not_applicable"
    assert _permission_prompt_state.permission_prompt_state(_row(CLAUDE, "headless")) == "not_applicable"
    request = type("Request", (), {"agent_runtime": FIXTURE_RUNTIME, "provider_env": {"KEY": "value"}})()
    try:
        refuse_unapplied_provider_env(cast("Any", request), FIXTURE_HOST)
    except VerbError as exc:
        assert exc.code == "provider_unsupported_for_runtime" and FIXTURE_RUNTIME in exc.message, exc
    else:
        raise AssertionError("a provider overlay was accepted for a runtime that declares none")


def case_f7_end_telemetry() -> None:
    for protocol, implementers in ((session_hosts.EndRefusalHost, (CLAUDE,)), (session_hosts.EndedWindowHost, (CODEX,))):
        found = tuple(runtime for runtime in (CLAUDE, CODEX, FIXTURE_RUNTIME) if session_hosts.runtime_host(runtime, protocol) is not None)
        assert found == implementers, (protocol.__name__, found)


def case_f8_operator_host_is_refused_by_name() -> None:
    body = PeerRegisterBody(agent_id=FIXTURE_RUNTIME, agent_instance_id="agi-seam", operator_tmux_host="pane", parent_pid=2)
    refused = http_routes._register_operator_hosts(body, "", "ases-seam", None, None)  # noqa: SLF001
    text = bytes(cast("Any", refused).body).decode()
    assert "operator_host_unqualified" in text and FIXTURE_RUNTIME in text, text


def _check_client_identity_declarations() -> None:
    claude, codex, fixture = (client_runtime(name) for name in (CLAUDE, CODEX, FIXTURE_RUNTIME))
    assert (claude.provides_inference, claude.wake_capable({}), claude.env_less_identity is not None) == (True, True, True)
    assert not claude.wake_capable({"CLAUDE_CODE_USE_BEDROCK": "1"})
    for other in (codex, fixture):
        assert (other.provides_inference, other.wake_capable({}), other.env_less_identity) == (False, False, None), other
    assert codex.session_id_env_vars == ("CODEX_THREAD_ID", "AGENT_SESSION_ID") and fixture.session_id_env_vars == ("AGENT_SESSION_ID",)
    assert codex.reports_working_from_parent_pane and not claude.reports_working_from_parent_pane


def _check_client_notification_methods() -> None:
    claude, codex = client_runtime(CLAUDE), client_runtime(CODEX)
    assert codex.notification_method("peer_message") == SOLET_PEER_MESSAGE_NOTIFICATION_METHOD
    assert codex.notification_method("other") == claude.notification_method("peer_message") == CLAUDE_CHANNEL_NOTIFICATION_METHOD


def _check_fixture_bridge_emits_nothing() -> None:
    written: list[object] = []

    class _Stream:
        async def send(self, message: object) -> None:
            written.append(message)

    forwarder = Forwarder("http://127.0.0.1:1", "smoke", agent_id=FIXTURE_RUNTIME, agent_instance_id="agi-seam", agent_session_id="ases-seam", session_label="seam", parent_pid=2, provides_inference=False)
    forwarder.bind_write_stream(cast("Any", _Stream()))
    asyncio.run(forwarder._emitter.emit_event({"event_type": "post_message", "content": "hello", "cursor": 7}))  # noqa: SLF001
    assert written == [] and forwarder._transport.cursor == 7, (written, forwarder._transport.cursor)  # noqa: SLF001


def case_f9_bridge_client_declarations() -> None:
    _check_client_identity_declarations()
    _check_client_notification_methods()
    _check_fixture_bridge_emits_nothing()


def case_q_real_watch_and_qualify_fleet() -> None:
    captured: list[cli_mod.WatchIdentity] = []
    resolve = cli_mod._resolve_watch_identity  # noqa: SLF001

    def capture(role: str | None, agent_id: str, **kwargs: Any) -> cli_mod.WatchIdentity:
        captured.append(resolve(role, agent_id, **kwargs))
        raise SystemExit(0)

    with _sandbox() as box:
        seen: dict[str, Any] = {}
        # A Claude Code session id in the environment must not reach a qualification watch.
        env = {**box.env(), "AGENT_INSTANCE_ID": "agi-qualification", "AGENT_SESSION_ID": "ases-agi-qualification"}
        with _cli_context(env, seen) as transport, patch.object(cli_mod, "_resolve_watch_identity", capture):
            ran = CliRunner().invoke(cli_mod.cli, ["watch", "--role", "Qualifier", "--agent-id", session_hosts.QUALIFICATION_HOST, "--no-spool"], obj={})
            assert ran.exit_code == 0 and len(captured) == 1, ran.output
            _arm(transport, captured[0], no_claim=captured[0].presence_only)
        register = seen["register"][-1]
        assert (register["agent_id"], register["agent_instance_id"], register["agent_session_id"]) == (session_hosts.QUALIFICATION_HOST, "agi-qualification", "ases-agi-qualification"), register
    case_q1_qualify_fleet_row_carries_runtime_qualification()


def main() -> int:
    assert Path(str(agent_messaging_plugin.__file__)).resolve().is_relative_to(ROOT), "lane source provenance"
    cases = (
        case_f1_declared_capabilities,
        case_f2_fixture_accepted_turn_is_unavailable,
        case_f3_doorbell_by_capability_and_channel,
        case_f4_idle_only_is_the_channels_offer,
        case_f5_membership_is_the_registry,
        case_f6_prompt_and_provider_env,
        case_f7_end_telemetry,
        case_f8_operator_host_is_refused_by_name,
        case_f9_bridge_client_declarations,
        case_q_real_watch_and_qualify_fleet,
    )
    failed = 0
    with patch.dict(os.environ, {"FLEET_SESSION_HOST": "tmux"}), _fixture_registered():
        for case in cases:
            try:
                case()
            except Exception as exc:  # noqa: BLE001 -- every leg reports
                failed += 1
                print(f"FAIL {case.__name__}: {type(exc).__name__}: {exc}")
            else:
                print(f"PASS {case.__name__}")
    print(f"runtime_seam_behaviour_smoke: {len(cases) - failed}/{len(cases)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
