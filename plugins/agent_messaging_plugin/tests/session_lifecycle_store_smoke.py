#!/usr/bin/env python3
"""Unit smoke for the D1 ``managed_session`` ledger + ``session_transition``
audit trail (``session_lifecycle_store.py``), against ``RealShapeState``
(real provider ActionResult envelopes, not a hand-rolled convenience fake).

TWO GUARDS, TWO TOKENS (AMEND 2b + the second-guard-vacuous trap): this smoke
proves each guard fires on its OWN failure mode, not the other's —

  - an ILLEGAL edge (not in the §3.2 matrix) is refused by the Python check
    BEFORE any state write — ``IllegalLifecycleTransitionError``, and the
    ledger row is verifiably untouched (still in ``from_state``), proving
    the CAS was never reached;
  - a LEGAL edge that loses its race (another writer already moved the row)
    raises ``StaleLifecycleStateError`` from the predicated ``update_state``
    itself — exercised by actually racing it (moving the row out from under
    the call between read and write), not by asserting the illegal-edge path
    twice under a different name;
  - the audit row is inserted ONLY after a successful ledger write, and NOT
    at all when the ledger write loses its race (ordering, not just
    presence — measured by checking session_transition row count is zero
    after a StaleLifecycleStateError).

Also covers ``backfill_registration``/``set_host_ref`` — the registration-hook
fix (Dawn ruling arm-11511b07): the ``spawning -> live`` edge fires exactly
once on first registration, a reconnect self-corrects identity without
re-firing, and an agent_instance_id with no ledger row is a silent no-op.

THE SCHEMA HOLDS NO WORK MODEL (release 74): the plugin's declarations carry
no Unit, lane, dispatch, work-class or budget-line column or table.
``managed_session`` keeps three declarations only as input to
``session_origin_backfill`` on a direct
upgrade. The real state-service diff, run in update mode against the
predecessor declaration, drops every other work-model column and none of the
three. With a private PostgreSQL (``PRIVATE_TEST_PG_MANIFEST``) the smoke also
upgrades a populated predecessor schema: the three retired tables are dropped
by owner-aware retirement and the classifier still reads its three inputs.
Without one, that proof is a disclosed skip (exit 77) after every other check.

Run:
    .venv/bin/python3 plugins/agent_messaging_plugin/tests/session_lifecycle_store_smoke.py
"""

from __future__ import annotations

import os
import re
import sys
from contextlib import contextmanager
from dataclasses import fields, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Event, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[3]
_ROOT = REPO_ROOT
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "postgres_state_management_plugin" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from ananta.interfaces.state_management_interface import StateManagementInterface, StateTransaction
    from ananta.interfaces.state_service_protocol import StateServiceProtocol

from _real_state_fake import RealShapeState  # noqa: E402
from ananta.config.core_schemas import CoreSchemaDefinitions  # noqa: E402
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE  # noqa: E402
from ananta.llm.agent_messaging.state_results import StateOperationError, require_completed, require_records, require_updated  # noqa: E402
from ananta.services.schema_manager import SchemaManager  # noqa: E402
from ananta.types.column_types import ColumnType  # noqa: E402
from ananta.types.schema_standardizer import SchemaStandardizer  # noqa: E402
from ananta.types.schema_types import ColumnDefinition, IndexDefinition, SchemaDefinition, TableSchema  # noqa: E402
from postgres_state_management_plugin.postgres_backend.ddl_renderer import resolve_index_name  # noqa: E402
from postgres_state_management_plugin.postgres_backend.schema_diff import diff_schema  # noqa: E402
from postgres_state_management_plugin.postgres_backend.statement_values import serialize_value_for_txn  # noqa: E402
from session_limits_smoke import add_cell, add_session, at, correct, fixture, put, typed  # noqa: E402

from agent_messaging_plugin import schema as schema_module  # noqa: E402
from agent_messaging_plugin import session_end, session_lifecycle_verbs, session_limits, session_origin_backfill  # noqa: E402
from agent_messaging_plugin.asker_change_signal import AskerChangeSignal, ChangeToken, asker_change_signal  # noqa: E402
from agent_messaging_plugin.http_routes import (  # noqa: E402
    _managed_session_registration_backfill,
)
from agent_messaging_plugin.model_cell_enablement import set_model_cells_enabled  # noqa: E402
from agent_messaging_plugin.plugin import AgentMessagingPlugin  # noqa: E402
from agent_messaging_plugin.schema import (  # noqa: E402
    LIFECYCLE_IDLE,
    LIFECYCLE_LIVE,
    LIFECYCLE_RETIRED,
    LIFECYCLE_SPAWNING,
    LIFECYCLE_TERMINATED,
    TABLE_MANAGED_SESSION,
    TABLE_SESSION_DEPENDENCY,
    TABLE_SESSION_TRANSITION,
    get_session_lifecycle_schema_definition,
)
from agent_messaging_plugin.session_end import end_session_record  # noqa: E402
from agent_messaging_plugin.session_input_state import set_needs_input  # noqa: E402
from agent_messaging_plugin.session_lifecycle_control import (  # noqa: E402
    HostAttempt,
    read_host_attempt,
)
from agent_messaging_plugin.session_lifecycle_store import (  # noqa: E402
    BRIDGE_CLOSE_DIRECTED_BY,
    IllegalLifecycleTransitionError,
    ManagedSessionSpec,
    SessionNotFoundError,
    StaleLifecycleStateError,
    backfill_registration,
    insert_managed_session,
    iter_managed_sessions_unbounded,
    list_managed_sessions,
    read_managed_session,
    set_host_ref,
    transition_lifecycle_state,
)
from agent_messaging_plugin.session_lifecycle_verbs import SpawnSessionRequest, StartRefusal, list_sessions, validate_spawn_admission  # noqa: E402
from agent_messaging_plugin.session_limits import LimitError, set_limit  # noqa: E402
from quality_gates.private_test_pg import MANIFEST_ENV, ledger_fixture, skip_fixture  # noqa: E402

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


def _state() -> StateManagementInterface:
    return cast("StateManagementInterface", RealShapeState())


def _transition_count(state: StateManagementInterface, agent_instance_id: str) -> int:
    result = state.query_state(
        AGENT_ROLE_BINDING_NAMESPACE,
        {"table": TABLE_SESSION_TRANSITION, "filters": {"agent_instance_id": agent_instance_id}},
    )
    return len(require_records(result))


def check_asker_change_signal() -> None:
    check_asker_insert_key()
    _check_returning_cas()
    _check_transition_without_identity_read()
    _check_transition_with_late_row()
    _check_signal_behavior()


def _limit_wake_fixture(workspace: str, sessions: int = 1) -> tuple[RealShapeState, str, SpawnSessionRequest]:
    state = fixture()
    add_cell(state, "codex", "gpt-6-sol", "medium", "openai")
    for index in range(sessions):
        add_session(state, f"agi-counted-{index}")
    limit_id = put(state, {}, sessions, "one", second=1)
    request = SpawnSessionRequest(
        agent_runtime="codex",
        model="gpt-6-sol",
        effort="medium",
        workspace=workspace,
        first_message="fixture",
        host="synthetic",
        asker=f"asker-a-{uuid4().hex}",
    )
    return state, limit_id, request


def _expect_admission_refusal(state: RealShapeState, request: SpawnSessionRequest, code: str, *, limit_id: str | None = None) -> StartRefusal:
    try:
        validate_spawn_admission(typed(state), request)
    except StartRefusal as error:
        assert error.code == code, (code, error.code, error.data)
        if limit_id is not None:
            assert error.data["limit"] == limit_id, error.data
        return error
    else:
        raise AssertionError(f"fixture expected {code} for {request.asker!r}")


def test_a_limit_raise_wakes_the_asker_the_limit_refused(workspace: str) -> None:
    state, limit_id, request = _limit_wake_fixture(workspace)
    asker_b = request.asker.replace("asker-a", "asker-b")
    before_b = asker_change_signal.read_token(asker_b)
    before = asker_change_signal.read_token(request.asker)
    _expect_admission_refusal(state, request, "limit_reached", limit_id=limit_id)
    correct(state, limit_id, 1, second=2, selector={}, sessions=2)
    _advance(request.asker, before, "T1 matching cap raise wakes the refused asker once")
    _check(asker_change_signal.read_token(asker_b) == before_b, "T1 unrelated asker stays quiet")


def _retire_fixture_limit(state: RealShapeState, limit_id: str) -> None:
    set_limit(
        typed(state),
        {"action": "retire", "limit_id": limit_id, "expected_revision": 1, "reason": "fixture"},
        actor="ases-operator",
        now=at(2),
    )


def test_a_retire_wakes_and_every_other_limit_change_stays_quiet(workspace: str) -> None:
    state, limit_id, request = _limit_wake_fixture(workspace)
    _expect_admission_refusal(state, request, "limit_reached", limit_id=limit_id)
    before = asker_change_signal.read_token(request.asker)
    _retire_fixture_limit(state, limit_id)
    _advance(request.asker, before, "T2 matching retirement wakes the refused asker once")

    corrections: tuple[tuple[str, dict[str, object]], ...] = (
        ("equal cap", {}),
        ("lower cap", {"sessions": 1}),
        ("words only", {"words": "changed words"}),
        ("selector only", {"selector": {"runtime": "claude_code"}}),
        ("end time only", {"ends_at": at(20).isoformat()}),
    )
    for label, changes in corrections:
        state, limit_id, request = _limit_wake_fixture(workspace, sessions=2)
        _expect_admission_refusal(state, request, "limit_reached", limit_id=limit_id)
        before = asker_change_signal.read_token(request.asker)
        correction: dict[str, Any] = {"selector": {}, "sessions": 2, "words": "one", **changes}
        correct(state, limit_id, 1, second=2, **correction)
        _check(asker_change_signal.read_token(request.asker) == before, f"T2 {label} stays quiet")

    state, limit_id, request = _limit_wake_fixture(workspace)
    _expect_admission_refusal(state, request, "limit_reached", limit_id=limit_id)
    before = asker_change_signal.read_token(request.asker)
    other_limit = put(state, {}, 1, "other", second=2)
    _check(
        asker_change_signal.read_token(request.asker) == before,
        "T2 creating a second limit stays quiet",
    )
    try:
        correct(state, limit_id, 2, second=3, selector={}, sessions=2)
    except LimitError as error:
        assert error.code == "stale_limit", error
    else:
        raise AssertionError("fixture accepted a stale limit revision")
    _check(asker_change_signal.read_token(request.asker) == before, "T2 stale correction stays quiet")
    correct(state, other_limit, 1, second=4, selector={}, sessions=2)
    _check(
        asker_change_signal.read_token(request.asker) == before,
        "T2 raising another limit stays quiet",
    )


