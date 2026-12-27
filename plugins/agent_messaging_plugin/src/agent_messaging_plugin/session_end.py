"""The one writer of a session end, and the verbs' logic that calls it.

A host's notice that a session closed is a trigger, never proof: a person's
session of the same name may exist again, and a hand seat's host session can
outlive its harness. A notice therefore ends a record only after the exact host
check says gone; a check that cannot be made (unknown) leaves the record exactly
as it is and is counted in the result. A session's own report of its end needs
no host check: the session is the authority on its own end, and the report never
acts on the host.

An ended record says why: ``ended: <what was observed>``, and carries one typed
reason (:mod:`session_end_reason`). A tmux notice and the start check cannot say
why a host session went away, so they store ``unknown``; a headless notice may
carry the child's exit status, which types the reason (:func:`reason_for_exit_status`)
while the exact check still decides whether the record ends; a session's own
report may say ``finished`` or ``failed``. Every end goes through
:func:`end_session_record`, which is the only caller of the lifecycle write here.

A claimed session (contract ``solet.session_supply.v1``) whose host launch never
began has no host to check, so the exact check above says unknown for it forever.
:func:`end_orphan_launch` ends it only on positive proof that its launch can no
longer run, fenced against a late start; the start check and ``read_session_supply``
both apply it.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Any

from ananta.core.runtime.port_manager import get_runtime_dir
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE
from ananta.llm.agent_messaging.state_results import require_records

# session_lifecycle_control and session_lifecycle_verbs import each other. Entering
# through verbs is the order that resolves, so a caller may import this module first.
from . import session_lifecycle_verbs  # noqa: F401  # pyright: ignore[reportUnusedImport]
from .host_end_notice import HostObservation, observe_tmux_session
from .model_cell_enablement import record_provider_exhaustion_rule
from .provider_refusal import IgnoredRefusal, RefusedProvider
from .role_binding_store import list_roles_for_agent_instance
from .runtime_capabilities import TURN_END_WORK_REPORT_CAPABILITY
from .schema import LIFECYCLE_IDLE, LIFECYCLE_LIVE, LIFECYCLE_OVERDUE, LIFECYCLE_SPAWNING, LIFECYCLE_TERMINATED
from .session_end_reason import FAILED, FINISHED, REFUSED_BY_PROVIDER, UNKNOWN, end_reason_of
from .session_hosts import OPERATOR_HOST, EndedWindowHost, EndRefusalHost, resolve_host_driver, row_agent_runtime, runtime_capability, runtime_host
from .session_launch_jobs import owner_is_gone
from .session_launch_store import owner_alive
from .session_lifecycle_control import terminate_live_session
from .session_lifecycle_store import (
    _OBSERVATION_FIELDS,  # pyright: ignore[reportPrivateUsage]  # noqa: PLC2701
    SessionNotFoundError,
    StaleLifecycleStateError,
    list_managed_sessions,
    read_managed_session,
    transition_lifecycle_state,
)
from .session_list import _LIVE_STATES  # pyright: ignore[reportPrivateUsage]  # noqa: PLC2701
from .session_runtime_files import end_session_runtime_files, remove_files_without_live_session
from .session_supply_store import DECISION_STARTED, ClaimIntegrityError, abandon_unstarted, read_claim
from .tmux_launch_fault import fault_text

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from ananta.core.state.async_job_manager import AsyncJobManager
    from ananta.interfaces.state_management_interface import StateManagementInterface

_HOSTS_WITH_NOTICE = ("tmux", "headless")
_JOB_DONE_REASON = "ended: its turn ended and nothing it had started was running"
_JOB_DONE_LOCK = Lock()
_JOB_DONE_IN_FLIGHT: dict[str, bool] = {}
# What a session may say about its own end; the other reasons are the solet's to record.
_SELF_REPORTED_OUTCOMES = (FINISHED, FAILED)
ORPHAN_END_WHY = "host launch never began; launch owner gone"
logger = logging.getLogger(__name__)


def _job_done_in_flight(agent_instance_id: str) -> bool:
    with _JOB_DONE_LOCK:
        return _JOB_DONE_IN_FLIGHT.get(agent_instance_id, False)


def finish_quiet_session(
    state: StateManagementInterface,
    agent_instance_id: str,
    *,
    directed_by: str,
    channel_is_clear: Callable[[], bool],
) -> dict[str, Any]:
    """Coalesce concurrent Stop signals for the same session."""
    with _JOB_DONE_LOCK:
        if agent_instance_id in _JOB_DONE_IN_FLIGHT:
            return {"ended": False}
        _JOB_DONE_IN_FLIGHT[agent_instance_id] = False
    stopping: Mapping[str, Any] | None = None
    try:
        row = read_managed_session(state, agent_instance_id)
        if not _quiet_after_mail(state, row, channel_is_clear):
            return {"ended": False}
        with _JOB_DONE_LOCK:
            _JOB_DONE_IN_FLIGHT[agent_instance_id] = True
        stopping = row
        result = terminate_live_session(state, row, directed_by=directed_by, end_reason=FINISHED, human_reason=_JOB_DONE_REASON)
        return {"ended": result.get("already_terminal") is False, **result}
    except Exception as exc:  # noqa: BLE001 — a failed completion signal leaves the lane available
        logger.warning("job-done %s: %s", agent_instance_id, " ".join(str(exc).splitlines())[:400])
    finally:
        with _JOB_DONE_LOCK:
            del _JOB_DONE_IN_FLIGHT[agent_instance_id]
    if stopping is None:
        return {"ended": False}
    return _recover_quiet_session_end(state, agent_instance_id, stopping, directed_by=directed_by)


def _recover_quiet_session_end(state: StateManagementInterface, agent_instance_id: str, stopping: Mapping[str, Any], *, directed_by: str) -> dict[str, Any]:
    """Recheck the one host whose close notice may have been skipped."""
    try:
        row = read_managed_session(state, agent_instance_id)
        if row.get("lifecycle_state") in _LIVE_STATES and (row["host"], row["host_ref"]) == (stopping["host"], stopping["host_ref"]):
            outcome = end_records_if_gone(state, [row], cause="the job-done stop could not record its end", directed_by=directed_by)
            return {"ended": agent_instance_id in outcome["ended"]}
    except Exception as exc:  # noqa: BLE001 — a failed recheck leaves the record for the normal lifecycle paths
        logger.warning("job-done recovery %s: %s", agent_instance_id, " ".join(str(exc).splitlines())[:400])
    return {"ended": False}


def _quiet_after_mail(
    state: StateManagementInterface,
    row: Mapping[str, Any],
    channel_is_clear: Callable[[], bool],
) -> bool:
    from .delivery_drive import TABLE_DELIVERY_PICKUP  # noqa: PLC0415 — delivery drive imports the lifecycle facade

    if row.get("ends_when_done") is not True or row.get("host") not in _HOSTS_WITH_NOTICE:
        return False
    if runtime_capability(str(row.get("agent_runtime") or ""), TURN_END_WORK_REPORT_CAPABILITY) is not True:
        return False
    if row.get("lifecycle_state") not in (LIFECYCLE_LIVE, LIFECYCLE_IDLE, LIFECYCLE_OVERDUE) or not row.get("host_ref"):
        return False
    instance = str(row["agent_instance_id"])
    if list_roles_for_agent_instance(state, instance):
        return False
    filters = {"recipient_instance": instance, "role_name": ""}
    # The instance id is minted at spawn and never reused for a later start.
    read = state.query_state(
        AGENT_ROLE_BINDING_NAMESPACE,
        {"table": TABLE_DELIVERY_PICKUP, "filters": {**filters, "pending": False, "phase": "inbox_returned"}, "limit": 1},
    )
    if not require_records(read):
        return False
    pending = state.query_state(
        AGENT_ROLE_BINDING_NAMESPACE,
        {"table": TABLE_DELIVERY_PICKUP, "filters": {**filters, "pending": True}, "limit": 1},
    )
    return not require_records(pending) and channel_is_clear()


def _record_ended_window(state: StateManagementInterface, row: Mapping[str, Any], *, refresh: bool = False) -> None:
    host = runtime_host(str(row.get("agent_runtime") or ""), EndedWindowHost)
    if host is None:
        return
    instance = str(row["agent_instance_id"])
    try:
        ended = read_managed_session(state, instance) if refresh else row
        if ended["lifecycle_state"] != LIFECYCLE_TERMINATED:
            return
        advisory = host.record_ended_window(state, ended, datetime.now(UTC))
    except Exception:  # noqa: BLE001 — telemetry cannot undo a committed end
        advisory = "end_telemetry_unavailable"
    if advisory is not None:
        logger.warning("Provider window for %s: %s", instance, advisory)


def _record_host_ends(state: StateManagementInterface, rows: Sequence[Mapping[str, Any]], ended_instances: set[str]) -> None:
    for row in rows:
        if row["agent_instance_id"] in ended_instances:
            _record_ended_window(state, row, refresh=True)


def _read_end_refusal(state: StateManagementInterface, row: Mapping[str, Any]) -> RefusedProvider | None:
    host = runtime_host(str(row.get("agent_runtime") or ""), EndRefusalHost)
    if host is None:
        return None
    instance = str(row["agent_instance_id"])
    try:
        result = host.read_end_refusal(state, row, datetime.now(UTC))
    except Exception:  # noqa: BLE001 — unavailable telemetry leaves the end reason unchanged
        result = IgnoredRefusal("end_telemetry_unavailable")
    if result is None:
        return None
    if result.advisory is not None:
        logger.warning("Provider refusal for %s: %s", instance, result.advisory)
    return result if isinstance(result, RefusedProvider) else None


def _record_end_refusal(state: StateManagementInterface, instance: str, refusal: RefusedProvider) -> None:
    try:
        advisory = record_provider_exhaustion_rule(state, refusal.runtime, refusal.provider, refusal.window, refusal.reset, datetime.now(UTC))
    except Exception:  # noqa: BLE001 — telemetry cannot undo a committed end
        advisory = "refusal_rule_write_failed"
    if advisory is not None:
        logger.warning("Provider refusal for %s: %s", instance, advisory)


class SessionEndError(Exception):
    """A refused end request: ``parameter_invalid`` or ``session_not_found``."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def observe_host(row: Mapping[str, Any], *, tmux: Sequence[str] | None = None) -> HostObservation:
    """The exact check of one record's host session, as far as one exists."""
    host = str(row.get("host") or "")
    host_ref = str(row.get("host_ref") or "")
    if not host_ref:
        return HostObservation("unknown", "no host reference recorded")
    if host == "tmux":
        return observe_tmux_session(host_ref, tmux=tmux)
    if host == "headless":
        return _observe_headless(row, host_ref)
    if host == OPERATOR_HOST:
        return _observe_harness_pid(host_ref)
    return HostObservation("unknown", f"host {host} has no exact check")


