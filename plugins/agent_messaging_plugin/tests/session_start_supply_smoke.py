#!/usr/bin/env python3
"""Exercise repeat starts through the public launch adapter and lifecycle operation."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from subprocess import CompletedProcess
from threading import Barrier, BrokenBarrierError, Event, Lock
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock, patch

from ananta.core.actions.action_processor import ActionProcessor
from ananta.core.actions.action_queue_poller import ActionQueuePoller
from ananta.core.actions.action_queue_types import ActionFactoryProtocol, ActionProcessorProtocol
from ananta.core.plugins.plugin_manager import PluginManager
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph, TokenOwnerType
from ananta.services.blob_storage_service import BlobStorageService
from generic_spawn_smoke import _error_code, _fixture
from session_launch_fixture_support import action, finish_fixture, run_qualification

from agent_messaging_plugin import fleet_qualification, host_end_notice, session_hosts, session_launch_adapters, session_lifecycle_verbs, session_limits, session_spawn_params
from agent_messaging_plugin.model_capability_store import CatalogError
from agent_messaging_plugin.process_results import ProcessResults
from agent_messaging_plugin.schema import LIFECYCLE_LIVE, LIFECYCLE_SPAWNING, LIFECYCLE_TERMINATED, TABLE_MANAGED_SESSION, TABLE_MODEL_CAPABILITY_REFRESH_RUN, TABLE_MODEL_CELL_POLICY
from agent_messaging_plugin.session_lifecycle_store import ManagedSessionSpec, insert_managed_session, read_managed_session, set_host_ref, transition_lifecycle_state
from agent_messaging_plugin.session_lifecycle_verbs import SpawnSessionRequest, VerbError, spawn_session

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from generic_spawn_smoke import _Fixture


@contextmanager
def _supply_fixture() -> Generator[_Fixture]:
    with _fixture() as fx:
        write = fx.state.write_state

        def with_timestamp(namespace: str, data: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            if data.get("table") == TABLE_MANAGED_SESSION:
                # Match InMemoryStore's default UTC ISO timestamp on insert.
                data = {**data, "record": {"created_at": datetime.now(UTC).isoformat(), **data["record"]}}
            return write(namespace, data, **kwargs)

        # The recording driver stands in for a present tmux session. Give
        # its synthetic reference a matching observation unless a case
        # injects a specific host outcome.
        with patch.object(fx.state, "write_state", with_timestamp), patch.object(host_end_notice, "_run", return_value=CompletedProcess([], 0, "", "")):
            try:
                yield fx
            finally:
                finish_fixture(fx.plugin)


def _start(fx: _Fixture, **overrides: object) -> dict[str, Any]:
    receipt = fx.call("spawn_session", fx.generic_params(**overrides), caller=None)
    job_id = receipt.get("data", {}).get("job_id")
    assert job_id, receipt
    fx.plugin._launch_jobs.future.result(timeout=5)
    manager = fx.plugin._try_acquire_async_job_manager()
    result = manager.get_job_payload(job_id, "result")["data"]["payload"]
    assert result.get("action_status") == "completed", (receipt, result)
    return cast(dict[str, Any], result["data"])


def case_t1_same_asker_and_label() -> None:
    with _supply_fixture() as fx:
        first = _start(fx, asker="requester")
        repeat = fx.call("spawn_session", fx.generic_params(asker="requester", local_name="another-name"), caller=None)
        data = repeat.get("data", {})
        assert data.get("agent_instance_id") == first["agent_instance_id"], f"same identity returned {repeat!r}"
        assert first["already_started"] is False and data["already_started"] is True
        assert data["first_turn_delivered"] is True and data["first_turn_error"] == ""
        invalid = fx.call("spawn_session", fx.generic_params(asker="requester", workspace="relative"), caller=None)
        assert _error_code(invalid) == "generic_workspace_invalid", invalid


def case_t2_different_identity() -> None:
    with _supply_fixture() as fx:
        first = _start(fx, asker="first")
        other_asker = _start(fx, asker="second", local_name="second-worker")
        other_label = _start(fx, asker="first", label="second-label")
        assert len({row["agent_instance_id"] for row in (first, other_asker, other_label)}) == 3


def case_t3_blank_identity() -> None:
    with _supply_fixture() as fx:
        blank_asker = [_start(fx, asker=" ", local_name=f"empty-asker-{i}") for i in range(2)]
        blank_label = [_start(fx, asker="requester", label=" ", local_name=f"empty-label-{i}") for i in range(2)]
        assert len({row["agent_instance_id"] for row in blank_asker + blank_label}) == 4


def case_t4_ended_row() -> None:
    with _supply_fixture() as fx:
        first = _start(fx, asker="requester")
        transition_lifecycle_state(
            cast(Any, fx.state),
            agent_instance_id=first["agent_instance_id"],
            from_state=LIFECYCLE_SPAWNING,
            to_state=LIFECYCLE_TERMINATED,
            directed_by="supply-smoke",
            reason="exercise ended row",
        )
        second = _start(fx, asker="requester")
        assert second["agent_instance_id"] != first["agent_instance_id"]


def _simultaneous_round() -> bool:
    with _supply_fixture() as fx:
        enter = Barrier(2)
        missed_lookup = Barrier(2)
        query_ordered = fx.state.query_ordered

        def pause_after_empty_lookup(namespace: str, query: dict[str, Any]) -> dict[str, Any]:
            result = query_ordered(namespace, query)
            if query["table"] == TABLE_MANAGED_SESSION and "asker" in query["filters"] and not result["data"]["records"]:
                # If both lookups are outside the claim, both see the same miss
                # before either can insert. With the claim, only one misses.
                with suppress(BrokenBarrierError):
                    missed_lookup.wait(timeout=0.1)
            return result

        def start(name: str) -> dict[str, Any]:
            request = SpawnSessionRequest(**fx.generic_params(asker="requester", local_name=name))
            enter.wait(timeout=5)
            return spawn_session(cast(Any, fx.state), request)

        with patch.object(fx.state, "query_ordered", pause_after_empty_lookup), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(start, "first-worker")
            second = pool.submit(start, "second-worker")
            results = (first.result(timeout=5), second.result(timeout=5))
        return len(fx.rows(TABLE_MANAGED_SESSION)) == len(fx.driver.specs) == 1 and results[0]["agent_instance_id"] == results[1]["agent_instance_id"] and {result["already_started"] for result in results} == {False, True}


def case_t5_simultaneous_operations() -> None:
    failures = sum(not _simultaneous_round() for _ in range(20))
    print(f"  T5 claim: {20 - failures}/20 rounds returned one row and one id, {failures}/20 failed")
    assert failures == 0, f"{failures}/20 rounds created separate sessions for the same asker and label"


def case_t6_repeat_during_launch_without_new_job() -> None:
    with _supply_fixture() as fx:
        before_insert, allow_insert = Event(), Event()
        host_entered, allow_host = Event(), Event()
        insert = session_lifecycle_verbs.insert_managed_session
        spawn = fx.driver.spawn

        def wait_before_insert(*args: Any) -> dict[str, Any]:
            before_insert.set()
            assert allow_insert.wait(5), "fixture did not release the insert"
            return insert(*args)

        def wait_in_host(spec: object) -> str:
            host_entered.set()
            assert allow_host.wait(5), "fixture did not release the host"
            return spawn(spec)

        with (
            patch.object(session_lifecycle_verbs, "insert_managed_session", wait_before_insert),
            patch.object(fx.driver, "spawn", wait_in_host),
        ):
            try:
                params = fx.generic_params(asker="requester")
                first = fx.call("spawn_session", params, caller=None)
                assert first.get("data", {}).get("job_id") and before_insert.wait(5), first
                busy = fx.call("spawn_session", params, caller=None)
                assert _error_code(busy) == "launch_busy", busy
                allow_insert.set()
                assert host_entered.wait(5), "first job did not reach the host after inserting the row"
                repeat = fx.call("spawn_session", params, caller=None)
                data = repeat.get("data", {})
                assert data.get("agent_instance_id") == fx.rows(TABLE_MANAGED_SESSION)[0]["agent_instance_id"], repeat
                assert len(fx.rows("job")) == 1 and "job_id" not in data and data["already_started"] is True
                assert data["first_turn_delivered"] is None and data["first_turn_error"] is None
            finally:
                allow_insert.set()
                allow_host.set()


def case_t7_repeat_bypasses_preflight() -> None:
    with _supply_fixture() as fx:
        first = _start(fx, asker="requester")
        full = VerbError("limit_reached", "supply smoke stand-in for a full limit")
        with patch.object(session_launch_adapters, "_preflight", side_effect=full) as preflight:
            repeat = fx.call("spawn_session", fx.generic_params(asker="requester"), caller=None)
            assert repeat.get("data", {}).get("agent_instance_id") == first["agent_instance_id"], repeat
            preflight.assert_not_called()
            new = fx.call("spawn_session", fx.generic_params(asker="different"), caller=None)
            assert _error_code(new) == "limit_reached", new
        assert len(fx.rows("job")) == 1


_LIMIT_WORDS = "One session at a time"
_RULE_WORDS = "Pause all model cells"


def _model_policy(fx: _Fixture, **later_rule: object) -> None:
    model = fx.generic_params()["model"]
    fx.seed_cell(model, disabled_by="off-rule")
    rules: list[dict[str, object]] = [{"id": "off-rule", "selector": {}, "enabled": False, "words": _RULE_WORDS}]
    if later_rule:
        rules.append({"id": "on-rule", "selector": {"model": model}, "enabled": True, "words": "Resume this cell", **later_rule})
    fx.rows(TABLE_MODEL_CELL_POLICY)[0]["rules"] = rules


def _limit(fx: _Fixture, sessions: int = 1, *, ends_at: str | None = None) -> str:
    result = session_limits.set_limit(
        cast(Any, fx.state),
        {"selector": {}, "sessions": sessions, "words": _LIMIT_WORDS, "reason": "supply smoke", "ends_at": ends_at},
        actor="supply-smoke",
        now=datetime.now(UTC),
    )
    return str(result["limit"]["limit_id"])


def _operation(fx: _Fixture, **overrides: object) -> dict[str, Any]:
    return session_spawn_params.spawn_session(
        fx.generic_params(**overrides),
        {},
        get_state_service=fx.plugin._get_state_service,
        resolve_config_provider=fx.plugin._resolve_config_provider,
    )


def _refusal(result: dict[str, Any], code: str) -> dict[str, Any]:
    assert _error_code(result) == code, result
    data = result.get("data")
    assert isinstance(data, dict) and data.get("pass_condition"), result
    return cast(dict[str, Any], data)


def _admission(result: dict[str, Any]) -> dict[str, Any]:
    assert result.get("action_status") == "completed", result
    return cast(dict[str, Any], result["data"])


def case_model_off_names_the_rule() -> None:
    with _supply_fixture() as fx:
        _model_policy(fx)
        data = _refusal(_operation(fx), "model_off")
        assert data["rule"] == "off-rule" and data["words"] == _RULE_WORDS, data
        assert fx.generic_params()["model"] in str(data["cell"]), data
        assert data["change_with"] == "set_model_cells_enabled" and data["read_with"] == "read_model_cell_policy", data
        assert not fx.rows(TABLE_MANAGED_SESSION)


def case_model_off_survives_unreadable_rule_history() -> None:
    with _supply_fixture() as fx:
        _model_policy(fx)
        fx.rows(TABLE_MODEL_CELL_POLICY)[0]["rules"][0].pop("words")
        query_ordered = fx.state.query_ordered

        def fail_history(namespace: str, query: dict[str, Any]) -> dict[str, Any]:
            if query["table"] == TABLE_MODEL_CAPABILITY_REFRESH_RUN and query["filters"] == {"trigger": "policy_change"}:
                return {"action_status": "failed", "error": {"code": "state_unavailable", "message": "Policy history query failed"}}
            return query_ordered(namespace, query)

        with patch.object(fx.state, "query_ordered", fail_history):
            operation = _operation(fx)
            submission, _ = fx.spawn(fx.generic_params(), caller=None)
        for result in (operation, submission):
            data = _refusal(result, "model_off")
            assert data["rule"] == "off-rule" and data["words"] is None, data
            assert data["change_with"] == "set_model_cells_enabled" and data["read_with"] == "read_model_cell_policy", data
            (advisory,) = data["advisories"]
            assert advisory["code"] == "model_cell_policy_unreadable" and "wording" in advisory["message"], data
        assert not fx.rows(TABLE_MANAGED_SESSION)


def case_model_off_pass_path() -> None:
    with _supply_fixture() as fx:
        _model_policy(fx)
        _refusal(_operation(fx), "model_off")
        fx.rows(TABLE_MODEL_CELL_POLICY)[0]["rules"].append({"id": "on-rule", "selector": {}, "enabled": True})
        data = _admission(_operation(fx))
        assert data["admitted_by"]["rule"] == "on-rule", data


def _filled_limit(fx: _Fixture) -> tuple[str, str]:
    limit = _limit(fx)
    first = _admission(_operation(fx, label="first"))
    return limit, str(first["agent_instance_id"])


def case_limit_reached_names_the_limit() -> None:
    with _supply_fixture() as fx:
        limit, first = _filled_limit(fx)
        data = _refusal(_operation(fx), "limit_reached")
        assert (data["limit"], data["sessions"], data["words"], data["count"], data["in_use"]) == (limit, 1, _LIMIT_WORDS, 1, [first]), data


def case_limit_pass_path() -> None:
    with _supply_fixture() as fx:
        limit, first = _filled_limit(fx)
        _refusal(_operation(fx), "limit_reached")
        transition_lifecycle_state(
            cast(Any, fx.state),
            agent_instance_id=first,
            from_state=LIFECYCLE_SPAWNING,
            to_state=LIFECYCLE_TERMINATED,
            directed_by="supply-smoke",
            reason="free the place",
        )
        data = _admission(_operation(fx))
        assert data["admitted_by"]["limits"] == [limit], data


def _seed_counted(fx: _Fixture, host: str, host_ref: str) -> str:
    instance = "agi-counted"
    state = cast(Any, fx.state)
    insert_managed_session(state, ManagedSessionSpec(agent_instance_id=instance, host=host, session_origin="spawned", local_name="counted", agent_runtime="claude_code"))
    set_host_ref(state, agent_instance_id=instance, host_ref=host_ref)
    transition_lifecycle_state(state, agent_instance_id=instance, from_state=LIFECYCLE_SPAWNING, to_state=LIFECYCLE_LIVE, directed_by="supply-smoke")
    return instance


def case_exact_tmux_gone_frees_slot() -> None:
    with _supply_fixture() as fx:
        limit = _limit(fx)
        first = _seed_counted(fx, "tmux", "counted-exact")
        claim = Lock()

        def gone(argv: list[str], **_kwargs: object) -> CompletedProcess[str]:
            assert not claim.locked()
            return CompletedProcess(argv, 1, "", "can't find session: counted-exact")

        with patch.object(session_lifecycle_verbs, "_START_CLAIM", claim), patch.object(host_end_notice, "_run", side_effect=gone) as probe:
            data = _start(fx)
        assert probe.call_count == 1 and probe.call_args.args[0][-3:] == ["has-session", "-t", "=counted-exact"], probe.call_args_list
        assert data["admitted_by"]["limits"] == [limit], data
        row = read_managed_session(cast(Any, fx.state), first)
        assert row["lifecycle_state"] == LIFECYCLE_TERMINATED and row["host_liveness"] == "dead", row


def _dispatch_start(fx: _Fixture) -> dict[str, Any]:
    queued = action("spawn_session")
    graph = FlowRuntimeGraph(cast(Any, fx.state))
    queued.flow_token_id = graph.create_token(str(queued.flow_id), TokenOwnerType.PROCESS, queued.id)
    queued.parameters = json.dumps(fx.generic_params())
    fx.state.write_state(
        "core",
        {"table": "action_events", "record": {"id": queued.id, "status": "queued", "process_key": queued.process_key, "parameters": queued.parameters}},
    )
    plugins = PluginManager()
    plugins.plugins["agent_messaging_plugin"] = fx.plugin
    processor = ActionProcessor(plugins, state_service=cast(Any, fx.state))
    poller = ActionQueuePoller(
        cast(Any, fx.state),
        cast(ActionProcessorProtocol, processor),
        graph,
        Mock(spec=ActionFactoryProtocol),
        blob_storage_service=Mock(spec=BlobStorageService),
    )

    def complete(action_id: str, result: dict[str, object], _token: object, *, on_status_written: Callable[[], None]) -> None:
        fx.state.update_state("core", {"table": "action_events", "filters": {"id": action_id}}, {"status": "completed"})
        poller.status_writes.store_action_result(action_id, result, queued.process_key)  # noqa: SLF001
        on_status_written()

    # Use real claim, dispatch, failure write and bridge readback. Stub
    # execution-context setup and the unrelated failure notification.
    with (
        patch.object(processor.results, "resolve_placeholders", side_effect=lambda arguments, _action: arguments),
        patch.object(processor.results, "store_result_in_context"),
        patch.object(poller.execution.flow_errors, "is_terminated_flow_sibling", return_value=False),
        patch.object(poller.execution, "_prepare_action_for_execution", return_value=True),
        patch.object(poller.execution.attachments, "resolve_io_context"),
        patch.object(poller.failure, "_get_error_dispatcher"),
        patch.object(poller.execution.completion, "mark_action_completed", side_effect=complete),
    ):
        assert poller.status_writes.mark_action_processing(queued.id)  # noqa: SLF001
        asyncio.run(poller.execution.process_action(queued))  # noqa: SLF001
    surface = ProcessResults(fx.state, None, None, Mock())
    return surface.process_result(queued.id, follow_job=False)


def _unverified(instance: str, detail: str) -> dict[str, Any]:
    return {"code": "host_unverified", "count": 1, "rows": [{"agent_instance_id": instance, "detail": detail}]}


def case_immediate_preflight_refusal_reaches_bridge_error_details() -> None:
    with _supply_fixture() as fx:
        limit = _limit(fx)
        first = _seed_counted(fx, "headless", "9876")
        result = _dispatch_start(fx)
        assert result["status"] == "failed" and _error_code(result["result"]) == "limit_reached", result
        details = result["result"]["error"]["details"]
        assert result["result"]["data"] == details, result
        assert details.get("advisories") == [_unverified(first, "host unverified (bare pid)")], details
        assert (details["limit"], details["words"], details["count"], details["in_use"]) == (limit, _LIMIT_WORDS, 1, [first]), details
        assert not fx.driver.specs and not fx.rows("job")


def _limit_race() -> tuple[int, list[str]]:
    with _supply_fixture() as fx, ThreadPoolExecutor(max_workers=2) as pool:
        _limit(fx)
        enter = Barrier(2)

        def start(label: str) -> dict[str, Any]:
            enter.wait(timeout=5)
            return _operation(fx, label=label)

        pending = [pool.submit(start, label) for label in ("first", "second")]
        outcomes = sorted(_error_code(result.result(timeout=5)) or "started" for result in pending)
        return len(fx.rows(TABLE_MANAGED_SESSION)), outcomes


def case_two_at_once() -> None:
    failures = [(round_number, result) for round_number in range(1, 21) if (result := _limit_race()) != (1, ["limit_reached", "started"])]
    print(f"  T5 supply: {20 - len(failures)}/20 passed, {len(failures)}/20 failed")
    assert not failures, failures


def case_unknown_cell_and_no_limit() -> None:
    with _supply_fixture() as fx:
        data = _admission(_operation(fx))
        assert any(text.startswith("model_cell_unknown") for text in data["advisories"]), data
        assert data.get("admitted_by") == {"rule": "cell_unknown", "limits": []}, data


def case_unreadable_limits_advise() -> None:
    with _supply_fixture() as fx, patch.object(session_lifecycle_verbs, "_read_room_and_rows", side_effect=session_limits.LimitError("test", "unreadable")):
        data = _admission(_operation(fx))
        assert any(text.startswith("session_limits_unreadable") for text in data["advisories"]), data
        assert data["admitted_by"]["limits"] == "unread", data


def case_unreadable_policy_starts() -> None:
    with _supply_fixture() as fx:
        _model_policy(fx)
        with patch.object(session_lifecycle_verbs, "read_cell_policy", side_effect=CatalogError("test", "unreadable")):
            data = _admission(_operation(fx))
        assert any(text.startswith("model_cell_policy_unreadable") for text in data["advisories"]), data
        assert data["admitted_by"]["rule"] == "policy_unread", data


def case_lapsed_limit_does_not_refuse() -> None:
    with _supply_fixture() as fx:
        _limit(fx, 0, ends_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat())
        live_limit, _ = _filled_limit(fx)
        data = _refusal(_operation(fx), "limit_reached")
        assert data["limit"] == live_limit, data


def case_public_path_carries_the_data() -> None:
    with _supply_fixture() as fx:
        _model_policy(fx)
        receipt, _ = fx.spawn(fx.generic_params(), caller=None)
        assert _refusal(receipt, "model_off")["words"] == _RULE_WORDS, receipt
    with _supply_fixture() as fx:
        limit = _limit(fx)
        first = _start(fx, asker="requester")
        receipt, _ = fx.spawn(fx.generic_params(asker="another", label="second"), caller=None)
        assert _refusal(receipt, "limit_reached")["limit"] == limit, receipt
        repeat = fx.call("spawn_session", fx.generic_params(asker="requester"), caller=None)
        assert _admission(repeat)["agent_instance_id"] == first["agent_instance_id"], repeat


def case_start_reads_no_kind() -> None:
    with _supply_fixture() as fx:
        _model_policy(fx, kind="author")
        result = _operation(fx, kind="author")
        assert result["action_status"] == "failed" and "off-rule" in result["error"]["message"], result
        assert not fx.rows(TABLE_MANAGED_SESSION)


def case_qualification_shares_global_limit() -> None:
    with _supply_fixture() as fx:
        limit, first = _filled_limit(fx)
        request = session_launch_adapters.qualification_request(spawned_by_instance_id="", directed_by="")
        drivers = {(request.agent_runtime, session_hosts.QUALIFICATION_HOST): fx.driver}
        with (
            patch.dict(session_hosts._REGISTRY, drivers),  # noqa: SLF001 -- replace the real host
            patch.object(fleet_qualification, "_qualify_fleet_worker", return_value=(False, False, None)),
            patch.object(fleet_qualification, "_retire_qualification_worker"),
        ):
            operation = run_qualification(fx.plugin)
            submission = fx.call("qualify_fleet", {}, caller=None)
            finish_fixture(fx.plugin)
        for result in (submission, operation):
            data = _refusal(result, "limit_reached")
            assert (data["limit"], data["words"], data["in_use"]) == (limit, _LIMIT_WORDS, [first]), data
        assert len(fx.rows(TABLE_MANAGED_SESSION)) == 1


def main() -> int:
    cases = (
        case_t1_same_asker_and_label,
        case_t2_different_identity,
        case_t3_blank_identity,
        case_t4_ended_row,
        case_t5_simultaneous_operations,
        case_t6_repeat_during_launch_without_new_job,
        case_t7_repeat_bypasses_preflight,
        case_model_off_names_the_rule,
        case_model_off_survives_unreadable_rule_history,
        case_model_off_pass_path,
        case_limit_reached_names_the_limit,
        case_limit_pass_path,
        case_exact_tmux_gone_frees_slot,
        case_immediate_preflight_refusal_reaches_bridge_error_details,
        case_two_at_once,
        case_unknown_cell_and_no_limit,
        case_unreadable_limits_advise,
        case_unreadable_policy_starts,
        case_lapsed_limit_does_not_refuse,
        case_public_path_carries_the_data,
        case_start_reads_no_kind,
        case_qualification_shares_global_limit,
    )
    failures = 0
    for case in cases:
        try:
            case()
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {case.__name__}: {exc}")
        else:
            print(f"PASS {case.__name__}")
    print(f"\n{len(cases) - failures} passed, {failures} failed")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