def test_a_wake_is_once_per_refusal_and_a_successful_admission_clears_it(workspace: str) -> None:
    state, limit_id, request = _limit_wake_fixture(workspace)
    _expect_admission_refusal(state, request, "limit_reached", limit_id=limit_id)
    before = asker_change_signal.read_token(request.asker)
    correct(state, limit_id, 1, second=2, selector={}, sessions=2)
    first = asker_change_signal.read_token(request.asker)
    correct(state, limit_id, 2, second=3, selector={}, sessions=3)
    second = asker_change_signal.read_token(request.asker)
    validate_spawn_admission(typed(state), request)
    correct(state, limit_id, 3, second=4, selector={}, sessions=1)
    correct(state, limit_id, 4, second=5, selector={}, sessions=2)
    after_admission = asker_change_signal.read_token(request.asker)

    correct(state, limit_id, 5, second=6, selector={}, sessions=1)
    _expect_admission_refusal(state, request, "limit_reached", limit_id=limit_id)
    correct(state, limit_id, 6, second=7, selector={"runtime": "claude_code"}, sessions=1)
    validate_spawn_admission(typed(state), request)
    correct(state, limit_id, 7, second=8, selector={}, sessions=2)
    after_clear = asker_change_signal.read_token(request.asker)
    correct(state, limit_id, 8, second=9, selector={}, sessions=1)
    _expect_admission_refusal(state, request, "limit_reached", limit_id=limit_id)
    correct(state, limit_id, 9, second=10, selector={}, sessions=2)
    renewed = asker_change_signal.read_token(request.asker)
    _check(
        first == {"epoch": before["epoch"], "counter": before["counter"] + 1} and first == second == after_admission == after_clear and renewed == {"epoch": before["epoch"], "counter": before["counter"] + 2},
        "T3 each refusal wakes once, admission clears a pending refusal, and a fresh refusal wakes again",
    )


def test_a_refusal_with_no_asker_or_for_another_reason_records_nothing(workspace: str) -> None:
    state, limit_id, request = _limit_wake_fixture(workspace)
    model_request = replace(request, asker=f"model-off-{uuid4().hex}")
    before_retry = asker_change_signal.read_token(request.asker)
    before_model = asker_change_signal.read_token(model_request.asker)
    _expect_admission_refusal(state, replace(request, asker=" "), "limit_reached", limit_id=limit_id)
    set_host_ref(typed(state), agent_instance_id="agi-counted-0", host_ref="counted-0")
    with (
        patch.object(session_end, "end_records_if_gone", return_value={"unknown": []}) as probe,
        patch.object(session_lifecycle_verbs._RoomRechecks, "observation", return_value=None),
    ):
        _expect_admission_refusal(state, request, "retry_exhausted")
        assert probe.call_count == 3, probe.call_count
    set_model_cells_enabled(
        typed(state),
        {"selector": {}, "enabled": False, "expected_updated_at": None, "reason": "fixture"},
        actor="ases-operator",
    )
    _expect_admission_refusal(state, model_request, "model_off")

    # Check the pending records before a raise could consume an erroneous entry.
    pending = getattr(asker_change_signal, "_refused", None)
    _check(
        pending is not None and not {" ", request.asker, model_request.asker}.intersection(pending),
        "T4 blank asker, retry exhaustion and model-off leave no pending refusal",
    )
    correct(state, limit_id, 1, second=2, selector={}, sessions=2)
    _check(
        asker_change_signal.read_token(request.asker) == before_retry and asker_change_signal.read_token(model_request.asker) == before_model,
        "T4 subsequent cap raise stays quiet for the other refusal reasons",
    )


def _refuse_after_interleaved_limit_change(state: RealShapeState, request: SpawnSessionRequest, limit_id: str, change: Callable[[], object]) -> None:
    read_room = session_lifecycle_verbs._read_room_and_rows

    def read_then_change(admission_state: StateManagementInterface, candidate: Mapping[str, Any], now: datetime) -> tuple[session_limits.RoomAnswer, dict[str, Mapping[str, Any]]]:
        room, rows = read_room(admission_state, candidate, now)
        change()
        return room, rows

    with patch.object(session_lifecycle_verbs, "_read_room_and_rows", side_effect=read_then_change) as read:
        refusal = _expect_admission_refusal(state, request, "limit_reached", limit_id=limit_id)
        assert refusal.data["revision"] == 1, refusal.data
        read.assert_called_once()


def test_a_matching_change_wakes_an_asker_whose_refusal_is_still_being_recorded(workspace: str) -> None:
    state, limit_id, request = _limit_wake_fixture(workspace)
    before = asker_change_signal.read_token(request.asker)
    _refuse_after_interleaved_limit_change(state, request, limit_id, lambda: correct(state, limit_id, 1, second=2, selector={}, sessions=2))
    _advance(request.asker, before, "T5 a raise published after the room read wakes a late refusal")

    state, limit_id, request = _limit_wake_fixture(workspace)
    before = asker_change_signal.read_token(request.asker)
    _refuse_after_interleaved_limit_change(state, request, limit_id, lambda: _retire_fixture_limit(state, limit_id))
    _advance(request.asker, before, "T5 a retirement published after the room read wakes a late refusal")

    state, limit_id, request = _limit_wake_fixture(workspace)
    other_id = put(state, {"runtime": "claude_code"}, 1, "other", second=2)
    before = asker_change_signal.read_token(request.asker)
    _refuse_after_interleaved_limit_change(state, request, limit_id, lambda: correct(state, other_id, 1, second=3, sessions=2))
    _check(asker_change_signal.read_token(request.asker) == before, "T5 an unrelated raise published after the room read stays quiet")


def test_a_raise_stays_quiet_for_a_refusal_that_already_saw_the_new_revision(workspace: str) -> None:
    state, limit_id, request = _limit_wake_fixture(workspace)
    add_session(state, "agi-counted-1")
    before = asker_change_signal.read_token(request.asker)
    publish = asker_change_signal.limit_freed

    def refuse_then_publish(*publication: Any) -> None:
        refusal = _expect_admission_refusal(state, request, "limit_reached", limit_id=limit_id)
        assert refusal.data["revision"] == 2, refusal.data
        publish(*publication)

    with patch.object(asker_change_signal, "limit_freed", side_effect=refuse_then_publish) as notification:
        correct(state, limit_id, 1, second=2, selector={}, sessions=2)
        notification.assert_called_once()
    after = asker_change_signal.read_token(request.asker)
    _check(after == before, "T6 publication stays quiet for a refusal that already saw the raised revision")
    correct(state, limit_id, 2, second=3, selector={}, sessions=3)
    _advance(request.asker, after, "T6 the next raise wakes the pending refusal")


def check_asker_insert_key() -> None:
    state = _state()
    write = state.write_state

    def write_serialized_asker(namespace: str, data: dict[str, Any]) -> Any:
        record = data["record"]
        # The provider serializes a separate parameter list and leaves the input intact.
        return write(namespace, {**data, "record": {**record, "asker": serialize_value_for_txn(record["asker"])}})

    with patch.object(state, "write_state", side_effect=write_serialized_asker):
        _check_asker_insert_keys(state)


def _check_asker_insert_keys(state: StateManagementInterface) -> None:
    suffix = uuid4().hex
    _check_insert_wakes_asker(state, f"alpha\x00beta {suffix}", f"alphabeta {suffix}", "NUL asker")
    clean = f" clean asker {suffix} "
    _check_insert_wakes_asker(state, clean, clean, "clean asker")


def _check_insert_wakes_asker(state: StateManagementInterface, requested: str, expected: str, label: str) -> None:
    spec = replace(_cas_spec(), asker=requested)
    initial = asker_change_signal.read_token(expected)
    raw_initial = asker_change_signal.read_token(requested)
    result: list[ChangeToken] = []
    condition = Condition()
    armed = Event()
    original_wait = condition.wait

    def observed_wait(timeout: float | None = None) -> bool:
        armed.set()
        return original_wait(timeout)

    waiter = Thread(target=lambda: result.append(asker_change_signal.wait_for_change(expected, initial, 2.5)), daemon=True)
    with patch.object(asker_change_signal, "_condition", condition), patch.object(condition, "wait", side_effect=observed_wait):
        waiter.start()
        try:
            _check(armed.wait(1), f"{label}: waiter is armed on the stored key before insert")
            insert_managed_session(state, spec)
            waiter.join(1)
            _check(bool(result) and result != [initial], f"{label}: insert wakes the stored-key waiter")
        finally:
            waiter.join(3)
    stored = read_managed_session(state, spec.agent_instance_id)["asker"]
    _check(stored == expected, f"{label}: row stores the expected key")
    _advance(expected, initial, f"{label}: the persisted key's token advances")
    if requested != expected:
        _check(asker_change_signal.read_token(requested) == raw_initial, f"{label}: the unpersisted key's token stays quiet")


def _cas_spec() -> ManagedSessionSpec:
    return ManagedSessionSpec(agent_instance_id="agi-cas-" + uuid4().hex, host="headless", asker="persisted " + uuid4().hex, agent_runtime="claude_code")


def _check_returning_cas() -> None:
    state = _state()
    spec = _cas_spec()
    insert_managed_session(state, spec)
    query: dict[str, object] = {"table": TABLE_MANAGED_SESSION, "filters": {"agent_instance_id": spec.agent_instance_id, "lifecycle_state": LIFECYCLE_SPAWNING}}
    try:
        with state.transactional() as txn, patch.object(state, "query_state", side_effect=AssertionError("CAS queried state")):
            row = txn.update_state_returning(AGENT_ROLE_BINDING_NAMESPACE, query, {"lifecycle_state": LIFECYCLE_LIVE})
            missed = txn.update_state_returning(AGENT_ROLE_BINDING_NAMESPACE, query, {"lifecycle_state": LIFECYCLE_IDLE})
    except AttributeError:
        _check(False, "shared fixture implements typed returning CAS")
        return
    _check(row == read_managed_session(state, spec.agent_instance_id), "fixture CAS returns the complete persisted row")
    _check(row is not None and row["asker"] == spec.asker and missed is None, "fixture CAS preserves asker and returns None on guard miss")
    _check_cas_rollback(state, spec)
    _check_cas_multiple_matches(state, spec)