def _observe_headless(row: Mapping[str, Any], host_ref: str) -> HostObservation:
    try:
        driver, _host = resolve_host_driver("headless", row_agent_runtime(row))
        alive = driver.alive(host_ref)
    except Exception as exc:  # noqa: BLE001 — a probe fault is unknown, never gone
        return HostObservation("unknown", fault_text(exc))
    if alive is True:
        return HostObservation("present", f"headless process {host_ref} is running")
    if alive is False:
        return HostObservation("gone", f"headless process {host_ref} is not running")
    return HostObservation("unknown", "driver.alive returned no boolean observation")


def _observe_harness_pid(host_ref: str) -> HostObservation:
    """The exact check of a hand-registered session: is its harness process still there?

    Signal 0 only asks the kernel whether the process exists; nothing is sent. A ref
    that is not a pid above 1 is unknown, because signal 0 to pid 0 or a negative pid
    reaches a whole process group and pid 1 is never a harness. A process we may not
    signal still exists.
    """
    if not (host_ref.isascii() and host_ref.isdigit()) or int(host_ref) <= 1:
        return HostObservation("unknown", f"host_ref {host_ref!r} is not a process id above 1")
    pid = int(host_ref)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return HostObservation("gone", f"harness process {pid} is not running")
    except PermissionError:
        return HostObservation("present", f"harness process {pid} is running (not ours to signal)")
    except (OSError, OverflowError) as exc:
        return HostObservation("unknown", fault_text(exc))
    return HostObservation("present", f"harness process {pid} is running")


