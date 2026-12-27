#!/usr/bin/env python3
"""A missing runtime or peer kind is refused by name, never read as Claude (chg_cc341da9, Plan A acceptance 4).

Cases:
  (r1-r5) each reader that once read a row with no ``agent_runtime`` as Claude now
          reports ``agent_runtime_missing``: the liveness probe, the driver-channel
          and termination resolvers, the headless end check, the accepted-turn host
          read and the limit selector view.
  (r7)    the Claude refusal record states its runtime; the record type has no default.
  (s1)    the one builder of every session row refuses an absent or blank runtime by
          name and writes nothing; a stated runtime is stored as given.
  (b1)    the MCP bridge started with no AGENT_IDENTITY refuses before it looks for a solet.
  (w1)    ``watch`` with no --agent-id and no AGENT_IDENTITY refuses by name before it
          resolves an identity, naming the remedy for a launcher rendered before the
          launchers exported it; with AGENT_IDENTITY set it registers that peer kind.
  (w2)    an env-less Claude session that runs the SessionStart claim line (CLAIM_PATH)
          registers as claude_code under its file identity.
  (q1)    qualify_fleet completes and its session row carries runtime ``qualification``.

Hermetic: in-memory state and fake host drivers, a mock bridge, a temporary runtime
directory. No database, real host, register or git is used.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/runtime_missing_refusal_smoke.py
"""

from __future__ import annotations

import asyncio
import os
import shlex
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
_TESTS = Path(__file__).resolve().parent
for _path in (ROOT / "ananta/src", ROOT / "plugins/agent_messaging_plugin/src", ROOT / "ananta/tests/core/actions", _TESTS):
    sys.path.insert(0, str(_path))

from _real_state_fake import RealShapeState  # noqa: E402
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE  # noqa: E402
from ananta.llm.agent_messaging.state_results import require_records  # noqa: E402
from click.testing import CliRunner  # noqa: E402
from desktop_session_identity_smoke import ROLE, _arm, _cli_context, _minted, _sandbox, hook_identity  # noqa: E402
from generic_spawn_smoke import _error_code, _fixture, _RecordingDriver  # noqa: E402
from session_launch_fixture_support import run_qualification  # noqa: E402

import agent_messaging_plugin  # noqa: E402
import agent_messaging_plugin.local_cli.cli as cli_mod  # noqa: E402
import agent_messaging_plugin.mcp_bridge.__main__ as bridge_mod  # noqa: E402
from agent_messaging_plugin import (  # noqa: E402
    fleet_qualification,
    provider_refusal,
    session_end,
    session_hosts,
    session_lifecycle_control,
    session_limits,
    session_supply_result,
)
from agent_messaging_plugin.schema import TABLE_MANAGED_SESSION  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import ManagedSessionSpec, insert_managed_session, managed_session_record, read_managed_session  # noqa: E402

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface

_ROW: dict[str, Any] = {"agent_instance_id": "agi-no-runtime", "host": "tmux", "host_ref": "pane-1", "session_origin": "spawned", "agent_runtime": None}
_MISSING = "agent_runtime_missing"


def _raises_missing(call: Any) -> str:
    """Run ``call``; return the named error's text, failing when it reads the row as any runtime."""
    try:
        call()
    except Exception as exc:  # noqa: BLE001 -- the refusal's name, not its type, is the contract
        text = f"{getattr(exc, 'code', '')} {exc}".strip()
        assert _MISSING in text and "agi-no-runtime" in text, f"{type(exc).__name__}: {text}"
        return text
    raise AssertionError("a row with no runtime was read as a runtime")


def case_r1_liveness_probe_names_the_missing_runtime() -> None:
    probe = getattr(session_lifecycle_control, "_probe_host_liveness")  # noqa: B009 -- module-private reader under test
    verdict, detail = probe(_ROW)
    assert verdict == "unknown" and _MISSING in detail, (verdict, detail)


def case_r2_driver_channel_and_termination_refuse() -> None:
    text = _raises_missing(lambda: session_lifecycle_control._resolve_driver_channel(dict(_ROW)))  # noqa: SLF001
    assert text.startswith(_MISSING), text
    text = _raises_missing(lambda: session_lifecycle_control._resolve_termination_driver(_ROW, "agi-no-runtime"))  # noqa: SLF001
    assert text.startswith(_MISSING), text