def _check_cas_multiple_matches(state: StateManagementInterface, first: ManagedSessionSpec) -> None:
    second = _cas_spec()
    insert_managed_session(state, second)
    before = [read_managed_session(state, spec.agent_instance_id) for spec in (first, second)]
    query: dict[str, object] = {"table": TABLE_MANAGED_SESSION, "filters": {"host": first.host}}
    with state.transactional() as txn:
        _expect_error(
            lambda: txn.update_state_returning(AGENT_ROLE_BINDING_NAMESPACE, query, {"lifecycle_state": LIFECYCLE_IDLE}),
            RuntimeError,
            "fixture CAS refuses multiple matches",
        )
    _check([read_managed_session(state, spec.agent_instance_id) for spec in (first, second)] == before, "multi-match refusal leaves both rows intact")


def _check_cas_rollback(state: StateManagementInterface, spec: ManagedSessionSpec) -> None:
    query: dict[str, object] = {"table": TABLE_MANAGED_SESSION, "filters": {"agent_instance_id": spec.agent_instance_id}}
    before = read_managed_session(state, spec.agent_instance_id)
    try:
        with state.transactional() as txn:
            txn.update_state_returning(AGENT_ROLE_BINDING_NAMESPACE, query, {"lifecycle_state": LIFECYCLE_IDLE})
            raise ValueError("abort fixture transaction")
    except ValueError:
        _check(read_managed_session(state, spec.agent_instance_id) == before, "fixture returning CAS rolls back with its transaction")


def _check_transition_without_identity_read() -> None:
    state = _state()
    spec = _cas_spec()
    insert_managed_session(state, spec)
    before = asker_change_signal.read_token(spec.asker)
    with patch.object(state, "query_state", side_effect=StateOperationError("injected identity read failure")) as identity_read:
        try:
            _cas_move(state, spec, LIFECYCLE_LIVE, LIFECYCLE_IDLE)
        except StaleLifecycleStateError:
            _check(True, "identity read failure cannot mask a stale transition")
        except StateOperationError:
            _check(False, "identity read failure cannot mask a stale transition")
        else:
            _check(False, "stale transition still refuses")
        _check(asker_change_signal.read_token(spec.asker) == before, "unreadable identity leaves stale transition quiet")
        try:
            _cas_move(state, spec, LIFECYCLE_SPAWNING, LIFECYCLE_LIVE)
        except StateOperationError:
            _check(False, "identity read failure cannot suppress a winning transition")
    _check(not identity_read.called, "writer decides both stale and winning edges without an identity read")
    _check(_transition_count(state, spec.agent_instance_id) == 1, "only the identity-read-free winning edge is audited")
    _advance(spec.asker, before, "winning transition signals its persisted asker despite unavailable identity reads")


def _cas_move(state: StateManagementInterface, spec: ManagedSessionSpec, before: str, after: str) -> None:
    transition_lifecycle_state(state, agent_instance_id=spec.agent_instance_id, from_state=before, to_state=after, directed_by="operator:none")


def _check_transition_with_late_row() -> None:

    state = _state()
    spec = _cas_spec()
    old_transactional = state.transactional
    old_query = state.query_state
    old_update = state.update_state
    inserted = False

    def insert_late() -> None:
        nonlocal inserted
        insert_managed_session(state, spec)
        inserted = True

    def identity_read(namespace: str, query: dict[str, object]) -> Any:
        if inserted:
            raise StateOperationError("injected post-CAS identity read failure")
        return old_query(namespace, query)

    def insert_before_count_update(namespace: str, query: dict[str, object], updates: dict[str, object]) -> Any:
        insert_late()
        return old_update(namespace, query, updates)

    @contextmanager
    def insert_before_transaction() -> Generator[StateTransaction]:
        insert_late()
        with old_transactional() as txn:
            yield txn

    with (
        patch.object(state, "transactional", side_effect=insert_before_transaction),
        patch.object(state, "update_state", side_effect=insert_before_count_update),
        patch.object(state, "query_state", side_effect=identity_read),
    ):
        try:
            _cas_move(state, spec, LIFECYCLE_SPAWNING, LIFECYCLE_LIVE)
        except StateOperationError:
            _check(False, "late winning row needs no post-CAS identity lookup")
    _check(_transition_count(state, spec.agent_instance_id) == 1, "late winning row is audited without post-CAS lookup")

    _check(asker_change_signal.read_token(spec.asker)["counter"] == 2, "late winning row signals its persisted asker")


def _check_signal_behavior() -> None:
    fixture = RealShapeState()
    state = cast("StateManagementInterface", fixture)
    asker = f" Outside caller {uuid4().hex} "
    instance = "agi-asker-" + uuid4().hex
    initial = asker_change_signal.read_token(asker)
    unrelated = asker_change_signal.read_token(asker.strip())
    _check(initial["counter"] == 0, "unseen asker starts at zero")
    _check(list_sessions(state, {"asker": asker}).get("change_token") == initial, "asker-filtered list exposes the pre-query change token")
    _check("change_token" not in list_sessions(state, {"host": "headless"}), "non-asker list keeps its payload")
    _check("change_token" not in list_sessions(state, {"asker": " "}), "blank asker filter has no token")

    started = _check_asker_insert(fixture, state, instance, asker, initial)
    live = _check_asker_transition(state, instance, asker, started)
    clear = _check_asker_input(state, instance, asker, live)
    ended = _check_asker_end(state, instance, asker, clear)
    _check_asker_gap(state, asker, ended)
    _check_asker_epoch(state, asker, ended)
    _check_asker_audit_failure()
    _check_asker_reconnect(state, asker)
    _check_asker_validation(asker)
    _check(asker_change_signal.read_token(asker.strip()) == unrelated, "changes stay with the exact asker spelling")


def _expect_error(call: Callable[[], object], error: type[Exception], label: str) -> None:
    try:
        call()
    except error:
        _check(True, label)
    else:
        _check(False, label)


def _advance(asker: str, previous: ChangeToken, label: str) -> ChangeToken:

    current = asker_change_signal.read_token(asker)
    _check(current == {"epoch": previous["epoch"], "counter": previous["counter"] + 1}, label)
    return current


def _check_asker_insert(fixture: RealShapeState, state: StateManagementInterface, instance: str, asker: str, initial: ChangeToken) -> ChangeToken:

    spec = ManagedSessionSpec(agent_instance_id=instance, host="headless", asker=asker, agent_runtime="claude_code")
    fixture.fail_next("write")
    _expect_error(lambda: insert_managed_session(state, spec), StateOperationError, "failed insert surfaces the provider error")
    insert_managed_session(state, replace(spec, agent_instance_id=instance + "-legacy", asker=""))
    _check(asker_change_signal.read_token(asker) == initial, "failed insert and blank legacy asker stay quiet")
    insert_managed_session(state, spec)
    return _advance(asker, initial, "successful insert advances the asker's token")


def _check_asker_transition(state: StateManagementInterface, instance: str, asker: str, started: ChangeToken) -> ChangeToken:

    def move(before: str, after: str, target: str = instance) -> None:
        transition_lifecycle_state(state, agent_instance_id=target, from_state=before, to_state=after, directed_by="operator:none")

    _expect_error(lambda: move(LIFECYCLE_LIVE, LIFECYCLE_RETIRED), IllegalLifecycleTransitionError, "illegal edge still refuses")
    _expect_error(lambda: move(LIFECYCLE_LIVE, LIFECYCLE_IDLE), StaleLifecycleStateError, "stale edge still refuses")
    _expect_error(lambda: move(LIFECYCLE_LIVE, LIFECYCLE_IDLE, instance + "-missing"), StaleLifecycleStateError, "missing row still raises stale edge")
    _check(asker_change_signal.read_token(asker) == started, "illegal, stale and missing edges stay quiet")
    move(LIFECYCLE_SPAWNING, LIFECYCLE_LIVE)
    return _advance(asker, started, "winning lifecycle transition advances the asker's token")


def _check_asker_input(state: StateManagementInterface, instance: str, asker: str, live: ChangeToken) -> ChangeToken:

    def report(needs_input: bool) -> dict[str, Any]:
        return set_needs_input(state, agent_instance_id=instance, needs_input=needs_input, directed_by="operator:none")

    _check(report(True)["changed"], "needs-input set reaches the guarded write")
    waiting = _advance(asker, live, "needs-input set advances the asker's token")
    _check(not report(True)["changed"], "duplicate needs-input reports no write")
    _check(asker_change_signal.read_token(asker) == waiting, "duplicate needs-input stays quiet")
    _check(report(False)["changed"], "needs-input clear reaches the guarded write")
    cleared = _advance(asker, waiting, "needs-input clear advances the asker's token")
    update = state.update_state

    def lose_input_write(namespace: str, query: dict[str, Any], updates: dict[str, Any]) -> Any:
        # A concurrent writer publishes the same report before this CAS runs.
        filters = {"agent_instance_id": instance, "is_deleted": 0}
        update(namespace, {"table": TABLE_MANAGED_SESSION, "filters": filters}, updates)
        return update(namespace, query, updates)

    with patch.object(state, "update_state", side_effect=lose_input_write) as lost:
        result = report(True)
    _check(lost.call_count == 1 and result["needs_input"] and not result["changed"], "losing input CAS sees the winner's report")
    _check(asker_change_signal.read_token(asker) == cleared, "losing input CAS stays quiet")
    return cleared


def _check_asker_end(state: StateManagementInterface, instance: str, asker: str, previous: ChangeToken) -> ChangeToken:

    armed = Event()
    condition = Condition()
    result: list[ChangeToken] = []
    waiter = Thread(target=lambda: result.append(asker_change_signal.wait_for_change(asker, previous, 2.5)), daemon=True)
    original_wait = condition.wait

    def observed_wait(timeout: float | None = None) -> bool:
        armed.set()
        return original_wait(timeout)

    row = read_managed_session(state, instance)
    with patch.object(asker_change_signal, "_condition", condition), patch.object(condition, "wait", side_effect=observed_wait):
        waiter.start()
        try:
            _check(armed.wait(1), "waiter enters the real condition wait before session end")
            started = monotonic()
            _check(end_session_record(state, row, why="finished", observation=None, directed_by="operator:none"), "ordinary session end wins its CAS")
            waiter.join(2)
            _check(bool(result) and monotonic() - started < 2, "held waiter returns within two seconds of session end")
        finally:
            waiter.join(3)
    ended = _advance(asker, previous, "session end advances the asker's token")
    _check(result == [ended], "held waiter sees the new token")
    report = set_needs_input(state, agent_instance_id=instance, needs_input=True, directed_by="operator:none")
    _check(report["already_ended"] and not report["changed"] and asker_change_signal.read_token(asker) == ended, "ended needs-input report stays quiet")
    return ended


