"""The job, flow and session cases that ``old_records_smoke.py`` runs."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC, timedelta
from typing import Any
from uuid import uuid4

from ananta.core.orchestration.managers.flow_manager import FlowManager
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph, TokenOwnerType
from ananta.error_handling import FrameworkError
from ananta.services.schema_manager import SchemaManager
from old_records_parents_fixture import NOW, Family, Hooked, Schedules, attached_job, check, failed, in_thread, parent_schemas, paused, release
from platform_health_plugin import old_records

from quality_gates.private_test_pg import ledger_fixture


def _jobs_that_stay(world: Family) -> list[str]:
    return [world.job(29.9), world.job(90, status="queued", ended=False), world.job(90, status="processing", ended=False), world.job(90, ended=False)]


def _check_preview_and_window(world: Family, old: str) -> None:
    before = (world.ids("job"), world.ids("job_payload"))
    preview = world.run()
    check(preview["status"] == "preview" and (world.ids("job"), world.ids("job_payload")) == before and preview["job"] == 2, f"preview counts the old jobs and writes nothing: {preview}")
    custom = world.run(confirm=True, days=60)
    check(custom["status"] == "not_due" and old in world.ids("job"), "a longer window keeps what is younger than it")


def _case_one_family_and_weekly(world: Family) -> None:
    job = world.job(35)
    check(world.run(confirm=True)["status"] == "not_due" and job in world.ids("job"), "a job less than a week past 30 days waits")
    old, kept = world.job(37.5), _jobs_that_stay(world)
    _check_preview_and_window(world, old)
    report = world.run(confirm=True)
    check(report["status"] == "done" and report["job"] == 2 and report["job_payload"] == 6 and "action_events" not in report, f"only the job family is due: {report}")
    check(not {job, old} & world.ids("job") and world.payloads_of(old) == 0, "jobs go with all three kinds of payload")
    check(set(kept) <= world.ids("job") and all(world.payloads_of(k) == 3 for k in kept), "young, queued, processing and undated jobs keep their payloads")
    _check_repeat_deletes_nothing(world)


def _check_repeat_deletes_nothing(world: Family) -> None:
    after = (world.ids("job"), world.ids("job_payload"))
    check(world.run(confirm=True)["status"] == "not_due" and (world.ids("job"), world.ids("job_payload")) == after, "a repeat deletes nothing")


def _case_payload_failure_rolls_back(world: Family) -> None:
    job = world.job(50)

    def fail(_real: Callable[[], Any]) -> Any:
        raise RuntimeError("injected")

    try:
        world.run(Hooked(world.state, "delete_records", "job_payload", fail), confirm=True)
        check(False, "a failed payload delete is raised")
    except RuntimeError:
        check(job in world.ids("job") and world.payloads_of(job) == 3, "a failed payload delete rolls the job back")
    check(world.run(confirm=True)["job"] == 1 and job not in world.ids("job"), "the next run deletes it")


def _case_flows_and_sessions(world: Family) -> None:
    session = world.session(90)
    done = world.flow(90, session)
    busy = [world.flow(90, world.session(90), work=1), world.flow(90, world.session(90), status="active"), world.flow(90, world.session(90), ended=False)]
    recent, undated = world.session(1), world.session(90, expires=False)
    report = world.run(confirm=True)
    check(done not in world.ids("flows") and session not in world.ids("sessions"), f"a finished flow goes and then its idle active-labelled session: {report}")
    check(set(busy) <= world.ids("flows") and {recent, undated} <= world.ids("sessions"), "busy, active and undated flows, recent and undated sessions stay")


def _case_what_names_a_row_keeps_it(world: Family) -> None:
    """Every consumer, 40 days old; then the writers that reuse them leave nothing dangling."""
    scheduled_session, bound, held_session, thinking_session = (world.session(40) for _ in range(4))
    released_session = world.session(40)
    flow_session = world.session(40)
    scheduled, held, deferred, thinking, threaded, released_flow, gone = (world.flow(40, flow_session) for _ in range(7))
    world.write("schedules", "sch", 40, {"flow_id": scheduled, "session_id": scheduled_session}, "default_scheduling_plugin")
    world.write("conversation_binding", "scb", 40, {"signal_address": "+1", "session_id": bound}, "signal_plugin")
    world.write("inference_deferred_vertex", "idv", 40, {"flow_id": deferred, "role": "r", "agent_instance_id": "a", "method": "process_results", "state": "deferred", "attempts": 0})
    world.write("thinking_joseki_run", "jrun", 40, {"flow_id": thinking, "session_id": thinking_session}, "default_thinking_plugin")
    world.write("agent_thread", "agt", 40, {"active_flow_id": threaded, "originator_type": "mcp_bridge", "target_backend": "codex", "target_plugin_name": "p", "status": "open"})
    stamp = {"action": "released", "at": (NOW - timedelta(days=2)).replace(tzinfo=UTC).isoformat()}
    released = world.job(40, released_flow, metadata=json.dumps({"session_id": released_session, "flow_id": released_flow, "bridge_wait_history": [stamp]}))
    launched = world.job(40)
    world.write("session_launch_reservation", "slr", 40, {"job_id": launched}, "agent_messaging_plugin")
    token = world.write("flow_tokens", "ft", 1, {"core__flows_id": "none", "flow_id_trace": "none", "owner_type": "process", "owner_ref": "x", "process_key": "a::b::c", "state": "waiting_job"})
    waiting = world.job(40, flow_token_id=token)
    root = world.job(40)
    child = world.job(1, status="processing", ended=False, metadata=json.dumps({"registered_root_job_id": root}))
    group = "registered:test"
    sibling = world.job(40, group_id=group, status="error", flow_token_id="ft-group")
    world.job(1, group_id=group, status="processing", ended=False, flow_token_id="ft-group")
    free = world.job(40)
    before = world.orphans()
    report = world.run(confirm=True, keep=old_records.Keep(sessions=frozenset({held_session}), flows=frozenset({held})))
    flows, sessions, jobs = world.ids("flows"), world.ids("sessions"), world.ids("job")
    check({scheduled, held, deferred, thinking, threaded, released_flow} <= flows and gone not in flows, f"named flows stay, the unnamed one goes: {report}")
    check({scheduled_session, bound, held_session, thinking_session, released_session, flow_session} <= sessions, "named sessions stay")
    check({released, launched, waiting, root, sibling, child} <= jobs and free not in jobs, "a recent release, a launch, a waiting token, a running child or sibling keep their job")
    check(report["kept"]["flows"] >= 6, "the rows that stay are counted")
    manager, graph = FlowManager(world.state), FlowRuntimeGraph(world.state)
    for named in (bound, scheduled_session):
        manager.create_flow(named, "test", {})
    graph.create_token(scheduled, TokenOwnerType.PROCESS, "ae-scheduled", process_key="test::a::b")
    check(world.orphans() - before == set(), f"no new dangling reference: {world.orphans() - before}")


def _case_unreadable_reference_keeps(world: Family) -> None:
    session = world.session(90)
    flow = world.flow(90, session)
    job = world.job(90)

    def fail(_real: Callable[[], Any]) -> Any:
        raise RuntimeError("injected")

    report = world.run(Hooked(world.state, "min_value", "schedules", fail), confirm=True)
    check(flow in world.ids("flows") and session in world.ids("sessions") and job not in world.ids("job"), "an unreadable consumer keeps its rows; other families go on")
    check(report["status"] == "goes_on" and len(report["unchecked"]) == 2, f"and says so: {report}")
    world.run(confirm=True)


def _case_interrupted_and_past_pinned_rows(world: Family) -> None:
    session = world.session(1)
    pinned = [world.job(100, group_id="registered:pin", flow_token_id="ft-pin") for _ in range(3)]
    world.job(1, group_id="registered:pin", status="processing", ended=False, flow_token_id="ft-pin")
    free = [world.job(99) for _ in range(5)]
    flow = world.flow(80, session)
    page = old_records._PAGE
    old_records._PAGE = 2
    try:
        # Time jumps past the job family's share as soon as one of the free jobs is gone.
        first = world.run(confirm=True, clock=lambda: 0.0 if set(free) <= world.ids("job") else 45.0)
        check(first["status"] == "goes_on" and 0 < len(set(free) & world.ids("job")) < 5, f"a long backlog stops at its share: {first}")
        check(flow not in world.ids("flows"), "and the family after it still has time")
        second = world.run(confirm=True)
    finally:
        old_records._PAGE = page
    check(second["status"] == "done" and not set(free) & world.ids("job") and set(pinned) <= world.ids("job"), f"the next run passes the pinned pages: {second}")


def _case_create_flow_against_cleaner(world: Family) -> None:
    session = world.session(90)
    before = world.last_activity(session)
    manager = FlowManager(world.state)
    flow = manager.create_flow(session, "test", {})
    after = world.last_activity(session)
    check(flow in world.ids("flows") and after > before, "create_flow on a live session makes the flow and moves last_activity")
    count = len(world.ids("flows"))
    try:
        manager.create_flow("sess-deleted", "test", {})
        check(False, "create_flow on a deleted session raises")
    except FrameworkError as error:
        check(error.error_code == "flow_manager.session_missing" and len(world.ids("flows")) == count, "create_flow on a deleted session raises and writes no flow")

    # The writer holds its transaction first.
    session = world.session(90)
    reached, release = threading.Event(), threading.Event()
    writer = FlowManager(Hooked(world.state, "write_state", "flows", paused(reached, release, after=False)))  # type: ignore[arg-type]
    writing, written = in_thread(lambda: writer.create_flow(session, "test", {}))
    assert reached.wait(20)
    cleaning, cleaned = in_thread(lambda: world.run(confirm=True))
    cleaning.join(1.0)
    blocked = cleaning.is_alive()
    release.set()
    writing.join(20)
    cleaning.join(20)
    check(blocked and session in world.ids("sessions") and written[0] in world.ids("flows"), f"writer first: the cleaner waits, then deletes nothing: {cleaned}")

    # The cleaner holds its delete first.
    session = world.session(90)
    reached, release = threading.Event(), threading.Event()
    cleaning, cleaned = in_thread(lambda: world.run(Hooked(world.state, "delete_records", "sessions", paused(reached, release, after=True)), confirm=True))
    assert reached.wait(20)
    writing, written = in_thread(lambda: FlowManager(world.state).create_flow(session, "test", {}))
    writing.join(1.0)
    blocked = writing.is_alive()
    release.set()
    cleaning.join(20)
    writing.join(20)
    check(blocked and isinstance(written[0], FrameworkError) and session not in world.ids("sessions"), f"cleaner first: create_flow waits, then raises: {written}")
    check(session not in world.values("flows", "core__sessions_id"), "and leaves no orphan flow")


def _case_release_against_cleaner(world: Family) -> None:
    job = attached_job(world)

    def release_between_read_and_delete(real: Callable[[], Any]) -> Any:
        release(world, job)
        return real()

    report = world.run(Hooked(world.state, "delete_records", "job", release_between_read_and_delete), confirm=True)
    check(job in world.ids("job") and world.payloads_of(job) == 3, f"release first: the delete matches nothing: {report}")
    world.run(confirm=True)
    check(job in world.ids("job"), "a recent release keeps the job on later runs")
    other = attached_job(world)
    world.run(confirm=True)
    try:
        release(world, other)
        check(False, "release after the delete says the job is gone")
    except ValueError as error:
        check("not found" in str(error), "release after the delete says the job is gone")


def _case_the_schedule_reaches_the_command(world: Family) -> None:
    schedules = Schedules()
    old_records.ensure_old_records_schedule(schedules)
    job = world.job(90)
    (action,) = schedules.actions
    check(action["process_key"].endswith("::delete_old_records") and world.run(**action["arguments"])["status"] == "done" and job not in world.ids("job"), "the scheduled arguments delete")


def run_parent_cases() -> list[str]:
    """Run every case in one private schema and return the labels that failed."""
    with ledger_fixture("ledger_ingest", schema="old_parents_" + uuid4().hex[:12]) as fixture:
        schemas = SchemaManager(fixture.state, fixture.plugin)  # type: ignore[arg-type]
        schemas.initialize_schemas(parent_schemas())
        fixture.state.fields.set_schema_manager(schemas)
        world = Family(fixture.state, fixture.app_home)
        for case in (
            _case_one_family_and_weekly,
            _case_payload_failure_rolls_back,
            _case_flows_and_sessions,
            _case_what_names_a_row_keeps_it,
            _case_unreadable_reference_keeps,
            _case_interrupted_and_past_pinned_rows,
            _case_create_flow_against_cleaner,
            _case_release_against_cleaner,
            _case_the_schedule_reaches_the_command,
        ):
            case(world)
    return failed
