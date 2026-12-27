"""Bounded submission adapters for the session-launch family only.

The launch activity record is one process-wide set of the supplier launch
operations this process is still running. A supplier operation id
(``session-supply-`` plus 32 lowercase hex digits) is minted only by
:func:`begin_supply_operation`, which enters it before the slot reservation and
so before any claim naming it can commit. It leaves exactly once, after its
exit's cleanup. Absence from the record is therefore positive proof that a
supplier launch owned by this process can no longer run (``self_idle``). Other
operation ids (such as ``launch-``) are never entered, so their absence
proves nothing.
"""

import logging
import os
import re
import secrets
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Final

from ananta.core.state.async_job_manager import AsyncJobManager
from ananta.interfaces.state_service_protocol import StateServiceProtocol

from .constants import PLUGIN_NAME
from .session_launch_store import (
    LaunchBusyError,
    _own_start_token,  # pyright: ignore[reportPrivateUsage]  # noqa: PLC2701 -- the one cached reading of this process's token
    bind_launch_job,
    owner_alive,
    recorded_owner_pid,
    release_launch,
    reserve_launch,
)
from .tmux_launch_fault import fault_site, fault_text

logger = logging.getLogger(__name__)
LaunchOperation = Callable[[], dict[str, object]]
TERMINAL_JOB_STATUSES = frozenset({"completed", "error", "cancelled"})
SUPPLY_OPERATION_PREFIX: Final = "session-supply-"
_SUPPLY_OPERATION = re.compile(r"session-supply-[0-9a-f]{32}")
_ACTIVE_SUPPLY_OPERATIONS: set[str] = set()
_ACTIVITY = threading.Lock()


class LaunchRefusal(RuntimeError):  # noqa: N818 -- a refusal in this module's own words
    """A launch fault worded by this plugin from fixed words; its text may be stored and replied."""


def launch_fault_text(exc: BaseException) -> str:
    """A launch fault's stored or replied text: this plugin's own sentence, else class and number."""
    return str(exc) if isinstance(exc, LaunchRefusal) else fault_text(exc)


def begin_supply_operation() -> str:
    """Mint a fresh supplier launch operation id and enter it in the activity record."""
    operation_id = f"{SUPPLY_OPERATION_PREFIX}{secrets.token_hex(16)}"
    with _ACTIVITY:
        _ACTIVE_SUPPLY_OPERATIONS.add(operation_id)
    return operation_id


def end_supply_operation(operation_id: str) -> None:
    """Leave the activity record; a no-op for an id that was never entered."""
    with _ACTIVITY:
        _ACTIVE_SUPPLY_OPERATIONS.discard(operation_id)


def active_supply_operations() -> frozenset[str]:
    """The supplier launch operations this process is still running."""
    with _ACTIVITY:
        return frozenset(_ACTIVE_SUPPLY_OPERATIONS)


def _self_idle(owner: dict[str, object]) -> bool:
    """This process owns the launch and has finished with it.

    The recorded pid and nonblank start token must be this process's own, and the
    operation must be a supplier id absent from the activity record, read under its lock.
    """
    own_pid = os.getpid()
    recorded = owner.get("owner_started")
    operation_id = owner.get("operation_id")
    if recorded_owner_pid(owner) != own_pid or not isinstance(recorded, str) or not recorded or recorded != _own_start_token(own_pid):
        return False
    if not isinstance(operation_id, str) or _SUPPLY_OPERATION.fullmatch(operation_id) is None:
        return False
    with _ACTIVITY:
        return operation_id not in _ACTIVE_SUPPLY_OPERATIONS


def _require_success(result: dict[str, object]) -> dict[str, object]:
    data = result.get("data")
    if result.get("action_status") != "completed" or not isinstance(data, dict):
        raise LaunchRefusal(f"Launch job persistence failed: action_status={result.get('action_status')!r}")
    return data


def _terminal_outcome(result: dict[str, object]) -> dict[str, object]:
    failed = result.get("action_status") in {"error", "failed"} or result.get("success") is False
    updates: dict[str, object] = {"status": "error" if failed else "completed", "result": result}
    if failed:
        error = result.get("error")
        updates["error"] = error if isinstance(error, dict) else {"message": str(error)}
    return updates


def finish_launch(
    manager: AsyncJobManager,
    state: StateServiceProtocol,
    operation_id: str,
    job_id: str,
    updates: dict[str, object],
) -> None:
    """Release only after observing durable terminal data, even if push failed."""
    updated = manager.update_job(job_id, updates)
    data = updated.get("data")
    if not isinstance(data, dict) or data.get("outcome_committed") is not True:
        raise LaunchRefusal(f"Launch {operation_id} retained: terminal outcome not committed: action_status={updated.get('action_status')!r}")
    release_launch(state, operation_id, os.getpid())
    if updated.get("action_status") != "completed":
        logger.error("Launch %s terminal outcome persisted; completion delivery failed: action_status=%r", operation_id, updated.get("action_status"))