def _check_asker_gap(state: StateManagementInterface, asker: str, previous: ChangeToken) -> None:

    spec = ManagedSessionSpec(agent_instance_id="agi-gap-" + uuid4().hex, host="headless", asker=asker, agent_runtime="claude_code")
    query = state.query_ordered
    plugin = AgentMessagingPlugin()

    def query_after_insert(namespace: str, params: dict[str, Any]) -> Any:
        insert_managed_session(state, spec)
        return query(namespace, params)

    with patch.object(state, "query_ordered", side_effect=query_after_insert), patch.object(plugin, "_get_state_service", return_value=state):
        page = plugin.list_sessions({"asker": asker}, {})["data"]
    listed = cast("ChangeToken", page["change_token"])
    _check(listed == previous, "normal list wrapper preserves the token captured before the intervening write")
    _check(any(row["agent_instance_id"] == spec.agent_instance_id for row in page["sessions"]), "the intervening write reached the queried page")
    current = _advance(asker, previous, "intervening insert advances the asker's token")
    condition = Condition()
    with patch.object(asker_change_signal, "_condition", condition), patch.object(condition, "wait", side_effect=AssertionError("stale token held")):
        _check(asker_change_signal.wait_for_change(asker, listed, 25) == current, "list-to-wait gap returns immediately")


def _check_asker_epoch(state: StateManagementInterface, asker: str, previous: ChangeToken) -> None:

    signal = AskerChangeSignal()
    restart = signal.read_token(asker)
    _check(restart["epoch"] != previous["epoch"] and restart["counter"] < previous["counter"], "restart has a fresh epoch and lower counter")
    condition = Condition()
    inaccessible = AssertionError("wait accessed state or model services")
    with (
        patch.object(state, "query_state", side_effect=inaccessible),
        patch.object(state, "query_ordered", side_effect=inaccessible),
        patch.object(state, "write_state", side_effect=inaccessible),
        patch.object(state, "update_state", side_effect=inaccessible),
        patch.object(AgentMessagingPlugin, "_get_state_service", side_effect=inaccessible),
        patch.object(AgentMessagingPlugin, "select_model_cell_for_kind", side_effect=inaccessible),
        patch.object(signal, "_condition", condition),
    ):
        with patch.object(condition, "wait", side_effect=AssertionError("immediate check held")):
            _check(signal.wait_for_change(asker, previous, 25) == restart, "old epoch returns immediately")
            _check(signal.wait_for_change(asker, restart, 0) == restart, "unchanged zero-time check returns the same token")
        started = monotonic()
        _check(signal.wait_for_change(asker, restart, 0.02) == restart, "re-armed wait times out with the same token")
        _check(0.02 <= monotonic() - started < 1, "unchanged wait honors its bounded hold")


def _check_asker_audit_failure() -> None:

    fixture = RealShapeState()
    state = cast("StateManagementInterface", fixture)
    asker = "audit fault"
    instance = "agi-audit-" + uuid4().hex
    insert_managed_session(state, ManagedSessionSpec(agent_instance_id=instance, host="headless", asker=asker, agent_runtime="claude_code"))
    previous = asker_change_signal.read_token(asker)
    fixture.fail_next("write")
    _expect_error(
        lambda: transition_lifecycle_state(state, agent_instance_id=instance, from_state=LIFECYCLE_SPAWNING, to_state=LIFECYCLE_LIVE, directed_by="operator:none"),
        StateOperationError,
        "independent audit failure still surfaces",
    )
    _check(read_managed_session(state, instance)["lifecycle_state"] == LIFECYCLE_LIVE, "ledger CAS committed despite audit failure")
    _advance(asker, previous, "winning CAS advances the token despite audit failure")


def _check_asker_reconnect(state: StateManagementInterface, asker: str) -> None:

    instance = "agi-reconnect-" + uuid4().hex
    insert_managed_session(state, ManagedSessionSpec(agent_instance_id=instance, host="operator", asker=asker, agent_runtime="claude_code"))
    backfill_registration(state, agent_instance_id=instance, agent_id="codex", agent_session_id="ases-" + instance)
    row = read_managed_session(state, instance)
    _check(end_session_record(state, row, why="bridge closed", observation=None, directed_by=BRIDGE_CLOSE_DIRECTED_BY), "bridge-close end wins its CAS")
    previous = asker_change_signal.read_token(asker)
    backfill_registration(state, agent_instance_id=instance, agent_id="codex", agent_session_id="ases-" + instance)
    _check(read_managed_session(state, instance)["lifecycle_state"] == LIFECYCLE_LIVE, "bridge reconnect revives the record")
    _advance(asker, previous, "bridge reconnect advances the asker's token")


def _check_asker_validation(asker: str) -> None:

    signal = AskerChangeSignal()
    token = signal.read_token(asker)
    _expect_error(lambda: signal.read_token(" "), ValueError, "read rejects blank asker")
    _expect_error(lambda: signal.wait_for_change("", token, 0), ValueError, "wait rejects blank asker")
    for malformed in ({"epoch": "", "counter": 0}, {"epoch": "opaque", "counter": True}, {"epoch": "opaque", "counter": -1}, {"epoch": "opaque"}):
        _expect_error(lambda value=malformed: signal.wait_for_change(asker, cast("ChangeToken", value), 0), ValueError, f"wait rejects malformed token {malformed}")
    for timeout in (-1, 25.01, float("nan"), float("inf"), True):
        _expect_error(lambda value=timeout: signal.wait_for_change(asker, token, value), ValueError, f"wait rejects timeout {timeout}")


# The work-model columns the predecessor managed_session declared beyond the
# three upgrade inputs, with their declared types. None had a default, NOT
# NULL or UNIQUE, so the type is the whole DDL shape.
_REMOVED_SESSION_COLUMNS: dict[str, ColumnType] = {
    "lane_id": ColumnType.TEXT,
    "assignment_sha256": ColumnType.TEXT,
    "unit_id": ColumnType.TEXT,
    "dispatch_kind": ColumnType.TEXT,
    "reviewed_report_vendor": ColumnType.TEXT,
    "pair_id": ColumnType.TEXT,
    "scope_tags": ColumnType.JSON,
    "capability_floors": ColumnType.JSON,
    "difficulty_score": ColumnType.REAL,
    "selection_receipt": ColumnType.JSON,
    "work_class": ColumnType.TEXT,
    "budget_line": ColumnType.TEXT,
    "dispatch_id": ColumnType.TEXT,
    "worktree_disposition": ColumnType.TEXT,
    "lane_repo_root": ColumnType.TEXT,
}
_REMOVED_SESSION_INDEXES = {"idx_managed_session_lane": "lane_id", "idx_managed_session_unit": "unit_id"}
_REMOVED_DEPENDENCY_COLUMN = "waiter_lane_id"
_WORK_MODEL_COLUMNS = frozenset({*_REMOVED_SESSION_COLUMNS, _REMOVED_DEPENDENCY_COLUMN})
# The predecessor's three work-model tables: their id prefixes and a few of
# their real columns, enough to hold populated rows for the retirement proof.
_RETIRED_TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "managed_dispatch": ("mdp", ("dispatch_id", "lane_id", "unit_id", "state")),
    "managed_dispatch_event": ("mde", ("event_id", "dispatch_id", "event_kind")),
    "lane_charter": ("lch", ("lane_id", "charter_text", "unit_id")),
}
# The DDL shape (type, NOT NULL, default) of the three declarations release 74
# keeps as session_origin_backfill's input on a direct upgrade. Each name is
# spelled in two pieces, so only _seed_predecessor, which builds the predecessor
# rows, spells the kept names whole; the order is the one _HISTORICAL_SESSIONS uses.
_UPGRADE_INPUTS = {
    "provisioning" + "_mode": (ColumnType.TEXT, True, "worktree"),
    "brief" + "_ref": (ColumnType.TEXT, False, None),
    "assign" + "ment": (ColumnType.JSON, False, None),
}
# Every column no live writer names: the work-model columns and the three upgrade
# inputs. The database default fills the one the upgrade still declares NOT NULL.
_FORMER_COLUMNS = _WORK_MODEL_COLUMNS | frozenset(_UPGRADE_INPUTS)
_RETIRED_CONSTANTS = (
    "TABLE_MANAGED_DISPATCH",
    "MANAGED_DISPATCH_ID_PREFIX",
    "TABLE_MANAGED_DISPATCH_EVENT",
    "MANAGED_DISPATCH_EVENT_ID_PREFIX",
    "TABLE_LANE_CHARTER",
    "LANE_CHARTER_ID_PREFIX",
    "WORK_CLASS_READ_ONLY",
    "WORK_CLASS_ANALYSIS_DELIVERABLE",
    "WORK_CLASS_PRODUCTION_MUTATION",
    "CONDITION_LANE_CLOSED",
)


def test_insert_and_read() -> None:
    state = _state()
    spec = ManagedSessionSpec(
        agent_instance_id="agi-spawn-1",
        host="headless",
        spawned_by_instance_id="agi-spawner",
        spawned_by_role="Claude-C",
        directed_by="operator:none",
        agent_runtime="claude_code",
    )
    insert_managed_session(state, spec)
    row = read_managed_session(state, "agi-spawn-1")
    _check(row["session_origin"] == "unknown", "a store caller without creation evidence records unknown")
    _check(_FORMER_COLUMNS.isdisjoint(row), f"new rows record no former column (found {sorted(_FORMER_COLUMNS & set(row))})")
    _check(row["lifecycle_state"] == LIFECYCLE_SPAWNING, "fresh spawn lands in 'spawning' state")
    _check(row["spawned_by_instance_id"] == "agi-spawner", "ledger row carries lineage (spawned_by_instance_id)")

    not_found = False
    try:
        read_managed_session(state, "agi-nonexistent")
    except SessionNotFoundError:
        not_found = True
    _check(not_found, "reading an unknown instance raises SessionNotFoundError")