def end_session_record(
    state: StateManagementInterface,
    row: Mapping[str, Any],
    *,
    why: str,
    observation: HostObservation | None,
    directed_by: str,
    reason_kind: str = UNKNOWN,
) -> bool:
    """End one record under the exact snapshot it was read in.

    False means the record changed since ``row`` was read (the compare-and-set
    lost): nothing was written. True means it is terminated with ``reason_kind``
    as its typed reason, its audit row is written and its runtime
    files have ended.
    """
    now = datetime.now(UTC).isoformat()
    agent_instance_id = str(row["agent_instance_id"])
    recorded: dict[str, object] | None = None
    if observation is not None:
        recorded = {
            "host_liveness": "dead",
            "host_liveness_detail": observation.detail,
            "host_liveness_observed_at": now,
            "last_reconciled_at": now,
        }
    try:
        transition_lifecycle_state(
            state,
            agent_instance_id=agent_instance_id,
            from_state=str(row["lifecycle_state"]),
            to_state=LIFECYCLE_TERMINATED,
            directed_by=directed_by,
            reason=f"ended: {why}",
            recorded_fields=recorded,
            expected_observation={key: row.get(key) for key in _OBSERVATION_FIELDS},
            end_reason=reason_kind,
        )
    except StaleLifecycleStateError:
        return False
    end_session_runtime_files(agent_instance_id)
    return True