def owner_is_gone(manager: AsyncJobManager, owner: dict[str, object], alive: bool | None) -> str:
    """The inactive-launch proof: why this launch can no longer run, else "".

    ``owner`` carries the recorded ``owner_pid``, ``owner_started`` (start token),
    ``operation_id`` and ``job_id``, as a reservation row or a supply claim records
    them. Proven when the bound job reads terminal (``terminal_job``), the recorded
    process no longer runs (``alive`` is False: ``dead_owner``), or this process owns
    the supplier launch and has left the activity record (``self_idle``). A blank
    token, ``alive`` None, an absent job or an unknown lookup proves nothing. The
    caller reads liveness once and passes it in.
    """
    job_id = owner.get("job_id")
    if isinstance(job_id, str) and job_id:
        data = manager.get_job(job_id).get("data")
        job = data.get("job") if isinstance(data, dict) else None
        if isinstance(job, dict) and job.get("status") in TERMINAL_JOB_STATUSES:
            return "terminal_job"
    if alive is False:
        return "dead_owner"
    return "self_idle" if _self_idle(owner) else ""


def reserve_reconciling(
    manager: AsyncJobManager,
    state: StateServiceProtocol,
    operation_id: str,
    job_id: str = "",
) -> None:
    """Reserve, releasing a provably gone owner once; a second conflict raises LaunchBusyError."""
    try:
        reserve_launch(state, operation_id, job_id)
        return
    except LaunchBusyError as exc:
        owner = exc.owner
        alive = owner_alive(owner)
        reason = owner_is_gone(manager, owner, alive)
        if not reason:
            if alive is None:
                logger.warning(
                    "Launch reservation kept: operation=%s job=%s reason=owner_unproven",
                    owner.get("operation_id"),
                    owner.get("job_id"),
                )
            raise
    release_launch(state, str(owner.get("operation_id")), recorded_owner_pid(owner))
    logger.warning(
        "Launch reservation released: operation=%s job=%s reason=%s",
        owner.get("operation_id"),
        owner.get("job_id"),
        reason,
    )
    reserve_launch(state, operation_id, job_id)


@dataclass(frozen=True, slots=True)
class ReservedLaunch:
    """What a decision made under the reservation admitted.

    ``parameters`` are persisted on the job and must hold no secret. ``bind`` records
    the new job id on the caller's own decision. ``not_run`` cleans up a launch that
    recorded no start; it runs on every exit before the operation is invoked, and the
    operation runs it itself on its own exits before recording a start.
    """

    parameters: dict[str, object]
    operation: LaunchOperation
    bind: Callable[[str], None]
    not_run: Callable[[], None]


def _operation_failed(exc: Exception) -> dict[str, object]:
    return {"status": "error", "error": {"code": "launch_operation_failed", "message": launch_fault_text(exc)}}


def _execute(manager: AsyncJobManager, job_id: str, operation: LaunchOperation) -> tuple[dict[str, object], bool]:
    """The job's terminal updates, and whether ``operation`` was invoked."""
    try:
        _require_success(manager.update_job(job_id, {"status": "processing"}))
    except Exception as exc:
        return _operation_failed(exc), False
    try:
        return _terminal_outcome(operation()), True
    except Exception as exc:
        return _operation_failed(exc), True


def _settle_not_run(
    manager: AsyncJobManager,
    state: StateServiceProtocol,
    operation_id: str,
    job_id: str,
    launch: ReservedLaunch,
    error: object,
) -> None:
    """Clean up a launch that recorded no start: its own cleanup, the job's error, then the slot.

    A cleanup failure is logged and leaves the slot reserved. The caller still leaves the
    activity record afterwards, so self-idle proof frees the slot at the next reservation.
    """
    try:
        launch.not_run()
    except Exception as exc:
        logger.error("Launch %s not-run cleanup failed; reservation retained until self-idle proof frees it: %s at %s", operation_id, fault_text(exc), fault_site(exc))
        return
    try:
        if job_id:
            finish_launch(manager, state, operation_id, job_id, {"status": "error", "error": error})
        release_launch(state, operation_id, os.getpid())
    except Exception as exc:
        logger.error("Launch %s not run; its job outcome or slot release failed and the reservation is retained: %s at %s", operation_id, fault_text(exc), fault_site(exc))


