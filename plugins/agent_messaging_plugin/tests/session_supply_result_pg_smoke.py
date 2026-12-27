#!/usr/bin/env python3
"""``submit_session_output`` and ``read_session_supply`` (solet.session_supply.v1) on private PostgreSQL: R06 and R07.

Run only under the repository's private PostgreSQL provisioner
(``quality_gates/provision_test_pg.py --exec``); a missing fixture exits 77
(UNMEASURED), which is never a pass. The fixture is ``session_supply_start_pg_smoke``'s:
two state services, each with its own connection pool over one private schema, and two
plugin instances over them, with a recording driver standing in for the tmux host. The
schema is the plugin's own declarations, applied by the state plugin's declarative
lifecycle. This module never opens a driver connection or executes SQL, and never
touches a live database.

R06 forces each fact insert race on events and a barrier, and asserts every reply equal
to the one stored row read afterwards. R07 drives the orphan rule: ensure_session's failed admission
paths with their cleanup succeeding and failing, each positive proof, each non-proof,
both orders of the start fence, an earlier fence, the post-launch residual and the
solet's start check.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess
from threading import Barrier, Event
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

_ROOT = Path(__file__).resolve().parents[3]
for _source in (_ROOT / "ananta/src", _ROOT / "plugins/agent_messaging_plugin/src", _ROOT / "ananta/tests/core/actions", Path(__file__).resolve().parent):
    sys.path.insert(0, str(_source))

from ananta.core.actions.action_processor import ActionProcessor  # noqa: E402
from ananta.core.plugins.plugin_manager import PluginManager  # noqa: E402
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE  # noqa: E402
from ananta.llm.agent_messaging.state_results import require_records  # noqa: E402
from session_launch_fixture_support import action, dispatch  # noqa: E402
from session_supply_start_pg_smoke import Fixture, _failed_paths, _plugin, _settle_worker  # noqa: E402

import agent_messaging_plugin  # noqa: E402
from agent_messaging_plugin import host_end_notice, session_end, session_launch_store, session_supply_result, session_supply_start  # noqa: E402
from agent_messaging_plugin.schema import LIFECYCLE_SPAWNING, LIFECYCLE_TERMINATED, TABLE_SESSION_TRANSITION  # noqa: E402
from agent_messaging_plugin.session_end import ORPHAN_END_WHY, check_session_records, end_session_record  # noqa: E402
from agent_messaging_plugin.session_end_reason import FINISHED  # noqa: E402
from agent_messaging_plugin.session_launch_jobs import begin_supply_operation, end_supply_operation  # noqa: E402
from agent_messaging_plugin.session_launch_store import owner_alive, process_start_token  # noqa: E402
from agent_messaging_plugin.session_lifecycle_control import terminate_session  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import ManagedSessionSpec, managed_session_record, read_managed_session  # noqa: E402
from agent_messaging_plugin.session_output_store import TABLE_SESSION_OUTPUT_FACT, FactCandidate, fact_block, read_output_fact  # noqa: E402
from agent_messaging_plugin.session_supply_store import (  # noqa: E402
    LaunchOwner,
    SupplyIdentity,
    abandon_unstarted,
    bind_launch_job,
    canonical_json,
    insert_started_claim_and_session,
    mark_launch_started,
    read_claim,
)

_ASKER = "graph-pg-supplier"  # the fixture's asker
_INVOCATION = "inv:pg"  # the fixture's invocation_digest
_OUTPUT: dict[str, object] = {"answer": "pg", "count": 3}
_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _call(plugin: Any, verb: str, params: dict[str, Any], caller: str | None = None) -> dict[str, Any]:
    """One call through the platform's dispatch, carrying ``caller`` as the server-derived trigger identity."""
    processor = ActionProcessor(PluginManager())
    trigger = {"inference_vertex_session_id": caller} if caller else {}
    with patch.object(processor.call_context, "get_flow_trigger_data", return_value=trigger):
        return cast(dict[str, Any], processor.plugin_calls.execute_plugin_method(plugin, verb, params, action(verb)))  # noqa: SLF001


