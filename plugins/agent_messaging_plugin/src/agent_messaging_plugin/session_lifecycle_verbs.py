"""Fleet session-management Phase B, D1 (§4) — the L1 verb bodies:
``spawn_session``, ``list_sessions``, ``session_status``, ``clear_session``,
``compact_session``, ``drive_session``, ``terminate_session``,
``retire_session``, ``report_alive``. Pure functions over
:mod:`session_lifecycle_store` + :mod:`session_hosts` (+ role-binding lookups
for the fill-never-mint validation) — the ``@platform_process`` wiring in
``plugin.py`` is a thin transport shim, mirroring the ``role_claim.py`` /
``plugin.py`` split.

``clear_session``/``compact_session`` (AMEND 5b) and ``drive_session`` (D2
window, rotation-boundary rider ruling 2026-08-04) ride the host driver's
driver channel — fire-and-forget (send the text, do not await the resulting
turn). ``clear_session(park=True)`` additionally drives
``live/idle/overdue -> parked`` (§3.2 matrix, L3 rule 2, steward direction) —
the ONLY writer of that edge; ``compact_session`` never parks;
``drive_session`` is the §3.2 ``parked -> live`` writer ("new dispatch through
the driver channel"). All three share ``_resolve_driver_channel`` for the
``unsupported_on_host`` refusal (hosts with no driver channel, e.g.
``host='operator'``) — a config/mechanism gap, never a silent degradation.

The platform sweep lives in ``session_sweep.py`` (an ``on_tick`` rider, not a
verb) — this module provides the primitives it calls
(``transition_lifecycle_state``, the managed_session reads).
``retire_session`` composes ``terminate_session``.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Final, Literal, Never

from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE
from ananta.llm.agent_messaging.state_results import StateOperationError, require_records

from . import session_limits
from .asker_change_signal import asker_change_signal, is_asker_name
from .model_capability_store import CatalogError
from .model_cell_enablement import decision as cell_decision
from .model_cell_enablement import read_policy as read_cell_policy
from .model_cell_enablement import rule_words
from .runtime_capabilities import TURN_END_WORK_REPORT_CAPABILITY
from .schema import (
    LIFECYCLE_RETIRED,
    LIFECYCLE_SPAWNING,
    LIFECYCLE_TERMINATED,
    SESSION_HOST_HEADLESS,
    SESSION_HOST_TMUX,
    SESSION_VISIBILITY_HEADLESS,
    SESSION_VISIBILITY_VISIBLE,
    TABLE_MODEL_CAPABILITY_CELL,
)
from .session_end_reason import FAILED, end_reason_of
from .session_hosts import (
    QUALIFICATION_HOST,
    AcceptedTurnRecordingHost,
    AgentRuntimeNotSupportedError,
    DriverChannelSendError,
    HostCannotSpawnError,
    HostMechanismMissingError,
    HostNotDeclaredError,
    resolve_host_driver,
    runtime_capability,
)
from .session_input_state import NEEDS_INPUT_SINCE, needs_input_of
from .session_lifecycle_store import (
    _OBSERVATION_FIELDS,  # pyright: ignore[reportPrivateUsage]  # noqa: PLC2701
    ManagedSessionSpec,
    SessionNotFoundError,
    insert_managed_session,
    list_managed_sessions,
    persist_first_turn_evidence,
    read_managed_session,
    set_host_ref,
    transition_lifecycle_state,
)
from .session_lifecycle_store import (  # noqa: F401
    DEFAULT_REPORT_BY_SECONDS as DEFAULT_REPORT_BY_SECONDS,
)
from .session_limits import LIVE_STATES, _read_room_and_rows  # pyright: ignore[reportPrivateUsage]  # noqa: PLC2701
from .session_list import (
    LIST_SESSIONS_DEFAULT_LIMIT,
    SessionListError,
    list_session_rows,
)
from .session_list import LIST_SESSIONS_MAX_LIMIT as LIST_SESSIONS_MAX_LIMIT  # noqa: F401
from .session_role_claim_store import (
    delete_session_role_claim_if_still_holds,
    read_session_role_claim,
)
from .spawn_provider_env import provider_env_host_spec, refuse_unapplied_provider_env
from .tmux_launch_fault import fault_text
from .verb_errors import VerbError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from ananta.interfaces.state_management_interface import StateManagementInterface

    from .session_hosts import HostDriver

logger = logging.getLogger(__name__)

_START_CLAIM = Lock()
_MAX_ROOM_RECHECKS = 3
_TERMINAL_STATES = frozenset({LIFECYCLE_TERMINATED, LIFECYCLE_RETIRED})

# A spawned session's first turn is the caller's own text, delivered verbatim.
FIRST_TURN_SOURCE_FIRST_MESSAGE: Final = "first_message"


class StartRefusal(VerbError):  # noqa: N818 -- the start admission contract names this refusal type
    """Readable supply ruled out the requested start."""

    def __init__(self, code: str, message: str, data: dict[str, Any]) -> None:
        super().__init__(code, message)
        self.data = data


@dataclass(frozen=True, slots=True)
class SpawnSessionRequest:
    """One session start, described by the solet's own concepts only: the
    runtime, model and effort, a workspace directory, the first message,
    permissions and an opaque label. An empty text field is the transport
    representation of an omitted argument; admission refuses the ones a start
    cannot do without."""

    # Exact peer-registry agent_id vocabulary.  Kept orthogonal to ``host``:
    # claude_code/codex select the worker runtime; headless/tmux/operator
    # select the hosting topology.
    agent_runtime: str
    model: str = ""
    effort: str = ""
    # The caller's existing directory, used verbatim as the host's working
    # directory; nothing is created in it.
    workspace: str = ""
    # Delivered byte for byte as the session's first turn.
    first_message: str = ""
    # Opaque caller text, stored and reported, never parsed.
    label: str = ""
    # Plain text naming who is asking and the kind of work. It is recorded with the
    # session and never parsed, and it grants nothing.
    asker: str = ""
    kind: str = ""
    host: str | None = None
    visibility: str = ""
    # The name the session answers to on its own machine. Empty defaults to the
    # label when one is given, else the instance id.
    local_name: str = ""
    report_by_seconds: int = 0
    # Lineage only: the spawning session's instance id when the call carries one.
    spawned_by_instance_id: str = ""
    # Server-built provenance string from the call context, never caller-supplied.
    directed_by: str = ""
    # The headless driver's spawn-time PreToolUse allowlist, --permission-mode
    # value and declared fleet transport. For allowed_tools ``None`` means omitted
    # ("let the policy resolver fill it") and an explicit empty tuple means no
    # tool allowed; the other two fields treat empty as omitted.
    allowed_tools: tuple[str, ...] | None = None
    permission_mode: str = ""
    transport: str = ""
    # AskUserQuestion default-deny (operator ruling 2026-08-14): per-spawn escape
    # hatch; only the tmux driver reads it.
    allow_askuserquestion: bool = False
    # Per-spawn Claude provider overlay, carried ONLY on this bounded request
    # and on the host spawn spec: never written to the ledger row or any
    # record, because it may carry credentials. The host rule that accepts or
    # refuses it lives in spawn_provider_env.
    provider_env: dict[str, str] = field(default_factory=dict)
    # W4A item 3 (#8 §43.1): proceed even though the host's preflight can prove
    # the worker's hooks will not run. Default off — running degraded is a
    # stated choice, recorded on the ledger row and logged loudly.
    degraded_hooks_acknowledged: bool = False
    supplier_workspace: Path | None = None
    ends_when_done: bool = False


_VISIBLE_HOSTS: Final[frozenset[str]] = frozenset({SESSION_HOST_TMUX})
_HEADLESS_HOSTS: Final[frozenset[str]] = frozenset({SESSION_HOST_HEADLESS})


def _require_visibility_matches_host(visibility: str, resolved_host: str) -> None:
    """Refuse a descriptive visibility label that disagrees with the host.

    ``visible`` is the persisted visibility vocabulary and means a tmux-hosted
    worker. ``tmux`` is accepted as the explicit spelling used by callers of
    the spawn API. An omitted visibility has no asserted topology to check.
    """
    if resolved_host not in _VISIBLE_HOSTS | _HEADLESS_HOSTS:
        return
    expected_hosts = {
        SESSION_VISIBILITY_VISIBLE: _VISIBLE_HOSTS,
        "tmux": _VISIBLE_HOSTS,
        SESSION_VISIBILITY_HEADLESS: _HEADLESS_HOSTS,
    }.get(visibility)
    if expected_hosts is not None and resolved_host in expected_hosts:
        return
    if not visibility:
        return
    expected = " or ".join(sorted(expected_hosts)) if expected_hosts else "a declared visibility"
    raise VerbError(
        "visibility_host_mismatch",
        f"visibility {visibility!r} requires {expected}; resolved host is {resolved_host!r}.",
    )


@dataclass(frozen=True, slots=True)
class DispatchActor:
    """Server-derived caller identity used for lane-custody authorization.

    The public process adapter builds this from an OAuth principal or a
    server-stamped local bridge identity, then verifies its live peer binding.
    Caller parameters never construct this type. The custody verbs still
    re-check the durable role binding at act time.
    """

    agent_instance_id: str
    agent_session_id: str
    authority_source: Literal["oauth_principal", "live_peer_binding"]


_RETIRE_CAPTURE_FIELDS: Final = frozenset({"disposition", "rationale", "predecessor_packet_id"})


def _release_retiring_session_role_claim(  # pyright: ignore[reportUnusedFunction]
    state: StateManagementInterface,
    row: Mapping[str, object],
) -> None:
    """Best-effort cardinality cleanup after the host has reached terminal state."""
    session_id = str(row.get("agent_session_id") or "")
    if not session_id:
        return
    claim_row = read_session_role_claim(state, session_id)
    if claim_row is None:
        return
    delete_session_role_claim_if_still_holds(
        state,
        agent_session_id=session_id,
        expected_held_role=str(claim_row.get("held_role") or ""),
    )


def _resolve_spawn_host(req: SpawnSessionRequest) -> tuple[HostDriver, str]:
    """Resolve and policy-check a requested host before allocating a worker identity."""
    try:
        driver, resolved_host = resolve_host_driver(req.host, req.agent_runtime)
    except AgentRuntimeNotSupportedError as exc:
        raise VerbError("agent_runtime_unsupported", str(exc)) from exc
    except HostNotDeclaredError as exc:
        raise VerbError("host_not_declared", str(exc)) from exc
    except HostMechanismMissingError as exc:
        raise VerbError("host_mechanism_missing", exc.remedy) from exc
    _require_visibility_matches_host(req.visibility, resolved_host)
    refuse_unapplied_provider_env(req, resolved_host)
    return driver, resolved_host


def _decide_model_cell(state: StateManagementInterface, req: SpawnSessionRequest) -> tuple[str, list[str]]:
    """Apply the global model rules and report an unknown or unreadable policy."""
    cell_key = f"({req.agent_runtime}, {req.model}, {req.effort})"
    try:
        rows = require_records(
            state.query_ordered(
                AGENT_ROLE_BINDING_NAMESPACE,
                {
                    "table": TABLE_MODEL_CAPABILITY_CELL,
                    "filters": {"runtime": req.agent_runtime, "model": req.model, "effort": req.effort},
                    "order_by": [["updated_at", "desc"], ["id", "desc"]],
                    "limit": 1,
                },
            ),
        )
        if not rows:
            return "cell_unknown", [f"model_cell_unknown: {cell_key} is not in the model capability catalog, so no cell rule decides it; the session starts."]
        policy = read_cell_policy(state)
    except (CatalogError, StateOperationError) as exc:
        return "policy_unread", [f"model_cell_policy_unreadable: {fault_text(exc)}; the session starts."]
    enabled, provenance = cell_decision(policy, rows[0])
    if enabled:
        return provenance, []
    rule = next(rule for rule in policy.rules if rule.id == provenance)
    data: dict[str, Any] = {
        "reason": "model_off",
        "rule": rule.id,
        "kind": rule.kind,
        "words": rule.words,
        "cell": {"runtime": req.agent_runtime, "model": req.model, "effort": req.effort},
        "pass_condition": "The effective global model policy enables this cell.",
        "change_with": "set_model_cells_enabled",
        "read_with": "read_model_cell_policy",
    }
    if rule.words is None:
        try:
            data["words"] = rule_words(state, (rule,)).get(rule.id)
        except StateOperationError:
            data["advisories"] = [
                {
                    "code": "model_cell_policy_unreadable",
                    "message": f"The wording lookup failed for model cell rule {rule.id}.",
                },
            ]
    raise StartRefusal(
        "model_off",
        f"Model cell {cell_key} is turned off by {rule.id}; change the rule with set_model_cells_enabled.",
        data,
    )


def _host_snapshot(row: Mapping[str, Any]) -> dict[str, object]:
    return {field: row.get(field) for field in _OBSERVATION_FIELDS}


@dataclass(slots=True)
class _RoomRechecks:
    checked: dict[str, tuple[dict[str, object], str | None]] = field(default_factory=dict)
    attempts: int = 0

    def observation(self, instance: str, row: Mapping[str, Any]) -> tuple[dict[str, object], str | None] | None:
        checked = self.checked.get(instance)
        return checked if checked is not None and checked[0] == _host_snapshot(row) else None

    def probe(self, state: StateManagementInterface, req: SpawnSessionRequest, rows: list[Mapping[str, Any]]) -> None:
        # The end writer also imports lifecycle verbs.
        from .session_end import end_records_if_gone  # noqa: PLC0415

        snapshots = {str(row["agent_instance_id"]): _host_snapshot(row) for row in rows}
        result = end_records_if_gone(state, rows, cause="session limit admission recheck", directed_by=req.directed_by)
        unknown = {item["agent_instance_id"]: item["detail"] for item in result["unknown"]}
        self.checked.update((instance, (snapshot, unknown.get(instance))) for instance, snapshot in snapshots.items())
        self.attempts += 1


def _check_room(state: StateManagementInterface, req: SpawnSessionRequest, now: datetime, rechecks: _RoomRechecks) -> tuple[list[str] | Literal["unread"], list[str]] | list[Mapping[str, Any]]:
    """Read admission from the ledger, or return the rows to probe outside the claim."""
    candidate = {"agent_runtime": req.agent_runtime, "model": req.model, "effort": req.effort}
    try:
        answer, rows = _read_room_and_rows(state, candidate, now)
    except (session_limits.LimitError, CatalogError, StateOperationError) as exc:
        return "unread", [f"session_limits_unreadable: {fault_text(exc)}; the session starts."]
    if answer.room:
        asker_change_signal.clear_refusal(req.asker)
        return list(answer.applied), []

    pending = {instance: row for instance, row in rows.items() if row.get("host") == SESSION_HOST_TMUX and row.get("host_ref") and rechecks.observation(instance, row) is None}
    if pending and rechecks.attempts < _MAX_ROOM_RECHECKS:
        return list(pending.values())

    refusal = answer.refusals[0]
    advisories = _host_advisories(refusal, rows, rechecks)
    if pending:
        raise StartRefusal(
            "retry_exhausted",
            "Counted sessions changed during admission. Retry the start.",
            {
                "reason": "retry_exhausted",
                "attempts": rechecks.attempts,
                "advisories": [{"code": "counted_hosts_changed", "count": len(pending), "in_use": sorted(pending)}, *advisories],
            },
        )
    asker_change_signal.record_refusal(req.asker, refusal.limit.limit_id, refusal.limit.revision)
    _refuse_for_limit(refusal, advisories)


def _host_advisories(refusal: session_limits.Refusal, rows: Mapping[str, Mapping[str, Any]], rechecks: _RoomRechecks) -> list[dict[str, object]]:
    unverified: list[dict[str, str]] = []
    for instance in dict.fromkeys(refusal.in_use):
        row = rows[instance]
        if row.get("host") == SESSION_HOST_HEADLESS and str(row.get("host_ref")).isdecimal():
            detail = "host unverified (bare pid)"
        else:
            observed = rechecks.observation(instance, row)
            detail = observed[1] if observed is not None else None
        if detail is not None:
            unverified.append({"agent_instance_id": instance, "detail": detail})
    return [{"code": "host_unverified", "count": len(unverified), "rows": unverified}] if unverified else []


def _refuse_for_limit(refusal: session_limits.Refusal, advisories: list[dict[str, object]]) -> Never:
    limit = refusal.limit
    raise StartRefusal(
        "limit_reached",
        f"Session limit {limit.limit_id} has {refusal.count} of {limit.sessions} places in use: {limit.words}",
        {
            "reason": "limit_reached",
            "limit": limit.limit_id,
            "revision": limit.revision,
            "sessions": limit.sessions,
            "words": limit.words,
            "ends_at": None if limit.ends_at is None else limit.ends_at.isoformat(),
            "count": refusal.count,
            "in_use": list(refusal.in_use),
            "pass_condition": "Every matching active limit has room for this start.",
            "change_with": ["set_session_limit", "retire_session"],
            "read_with": "list_session_limits",
            **({"advisories": advisories} if advisories else {}),
        },
    )


def validate_spawn_admission(
    state: StateManagementInterface,
    req: SpawnSessionRequest,
) -> tuple[HostDriver, str, list[str], dict[str, Any]]:
    """Validate the request and read its model-rule and session-limit admission."""
    driver, resolved_host = validate_spawn_fields(req)
    rule, model_advisories = _decide_model_cell(state, req)
    rechecks = _RoomRechecks()
    while True:
        room = _check_room(state, req, datetime.now(UTC), rechecks)
        if isinstance(room, tuple):
            limits, limit_advisories = room
            return driver, resolved_host, [*model_advisories, *limit_advisories], {"rule": rule, "limits": limits}
        rechecks.probe(state, req, room)


def validate_spawn_fields(req: SpawnSessionRequest) -> tuple[HostDriver, str]:
    """Validate the request and resolve its host without reading session state."""
    values = {"agent_runtime": req.agent_runtime, "model": req.model, "effort": req.effort, "first_message": req.first_message}
    missing = [name for name, value in values.items() if not value.strip()]
    if missing:
        raise VerbError("generic_spawn_field_required", f"A spawn requires non-blank {missing}.")
    workspace = Path(req.workspace)
    if not req.workspace or not workspace.is_absolute() or not workspace.is_dir():
        raise VerbError(
            "generic_workspace_invalid",
            "workspace must be the absolute path of an existing directory.",
        )
    return _resolve_spawn_host(req)


def find_started_session(state: StateManagementInterface, req: SpawnSessionRequest) -> dict[str, Any] | None:
    """Find a live session for the exact asker and label, if both are nonblank."""
    if not req.asker.strip() or not req.label.strip():
        return None
    rows = list_managed_sessions(state, {"asker": req.asker, "label": req.label, "lifecycle_state": list(LIVE_STATES)})
    return next(iter(rows), None)


def started_session_result(row: Mapping[str, Any], *, ends_when_done: bool = False) -> dict[str, Any]:
    """Report the existing row, including any recorded first-turn receipt."""
    return {
        "agent_instance_id": row["agent_instance_id"],
        "agent_runtime": row.get("agent_runtime"),
        "host": row.get("host"),
        "host_ref": row.get("host_ref"),
        "lifecycle_state": row.get("lifecycle_state"),
        "first_turn_delivered": row.get("first_turn_delivered"),
        "first_turn_error": row.get("first_turn_error"),
        "label": row.get("label"),
        "asker": row.get("asker"),
        "kind": row.get("kind"),
        "workspace": row.get("workspace"),
        "advisories": _job_done_advisories(ends_when_done, str(row.get("agent_runtime") or "")),
        "admitted_by": row.get("admitted_by", {}),
        "already_started": True,
    }


def _job_done_advisories(requested: bool, runtime: str) -> list[str]:
    if requested and runtime_capability(runtime, TURN_END_WORK_REPORT_CAPABILITY) is not True:
        return [f"ends_when_done has no effect for {runtime.capitalize() or 'this runtime'} because its Stop hook does not report background tasks or scheduled work."]
    return []


def _host_spawn_spec(req: SpawnSessionRequest, agent_instance_id: str, local_name: str, resolved_host: str) -> dict[str, object]:
    """The host driver's spawn spec: the request's own fields and nothing else."""
    spec: dict[str, object] = {
        "agent_instance_id": agent_instance_id,
        "local_name": local_name,
        "model": req.model,
        "effort": req.effort,
        "allowed_tools": req.allowed_tools or (),
        "permission_mode": req.permission_mode,
        "transport": req.transport,
        "allow_askuserquestion": req.allow_askuserquestion,
        "agent_runtime": req.agent_runtime,
        "degraded_hooks_acknowledged": req.degraded_hooks_acknowledged,
        "ends_when_done": req.ends_when_done,
        **provider_env_host_spec(req),
    }
    # The qualification host is a bounded watch process with no CLI, so it takes
    # no working directory; every other host runs its CLI in the workspace.
    if resolved_host != QUALIFICATION_HOST:
        spec["workspace"] = req.workspace
    if req.supplier_workspace is not None:
        spec["supplier_workspace"] = req.supplier_workspace
    return spec


@dataclass(frozen=True, slots=True)
class StartAdmission:
    """A start admitted under the start claim: its host, advisories, deciding
    rule and limits, and the instance id and local name minted for it."""

    driver: HostDriver
    resolved_host: str
    advisories: list[str]
    admitted_by: dict[str, Any]
    agent_instance_id: str
    local_name: str


def admit_start[R, C](
    state: StateManagementInterface,
    req: SpawnSessionRequest,
    *,
    under_claim: Callable[[], R | None],
    commit: Callable[[StartAdmission], C],
) -> R | C:
    """Decide one start under the start claim; probe counted hosts outside it.

    Holding ``_START_CLAIM``: validate the fields, then ask ``under_claim``, whose
    non-None answer is returned at once (an existing start for the same key). Then
    read the model cell rule and the session limits. An admitted start mints its
    instance id, refuses a held local name and is passed to ``commit`` while the
    claim is still held, so the row it writes is counted by the next admission.
    A refusal raises :class:`StartRefusal` or :class:`VerbError` and writes nothing.
    """
    rechecks = _RoomRechecks()
    while True:
        with _START_CLAIM:
            driver, resolved_host = validate_spawn_fields(req)
            early = under_claim()
            if early is not None:
                return early
            rule, model_advisories = _decide_model_cell(state, req)
            room = _check_room(state, req, datetime.now(UTC), rechecks)
            if isinstance(room, tuple):
                limits, limit_advisories = room
                agent_instance_id = f"agi-{secrets.token_hex(16)}"
                local_name = req.local_name or req.label or agent_instance_id
                # A name the caller chose is checked for a live holder; the instance id cannot be held.
                _refuse_if_local_name_held(state, local_name=local_name, role_name="", directed_by=req.directed_by)
                admitted_by = {"rule": rule, "limits": limits}
                return commit(StartAdmission(driver, resolved_host, [*model_advisories, *limit_advisories], admitted_by, agent_instance_id, local_name))
        rechecks.probe(state, req, room)


def managed_session_spec(req: SpawnSessionRequest, admission: StartAdmission) -> ManagedSessionSpec:
    """The spawning ledger row of an admitted start."""
    return ManagedSessionSpec(
        agent_instance_id=admission.agent_instance_id,
        host=admission.resolved_host,
        agent_runtime=req.agent_runtime,
        spawned_by_instance_id=req.spawned_by_instance_id,
        local_name=admission.local_name,
        degraded_hooks_acknowledged=req.degraded_hooks_acknowledged,
        ends_when_done=req.ends_when_done,
        visibility=req.visibility,
        model=req.model,
        effort=req.effort,
        report_by_seconds=req.report_by_seconds,
        directed_by=req.directed_by,
        session_origin="spawned",
        label=req.label,
        asker=req.asker,
        kind=req.kind,
        workspace=req.workspace,
        admitted_by=admission.admitted_by,
    )


def _started_repeat(state: StateManagementInterface, req: SpawnSessionRequest) -> dict[str, Any] | None:
    started = find_started_session(state, req)
    return None if started is None else started_session_result(started, ends_when_done=req.ends_when_done)


def spawn_session(state: StateManagementInterface, req: SpawnSessionRequest) -> dict[str, Any]:
    """§4 ``spawn_session``: validate -> reuse a matching live row or insert (spawning,
    BEFORE dispatch) -> launch the host in the caller's workspace -> deliver the
    caller's first message byte for byte. A host refusal transitions the row
    straight to ``terminated`` (we know synchronously no process exists) and
    propagates the original error token, never leaving a stuck ``spawning`` row.

    ``agent_instance_id`` is passed through the spawn spec so a real driver can
    inject it into the worker's environment, which is how ``backfill_registration``
    finds the ledger row when the process later registers. Nothing is created in
    the workspace, and lineage is whatever the request carries (empty when the
    caller has no session identity).
    """
    decided = admit_start(
        state,
        req,
        under_claim=lambda: _started_repeat(state, req),
        commit=lambda admission: (admission, insert_managed_session(state, managed_session_spec(req, admission))),
    )
    if isinstance(decided, dict):
        return decided
    admission, row = decided
    return launch_admitted(state, req, admission, row)


def launch_admitted(state: StateManagementInterface, req: SpawnSessionRequest, admission: StartAdmission, row: Mapping[str, Any]) -> dict[str, Any]:
    """Launch the host of an admitted start whose row is written, and report it."""
    host_ref, delivered, error = _launch_spawned_host(state, req, admission.driver, admission.agent_instance_id, admission.local_name, admission.resolved_host)
    return {
        "agent_instance_id": admission.agent_instance_id,
        "agent_runtime": req.agent_runtime,
        "host": admission.resolved_host,
        "host_ref": host_ref,
        "lifecycle_state": str(row.get("lifecycle_state") or ""),
        "first_turn_delivered": delivered,
        "first_turn_error": error,
        "label": req.label,
        "asker": req.asker,
        "kind": req.kind,
        "workspace": req.workspace,
        "advisories": [*admission.advisories, *_job_done_advisories(req.ends_when_done, req.agent_runtime)],
        "admitted_by": admission.admitted_by,
        "already_started": False,
    }


def reconcile_lost_host_ref(state: StateManagementInterface, admission: StartAdmission) -> str | None:
    """After a launch that raised, record the reference the same host kept for the instance.

    The launch is uncertain: the host may have created the session and failed to return
    its reference. A host that keeps a durable instance record answers it, and recording
    it keeps the session's host and workspace, so the start is never taken for one that
    never launched. Returns the reference recorded now; None when the row already holds
    one or the host has none to give.
    """
    row = read_managed_session(state, admission.agent_instance_id)
    if row.get("host_ref") or not isinstance(admission.driver, AcceptedTurnRecordingHost):
        return None
    host_ref = admission.driver.recorded_host_ref(admission.agent_instance_id)
    if not host_ref:
        return None
    set_host_ref(state, agent_instance_id=admission.agent_instance_id, host_ref=host_ref)
    return host_ref


def _launch_spawned_host(state: StateManagementInterface, req: SpawnSessionRequest, driver: HostDriver, agent_instance_id: str, local_name: str, resolved_host: str) -> tuple[str, bool, str]:
    # A host that reports first_turn_on_launch hands the first message to the
    # CLI as its launch prompt; the others get it through the driver channel.
    carries = driver.capability_report().get("first_turn_on_launch") is True
    host_spec = {**_host_spawn_spec(req, agent_instance_id, local_name, resolved_host), **({"first_turn": req.first_message} if carries else {})}
    try:
        host_ref = driver.spawn(host_spec)
    except HostCannotSpawnError as exc:
        transition_lifecycle_state(
            state,
            agent_instance_id=agent_instance_id,
            from_state=LIFECYCLE_SPAWNING,
            to_state=LIFECYCLE_TERMINATED,
            directed_by=req.directed_by,
            reason=f"host_cannot_spawn: {exc.remedy}",
            end_reason=FAILED,
        )
        raise VerbError("host_cannot_spawn", exc.remedy) from exc
    if host_ref:
        set_host_ref(state, agent_instance_id=agent_instance_id, host_ref=host_ref)
    if carries:
        # The CLI submits the launch prompt itself, so true means handed to the
        # host at launch: no composer wait, no paste, nothing to lose.
        delivered, error = True, ""
    else:
        delivered, error = _send_first_turn(
            req.first_message,
            state=state,
            source=FIRST_TURN_SOURCE_FIRST_MESSAGE,
            agent_instance_id=agent_instance_id,
        )
    persist_first_turn_evidence(
        state,
        agent_instance_id=agent_instance_id,
        source=FIRST_TURN_SOURCE_FIRST_MESSAGE,
        delivered=delivered,
        error=error,
        observed_at=datetime.now(UTC),
    )
    return host_ref, delivered, error


def _send_first_turn(
    text: str,
    *,
    state: StateManagementInterface,
    source: str,
    agent_instance_id: str,
) -> tuple[bool, str]:
    """Send one first turn through the host's driver channel. Returns
    ``(delivered, error)``; NEVER raises, so a delivery fault never blocks the
    spawn (ordering-ruling guard (b)). The text itself is never logged."""
    delivered = False
    error = ""
    try:
        channel = _resolve_driver_channel(read_managed_session(state, agent_instance_id))
        channel.send(text)
        delivered = True
    except VerbError as exc:
        error = f"{exc.code}: {exc.message}"
    except DriverChannelSendError as exc:
        # A driver words this refusal from fixed words, so its sentence is kept.
        error = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001 — visibility, never a spawn-blocking fault
        error = fault_text(exc)
    if not delivered:
        # Ordering-ruling guard (b): a failed first-turn delivery must be
        # VISIBLE (logged + surfaced in the spawn result), never silent —
        # its silent failure mints exactly the unreachable-at-zero-cost
        # worker Finding 0 warns about. The spawn itself is NOT blocked.
        logger.warning(
            "spawn_session %s: first-turn delivery (%s) failed: %s",
            agent_instance_id,
            source,
            error,
        )
    return delivered, error


# The public session record is shared by the roster and the individual status
# read. The storage schema also contains private migration inputs.
_PUBLIC_SESSION_FIELDS: Final = frozenset(
    {
        "id",
        "namespace",
        "name",
        "external_id",
        "created_at",
        "created_by",
        "updated_at",
        "updated_by",
        "is_deleted",
        "agent_instance_id",
        "agent_session_id",
        "agent_id",
        "session_origin",
        "spawned_by_instance_id",
        "spawned_by_role",
        "role_name",
        "local_name",
        "label",
        "workspace",
        "agent_runtime",
        "model",
        "effort",
        "visibility",
        "directed_by",
        "host",
        "host_ref",
        "host_liveness",
        "host_liveness_observed_at",
        "host_liveness_detail",
        "last_reconciled_at",
        "capability_report",
        "first_turn_source",
        "first_turn_delivered",
        "first_turn_error",
        "first_turn_at",
        "hook_absence_checked_at",
        "hook_absence_warned_at",
        "degraded_hooks_acknowledged",
        "ends_when_done",
        "lifecycle_state",
        "last_transition_at",
        "registration_overdue_at",
        "registration_overdue_reason",
        "report_by",
        "report_by_seconds",
        "report_by_source",
        "status_source",
        "last_heartbeat_at",
        "heartbeat_failures_since_last",
        "heartbeat_failure_first_at",
        "heartbeat_failure_last_reason",
        NEEDS_INPUT_SINCE,
    }
)


def _public_session_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """One roster row: the public fields plus ``end_reason``, None while the record has not ended,
    and ``needs_input``, true while a live session is waiting on a question it has reported."""
    public = {key: row[key] for key in row if key in _PUBLIC_SESSION_FIELDS}
    public["end_reason"] = end_reason_of(row)
    public["needs_input"] = needs_input_of(row)
    return public


def list_sessions(
    state: StateManagementInterface,
    filters: dict[str, Any] | None = None,
    *,
    live_only: bool = False,
    limit: object = LIST_SESSIONS_DEFAULT_LIMIT,
    after_created_at: object = None,
    after_id: object = None,
) -> dict[str, Any]:
    """§4 filter-required, cursor-paginated fleet roster.

    ``limit`` defaults to 50 because this is an operator context payload, not
    an export; its maximum of 250 admits broad filtered coordination queries
    without reinstating a whole-ledger dump.  A full page carries a tie-safe
    ``next_cursor`` instead of refusing an append-mostly operator backlog.

    An exact asker filter carries a token from before the query so a change
    concurrent with the read stays visible to the next wait.
    """
    asker = filters.get("asker") if filters is not None else None
    token = asker_change_signal.read_token(asker) if is_asker_name(asker) else None
    try:
        result = list_session_rows(
            state,
            filters,
            live_only=live_only,
            limit=limit,
            after_created_at=after_created_at,
            after_id=after_id,
        )
    except SessionListError as exc:
        raise VerbError(exc.code, exc.message) from exc
    result["sessions"] = [{**_public_session_row(row), "asker": row.get("asker"), "kind": row.get("kind")} for row in result["sessions"]]
    if token is not None:
        result["change_token"] = token
    return result


def session_status(state: StateManagementInterface, agent_instance_id: str) -> dict[str, Any]:
    """§4 aggregate ledger state plus honest tri-state native liveness."""
    try:
        row = read_managed_session(state, agent_instance_id)
    except SessionNotFoundError as exc:
        raise VerbError("session_not_found", str(exc)) from exc
    liveness, detail = _probe_host_liveness(row)
    result = _public_session_row(row)
    result.update(
        {
            "ledger_state": str(row.get("lifecycle_state") or ""),
            "host_liveness": liveness,
            "host_liveness_detail": detail,
            "host_liveness_observed_at": datetime.now(UTC).isoformat(),
            "state_consistent": not (liveness == "dead" and str(row.get("lifecycle_state") or "") not in _TERMINAL_STATES),
        },
    )
    if row.get("lifecycle_state") in _TERMINAL_STATES:
        result.update(read_host_attempt(state, agent_instance_id))
    return result


from .session_lifecycle_control import (  # noqa: E402, F401
    _REPORT_ALIVE_EDGE,  # pyright: ignore[reportUnusedImport]
    CLEAR_VERIFICATION_CONFIRMED,
    CLEAR_VERIFICATION_UNSUPPORTED,
    DRIVE_DRIVER_ERROR,
    DRIVE_DRIVER_NOT_NEEDED,
    DRIVE_DRIVER_QUEUE_FULL,
    DRIVE_DRIVER_SCHEDULED,
    DRIVE_DRIVER_SENT,
    DRIVE_DRIVER_UNAVAILABLE,
    DRIVE_INELIGIBLE_STATE,
    DRIVE_NOT_MANAGED,
    REPORT_BY_SOURCE_EXPLICIT_SELF_REPORT,  # pyright: ignore[reportUnusedImport]
    REPORT_BY_SOURCE_OBSERVED_SPAWNING,  # pyright: ignore[reportUnusedImport]
    DeliveryDrive,
    DriveOnDeliveryOutcome,
    _probe_host_liveness,
    _rearm_report_by,  # pyright: ignore[reportUnusedImport]
    _refuse_report_alive_on_ineligible_state,  # pyright: ignore[reportUnusedImport]
    _resolve_driver_channel,
    _resolve_termination_driver,  # pyright: ignore[reportUnusedImport]
    _row_report_by_seconds,  # pyright: ignore[reportUnusedImport]
    _send_driver_text,  # pyright: ignore[reportUnusedImport]
    _terminate_host,  # pyright: ignore[reportUnusedImport]
    _write_explicit_status_source,  # pyright: ignore[reportUnusedImport]
    clear_session,
    compact_session,
    dispatch_event_age_seconds,  # pyright: ignore[reportUnusedImport]
    drive_on_delivery,
    drive_session,
    read_host_attempt,
    report_alive,
    resolve_delivery_drive,
    retire_session,
    terminate_session,
)
from .session_lifecycle_control import (  # noqa: E402 -- same late control/spawn cycle as the reexports above
    refuse_if_local_name_held as _refuse_if_local_name_held,
)

__all__ = [
    "CLEAR_VERIFICATION_CONFIRMED",
    "CLEAR_VERIFICATION_UNSUPPORTED",
    "DRIVE_DRIVER_ERROR",
    "DRIVE_DRIVER_NOT_NEEDED",
    "DRIVE_DRIVER_QUEUE_FULL",
    "DRIVE_DRIVER_SCHEDULED",
    "DRIVE_DRIVER_SENT",
    "DRIVE_DRIVER_UNAVAILABLE",
    "DRIVE_INELIGIBLE_STATE",
    "DRIVE_NOT_MANAGED",
    "DeliveryDrive",
    "DriveOnDeliveryOutcome",
    "FIRST_TURN_SOURCE_FIRST_MESSAGE",
    "LIST_SESSIONS_DEFAULT_LIMIT",
    "LIST_SESSIONS_MAX_LIMIT",
    "SpawnSessionRequest",
    "StartAdmission",
    "VerbError",
    "admit_start",
    "clear_session",
    "compact_session",
    "drive_on_delivery",
    "drive_session",
    "launch_admitted",
    "list_sessions",
    "managed_session_spec",
    "reconcile_lost_host_ref",
    "report_alive",
    "resolve_delivery_drive",
    "retire_session",
    "session_status",
    "spawn_session",
    "terminate_session",
]