def case_r3_headless_end_check_names_the_missing_runtime() -> None:
    observed = session_end._observe_headless({**_ROW, "host": "headless"}, "4242")  # noqa: SLF001
    assert observed.state == "unknown" and _MISSING in observed.detail, observed


def case_r4_accepted_turn_host_read_raises() -> None:
    _raises_missing(lambda: session_supply_result._turn_host(_ROW))  # noqa: SLF001


def case_r5_limit_selector_view_raises() -> None:
    _raises_missing(lambda: session_limits.selector_view(_ROW, {}))


def case_r7_claude_refusal_states_its_runtime() -> None:
    reset = int((datetime.now(UTC) + timedelta(days=1)).timestamp())
    record = {"type": "assistant", "error": "rate_limit", "apiError": "usage_limit_reached", "uuid": "u-1", "apiErrorParams": {"rate_limit_info": {"rateLimitType": "seven_day", "isUsingOverage": False, "resetsAt": reset}}}
    refused = provider_refusal.classify_claude_record(record, datetime.now(UTC))
    assert isinstance(refused, provider_refusal.RefusedProvider) and refused.runtime == session_hosts.AGENT_RUNTIME_CLAUDE_CODE, refused
    try:
        cast("Any", provider_refusal.RefusedProvider)("k", datetime.now(UTC), None)
    except TypeError:
        pass
    else:
        raise AssertionError("RefusedProvider still defaults its runtime")


def case_b1_bridge_without_identity_refuses_before_discovery() -> None:
    looked: list[str] = []

    async def discover(name: str) -> int:
        looked.append(name)
        raise RuntimeError("bridge discovery reached")

    with patch.dict(os.environ, {"SOLET_NAME": "deskcheck", "PATH": "/usr/bin:/bin"}, clear=True), patch.object(bridge_mod, "_discover_port", discover):
        try:
            asyncio.run(bridge_mod._run())  # noqa: SLF001
        except RuntimeError as exc:
            assert str(exc).startswith("agent_identity_missing"), exc
        else:
            raise AssertionError("the bridge started with no AGENT_IDENTITY")
    assert looked == [], "the bridge looked for a solet before refusing"


def case_s1_the_row_builder_refuses_a_missing_or_blank_runtime() -> None:
    """Every session insert is built by managed_session_record, so a row with no
    runtime cannot be created: the builder refuses it by name, nothing is written,
    and a stated runtime is stored as given."""
    state = cast("StateManagementInterface", RealShapeState())
    stated = ManagedSessionSpec(agent_instance_id="agi-runtime-stated", host="headless", agent_runtime="codex")
    for article, label, runtime in (("an", "absent", cast("str", None)), ("a", "blank", "  ")):
        spec = replace(stated, agent_instance_id=f"agi-runtime-{label}", agent_runtime=runtime)
        for writer in (managed_session_record, lambda s: insert_managed_session(state, s)):
            try:
                writer(spec)
                refused = ""
            except session_hosts.AgentRuntimeMissingError as exc:
                refused = str(exc)
            assert refused.startswith(f"agent_runtime_missing: session '{spec.agent_instance_id}'"), f"{article} {label} runtime is refused by name before any row ({refused!r})"
        written = require_records(state.query_state(AGENT_ROLE_BINDING_NAMESPACE, {"table": TABLE_MANAGED_SESSION, "filters": {"agent_instance_id": spec.agent_instance_id}}))
        assert written == [], f"{article} {label} runtime writes no managed_session row"
    insert_managed_session(state, stated)
    assert read_managed_session(state, "agi-runtime-stated")["agent_runtime"] == "codex", "a stated runtime is stored as given"


def case_w1_watch_takes_its_peer_kind_from_flag_or_env_or_refuses() -> None:
    resolved: list[str] = []

    def record(role: str | None, agent_id: str, **_kwargs: object) -> object:
        resolved.append(agent_id)
        raise SystemExit(0)

    with patch.object(cli_mod, "_resolve_watch_identity", record):
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True):
            refused = CliRunner().invoke(cli_mod.cli, ["watch", "--role", ROLE], obj={})
        assert refused.exit_code != 0 and "agent_identity_missing" in refused.output and resolved == [], (refused.exit_code, refused.output, resolved)
        # The refusal names the remedy for a launcher rendered before the Claude
        # launchers exported AGENT_IDENTITY: the flag, or re-rendering the launcher.
        assert "--agent-id claude_code" in refused.output and "hydration Step 2" in refused.output, refused.output
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "AGENT_IDENTITY": "codex"}, clear=True):
            from_env = CliRunner().invoke(cli_mod.cli, ["watch", "--role", ROLE], obj={})
            flagged = CliRunner().invoke(cli_mod.cli, ["watch", "--role", ROLE, "--agent-id", "qualification"], obj={})
    assert (from_env.exit_code, flagged.exit_code) == (0, 0) and resolved == ["codex", "qualification"], (from_env.output, flagged.output, resolved)