def _read(fx: Fixture, index: int, label: str, session_ref: str) -> dict[str, Any]:
    params = {"asker": _ASKER, "label": label, "invocation_digest": _INVOCATION, "agent_instance_id": session_ref}
    return _call(fx.plugins[index], "read_session_supply", params)


def _submit(fx: Fixture, index: int, session_ref: str, output: dict[str, object]) -> dict[str, Any]:
    return _call(fx.plugins[index], "submit_session_output", {"output": output}, caller=session_ref)


def _kind(envelope: dict[str, Any]) -> str:
    if envelope.get("action_status") != "completed":
        return "failure:" + str((envelope.get("error") or {}).get("code"))
    return str(envelope["data"]["kind"])


def _stored(fx: Fixture, session_ref: str) -> dict[str, object] | None:
    row = read_output_fact(fx.states[1], session_ref)
    return None if row is None else fact_block(row)


def _is_stored(fx: Fixture, envelope: dict[str, Any], session_ref: str) -> bool:
    """A terminal reply whose fact is byte-equal to the one stored row, read afterwards."""
    stored = _stored(fx, session_ref)
    return _kind(envelope) == "terminal" and stored is not None and canonical_json(envelope["data"]["fact"]) == canonical_json(stored)


def _fact_kind(fx: Fixture, session_ref: str) -> object:
    stored = _stored(fx, session_ref)
    return None if stored is None else stored["kind"]


def _ensured(fx: Fixture, label: str) -> str:
    reply = fx.ensure(0, label)
    assert _kind(reply) == "acknowledged", reply
    return str(reply["data"]["committed"]["session_ref"])


def _end(fx: Fixture, session_ref: str) -> None:
    row = read_managed_session(fx.states[0], session_ref)
    assert end_session_record(fx.states[0], row, why="supply result pg end", observation=None, directed_by="supply-result-pg", reason_kind=FINISHED), row


def _ended_why(fx: Fixture, session_ref: str) -> list[str]:
    return [str(row["reason"]) for row in fx.transitions(session_ref) if row["to_state"] == LIFECYCLE_TERMINATED]


@contextmanager
def _insert_holds(holds: dict[str, Callable[[FactCandidate], None]]) -> Generator[None]:
    """Run ``holds[kind]`` in the writer's thread immediately before its fact insert."""
    real = session_supply_result.insert_output_fact

    def held(state: Any, candidate: FactCandidate) -> bool:
        hold = holds.get(candidate.kind)
        if hold is not None:
            hold(candidate)
        return real(state, candidate)

    with patch.object(session_supply_result, "insert_output_fact", held):
        yield


def _new_plugin_read(fx: Fixture, label: str, session_ref: str) -> dict[str, Any]:
    plugin = _plugin(fx.states[1])
    try:
        params = {"asker": _ASKER, "label": label, "invocation_digest": _INVOCATION, "agent_instance_id": session_ref}
        return _call(plugin, "read_session_supply", params)
    finally:
        plugin._launch_jobs.stop()


# --- R06: forced fact insert races ----------------------------------------