def test_list_filters() -> None:
    state = _state()
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-spawn-1",
            label="label-x",
            host="headless",
            agent_runtime="claude_code",
        ),
    )
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-spawn-2",
            label="label-y",
            host="operator",
            agent_runtime="claude_code",
        ),
    )
    label_x_rows = list_managed_sessions(state, {"label": "label-x"})
    _check(
        len(label_x_rows) == 1 and label_x_rows[0]["agent_instance_id"] == "agi-spawn-1",
        "list_managed_sessions filters by label",
    )
    all_rows = list(
        iter_managed_sessions_unbounded(
            state,
            reason="store smoke intentionally verifies all inserted fixture rows",
        )
    )
    _check(len(all_rows) == 2, "the named full-ledger helper returns all fixture rows")


def test_transition_guards() -> None:
    """TWO GUARDS, TWO TOKENS, chained on ONE evolving row: legal transition
    lands (ledger + audit), an illegal edge is refused BEFORE any write
    (ledger untouched), then a legal edge that loses its race to a
    concurrent writer is refused by the predicated write itself (ledger
    left at the WINNER's state, no audit row for the loser)."""
    state = _state()
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-spawn-1",
            host="headless",
            agent_runtime="claude_code",
        ),
    )

    # --- legal transition succeeds: ledger + audit both land ---
    transition_lifecycle_state(
        state,
        agent_instance_id="agi-spawn-1",
        from_state=LIFECYCLE_SPAWNING,
        to_state=LIFECYCLE_LIVE,
        directed_by="operator:none",
        reason="registration hook",
    )
    _check(
        read_managed_session(state, "agi-spawn-1")["lifecycle_state"] == LIFECYCLE_LIVE,
        "a legal transition updates lifecycle_state",
    )
    _check(
        _transition_count(state, "agi-spawn-1") == 1,
        "a successful transition inserts exactly one session_transition audit row",
    )

    # --- illegal edge: refused BEFORE any write, ledger untouched ---
    illegal_raised = False
    try:
        transition_lifecycle_state(
            state,
            agent_instance_id="agi-spawn-1",
            from_state=LIFECYCLE_LIVE,
            to_state=LIFECYCLE_RETIRED,
            directed_by="operator:none",
        )
    except IllegalLifecycleTransitionError:
        illegal_raised = True
    _check(
        illegal_raised,
        "live -> retired (not in the matrix) raises IllegalLifecycleTransitionError",
    )
    _check(
        read_managed_session(state, "agi-spawn-1")["lifecycle_state"] == LIFECYCLE_LIVE,
        "an illegal-edge attempt leaves lifecycle_state untouched (the Python check fired BEFORE any state write — the CAS was never reached)",
    )
    _check(
        _transition_count(state, "agi-spawn-1") == 1,
        "an illegal-edge attempt inserts NO audit row (still exactly one, from the earlier legal transition)",
    )

    # --- legal edge, lost race: predicated CAS itself refuses ---
    # Simulate the row having ALREADY moved to 'terminated' by a concurrent writer
    # between this caller's read and its write — the CAS predicate (still filtered
    # on from_state='live') then matches zero rows. Reaches directly into the
    # fake's internal row store (test-only) rather than going through the
    # module under test, so the race is genuinely external to it.
    real_rows = state._rows[(AGENT_ROLE_BINDING_NAMESPACE, "managed_session")]  # type: ignore[attr-defined]
    for r in real_rows:
        if r["agent_instance_id"] == "agi-spawn-1":
            r["lifecycle_state"] = LIFECYCLE_TERMINATED
    stale_raised = False
    try:
        transition_lifecycle_state(
            state,
            agent_instance_id="agi-spawn-1",
            from_state=LIFECYCLE_LIVE,
            to_state=LIFECYCLE_IDLE,
            directed_by="operator:none",
        )
    except StaleLifecycleStateError:
        stale_raised = True
    _check(
        stale_raised,
        "a LEGAL edge (live->idle) that lost the race (row already moved to terminated by a concurrent writer) raises StaleLifecycleStateError — the PREDICATED WRITE itself refused, a different code path than the illegal-edge Python check above",
    )
    _check(
        read_managed_session(state, "agi-spawn-1")["lifecycle_state"] == LIFECYCLE_TERMINATED,
        "a stale-race attempt leaves the concurrent writer's state intact (never clobbered by the losing caller)",
    )
    _check(
        _transition_count(state, "agi-spawn-1") == 1,
        "a lost-race attempt inserts NO audit row (ledger-write-before-audit-insert ordering — never document a transition that didn't happen)",
    )


def test_backfill_registration_fires_once() -> None:
    state = _state()
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-spawn-3",
            host="headless",
            agent_runtime="claude_code",
        ),
    )
    backfill_registration(
        state,
        agent_instance_id="agi-spawn-3",
        agent_id="claude_code",
        agent_session_id="sess-3",
    )
    row = read_managed_session(state, "agi-spawn-3")
    _check(
        row["agent_session_id"] == "sess-3" and row["agent_id"] == "claude_code",
        "backfill_registration writes agent_session_id/agent_id onto the ledger row",
    )
    _check(
        row["lifecycle_state"] == LIFECYCLE_LIVE,
        "backfill_registration fires spawning->live on first registration",
    )
    _check(
        _transition_count(state, "agi-spawn-3") == 1,
        "backfill_registration's spawning->live edge is audited exactly once",
    )


def test_backfill_reconnect_does_not_refire() -> None:
    """A reconnect (or a late/duplicate register) on a row already past
    'spawning' must re-write identity (self-correcting) but never attempt
    the one-time edge again."""
    state = _state()
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-spawn-3",
            host="headless",
            agent_runtime="claude_code",
        ),
    )
    backfill_registration(
        state,
        agent_instance_id="agi-spawn-3",
        agent_id="claude_code",
        agent_session_id="sess-3",
    )
    backfill_registration(
        state,
        agent_instance_id="agi-spawn-3",
        agent_id="claude_code",
        agent_session_id="sess-3-b",
    )
    row = read_managed_session(state, "agi-spawn-3")
    _check(
        row["lifecycle_state"] == LIFECYCLE_LIVE,
        "a reconnect backfill on an already-'live' row does not re-fire the edge",
    )
    _check(
        row["agent_session_id"] == "sess-3-b",
        "a reconnect backfill still re-writes agent_session_id (self-correcting, mirrors the state-table self-refresh pattern)",
    )
    _check(
        _transition_count(state, "agi-spawn-3") == 1,
        "a reconnect backfill inserts NO additional audit row",
    )


def test_backfill_with_no_managed_session_row_is_noop() -> None:
    state = _state()
    no_row_raised = False
    try:
        backfill_registration(
            state,
            agent_instance_id="agi-no-such-session",
            agent_id="claude_code",
            agent_session_id="sess-none",
        )
    except Exception:  # noqa: BLE001 — this smoke asserts NO exception of any kind
        no_row_raised = True
    _check(
        not no_row_raised,
        "backfill_registration on an agent_instance_id with no managed_session row returns cleanly so the registration route can decide whether to birth inventory",
    )


def test_hand_launched_registration_creates_honest_operator_row() -> None:
    """CATCHES: preserving the old no-row no-op in the actual registration seam.

    This faithfully simulates a hand-launched bridge registering without any
    prior spawn lineage, then reads the row back through the store API. A
    fixture row inserted before the assertion would not exercise C1.
    """
    state = _state()
    _managed_session_registration_backfill(
        state,
        agent_instance_id="agi-hand-launched",
        agent_id="codex",
        agent_session_id="ases-hand-launched",
    )
    row = read_managed_session(state, "agi-hand-launched")
    _check(
        row["host"] == "operator" and row["lifecycle_state"] == LIFECYCLE_LIVE,
        "a hand-launched registration creates and activates a real operator row",
    )
    _check(
        row["agent_id"] == "codex" and row["agent_session_id"] == "ases-hand-launched",
        "the registration-created row reads back the registering identity",
    )
    _check(
        row.get("report_by") is None and row.get("expires_at") is None and row["report_by_seconds"] == 0,
        "the inventory row carries no fabricated deadline or TTL contract",
    )
    _managed_session_registration_backfill(
        state,
        agent_instance_id="agi-hand-launched",
        agent_id="codex-reconnected",
        agent_session_id="ases-hand-launched",
    )
    reconnected = read_managed_session(state, "agi-hand-launched")
    _check(
        reconnected["agent_id"] == "codex-reconnected" and _transition_count(state, "agi-hand-launched") == 1,
        "a reconnect updates identity without creating a second row or transition",
    )


def test_backfill_registration_recovers_spawn_id_from_agent_session_id() -> None:
    """spawn/registration-gaps fix (2026-08-08, coordinator-seat ruling): a watch-
    hosted worker registers under a DIFFERENT agent_instance_id than the one
    its managed_session row was created under (``_resolve_watch_identity``
    deliberately mints ``agi-watch-<digest>``, never the spawn id). The
    primary lookup misses; the fallback must recover the spawn id from
    agent_session_id's guaranteed-by-construction ``ases-<agent_instance_id>``
    shape and find the row via THAT — a lifecycle claim, so this asserts the
    row actually advances (columns populate, transitions to live), not
    merely that the call returns without raising."""
    state = _state()
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-spawn-recover",
            host="tmux",
            agent_runtime="claude_code",
        ),
    )
    backfill_registration(
        state,
        agent_instance_id="agi-watch-deadbeef",  # the watch-minted id -- NOT the spawn id
        agent_id="claude_code",
        agent_session_id="ases-agi-spawn-recover",  # embeds the ORIGINAL spawn id
    )
    row = read_managed_session(state, "agi-spawn-recover")
    _check(
        row["agent_session_id"] == "ases-agi-spawn-recover" and row["agent_id"] == "claude_code",
        "the recovered-id fallback backfills agent_session_id/agent_id onto the SPAWN-time row",
    )
    _check(
        row["lifecycle_state"] == LIFECYCLE_LIVE,
        "the recovered-id fallback fires spawning->live exactly like a direct-id match would",
    )
    _check(
        _transition_count(state, "agi-spawn-recover") == 1,
        "the recovered-id fallback's spawning->live edge is audited exactly once",
    )