def _end_with_provider_refusal(
    state: StateManagementInterface,
    row: Mapping[str, Any],
    *,
    why: str,
    observation: HostObservation | None,
    directed_by: str,
    reason_kind: str,
) -> bool:
    refusal = _read_end_refusal(state, row)
    ended = end_session_record(
        state,
        row,
        why=why,
        observation=observation,
        directed_by=directed_by,
        reason_kind=REFUSED_BY_PROVIDER if refusal is not None else reason_kind,
    )
    if ended and refusal is not None and refusal.advisory is None:
        _record_end_refusal(state, str(row["agent_instance_id"]), refusal)
    return ended


def end_records_if_gone(
    state: StateManagementInterface,
    rows: Sequence[Mapping[str, Any]],
    *,
    cause: str,
    directed_by: str,
    tmux: Sequence[str] | None = None,
    reason_kind: str = UNKNOWN,
    classify_provider_refusal: bool = False,
) -> dict[str, Any]:
    """Check each distinct host session once; end the records whose host is gone.

    A present host leaves its records; an unknown one leaves them too and is
    listed with the detail. Ids are in row order. Ends use ``reason_kind``
    unless a host close notice enables provider telemetry and it finds a refusal.
    """
    end_record = _end_with_provider_refusal if classify_provider_refusal else end_session_record
    observed: dict[tuple[str, str], HostObservation] = {}
    ended: list[str] = []
    present: list[str] = []
    unknown: list[dict[str, str]] = []
    changed_meanwhile: list[str] = []
    for row in rows:
        agent_instance_id = str(row["agent_instance_id"])
        key = (str(row.get("host") or ""), str(row.get("host_ref") or ""))
        if key not in observed:
            observed[key] = observe_host(row, tmux=tmux)
        observation = observed[key]
        if observation.state == "gone":
            if _job_done_in_flight(agent_instance_id):
                changed_meanwhile.append(agent_instance_id)
                continue
            ended_now = end_record(
                state,
                row,
                why=f"{cause}; {observation.detail}",
                observation=observation,
                directed_by=directed_by,
                reason_kind=reason_kind,
            )
            (ended if ended_now else changed_meanwhile).append(agent_instance_id)
        elif observation.state == "present":
            present.append(agent_instance_id)
        else:
            unknown.append({"agent_instance_id": agent_instance_id, "detail": observation.detail})
    return {
        "checked": len(rows),
        "ended": ended,
        "present": present,
        "unknown": unknown,
        "changed_meanwhile": changed_meanwhile,
    }