def _r06_reader_loses_to_late_submit(fx: Fixture) -> None:
    """(1) A reader holds before its no_output insert; a submit that passed its live pre-check inserts output first."""
    label = "r06-late-submit"
    ref = _ensured(fx, label)
    before_end = _kind(_read(fx, 1, label, ref))
    prechecked, reader_holding, go_submit, go_reader = Event(), Event(), Event(), Event()

    def hold_output(_candidate: FactCandidate) -> None:
        prechecked.set()
        assert go_submit.wait(30), "submit release"

    def hold_no_output(_candidate: FactCandidate) -> None:
        reader_holding.set()
        assert go_reader.wait(30), "reader release"

    with _insert_holds({"output": hold_output, "no_output": hold_no_output}), ThreadPoolExecutor(max_workers=2) as pool:
        submit = pool.submit(_submit, fx, 0, ref, _OUTPUT)
        assert prechecked.wait(30), "submit pre-check"
        _end(fx, ref)
        reader = pool.submit(_read, fx, 1, label, ref)
        assert reader_holding.wait(30), "reader hold"
        go_submit.set()
        receipt = submit.result(timeout=30)
        go_reader.set()
        reply = reader.result(timeout=30)
    later = [_read(fx, 0, label, ref), _read(fx, 1, label, ref), _new_plugin_read(fx, label, ref)]
    _check(before_end == "not_terminal" and _kind(receipt) == "output_recorded" and receipt["data"]["replayed"] is False, "r06_1_live_reads_not_terminal_and_the_late_submit_inserted")
    _check(_fact_kind(fx, ref) == "output" and _is_stored(fx, reply, ref), "r06_1_reader_insert_lost_and_reply_equals_stored_output")
    _check(all(_is_stored(fx, item, ref) for item in later), "r06_1_later_reads_and_a_new_plugin_return_the_stored_bytes")