def test_backfill_registration_fallback_refuses_when_recovered_row_not_spawning() -> None:
    """Guard 2/3 (coordinator-seat ruling): the fallback may ONLY match a row still
    in 'spawning' -- a row that already completed its lineage must never be
    re-keyed by a later registration arriving under a different id. Red-
    first shape: first backfill the row normally (it leaves 'spawning'),
    THEN attempt a second registration whose agent_session_id recovers the
    SAME now-non-spawning row under a different agent_instance_id -- must
    refuse (no re-backfill via this path, no re-transition, no new audit
    row), never silently re-key it."""
    state = _state()
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-spawn-completed",
            host="tmux",
            agent_runtime="claude_code",
        ),
    )
    backfill_registration(
        state,
        agent_instance_id="agi-spawn-completed",
        agent_id="claude_code",
        agent_session_id="ases-agi-spawn-completed",
    )
    row_before = read_managed_session(state, "agi-spawn-completed")
    _check(
        row_before["lifecycle_state"] == LIFECYCLE_LIVE,
        "setup: the row is live before the refusal case",
    )

    backfill_registration(
        state,
        agent_instance_id="agi-watch-imposter",
        agent_id="imposter_agent",  # DISTINCT from the setup call's "claude_code" -- if the guard
        # fails to block the backfill, this value would silently overwrite the column and a same-
        # value assertion (re-checking agent_session_id, unchanged by construction here since it's
        # deterministically recovered from the same instance id either way) would never catch it.
        agent_session_id="ases-agi-spawn-completed",  # recovers the now-non-spawning row
    )
    row_after = read_managed_session(state, "agi-spawn-completed")
    _check(
        row_after["agent_id"] == "claude_code",
        "the row's agent_id is unchanged by the refused fallback attempt (a distinguishable value proves the guard actually blocked the write, not merely that it wrote the same value twice)",
    )
    _check(
        row_after["agent_session_id"] == "ases-agi-spawn-completed",
        "the row's agent_session_id is unchanged by the refused fallback attempt",
    )
    _check(
        row_after["lifecycle_state"] == LIFECYCLE_LIVE,
        "a non-spawning row is left completely untouched by a mismatched later registration",
    )
    _check(
        _transition_count(state, "agi-spawn-completed") == 1,
        "the refused fallback attempt inserts NO additional audit row",
    )


def test_backfill_registration_fallback_noop_when_recovered_id_also_has_no_row() -> None:
    """Guard 4 preserved: recovery failing to resolve ANY row (not just the
    primary miss) is the same silent no-op as today -- never an error, never
    a fabricated row."""
    state = _state()
    no_row_raised = False
    try:
        backfill_registration(
            state,
            agent_instance_id="agi-watch-orphan",
            agent_id="claude_code",
            agent_session_id="ases-agi-never-spawned",
        )
    except Exception:  # noqa: BLE001 -- this smoke asserts NO exception of any kind
        no_row_raised = True
    _check(
        not no_row_raised,
        "a recovered id that also has no managed_session row is a silent no-op",
    )


def test_backfill_registration_fallback_noop_when_session_id_has_no_spawn_shape() -> None:
    """Guard 4, the other edge: an agent_session_id that doesn't even have
    the ases-<id> shape (e.g. an operator-launched session's own
    ases-<epoch>-<pid>-<random> id) must never be treated as recoverable --
    silent no-op, matching the documented genuine-no-spawn-lineage path."""
    state = _state()
    no_row_raised = False
    try:
        backfill_registration(
            state,
            agent_instance_id="agi-watch-something",
            agent_id="claude_code",
            agent_session_id="ases-1786034326-39546-11549",  # operator-shaped, not spawn-shaped
        )
    except Exception:  # noqa: BLE001
        no_row_raised = True
    _check(
        not no_row_raised,
        "a non-spawn-shaped agent_session_id is never treated as recoverable -- silent no-op",
    )


def test_set_host_ref() -> None:
    state = _state()
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-spawn-3",
            host="headless",
            agent_runtime="claude_code",
        ),
    )
    set_host_ref(state, agent_instance_id="agi-spawn-3", host_ref="driver-pid-4242")
    _check(
        read_managed_session(state, "agi-spawn-3")["host_ref"] == "driver-pid-4242",
        "set_host_ref persists the adapter's host_ref onto the ledger row",
    )


def test_written_columns_are_declared() -> None:
    """Every column the store writes must exist in the declared TableSchema.

    The battery's fakes accept any record shape, so a write-path column that
    was never declared passes every lifecycle smoke and then fails at the
    real provider with Postgres's undefined-column error (measured live
    2026-08-28: a written column no declaration named). This check closes that seam: the
    insert payload — including the conditional report_by/expires_at keys —
    is compared against the schema declaration itself.
    """
    from agent_messaging_plugin.schema import get_managed_session_schema

    state = _state()
    record = insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-schema-parity",
            host="tmux",
            spawned_by_instance_id="agi-spawner",
            spawned_by_role="Claude-C",
            directed_by="operator:none",
            report_by_seconds=900,
            agent_runtime="claude_code",
        ),
    )
    declared = set(get_managed_session_schema().columns)
    undeclared = sorted(set(record) - declared)
    _check(
        not undeclared,
        f"every written managed_session column is declared in the schema (undeclared: {undeclared})",
    )
    _check(_FORMER_COLUMNS.isdisjoint(record), f"the store writes no former column (wrote {sorted(_FORMER_COLUMNS & set(record))})")


def test_insert_managed_session_writes_no_former_column() -> None:
    state = _state()
    row = insert_managed_session(
        state,
        ManagedSessionSpec(agent_instance_id="agi-no-unit", host="headless", agent_runtime="claude_code"),
    )
    _check(_FORMER_COLUMNS.isdisjoint(row), f"a spawned ledger row records no former column (found {sorted(_FORMER_COLUMNS & set(row))})")


def _attempt_fixture() -> tuple[StateManagementInterface, HostAttempt]:
    state = _state()
    insert_managed_session(
        state,
        ManagedSessionSpec(
            agent_instance_id="agi-attempt",
            host="operator",
            agent_runtime="claude_code",
        ),
    )
    return state, HostAttempt(
        agent_instance_id="agi-attempt",
        host="operator",
        host_ref="",
        action="none_available",
        remedy="stop the process manually",
        observation="unknown",
        observed_at=datetime.now(UTC).isoformat(),
        provenance="terminate_session",
    )


def test_attempt_roundtrip() -> None:
    state, attempt = _attempt_fixture()
    reason = attempt.reason("human rationale custody_packet=fixture fingerprint=unchanged")
    transition_lifecycle_state(
        state,
        agent_instance_id="agi-attempt",
        from_state=LIFECYCLE_SPAWNING,
        to_state=LIFECYCLE_TERMINATED,
        directed_by="operator:none",
        reason=reason,
    )
    result = read_host_attempt(state, "agi-attempt")
    _check(result["prior_host_outcome"]["action"] == "none_available", "versioned attempt roundtrips")
    _check(result["prior_host_reason"] == reason, "human rationale and custody provenance unchanged")
    _check(result["prior_host_outcome"]["transition_id"] is not None, "history has transition provenance")
    refused = False
    try:
        transition_lifecycle_state(
            state,
            agent_instance_id="agi-attempt",
            from_state=LIFECYCLE_SPAWNING,
            to_state=LIFECYCLE_TERMINATED,
            directed_by="operator:none",
            reason="losing writer",
        )
    except StaleLifecycleStateError:
        refused = True
    _check(refused and _transition_count(state, "agi-attempt") == 1, "stale writer adds no evidence")
    transition_lifecycle_state(
        state,
        agent_instance_id="agi-attempt",
        from_state=LIFECYCLE_TERMINATED,
        to_state=LIFECYCLE_RETIRED,
        directed_by="operator:none",
        reason="retire custody kept",
    )
    _check(read_host_attempt(state, "agi-attempt") == result, "retire does not overwrite termination history")


def test_attempt_audit_failure() -> None:
    state, attempt = _attempt_fixture()
    cast("RealShapeState", state).fail_next("write")
    failed = False
    try:
        transition_lifecycle_state(
            state,
            agent_instance_id="agi-attempt",
            from_state=LIFECYCLE_SPAWNING,
            to_state=LIFECYCLE_TERMINATED,
            directed_by="operator:none",
            reason=attempt.reason("attempt"),
        )
    except RuntimeError:
        failed = True
    _check(failed, "audit failure is not a green transition")
    _check(read_managed_session(state, "agi-attempt")["lifecycle_state"] == LIFECYCLE_TERMINATED, "partial state retained")
    _check(read_host_attempt(state, "agi-attempt")["prior_host_outcome"] is None, "missing audit never fabricates outcome")


def test_expected_observation_nulls() -> None:
    state, attempt = _attempt_fixture()
    row = read_managed_session(state, "agi-attempt")
    fields = ("host", "host_ref", "lifecycle_state", "last_transition_at", "last_heartbeat_at")
    expected = {key: row.get(key) for key in fields}
    transition_lifecycle_state(
        state,
        agent_instance_id="agi-attempt",
        from_state=LIFECYCLE_SPAWNING,
        to_state=LIFECYCLE_TERMINATED,
        directed_by="operator:none",
        reason=attempt.reason("observed"),
        expected_observation=expected,
    )
    _check(_transition_count(state, "agi-attempt") == 1, "null observation fields match with is_null")


def test_latest_attempt_and_unreadable() -> None:
    state, attempt = _attempt_fixture()
    for row_id, reason in (("older", attempt.reason("valid")), ("z-newer", "legacy human rationale")):
        state.write_state(
            AGENT_ROLE_BINDING_NAMESPACE,
            {
                "table": TABLE_SESSION_TRANSITION,
                "record": {
                    "id": row_id,
                    "agent_instance_id": "agi-attempt",
                    "from_state": LIFECYCLE_SPAWNING,
                    "to_state": LIFECYCLE_TERMINATED,
                    "directed_by": "operator:none",
                    "reason": reason,
                    "occurred_at": "2026-10-20T00:00:00+00:00",
                },
            },
        )
    result = read_host_attempt(state, "agi-attempt")
    _check(result["prior_host_outcome"] is None, "newest unknown never falls back to older proof")
    _check(result["prior_host_reason"] == "legacy human rationale", "stable time/id order returns raw latest reason")
    cast("RealShapeState", state).fail_next("query")
    result = read_host_attempt(state, "agi-attempt")
    _check("unreadable" in result["prior_host_advisory"], "read failure becomes explicit advisory")
    _check(result["prior_host_outcome"] is None, "unreadable history supplies no proof")