def case_w2_env_less_claim_line_registers_as_claude_code() -> None:
    command = shlex.split(str(hook_identity.CLAIM_PATH).split(" (", 1)[0].replace("<Name>", ROLE))
    assert command[:2] == ["solet-bridge", "watch"], command
    captured: list[cli_mod.WatchIdentity] = []
    resolve = cli_mod._resolve_watch_identity  # noqa: SLF001

    def capture(role: str | None, agent_id: str, **kwargs: Any) -> cli_mod.WatchIdentity:
        captured.append(resolve(role, agent_id, **kwargs))
        raise SystemExit(0)

    with _sandbox() as box:
        seen: dict[str, Any] = {}
        env = box.env()
        assert "AGENT_IDENTITY" not in env and "CLAUDE_CODE_SESSION_ID" in env, env
        with _cli_context(env, seen) as transport, patch.object(cli_mod, "_resolve_watch_identity", capture):
            ran = CliRunner().invoke(cli_mod.cli, command[1:], obj={})
            assert ran.exit_code == 0 and len(captured) == 1, ran.output
            _arm(transport, captured[0], no_claim=captured[0].presence_only)
        register = seen["register"][-1]
        identity = (register["agent_instance_id"], register["agent_session_id"])
        assert register["agent_id"] == "claude_code" and identity == _minted()[:2], (register, _minted())
        assert seen["claim"]["name"] == ROLE, seen.get("claim")


def case_q1_qualify_fleet_row_carries_runtime_qualification() -> None:
    with _fixture() as fx:
        driver = _RecordingDriver()
        key = (session_hosts.QUALIFICATION_HOST, session_hosts.QUALIFICATION_HOST)
        plugin = fx.plugin
        with patch.dict(session_hosts._REGISTRY, {key: driver}):  # noqa: SLF001 -- replace the real watch host
            plugin.peer_release_role = lambda *_args: {"action_status": "completed", "data": {}}
            # The watch leg needs a live bridge.
            with (
                patch.object(fleet_qualification, "_qualify_fleet_worker", return_value=(True, True, None)),
                patch.object(fleet_qualification, "_retire_qualification_worker", return_value=None),
            ):
                qualified = run_qualification(plugin)
        assert qualified.get("action_status") == "completed", (_error_code(qualified), qualified.get("error"))
        (row,) = fx.rows(TABLE_MANAGED_SESSION)
        assert (row["agent_runtime"], row["host"]) == (session_hosts.QUALIFICATION_HOST, session_hosts.QUALIFICATION_HOST), row
        assert len(driver.specs) == 1 and driver.specs[0]["agent_runtime"] == session_hosts.QUALIFICATION_HOST, driver.specs


def main() -> int:
    assert Path(str(agent_messaging_plugin.__file__)).resolve().is_relative_to(ROOT), "lane source provenance"
    cases = (
        case_r1_liveness_probe_names_the_missing_runtime,
        case_r2_driver_channel_and_termination_refuse,
        case_r3_headless_end_check_names_the_missing_runtime,
        case_r4_accepted_turn_host_read_raises,
        case_r5_limit_selector_view_raises,
        case_r7_claude_refusal_states_its_runtime,
        case_s1_the_row_builder_refuses_a_missing_or_blank_runtime,
        case_w1_watch_takes_its_peer_kind_from_flag_or_env_or_refuses,
        case_w2_env_less_claim_line_registers_as_claude_code,
        case_q1_qualify_fleet_row_carries_runtime_qualification,
        case_b1_bridge_without_identity_refuses_before_discovery,
    )
    failures = 0
    for case in cases:
        try:
            case()
        except Exception as exc:  # noqa: BLE001 -- each case reports its own failure, red on base included
            failures += 1
            print(f"FAIL {case.__name__}: {type(exc).__name__}: {exc}")
        else:
            print(f"PASS {case.__name__}")
    print(f"\n{len(cases) - failures} passed, {failures} failed")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