def _race_two_readers(fx: Fixture, label: str, ref: str) -> tuple[list[dict[str, Any]], list[object]]:
    """End the session with its audit write held: one reader reaches its insert before the audit row exists, one after, and both insert at one barrier."""
    ledger_committed, go_audit, first_holding = Event(), Event(), Event()
    barrier = Barrier(2)
    seen: list[dict[str, Any]] = []
    real_write = fx.states[0].write_state

    def write(namespace: str, data: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        if data.get("table") == TABLE_SESSION_TRANSITION:
            ledger_committed.set()
            assert go_audit.wait(30), "audit release"
        return real_write(namespace, data, *args, **kwargs)

    def hold(candidate: FactCandidate) -> None:
        seen.append(json.loads(candidate.evidence_canonical))
        first_holding.set()
        barrier.wait(timeout=30)

    with patch.object(fx.states[0], "write_state", write), _insert_holds({"no_output": hold}), ThreadPoolExecutor(max_workers=3) as pool:
        ender = pool.submit(_end, fx, ref)
        assert ledger_committed.wait(30), "ledger commit"
        early = pool.submit(_read, fx, 1, label, ref)
        assert first_holding.wait(30), "early reader hold"
        go_audit.set()
        ender.result(timeout=30)
        late = pool.submit(_read, fx, 0, label, ref)
        replies = [early.result(timeout=30), late.result(timeout=30)]
    return replies, [item["transition_audit_id"] for item in seen]


def _fact_rows(fx: Fixture, session_ref: str) -> list[dict[str, Any]]:
    query: dict[str, object] = {"table": TABLE_SESSION_OUTPUT_FACT, "filters": {"agent_instance_id": session_ref}, "limit": 3}
    return [dict(row) for row in require_records(fx.states[1].read_state(AGENT_ROLE_BINDING_NAMESPACE, query))]


def _r06_two_readers(fx: Fixture) -> None:
    """(2) One reader before the transition audit row exists and one after insert no_output at one barrier."""
    label = "r06-two-readers"
    ref = _ensured(fx, label)
    before_end = _kind(_read(fx, 1, label, ref))
    replies, audit_ids = _race_two_readers(fx, label, ref)
    stored_audit = json.loads(str((_stored(fx, ref) or {}).get("evidence", "{}"))).get("transition_audit_id")
    print(f"        reach: r06_2 candidate audit ids {audit_ids}, stored evidence {stored_audit}")
    differing = len(audit_ids) == 2 and audit_ids[0] is None and isinstance(audit_ids[1], str)
    _check(before_end == "not_terminal" and differing, "r06_2_readers_held_differing_evidence_before_and_after_the_audit_row")
    _check(len(_fact_rows(fx, ref)) == 1, "r06_2_exactly_one_fact_row")
    _check(all(_is_stored(fx, reply, ref) for reply in replies) and _fact_kind(fx, ref) == "no_output", "r06_2_both_replies_equal_the_stored_no_output")


def _r06_submit_loses_to_reader(fx: Fixture) -> None:
    """(3) A submit holds after its live pre-check while a reader pins no_output."""
    label = "r06-submit-loses"
    ref = _ensured(fx, label)
    before_end = _kind(_read(fx, 1, label, ref))
    prechecked, go = Event(), Event()

    def hold_output(_candidate: FactCandidate) -> None:
        prechecked.set()
        assert go.wait(30), "submit release"

    with _insert_holds({"output": hold_output}), ThreadPoolExecutor(max_workers=1) as pool:
        submit = pool.submit(_submit, fx, 0, ref, _OUTPUT)
        assert prechecked.wait(30), "submit pre-check"
        _end(fx, ref)
        reply = _read(fx, 1, label, ref)
        go.set()
        refused = submit.result(timeout=30)
    stored = _stored(fx, ref) or {}
    committed = (refused.get("data") or {}).get("committed")
    _check(before_end == "not_terminal" and _is_stored(fx, reply, ref) and stored.get("kind") == "no_output", "r06_3_reader_pinned_no_output")
    _check(_kind(refused) == "failure:session_output_conflict" and committed == {"kind": "no_output", "fact_id": stored.get("fact_id"), "digest": stored.get("digest")}, "r06_3_late_submit_insert_lost_and_names_the_stored_no_output")
    _check(_fact_kind(fx, ref) == "no_output", "r06_3_no_output_write_by_the_losing_submit")


def _r06_submit_after_end(fx: Fixture) -> None:
    """(4) A submit whose pre-check sees the ended ledger writes nothing."""
    label = "r06-ended-precheck"
    ref = _ensured(fx, label)
    before_end = [_kind(_read(fx, index, label, ref)) for index in (0, 1)]
    _end(fx, ref)
    refused = _submit(fx, 0, ref, _OUTPUT)
    no_fact = _stored(fx, ref) is None
    reply = _read(fx, 1, label, ref)
    _check(before_end == ["not_terminal", "not_terminal"] and _kind(refused) == "failure:session_ended" and no_fact, "r06_4_submit_after_the_end_is_session_ended_and_writes_nothing")
    _check(_is_stored(fx, reply, ref) and _fact_kind(fx, ref) == "no_output", "r06_4_the_read_then_pins_no_output")


def check_r06_races(fx: Fixture) -> None:
    _r06_reader_loses_to_late_submit(fx)
    _r06_two_readers(fx)
    _r06_submit_loses_to_reader(fx)
    _r06_submit_after_end(fx)


# --- R07: the orphan rule --------------------------------------------------


@contextmanager
def _proof_spy() -> Generator[list[str]]:
    """Record every proof the orphan rule reads; an empty list means it read none."""
    real = session_end.owner_is_gone
    proofs: list[str] = []

    def spy(manager: Any, owner: dict[str, object], alive: bool | None) -> str:
        proof = real(manager, owner, alive)
        proofs.append(proof)
        return proof

    with patch.object(session_end, "owner_is_gone", spy):
        yield proofs


def _orphan_ended(fx: Fixture, envelope: dict[str, Any], ref: str, why: str = ORPHAN_END_WHY) -> bool:
    """Terminal no_output equal to the stored row, and the row ended FAILED with ``why``."""
    stored = _stored(fx, ref) or {}
    evidence = json.loads(str(stored.get("evidence") or "{}"))
    row = read_managed_session(fx.states[1], ref)
    return _is_stored(fx, envelope, ref) and stored.get("kind") == "no_output" and evidence.get("end_reason") == "failed" and (row["lifecycle_state"], row["end_reason"]) == (LIFECYCLE_TERMINATED, "failed") and _ended_why(fx, ref) == [f"ended: {why}"]


def _untouched(fx: Fixture, envelope: dict[str, Any], label: str, ref: str) -> bool:
    """not_terminal with no fact, no fence and the row still spawning."""
    claim = read_claim(fx.states[1], _ASKER, label) or {}
    row = read_managed_session(fx.states[1], ref)
    return _kind(envelope) == "not_terminal" and "fact" not in envelope["data"] and _stored(fx, ref) is None and claim.get("launch_abandoned_at") is None and row["lifecycle_state"] == LIFECYCLE_SPAWNING


@contextmanager
def _nothing() -> Generator[None]:
    yield


def _r07a_failed_admission(fx: Fixture) -> None:
    """(a) Each ensure_session failed admission path, its cleanup succeeding and forced to fail before the end."""
    for name, inject in _failed_paths(fx).items():
        for variant in ("cleanup", "cleanup-fails"):
            label = f"r07a-{name}-{variant}"
            with inject(), patch.object(session_supply_start, "abandon_unstarted", side_effect=RuntimeError("injected cleanup failure before its end")) if variant == "cleanup-fails" else _nothing():
                first = fx.ensure(0, label)
            fx.plugins[0]._launch_jobs.start()
            (claim,) = fx.claims(label)
            ref = str(claim["agent_instance_id"])
            row_state = read_managed_session(fx.states[1], ref)["lifecycle_state"]
            with _proof_spy() as proofs:
                reply = _read(fx, 1, label, ref)
            why = "host launch never began" if variant == "cleanup" else ORPHAN_END_WHY
            print(f"        reach: {name}/{variant}: ensure {_kind(first)}, row before read {row_state}, proofs {proofs}")
            expected_row = LIFECYCLE_TERMINATED if variant == "cleanup" else LIFECYCLE_SPAWNING
            _check(row_state == expected_row and _orphan_ended(fx, reply, ref, why) and fx.specs(label) == 0, f"r07a_{name}_{variant}_reads_terminal_no_output")


def _direct(fx: Fixture, label: str, owner: LaunchOwner, job_id: str | None = None) -> str:
    """A started claim and its spawning row with no host_ref, as ensure_session commits them; returns the instance."""
    identity = SupplyIdentity(_ASKER, label, _INVOCATION, "sha256:direct", "", "supply-result-pg")
    row = managed_session_record(ManagedSessionSpec(agent_instance_id=f"agi-{label}-{uuid4().hex[:8]}", host="tmux", asker=_ASKER, label=label, agent_runtime="claude_code"))
    claim = insert_started_claim_and_session(fx.states[0], identity, owner, row)
    if job_id is not None:
        assert bind_launch_job(fx.states[0], str(claim["id"]), job_id), "bind the job"
    return str(claim["agent_instance_id"])


def _own(operation_id: str) -> LaunchOwner:
    pid = os.getpid()
    return LaunchOwner(operation_id, pid, process_start_token(pid))


def _parent() -> LaunchOwner:
    """A live process that is not this one: the parent, with its real start token."""
    pid = os.getppid()
    return LaunchOwner(f"session-supply-{uuid4().hex}", pid, process_start_token(pid))


def _idle_operation() -> str:
    return f"session-supply-{uuid4().hex}"


def _r07b_inactive_self_owner(fx: Fixture) -> None:
    label = "r07b-self-idle"
    ref = _direct(fx, label, _own(_idle_operation()))
    with _proof_spy() as proofs:
        reply = _read(fx, 1, label, ref)
    _check(proofs == ["self_idle"] and _orphan_ended(fx, reply, ref), "r07b_inactive_self_owner_ends_failed_and_reads_no_output")


def _r07c_active_self_owner(fx: Fixture) -> None:
    label = "r07c-self-active"
    operation = begin_supply_operation()
    try:
        ref = _direct(fx, label, _own(operation))
        with _proof_spy() as proofs:
            reply = _read(fx, 1, label, ref)
    finally:
        end_supply_operation(operation)
    _check(proofs == [""] and _untouched(fx, reply, label, ref), "r07c_active_self_owner_is_not_terminal_unfenced_no_fact")


def _dead_owner() -> LaunchOwner:
    child = subprocess.Popen(["sleep", "30"])  # noqa: S607 -- a short-lived child whose exit is the proof
    token = process_start_token(child.pid)
    child.kill()
    child.wait(timeout=10)
    return LaunchOwner(_idle_operation(), child.pid, token)


def _terminal_job(fx: Fixture) -> str:
    manager = fx.plugins[1]._try_acquire_async_job_manager()
    job_id = str(manager.create_job("agent_messaging_plugin", "ensure_session", {"notes": "r07 terminal job"})["data"]["job_id"])
    manager.update_job(job_id, {"status": "error", "error": {"code": "r07_terminal", "message": "terminal before any start"}})
    return job_id


def _r07d_dead_owner_and_terminal_job(fx: Fixture) -> None:
    label = "r07d-dead-owner"
    owner = _dead_owner()
    ref = _direct(fx, label, owner)
    with _proof_spy() as proofs:
        reply = _read(fx, 1, label, ref)
    _check(bool(owner.started.strip()) and proofs == ["dead_owner"] and _orphan_ended(fx, reply, ref), "r07d_dead_owner_ends_failed_and_reads_no_output")
    label = "r07d-terminal-job"
    parent = _parent()
    ref = _direct(fx, label, parent, job_id=_terminal_job(fx))
    with _proof_spy() as proofs:
        reply = _read(fx, 1, label, ref)
    _check(owner_alive({"owner_pid": parent.pid, "owner_started": parent.started}) is True and proofs == ["terminal_job"] and _orphan_ended(fx, reply, ref), "r07d_terminal_bound_job_ends_failed_and_reads_no_output")


def _r07e_alive_unknown(fx: Fixture) -> None:
    label = "r07e-alive-unknown"
    parent = _parent()
    ref = _direct(fx, label, parent)
    real = session_launch_store.process_start_token
    with patch.object(session_launch_store, "process_start_token", lambda pid: "" if pid == parent.pid else real(pid)), _proof_spy() as proofs:
        reply = _read(fx, 1, label, ref)
    _check(proofs == [""] and _untouched(fx, reply, label, ref), "r07e_owner_alive_none_is_not_terminal")


def _r07e_blank_token(fx: Fixture) -> None:
    """The same inactive self-owner as (b), read once with its token blanked: no proof; then with it: proof."""
    label = "r07e-blank-token"
    ref = _direct(fx, label, _own(_idle_operation()))
    real = session_supply_result.read_claim

    def blanked(state: Any, asker: str, claim_label: str) -> dict[str, Any] | None:
        claim = real(state, asker, claim_label)
        return None if claim is None else {**claim, "launch_owner_started": ""}

    with patch.object(session_supply_result, "read_claim", blanked), _proof_spy() as proofs:
        reply = _read(fx, 1, label, ref)
    _check(proofs == [""] and _untouched(fx, reply, label, ref), "r07e_blank_token_is_not_terminal")
    _check(_orphan_ended(fx, _read(fx, 1, label, ref), ref), "r07e_blank_token_contrast_the_real_token_proves_self_idle")


def _r07e_absent_slot_and_job(fx: Fixture) -> None:
    label = "r07e-absent-slot"
    parent = _parent()
    ref = _direct(fx, label, parent)
    no_slot = all(row.get("operation_id") != parent.operation_id for row in fx.slots())
    with _proof_spy() as proofs:
        reply = _read(fx, 1, label, ref)
    _check(no_slot and proofs == [""] and _untouched(fx, reply, label, ref), "r07e_absent_slot_row_alone_is_not_terminal")
    label = "r07e-absent-job"
    ref = _direct(fx, label, _parent(), job_id=f"job-absent-{uuid4().hex}")
    with _proof_spy() as proofs:
        reply = _read(fx, 1, label, ref)
    _check(proofs == [""] and _untouched(fx, reply, label, ref), "r07e_absent_job_alone_is_not_terminal")


def _r07f_mark_first(fx: Fixture) -> None:
    """The reader holds after its proof while the start is recorded: its fence updates no row."""
    label = "r07f-mark-first"
    ref = _direct(fx, label, _dead_owner())
    claim_id = str((read_claim(fx.states[1], _ASKER, label) or {})["id"])
    proved, go = Event(), Event()
    fenced: list[bool] = []
    real = session_end.abandon_unstarted

    def fence_after_hold(state: Any, held_claim: str) -> bool:
        proved.set()
        assert go.wait(30), "fence release"
        fenced.append(real(state, held_claim))
        return fenced[-1]

    with patch.object(session_end, "abandon_unstarted", fence_after_hold), ThreadPoolExecutor(max_workers=1) as pool:
        reader = pool.submit(_read, fx, 1, label, ref)
        assert proved.wait(30), "reader proof"
        marked = mark_launch_started(fx.states[0], claim_id)
        go.set()
        reply = reader.result(timeout=30)
    claim = read_claim(fx.states[1], _ASKER, label) or {}
    row = read_managed_session(fx.states[1], ref)
    observed = (marked, fenced, _kind(reply), bool((reply.get("data") or {}).get("launch_started_at")), claim.get("launch_abandoned_at"), row["lifecycle_state"], _stored(fx, ref))
    _check(observed == (True, [False], "not_terminal", True, None, LIFECYCLE_SPAWNING, None), "r07f_start_recorded_first_fence_updates_no_row_and_nothing_ends")


def _r07f_fence_first(fx: Fixture) -> None:
    """A real launch waits to record its start; the reader proves (its job was made terminal outside) and fences first."""
    label = "r07f-fence-first"
    real_mark = session_supply_start.mark_launch_started
    paused, resume = Event(), Event()
    marks: list[bool] = []

    def mark_after_pause(state: Any, claim_id: str) -> bool:
        paused.set()
        assert resume.wait(30), "mark resume"
        marks.append(real_mark(state, claim_id))
        return marks[-1]

    with patch.object(session_supply_start, "mark_launch_started", mark_after_pause):
        first = dispatch("ensure_session", fx.plugins[0], fx.params(label))
        assert paused.wait(30), "launch paused before its mark"
        (claim,) = fx.claims(label)
        ref = str(claim["agent_instance_id"])
        manager = fx.plugins[1]._try_acquire_async_job_manager()
        manager.update_job(str(claim["launch_job_id"]), {"status": "error", "error": {"code": "r07_outside_reconcile", "message": "job ended outside the launch"}})
        with _proof_spy() as proofs:
            reply = _read(fx, 1, label, ref)
        resume.set()
        _settle_worker(fx.plugins[0])
    (after,) = fx.claims(label)
    observed = (_kind(first), proofs, marks, fx.specs(label), after["launch_started_at"], after["launch_abandoned_at"] is not None)
    _check(observed == ("acknowledged", ["terminal_job"], [False], 0, None, True), "r07f_fence_committed_first_mark_updates_no_row_driver_never_called")
    _check(_orphan_ended(fx, reply, ref), "r07f_fence_first_reads_terminal_no_output")


def _r07g_fenced_earlier(fx: Fixture) -> None:
    """A claim fenced earlier, whose row is still spawning, is ended by the next read with no new proof."""
    label = "r07g-fenced-earlier"
    operation = begin_supply_operation()  # an active owner: no proof could hold
    try:
        ref = _direct(fx, label, _own(operation))
        fenced = abandon_unstarted(fx.states[0], str((read_claim(fx.states[1], _ASKER, label) or {})["id"]))
        with _proof_spy() as proofs:
            reply = _read(fx, 1, label, ref)
    finally:
        end_supply_operation(operation)
    _check(fenced and proofs == [] and _orphan_ended(fx, reply, ref), "r07g_fenced_claim_ends_on_the_next_read_without_a_proof")


def _residual_launch(fx: Fixture, label: str) -> str:
    """Ensure a session whose driver raises after the start was recorded, as after a host created with its identity lost."""

    def raise_after_create(spec: dict[str, object]) -> None:
        if spec.get("local_name") == label:
            raise RuntimeError("injected: host created, identity never returned")

    fx.driver.hold = raise_after_create
    try:
        return _ensured(fx, label)
    finally:
        fx.driver.hold = None


def _r07h_residual(fx: Fixture) -> None:
    """The driver raises after the start was recorded: not_terminal until an explicit end, then no_output."""
    label = "r07h-residual"
    ref = _residual_launch(fx, label)
    (claim,) = fx.claims(label)
    row = read_managed_session(fx.states[1], ref)
    shape = (claim["launch_started_at"] is not None, claim["launch_abandoned_at"], row["lifecycle_state"], row.get("host_ref") or None)
    with _proof_spy() as proofs:
        kinds = [_kind(_read(fx, index, label, ref)) for index in (0, 1)]
    _check((shape, proofs, kinds, _stored(fx, ref)) == ((True, None, LIFECYCLE_SPAWNING, None), [], ["not_terminal", "not_terminal"], None), "r07h_residual_stays_not_terminal_with_no_fact")
    ended = terminate_session(fx.states[1], agent_instance_id=ref, directed_by="supply-result-pg")
    reply = _read(fx, 1, label, ref)
    evidence = json.loads(str((_stored(fx, ref) or {}).get("evidence") or "{}"))
    observed = (ended["lifecycle_state"], _is_stored(fx, reply, ref), _fact_kind(fx, ref), evidence.get("end_reason"))
    _check(observed == (LIFECYCLE_TERMINATED, True, "no_output", ended["end_reason"]), "r07h_explicit_terminate_then_reads_no_output")


def _r07_start_check(fx: Fixture) -> None:
    """The solet's start check applies the same rule; with no job manager it judges nothing and says so."""
    judged = _direct(fx, "r07-start-check", _own(_idle_operation()))
    unjudged = _direct(fx, "r07-start-check-no-manager", _own(_idle_operation()))
    present = CompletedProcess([], 0, "", "")
    with patch.object(host_end_notice, "_run", return_value=present):
        blind = check_session_records(fx.states[1], directed_by="r07-start-check", tmux=["/fake/tmux"])
        blind_state = read_managed_session(fx.states[1], unjudged)["lifecycle_state"]
        with _proof_spy() as proofs:
            checked = check_session_records(fx.states[1], directed_by="r07-start-check", tmux=["/fake/tmux"], manager=fx.plugins[1]._try_acquire_async_job_manager())
    orphans, blind_orphans = checked["orphan_launches"], blind["orphan_launches"]
    _check({judged, unjudged} <= set(blind_orphans["unproven"]) and blind_orphans["advisory"] and blind_state == LIFECYCLE_SPAWNING, "r07_start_check_without_a_job_manager_ends_nothing_and_says_so")
    _check({judged, unjudged} <= set(orphans["ended"]) and "self_idle" in proofs and _ended_why(fx, judged) == [f"ended: {ORPHAN_END_WHY}"], "r07_start_check_ends_proven_orphans_failed")
    reply = _read(fx, 1, "r07-start-check", judged)
    _check(_orphan_ended(fx, reply, judged), "r07_start_check_orphan_then_reads_no_output")


def check_r07_orphans(fx: Fixture) -> None:
    _r07a_failed_admission(fx)
    _r07b_inactive_self_owner(fx)
    _r07c_active_self_owner(fx)
    _r07d_dead_owner_and_terminal_job(fx)
    _r07e_alive_unknown(fx)
    _r07e_blank_token(fx)
    _r07e_absent_slot_and_job(fx)
    _r07f_mark_first(fx)
    _r07f_fence_first(fx)
    _r07g_fenced_earlier(fx)
    _r07h_residual(fx)
    _r07_start_check(fx)


def main() -> int:
    fixture = Fixture()
    try:
        fixture.open()
        _check(Path(str(agent_messaging_plugin.__file__)).resolve().is_relative_to(_ROOT), "lane_source_provenance_agent_messaging_plugin")
        check_r06_races(fixture)
        check_r07_orphans(fixture)
    finally:
        fixture.close()
    print()
    print(f"PASSED: {_passed}")
    print(f"FAILED: {len(_failed)}")
    for label in _failed:
        print(f"  - {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