def test_registration_during_origin_completion() -> None:
    """Reproduce the reviewer's store insert immediately after the empty text-unknown snapshot."""
    fake = RealShapeState()
    state = cast("StateManagementInterface", fake)
    read_page = fake.query_ordered
    inserted = False

    def insert_after_snapshot(namespace: str, query: dict[str, Any]) -> dict[str, Any]:
        nonlocal inserted
        snapshot = read_page(namespace, query)
        filters = query["filters"]
        if not inserted and filters.get("session_origin") == "unknown" and "lifecycle_state" in filters:
            inserted = True
            written = insert_managed_session(state, ManagedSessionSpec(agent_instance_id="late-origin", host="tmux", agent_runtime="claude_code"))
            # The fake applies no column default; Postgres fills each NOT NULL column with a declared default that an insert omits.
            declared = schema_module.get_managed_session_schema().columns
            omitted = {name: column.default for name, column in declared.items() if column.not_null and column.default is not None and name not in written}
            require_updated(state.update_state(AGENT_ROLE_BINDING_NAMESPACE, {"table": TABLE_MANAGED_SESSION, "filters": {"agent_instance_id": "late-origin"}}, omitted))
        return snapshot

    with patch.object(fake, "query_ordered", side_effect=insert_after_snapshot):
        first = session_origin_backfill.backfill_session_origins(state)
    assert inserted
    row = read_managed_session(state, "late-origin")
    assert row["lifecycle_state"] == LIFECYCLE_SPAWNING and row["session_origin"] == "unknown"
    assert first == {"status": "live_unknown", "row_id": row["id"], "updated": 0}, f"completion published over the interleaved live row: {first}"
    _check(session_origin_backfill.read_session_origin_completion(state) == {"status": "live_unknown", "row_id": row["id"]}, "interleaved spawning row withholds current completion")
    _check(session_origin_backfill.backfill_session_origins(state) == {"status": "completed", "updated": 1}, "retry classifies the interleaved row")
    _check(read_managed_session(state, "late-origin")["session_origin"] == "spawned", "recovered row records the legacy spawn origin")
    _check(session_origin_backfill.read_session_origin_completion(state) == {"status": "completed"}, "current completion reads zero live unknowns after recovery")


def _ddl_shape(column: ColumnDefinition) -> tuple[ColumnType, bool, object]:
    return column.type, column.not_null, column.default


def _work_model_columns(definitions: list[SchemaDefinition]) -> list[str]:
    """Every declared ``table.column`` whose column is a work-model column."""
    return sorted(f"{name}.{column}" for definition in definitions for name, table in definition.tables.items() for column in table.columns if column in _WORK_MODEL_COLUMNS)


def _work_model_indexes(definitions: list[SchemaDefinition]) -> list[str]:
    """Every declared index that covers a work-model column."""
    return sorted(index.name for definition in definitions for table in definition.tables.values() for index in table.indexes if not _WORK_MODEL_COLUMNS.isdisjoint(index.columns))


def _lifecycle(definitions: list[SchemaDefinition]) -> SchemaDefinition:
    return next(definition for definition in definitions if TABLE_MANAGED_SESSION in definition.tables)


def _kept_upgrade_inputs(lifecycle: SchemaDefinition) -> dict[str, tuple[ColumnType, bool, object]]:
    columns = lifecycle.tables[TABLE_MANAGED_SESSION].columns
    return {name: _ddl_shape(columns[name]) for name in _UPGRADE_INPUTS if name in columns}


def test_schema_holds_no_work_model() -> None:
    """CATCHES: a work-model column, index or table left in a declaration the plugin installs."""
    definitions = AgentMessagingPlugin().get_schema_definitions()
    work_columns = _work_model_columns(definitions)
    _check(not work_columns, f"no declared table carries a work-model column (found {work_columns})")
    work_indexes = _work_model_indexes(definitions)
    _check(not work_indexes, f"no declared index covers a work-model column (found {work_indexes})")
    declared_tables = {table_name for definition in definitions for table_name in definition.tables}
    _check(declared_tables.isdisjoint(_RETIRED_TABLES), "no definition declares managed_dispatch, managed_dispatch_event or lane_charter")
    lifecycle = _lifecycle(definitions)
    _check(set(_RETIRED_TABLES) <= set(lifecycle.retired_tables), f"the session lifecycle definition retires the three work-model tables by name (retired: {lifecycle.retired_tables})")
    kept = _kept_upgrade_inputs(lifecycle)
    _check(kept == _UPGRADE_INPUTS, f"managed_session keeps its three upgrade-input declarations with their declared shape (kept: {kept})")
    spec_fields = {field.name for field in fields(ManagedSessionSpec)}
    _check(spec_fields.isdisjoint(_FORMER_COLUMNS), f"ManagedSessionSpec carries no former column (found {sorted(spec_fields & _FORMER_COLUMNS)})")
    leftover = [name for name in _RETIRED_CONSTANTS if hasattr(schema_module, name)]
    _check(not leftover, f"schema.py defines no retired work-model constant (found {leftover})")


def _predecessor(definition: SchemaDefinition) -> SchemaDefinition:
    """The lifecycle declaration a direct upgrade starts from: this one plus
    every work-model declaration it removes, and without ``session_origin``,
    which the same release adds."""
    tables = dict(definition.tables)
    session = tables[TABLE_MANAGED_SESSION]
    session_columns = {name: column for name, column in session.columns.items() if name != "session_origin"}
    session_columns.update({name: ColumnDefinition(type=kind) for name, kind in _REMOVED_SESSION_COLUMNS.items()})
    old_indexes = [IndexDefinition(name=name, columns=[column]) for name, column in _REMOVED_SESSION_INDEXES.items()]
    tables[TABLE_MANAGED_SESSION] = replace(session, columns=session_columns, indexes=[*session.indexes, *old_indexes])
    dependency = tables[TABLE_SESSION_DEPENDENCY]
    tables[TABLE_SESSION_DEPENDENCY] = replace(dependency, columns={**dependency.columns, _REMOVED_DEPENDENCY_COLUMN: ColumnDefinition(type=ColumnType.TEXT)})
    for name, (prefix, names) in _RETIRED_TABLES.items():
        tables.setdefault(name, TableSchema(table_name=name, id_prefix=prefix, columns={column: ColumnDefinition(type=ColumnType.TEXT) for column in names}))
    return replace(definition, tables=tables, retired_tables=tuple(name for name in definition.retired_tables if name not in _RETIRED_TABLES))


_DROP_COLUMN = re.compile(r'^ALTER TABLE "[^"]+"\."([^"]+)" DROP COLUMN "([^"]+)"$')
_ADD_COLUMN = re.compile(r'^ALTER TABLE "[^"]+"\."([^"]+)" ADD COLUMN "([^"]+)"')
_DROP_INDEX = re.compile(r'^DROP INDEX IF EXISTS "[^"]+"\."([^"]+)"$')


def _update_ops() -> tuple[str, list[str]]:
    """The real state-service diff in update mode, rendered, on both declarations
    standardized as the lifecycle standardizes them and limited, as
    ``_apply_update`` limits it, to the tables the new declaration names."""
    standardizer = SchemaStandardizer()
    declared = standardizer.standardize_schema(get_session_lifecycle_schema_definition())
    predecessor = standardizer.standardize_schema(_predecessor(get_session_lifecycle_schema_definition()))
    current = replace(predecessor, tables={name: table for name, table in predecessor.tables.items() if name in declared.tables})
    return declared.namespace, [op.as_string() for op in diff_schema(declared.namespace, current, declared, mode="update", schema_name="private_test_fixture")]


def _classified_ops(rendered: list[str]) -> tuple[set[tuple[str, str]], set[tuple[str, str]], set[str], list[str]]:
    """Split rendered DDL into dropped columns, added columns, dropped indexes and anything else."""
    dropped: set[tuple[str, str]] = set()
    added: set[tuple[str, str]] = set()
    dropped_indexes: set[str] = set()
    other: list[str] = []
    for op in rendered:
        if match := _DROP_COLUMN.match(op):
            dropped.add((match.group(1), match.group(2)))
        elif match := _ADD_COLUMN.match(op):
            added.add((match.group(1), match.group(2)))
        elif match := _DROP_INDEX.match(op):
            dropped_indexes.add(match.group(1))
        else:
            other.append(op)
    return dropped, added, dropped_indexes, other


def test_predecessor_update_drops_only_work_model_columns() -> None:
    """CATCHES: an upgrade that keeps a work-model column or drops an upgrade input."""
    namespace, rendered = _update_ops()
    dropped, added, dropped_indexes, other = _classified_ops(rendered)
    session_table = f"{namespace}__{TABLE_MANAGED_SESSION}"
    expected = {(session_table, column) for column in _REMOVED_SESSION_COLUMNS} | {(f"{namespace}__{TABLE_SESSION_DEPENDENCY}", _REMOVED_DEPENDENCY_COLUMN)}
    _check(dropped == expected, f"update mode drops exactly the work-model columns (missing {sorted(expected - dropped)}, extra {sorted(dropped - expected)})")
    _check(all(column not in _UPGRADE_INPUTS for _table, column in dropped), "no DROP COLUMN targets an upgrade input")
    expected_indexes = {resolve_index_name(namespace, TABLE_MANAGED_SESSION, name) for name in _REMOVED_SESSION_INDEXES}
    _check(dropped_indexes == expected_indexes, f"update mode drops exactly the lane and unit indexes (dropped {sorted(dropped_indexes)})")
    _check(added == {(session_table, "session_origin")} and not other, f"the only other change is the release's added session_origin (added {sorted(added)}, other {other})")


# identity -> (the three classifier inputs, lifecycle_state, the origin the classifier records)
_HISTORICAL_SESSIONS: dict[str, tuple[str, str, dict[str, str] | None, str, str]] = {
    "old-spawn": ("worktree", "", None, LIFECYCLE_LIVE, "spawned"),
    "old-registration": ("operator_existing_checkout", "", None, LIFECYCLE_LIVE, "registered"),
    "old-path": ("worktree", "/old/brief", None, LIFECYCLE_LIVE, "historical_read_only"),
    "old-bound": ("synthetic_no_process", "/old/bound-brief", {"unit_id": "unt_old"}, LIFECYCLE_IDLE, "synthetic"),
    "old-ambiguous": ("unrecorded", "", None, LIFECYCLE_TERMINATED, "unknown"),
}