class SessionLaunchJobs:
    """One running operation, zero pending backlog, no stale-job replay."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-launch")
        self._admission = threading.BoundedSemaphore(1)
        self._control = threading.Lock()
        self._active_owner: dict[str, object] = {}
        self._stopped = threading.Event()
        self.future: Future[None] | None = None

    def start(self) -> None:
        with self._control:
            if self._stopped.is_set():
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-launch")
                self._stopped.clear()

    def stop(self) -> None:
        """Stop admission. An outstanding worker keeps its durable ownership."""
        with self._control:
            self._stopped.set()
            if self._active_owner:
                logger.warning("Launch worker stopping with outstanding ownership: %r", self._active_owner)
            self._executor.shutdown(wait=False, cancel_futures=False)

    def submit(
        self,
        *,
        manager: AsyncJobManager,
        state: StateServiceProtocol,
        action_name: str,
        parameters: dict[str, object],
        context: dict[str, object],
        operation: LaunchOperation,
    ) -> dict[str, object]:
        """Validate context, reserve, persist, hand off, and return the canonical id."""
        _require_context(context)
        operation_id = f"launch-{secrets.token_hex(16)}"
        self._admit(operation_id)
        try:
            reserve_reconciling(manager, state, operation_id)
        except Exception:
            self._release_local(operation_id)
            raise
        return self._submit_reserved(manager, state, operation_id, action_name, parameters, context, operation, None)

    def submit_decided[T](
        self,
        *,
        manager: AsyncJobManager,
        state: StateServiceProtocol,
        operation_id: str,
        action_name: str,
        context: dict[str, object],
        decide: Callable[[], tuple[T, ReservedLaunch | None]],
    ) -> T:
        """Reserve, decide while the slot stays reserved, then launch what the decision admitted.

        ``operation_id`` comes from :func:`begin_supply_operation`. ``decide`` returns the
        caller's answer and, when it committed a start, the launch to run; the slot is
        released at once when it committed none. Every exit leaves the activity record
        exactly once, after that exit's cleanup. A reservation conflict raises
        :class:`LaunchBusyError`; a launch hand-off failure raises after its not-run cleanup.
        """
        try:
            _require_context(context)
            self._admit(operation_id)
        except BaseException:
            end_supply_operation(operation_id)
            raise
        try:
            reserve_reconciling(manager, state, operation_id)
        except BaseException:
            self._release_local(operation_id)
            raise
        try:
            answer, launch = decide()
        except BaseException:
            self._release_reserved(state, operation_id)
            raise
        if launch is None:
            self._release_reserved(state, operation_id)
        else:
            self._submit_reserved(manager, state, operation_id, action_name, launch.parameters, context, launch.operation, launch)
        return answer

    def _admit(self, operation_id: str) -> None:
        with self._control:
            if self._stopped.is_set():
                raise LaunchRefusal("Session launch admission is stopped")
            if not self._admission.acquire(blocking=False):
                raise LaunchBusyError(dict(self._active_owner))
            self._active_owner = {"operation_id": operation_id, "job_id": ""}

    def _release_reserved(self, state: StateServiceProtocol, operation_id: str) -> None:
        try:
            release_launch(state, operation_id, os.getpid())
        finally:
            self._release_local(operation_id)

    def _release_local(self, operation_id: str) -> None:
        with self._control:
            self._active_owner = {}
            self._admission.release()
        end_supply_operation(operation_id)

    def _submit_reserved(
        self,
        manager: AsyncJobManager,
        state: StateServiceProtocol,
        operation_id: str,
        action_name: str,
        parameters: dict[str, object],
        context: dict[str, object],
        operation: LaunchOperation,
        launch: ReservedLaunch | None,
    ) -> dict[str, object]:
        job_id = ""
        try:
            receipt = manager.create_job(
                PLUGIN_NAME,
                action_name,
                request_data={"notes": f"Session launch: {action_name}", "parameters": parameters, "context": context, "operation_id": operation_id},
                job_metadata={**context, "operation_id": operation_id},
            )
            data = _require_success(receipt)
            value = data.get("job_id")
            if not isinstance(value, str) or not value:
                raise LaunchRefusal("Launch job creation returned no canonical job id")
            job_id = value
            bind_launch_job(state, operation_id, job_id)
            if launch is not None:
                launch.bind(job_id)
            with self._control:
                self._active_owner["job_id"] = job_id
                if self._stopped.is_set():
                    raise LaunchRefusal("Session launch admission stopped before worker submission")
                self.future = self._executor.submit(self._run, manager, state, operation_id, job_id, operation, launch)
            return receipt
        except Exception as exc:
            error = {"code": "launch_admission_failed", "message": launch_fault_text(exc)}
            try:
                if launch is not None:
                    _settle_not_run(manager, state, operation_id, job_id, launch, error)
                elif job_id:
                    finish_launch(manager, state, operation_id, job_id, {"status": "error", "error": error})
                else:
                    release_launch(state, operation_id, os.getpid())
            finally:
                self._release_local(operation_id)
            raise

    def _run(
        self,
        manager: AsyncJobManager,
        state: StateServiceProtocol,
        operation_id: str,
        job_id: str,
        operation: LaunchOperation,
        launch: ReservedLaunch | None,
    ) -> None:
        try:
            updates, invoked = _execute(manager, job_id, operation)
            if launch is not None and not invoked:
                _settle_not_run(manager, state, operation_id, job_id, launch, updates["error"])
            else:
                finish_launch(manager, state, operation_id, job_id, updates)
        except Exception as exc:
            # The durable reservation survives this process and blocks replay.
            logger.error("Launch %s needs reconciliation; reservation retained: %s at %s", operation_id, fault_text(exc), fault_site(exc))
        finally:
            self._release_local(operation_id)


def _require_context(context: Mapping[str, object]) -> None:
    for name in ("session_id", "flow_id"):
        value = context.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Launch submission requires server-injected {name}")