def _orphan_candidate(claim: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    """A started claim of this row whose launch recorded no start, and a row that never got a host."""
    return claim.get("decision") == DECISION_STARTED and claim.get("agent_instance_id") == row.get("agent_instance_id") and claim.get("launch_started_at") is None and row.get("lifecycle_state") == LIFECYCLE_SPAWNING and not row.get("host_ref")


def _fence_proven_orphan(state: StateManagementInterface, manager: AsyncJobManager, claim: Mapping[str, Any]) -> bool:
    """Proof first, then the fence; True when the claim is now fenced and may be ended.

    The proof is the launch's inactive-launch proof (``owner_is_gone``) over the claim's owner pid, start token,
    operation and job. The fence is the claim's ``abandon_unstarted``, whose guarded update is
    the atomic re-read of ``launch_started_at``: when it updates no row, a recorded start
    means the launch did begin (not an orphan) and a recorded abandonment means another
    party fenced it first.
    """
    owner: dict[str, object] = {
        "owner_pid": claim.get("launch_owner_pid"),
        "owner_started": claim.get("launch_owner_started"),
        "operation_id": claim.get("launch_operation_id"),
        "job_id": claim.get("launch_job_id") or "",
    }
    proof = owner_is_gone(manager, owner, owner_alive(owner))
    if not proof:
        return False
    claim_id = str(claim["id"])
    if abandon_unstarted(state, claim_id):
        logger.info("Session supply claim %s fenced as an orphan launch (%s)", claim_id, proof)
        return True
    stored = read_claim(state, str(claim["asker"]), str(claim["label"]))
    if stored is None or stored.get("id") != claim_id:
        raise ClaimIntegrityError(f"session supply claim {claim_id} no longer reads back")
    if stored.get("launch_started_at") is not None:
        return False
    if stored.get("launch_abandoned_at") is not None:
        return True
    raise ClaimIntegrityError(f"session supply claim {claim_id} refused its fence but records neither a start nor an abandonment")


def end_orphan_launch(
    state: StateManagementInterface,
    manager: AsyncJobManager,
    claim: Mapping[str, Any],
    row: Mapping[str, Any],
    *,
    directed_by: str,
) -> dict[str, Any]:
    """The orphan rule of contract ``solet.session_supply.v1``; returns the session row as it stands after it.

    A candidate is a started claim with no recorded start whose row is still ``spawning``
    with no host_ref. An unfenced candidate is fenced only after positive proof that its
    launch can no longer run; no proof leaves everything unchanged. A fenced candidate
    (fenced here, by ensure_session's not-run cleanup or by an earlier reader) is ended FAILED by a
    compare-and-set on a fresh snapshot that is still spawning with no host_ref. A lost
    compare-and-set is answered by the row re-read after it, whatever ended or moved it.

    Because the mark and the fence share one guard, a launch that recorded its start is
    never ended here: either its mark committed first and the fence fails, or the fence
    committed first and the mark fails, so no host is created. A launch whose start was
    recorded but whose host identity never came back (the driver raised after creating
    a host) is outside this rule: only an explicit terminate_session or retire_session
    ends it.
    """
    if not _orphan_candidate(claim, row):
        return dict(row)
    if claim.get("launch_abandoned_at") is None and not _fence_proven_orphan(state, manager, claim):
        return dict(row)
    instance = str(row["agent_instance_id"])
    fresh = read_managed_session(state, instance)
    if fresh.get("lifecycle_state") == LIFECYCLE_SPAWNING and not fresh.get("host_ref"):
        end_session_record(state, fresh, why=ORPHAN_END_WHY, observation=None, directed_by=directed_by, reason_kind=FAILED)
        fresh = read_managed_session(state, instance)
    return fresh


def _claim_of(state: StateManagementInterface, row: Mapping[str, Any]) -> dict[str, Any] | None:
    """The supply claim that admitted exactly this row, or None for an unclaimed session."""
    asker, label = row.get("asker"), row.get("label")
    if not isinstance(asker, str) or not asker or not isinstance(label, str) or not label:
        return None
    claim = read_claim(state, asker, label)
    return claim if claim is not None and claim.get("agent_instance_id") == row.get("agent_instance_id") else None


def _end_orphan_launches(
    state: StateManagementInterface,
    manager: AsyncJobManager | None,
    rows: Sequence[Mapping[str, Any]],
    *,
    directed_by: str,
) -> dict[str, Any]:
    """Apply the orphan rule to every claimed row still spawning with no host_ref.

    With no job manager the bound job cannot be read, so no candidate is judged: each is
    listed as unproven under an advisory, and none is ended on less than the full proof.
    """
    ended: list[str] = []
    unproven: list[str] = []
    for row in rows:
        if row.get("lifecycle_state") != LIFECYCLE_SPAWNING or row.get("host_ref"):
            continue
        claim = _claim_of(state, row)
        if claim is None:
            continue
        instance = str(row["agent_instance_id"])
        after = None if manager is None else end_orphan_launch(state, manager, claim, row, directed_by=directed_by)
        (unproven if after is None or after.get("lifecycle_state") == LIFECYCLE_SPAWNING else ended).append(instance)
    advisory = "job manager unavailable: claimed launches were not judged" if manager is None and unproven else None
    return {"ended": ended, "unproven": unproven, "advisory": advisory}


def _sweep_session_files(state: StateManagementInterface) -> dict[str, Any]:
    """Remove the runtime files of every instance with no record still live, and count what happened."""
    live = {str(row["agent_instance_id"]) for row in list_managed_sessions(state, {"lifecycle_state": list(_LIVE_STATES)})}
    removal = remove_files_without_live_session(get_runtime_dir(), live)
    return {
        "removed": len(removal.removed),
        "kept_locked": len(removal.kept_locked),
        "failed": len(removal.failed),
    }


def check_session_records(
    state: StateManagementInterface,
    *,
    directed_by: str,
    tmux: Sequence[str] | None = None,
    sweep_session_files: bool = False,
    manager: AsyncJobManager | None = None,
) -> dict[str, Any]:
    """Check every non-ended record once when this solet starts.

    A claimed record still spawning with no host_ref gets the orphan rule
    (:func:`end_orphan_launch`): ``orphan_launches`` lists the ones it ended and the
    ones left unproven. The bound launch job is read through ``manager``.

    With ``sweep_session_files``, once the gone records are ended, the runtime folder is
    swept too: the watch and wake files of every instance with no record still live go
    (a family whose watcher holds its lock stays), and ``session_files`` counts them.
    Off by default, so only the live start check ever reads the folder.
    """
    rows = list_managed_sessions(state, {"lifecycle_state": list(_LIVE_STATES)})
    result = end_records_if_gone(
        state,
        rows,
        cause="the solet's start check found its host session gone",
        directed_by=directed_by,
        tmux=tmux,
    )
    result["orphan_launches"] = _end_orphan_launches(state, manager, rows, directed_by=directed_by)
    result["counts"] = {
        "checked": result["checked"],
        "ended": len(result["ended"]),
        "present": len(result["present"]),
        "unknown": len(result["unknown"]),
        "changed_meanwhile": len(result["changed_meanwhile"]),
    }
    details: dict[str, int] = {}
    for unknown in result["unknown"]:
        detail = str(unknown["detail"])
        details[detail] = details.get(detail, 0) + 1
    result["unknown_by_detail"] = details
    if sweep_session_files:
        result["session_files"] = _sweep_session_files(state)
    return result


def reason_for_exit_status(status: object) -> str:
    """The typed reason a child's exit status is evidence of.

    0 is finished and a positive int is failed. Anything else is unknown: a
    negative status is a kill by a signal, and a kill by the solet, by memory
    pressure or by a person look the same, so it is no evidence of failure; a
    bool or no status says nothing.
    """
    if not isinstance(status, int) or isinstance(status, bool):
        return UNKNOWN
    if status == 0:
        return FINISHED
    if status > 0:
        return FAILED
    return UNKNOWN


def on_host_session_closed(
    state: StateManagementInterface,
    *,
    host: object,
    host_ref: object,
    directed_by: str,
    tmux: Sequence[str] | None = None,
    reason_kind: str = UNKNOWN,
    exit_status: object = None,
) -> dict[str, Any]:
    """A host reported that its session ``host_ref`` closed: end the records
    that name it, if the exact check agrees.

    A headless notice may carry the child's ``exit_status``; when it does, the
    records ended take :func:`reason_for_exit_status` of it and the cause names
    it. A tmux notice cannot say why, so its reason is ``reason_kind`` (unknown
    unless a caller that knows passes one), whatever status it carries. A status
    that is neither None nor an int is refused before anything is read or written.
    """
    if not isinstance(host, str) or host not in _HOSTS_WITH_NOTICE:
        raise SessionEndError("parameter_invalid", f"host must be one of {', '.join(_HOSTS_WITH_NOTICE)}")
    if not isinstance(host_ref, str) or not host_ref.strip():
        raise SessionEndError("parameter_invalid", "host_ref must be a non-blank string")
    if exit_status is not None and (not isinstance(exit_status, int) or isinstance(exit_status, bool)):
        raise SessionEndError("parameter_invalid", "exit_status must be an integer when given")
    cause = f"{host} reported host session {host_ref} closed"
    if host == "headless" and exit_status is not None:
        reason_kind = reason_for_exit_status(exit_status)
        cause = f"{cause} (exit status {exit_status})"
    rows = list_managed_sessions(
        state,
        {"host": host, "host_ref": host_ref, "lifecycle_state": list(_LIVE_STATES)},
    )
    outcome = end_records_if_gone(
        state,
        rows,
        cause=cause,
        directed_by=directed_by,
        tmux=tmux,
        reason_kind=reason_kind,
        classify_provider_refusal=True,
    )
    _record_host_ends(state, rows, set(outcome["ended"]))
    return {"host": host, "host_ref": host_ref, **outcome}


def _self_reported_reason(outcome: object) -> str:
    """The typed reason for a session's own outcome: none given is unknown."""
    if outcome is None:
        return UNKNOWN
    if isinstance(outcome, str) and outcome in _SELF_REPORTED_OUTCOMES:
        return outcome
    raise SessionEndError("parameter_invalid", f"outcome must be {' or '.join(_SELF_REPORTED_OUTCOMES)} when given")


def end_reported_session(
    state: StateManagementInterface,
    *,
    agent_instance_id: object,
    reason: object,
    directed_by: str,
    outcome: object = None,
) -> dict[str, Any]:
    """A session reported its own end: record it, with no host check.

    ``outcome`` is the session's own typed result, ``finished`` or ``failed``;
    none given records ``unknown`` and any other value is refused before anything
    is written. The result carries the record's ``end_reason`` as read back.
    """
    if not isinstance(agent_instance_id, str) or not agent_instance_id.strip():
        raise SessionEndError("parameter_invalid", "agent_instance_id must be a non-blank string")
    reason_kind = _self_reported_reason(outcome)
    instance = agent_instance_id.strip()
    try:
        row = read_managed_session(state, instance)
    except SessionNotFoundError as exc:
        raise SessionEndError("session_not_found", f"no managed session {instance!r}") from exc
    if row["lifecycle_state"] not in _LIVE_STATES:
        _record_ended_window(state, row)
        return {
            "agent_instance_id": instance,
            "ended": False,
            "already_ended": True,
            "lifecycle_state": row["lifecycle_state"],
            "end_reason": end_reason_of(row),
        }
    said = reason.strip() if isinstance(reason, str) else ""
    ended = _end_with_provider_refusal(
        state,
        row,
        why=f"the session reported its own end ({said or 'no reason given'})",
        observation=None,
        directed_by=directed_by,
        reason_kind=reason_kind,
    )
    after = read_managed_session(state, instance)
    if ended:
        _record_ended_window(state, after)
    return {
        "agent_instance_id": instance,
        "ended": ended,
        "already_ended": False,
        "lifecycle_state": after["lifecycle_state"],
        "end_reason": end_reason_of(after),
    }