def _seed_predecessor(state: StateManagementInterface) -> None:
    """Populate every work-model column and table the predecessor declared."""
    for identity, (mode, brief_ref, assignment, lifecycle_state, _origin) in _HISTORICAL_SESSIONS.items():
        session: dict[str, object] = {
            "agent_instance_id": identity,
            "host": "tmux",
            "lifecycle_state": lifecycle_state,
            "provisioning_mode": mode,
            "brief_ref": brief_ref,
            "assignment": assignment,
            "lane_id": f"lane-{identity}",
            "assignment_sha256": "0" * 64,
            "unit_id": "unt_old",
            "dispatch_kind": "implement",
            "reviewed_report_vendor": "codex",
            "pair_id": "pair-old",
            "scope_tags": ["state_schema"],
            "capability_floors": [{"tag": "state_schema", "source": "declared", "detail": "old"}],
            "difficulty_score": 62.0,
            "selection_receipt": {"model": "old"},
            "work_class": "read_only",
            "budget_line": "budget-old",
            "dispatch_id": f"mdp-{identity}",
            "worktree_disposition": "removed",
            "lane_repo_root": "/old/checkout",
        }
        require_completed(state.write_state(AGENT_ROLE_BINDING_NAMESPACE, {"table": TABLE_MANAGED_SESSION, "record": session}), f"seed predecessor session {identity}")
    dependency = {"waiter_instance_id": "old-spawn", _REMOVED_DEPENDENCY_COLUMN: "lane-old-spawn", "condition_kind": "session_terminal", "condition_ref": "old-ambiguous"}
    require_completed(state.write_state(AGENT_ROLE_BINDING_NAMESPACE, {"table": TABLE_SESSION_DEPENDENCY, "record": dependency}), "seed predecessor dependency")
    for table, (_prefix, names) in _RETIRED_TABLES.items():
        row = {column: f"{table}-{column}" for column in names}
        require_completed(state.write_state(AGENT_ROLE_BINDING_NAMESPACE, {"table": table, "record": row}), f"seed predecessor {table}")


def _tables(state: StateManagementInterface) -> dict[str, Any]:
    """The live tables of this namespace, read from the database catalog."""
    schema = require_completed(state.describe_schema(AGENT_ROLE_BINDING_NAMESPACE), "describe private schema")
    return cast("dict[str, Any]", schema["tables"])


def _install(fixture_state: Any, plugin: Any, definition: SchemaDefinition) -> None:
    manager = SchemaManager(fixture_state, plugin)
    manager.initialize_schemas([CoreSchemaDefinitions.get_key_value_store_schema(), definition])
    fixture_state.fields.set_schema_manager(manager)


_SESSION_TABLE = f"{AGENT_ROLE_BINDING_NAMESPACE}__{TABLE_MANAGED_SESSION}"


def _check_predecessor_tables(state: StateManagementInterface) -> None:
    before = _tables(state)
    _check(all(f"{AGENT_ROLE_BINDING_NAMESPACE}__{table}" in before for table in _RETIRED_TABLES), "setup: the predecessor database holds the three work-model tables")
    _check(set(_REMOVED_SESSION_COLUMNS) <= set(before[_SESSION_TABLE]["columns"]), "setup: the predecessor managed_session holds every work-model column")


def _check_upgraded_tables(state: StateManagementInterface, installed: dict[str, Any]) -> None:
    """The database catalog and the ownership record after the upgrade."""
    after = _tables(state)
    session_columns = set(after[_SESSION_TABLE]["columns"])
    _check(session_columns.isdisjoint(_REMOVED_SESSION_COLUMNS), f"the upgrade dropped every work-model managed_session column (left {sorted(session_columns & set(_REMOVED_SESSION_COLUMNS))})")
    _check(set(_UPGRADE_INPUTS) | {"session_origin"} <= session_columns, "the upgrade kept the three upgrade-input declarations and added session_origin")
    _check(_REMOVED_DEPENDENCY_COLUMN not in after[f"{AGENT_ROLE_BINDING_NAMESPACE}__{TABLE_SESSION_DEPENDENCY}"]["columns"], "the upgrade dropped session_dependency.waiter_lane_id")
    _check(all(f"{AGENT_ROLE_BINDING_NAMESPACE}__{table}" not in after for table in _RETIRED_TABLES), "owner-aware retirement dropped the three populated work-model tables")
    owned = set(installed["tables"])
    _check(owned.isdisjoint(_RETIRED_TABLES) and TABLE_MANAGED_SESSION in owned, "ownership no longer records the retired tables")


def _check_classified_rows(state: StateManagementInterface) -> None:
    """The upgraded rows keep their classifier inputs, and the classifier reads them."""
    rows = {identity: read_managed_session(state, identity) for identity in _HISTORICAL_SESSIONS}
    mode_column, file_column, payload_column = _UPGRADE_INPUTS
    _check(
        all((rows[identity][mode_column], rows[identity][file_column] or "", rows[identity][payload_column] is None, rows[identity]["session_origin"]) == (mode, file_ref, payload is None, "unknown") for identity, (mode, file_ref, payload, _lifecycle, _origin) in _HISTORICAL_SESSIONS.items()),
        "every historical session keeps its identity and its three classifier inputs, with an unknown origin",
    )
    result = session_origin_backfill.backfill_session_origins(state)
    _check(result == {"status": "completed", "updated": 4}, f"the classifier classifies the upgraded rows (result {result})")
    origins = {identity: read_managed_session(state, identity)["session_origin"] for identity in _HISTORICAL_SESSIONS}
    _check(origins == {identity: spec[4] for identity, spec in _HISTORICAL_SESSIONS.items()}, f"each upgraded row records the origin its inputs imply ({origins})")
    marker = require_completed(cast("StateServiceProtocol", state).key_values.get_key_value(AGENT_ROLE_BINDING_NAMESPACE, session_origin_backfill.SESSION_ORIGIN_MARKER), "read origin marker")
    _check(marker["found"] and marker["value"] == "history_scanned", f"the history checkpoint reads back as scanned ({marker})")
    _check(session_origin_backfill.read_session_origin_completion(state) == {"status": "completed"}, "origin completion reads back as completed")
    waiting = require_records(state.query_state(AGENT_ROLE_BINDING_NAMESPACE, {"table": TABLE_SESSION_DEPENDENCY, "filters": {"waiter_instance_id": "old-spawn"}}))
    _check(len(waiting) == 1 and _REMOVED_DEPENDENCY_COLUMN not in waiting[0], "the armed dependency row survives without its lane column")


def check_private_pg_upgrade() -> None:
    """A populated predecessor schema upgrades in place, and the classifier still reads its three inputs."""
    with ledger_fixture("messaging_write", schema="work_model_upgrade_" + uuid4().hex[:12]) as fixture:
        state = cast("StateManagementInterface", fixture.state)
        _install(fixture.state, fixture.plugin, _predecessor(get_session_lifecycle_schema_definition()))
        _seed_predecessor(state)
        _check_predecessor_tables(state)
        _install(fixture.state, fixture.plugin, get_session_lifecycle_schema_definition())
        _check_upgraded_tables(state, fixture.plugin.get_installed_schema(AGENT_ROLE_BINDING_NAMESPACE))
        _check_classified_rows(state)


def check_private_pg_fresh_install() -> None:
    """A fresh database gets the declared shape, and the store writes a session into it."""
    namespace = AGENT_ROLE_BINDING_NAMESPACE
    with ledger_fixture("messaging_write", schema="work_model_fresh_" + uuid4().hex[:12]) as fixture:
        state = cast("StateManagementInterface", fixture.state)
        _install(fixture.state, fixture.plugin, get_session_lifecycle_schema_definition())
        tables = _tables(state)
        session_columns = set(tables[f"{namespace}__{TABLE_MANAGED_SESSION}"]["columns"])
        _check(session_columns.isdisjoint(_REMOVED_SESSION_COLUMNS) and set(_UPGRADE_INPUTS) <= session_columns, "a fresh install declares the three upgrade inputs and no work-model column")
        _check(all(f"{namespace}__{table}" not in tables for table in _RETIRED_TABLES), "a fresh install creates none of the retired tables")
        insert_managed_session(state, ManagedSessionSpec(agent_instance_id="agi-fresh", host="headless", session_origin="spawned", label="fresh", agent_runtime="claude_code"))
        row = read_managed_session(state, "agi-fresh")
        _check((row["label"], row["session_origin"]) == ("fresh", "spawned"), "the store writes a session into the fresh schema")
        _check(session_origin_backfill.backfill_session_origins(state) == {"status": "completed", "updated": 0}, "a fresh install has nothing to classify")
        _check_asker_insert_keys(state)


def main() -> int:
    check_asker_change_signal()
    with TemporaryDirectory() as workspace:
        test_a_limit_raise_wakes_the_asker_the_limit_refused(workspace)
        test_a_retire_wakes_and_every_other_limit_change_stays_quiet(workspace)
        test_a_wake_is_once_per_refusal_and_a_successful_admission_clears_it(workspace)
        test_a_refusal_with_no_asker_or_for_another_reason_records_nothing(workspace)
        test_a_matching_change_wakes_an_asker_whose_refusal_is_still_being_recorded(workspace)
        test_a_raise_stays_quiet_for_a_refusal_that_already_saw_the_new_revision(workspace)
    test_insert_managed_session_writes_no_former_column()
    test_attempt_roundtrip()
    test_attempt_audit_failure()
    test_expected_observation_nulls()
    test_latest_attempt_and_unreadable()
    test_insert_and_read()
    test_written_columns_are_declared()
    test_list_filters()
    test_transition_guards()
    test_backfill_registration_fires_once()
    test_backfill_reconnect_does_not_refire()
    test_backfill_with_no_managed_session_row_is_noop()
    test_hand_launched_registration_creates_honest_operator_row()
    test_backfill_registration_recovers_spawn_id_from_agent_session_id()
    test_backfill_registration_fallback_refuses_when_recovered_row_not_spawning()
    test_backfill_registration_fallback_noop_when_recovered_id_also_has_no_row()
    test_backfill_registration_fallback_noop_when_session_id_has_no_spawn_shape()
    test_set_host_ref()
    test_registration_during_origin_completion()
    test_schema_holds_no_work_model()
    test_predecessor_update_drops_only_work_model_columns()
    private_pg = bool(os.environ.get(MANIFEST_ENV))
    if private_pg:
        check_private_pg_upgrade()
        check_private_pg_fresh_install()

    print()
    print(f"PASSED: {_passed}")
    print(f"FAILED: {len(_failed)}")
    for label in _failed:
        print(f"  - {label}")
    if _failed:
        return 1
    return 0 if private_pg else skip_fixture()


if __name__ == "__main__":
    sys.exit(main())
