"""Claim actions and write terminal action status and results."""

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from ananta.core.actions.action_records import COMPLETED_READ_STATUSES, ActionRecords
from ananta.core.actions.payload_bounds import (
    MAX_ACTION_PARAMETERS_BYTES,
)
from ananta.core.actions.state_update_result import (
    StateUpdateResultError,
    updated_row_count,
)
from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph, TokenState
from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)


def storable_failure_data(data: object, action_id: str) -> object:
    """The data of a failed action when it can be stored, else ``None``.

    Data that does not serialise, or is larger than the action-payload bound,
    is dropped with a log line so that the error is still stored and served.
    """
    if not data:
        return None
    try:
        size = len(json.dumps(data).encode("utf-8"))
    except (TypeError, ValueError, RecursionError) as exc:
        logger.error("Dropping the data of failed action %s, it is not JSON serialisable: %s", action_id, exc)
        return None
    if size > MAX_ACTION_PARAMETERS_BYTES:
        logger.error(
            "Dropping the data of failed action %s, it is %d bytes, over the %d byte bound",
            action_id,
            size,
            MAX_ACTION_PARAMETERS_BYTES,
        )
        return None
    return data


def _terminal_write_landed(
    result: ActionResult,
    action_id: str,
    status: str,
    expected_status: str,
) -> bool:
    """Whether a guarded terminal status write changed the row; log when it did not.

    Never raises: this runs inside the drain loop, and a raise from a failure
    write would re-enter failure handling. A malformed or failed state result
    is logged at ERROR; a zero-row write means the row was not in
    ``expected_status`` and is kept as it is. This function cannot know who
    moved it, so the log line does not guess.
    """
    try:
        updated = updated_row_count(result, what=f"terminal write of {action_id}")
    except StateUpdateResultError as exc:
        logger.error("TERMINAL_WRITE_UNCONFIRMED: action %s -> %s: %s", action_id, status, exc)
        return True
    if updated == 0:
        logger.warning(
            "TERMINAL_WRITE_SKIPPED: action %s was not '%s' when this process tried to mark it '%s'; the row was left unchanged (another writer changed or removed it)",
            action_id,
            expected_status,
            status,
        )
        return False
    return True


class ActionStatusWrites:
    def __init__(
        self,
        state_service: StateServiceProtocol,
        flow_runtime_graph: FlowRuntimeGraph,
        records: ActionRecords,
    ) -> None:
        self.state_service = state_service
        self._flow_runtime_graph = flow_runtime_graph
        self.records = records
        # Double executions of a SINGLE action row, detected on the success
        # path by ``_report_double_execution``. Process-local like the counters
        # above (reset on restart) — the durable half of the signal is the
        # WARNING log line, which carries the action_id and both timestamps.
        self.total_double_executions_detected = 0

    def mark_action_processing(self, action_id: str) -> bool:
        """Atomically claim one queued action, returning whether this poller won.

        The ``id`` plus ``status='queued'`` predicate is the state-interface
        compare-and-set: only one concurrent poller can transition a row to
        ``processing``.  A zero-row result is an expected lost claim (another
        poller, cancellation, or deletion won the transition), not a reason to
        execute a stale fetched row.  Any malformed or failed state-service
        result is raised rather than silently treated as a lost claim.
        """
        result = self.state_service.update_state(
            namespace="core",
            query={
                "table": "action_events",
                "filters": {
                    "id": action_id,
                    "status": ActionStatus.QUEUED.value,
                },
            },
            updates={"status": ActionStatus.PROCESSING.value},
        )
        if result.get("action_status") not in COMPLETED_READ_STATUSES:
            raise RuntimeError(f"Failed to claim queued action {action_id}: state-service status={result.get('action_status')!r}")
        data = result.get("data")
        if not isinstance(data, dict):
            raise RuntimeError(f"Failed to claim queued action {action_id}: missing data envelope")
        inner = data.get("result")
        if not isinstance(inner, dict):
            raise RuntimeError(f"Failed to claim queued action {action_id}: missing result envelope")
        updated = inner.get("updated")
        if isinstance(updated, bool) or not isinstance(updated, int):
            raise RuntimeError(f"Failed to claim queued action {action_id}: invalid updated count {updated!r}")
        if updated > 1:
            raise RuntimeError(f"Claim of action {action_id} updated {updated} rows (expected at most one)")
        return updated == 1

    def update_action_status_to_completed(
        self,
        action_id: str,
        on_status_written: Callable[[], None] | None = None,
    ) -> None:
        """Complete the action AND clear any ``error_message`` a prior attempt left.

        This writer used to set ``status`` alone, while its failure counterpart
        ``_update_action_status_to_failed`` sets ``status`` *and*
        ``error_message``. That asymmetry is the whole of adopter issue #9:
        ``error_message`` is one mutable column on the ``action_events`` row,
        but ``result`` is the LATEST of many ``action_results`` rows for the
        same action. When one action row executes twice — attempt 1 fails and
        stamps the column, attempt 2 succeeds and appends a result row — the
        envelope reader (``PlatformSurface.process_result``) pairs attempt 1's
        error with attempt 2's success. Both halves are real; they are from
        different executions.

        Clearing the column fixes the envelope. Clearing it SILENTLY would be
        worse than the bug: the stale column is currently the only surviving
        evidence that an action executed twice at all, so a bare clear would
        close the symptom and delete the instrument. Hence the split below —
        clear the field, and treat having had something to clear as a detected
        double execution worth announcing.

        An error envelope, malformed count or zero updated rows raises
        ``StateUpdateResultError`` inside ``_process_action``'s existing try,
        routing through ``_mark_action_failed(expected_status=PROCESSING)``
        without requeueing. It is deliberately NOT guarded
        on ``status='processing'``: that guard (review N1 of the iss_30fb08fd
        fix) would keep a failed row failed while this execution's success
        result is still stored and delivered -- the split envelope of #9 again.
        Held for a decision; see the unit report.
        """
        stale_error = self._read_stale_error_message(action_id)
        write_result = self.state_service.update_state(
            namespace="core",
            query={"table": "action_events", "filters": {"id": action_id}},
            updates={
                "status": ActionStatus.COMPLETED.value,
                # Explicit NULL, not an omission: the column is the merge
                # surface, so leaving it alone is what produced #9.
                "error_message": None,
            },
        )
        updated = updated_row_count(write_result, what=f"complete action {action_id}")
        if updated != 1:
            raise StateUpdateResultError(
                f"complete action {action_id}: expected one updated row, got {updated}",
            )
        if on_status_written is not None:
            on_status_written()
        if stale_error is not None:
            self._report_double_execution(action_id, stale_error)

    def _read_stale_error_message(self, action_id: str) -> str | None:
        """The action row's current ``error_message``, or ``None`` if it has none.

        Read immediately BEFORE the success write, because the write destroys
        it. A non-empty value here cannot have come from this execution — the
        dispatch branch is a strict ``if is_success: mark_completed else:
        mark_failed``, so one execution never travels both paths. It therefore
        means an EARLIER attempt at this same action row already failed.

        A read that does not come back is a blind spot for the detector, not a
        reason to fail the completion: it is announced (below) rather than
        swallowed, so a detector that has gone deaf is visible as such instead
        of looking like a quiet, race-free platform.
        """
        read = self.state_service.query_state(
            "core",
            {"table": "action_events", "filters": {"id": action_id}},
        )
        if read.get("action_status") not in COMPLETED_READ_STATUSES:
            logger.warning(
                "DOUBLE-EXECUTION DETECTOR BLIND: could not read action_events for %s before clearing error_message (read envelope status=%r); a stale error on this row would be cleared unannounced.",
                action_id,
                read.get("action_status"),
            )
            return None
        record = self.records.first_record(read)
        if record is None:
            # Routine: the row was deleted or cancelled between claim and
            # completion. Zero-affected is already tolerated by the write.
            return None
        value = self.records.opt_str(record, "error_message")
        if value is None or not value.strip():
            return None
        return value

    def _report_double_execution(self, action_id: str, stale_error: str) -> None:
        """Announce that one action row was executed more than once.

        Called only when the success path found a non-empty ``error_message``
        to clear. That is evidence, not housekeeping — the two attempts leave
        no per-process provenance in the rows, so this log line is currently
        the only place the race is observable at all. It carries the action_id
        and both timestamps so the gap between the attempts can be measured
        without re-deriving it from the tables.

        Deliberately WARNING, not DEBUG: the poller logs its successes at
        DEBUG, and a signal that only appears when debug logging happens to be
        on is not an instrument.
        """
        self.total_double_executions_detected += 1
        previous_at, previous_rows = self._previous_result_row_summary(action_id)
        logger.warning(
            "DOUBLE-EXECUTION DETECTED: action %s completed, but an earlier attempt at the SAME action row had already failed and stamped error_message. Clearing the stale error. previous_attempt_result_at=%s this_completion_at=%s previous_result_rows=%d detections_this_process=%d cleared_error_message=%r",
            action_id,
            previous_at if previous_at is not None else "unknown",
            datetime.now(UTC).isoformat(),
            previous_rows,
            self.total_double_executions_detected,
            stale_error,
        )

    def _previous_result_row_summary(self, action_id: str) -> tuple[str | None, int]:
        """``(created_at of the newest result row so far, how many exist)``.

        Read on the detection path only. ``_mark_action_completed`` stores THIS
        execution's result row after the status write, so every row visible
        here belongs to an earlier execution — the newest of them is when the
        attempt that stamped ``error_message`` recorded its outcome.

        Returns ``(None, 0)`` when the earlier attempt recorded no result row
        at all. That combination is itself informative: it is the signature of
        the adjacent defect where a second execution flips an already-failed
        action to ``completed`` and takes the early return before storing
        anything. Reporting it honestly beats inventing a timestamp.
        """
        read = self.state_service.query_state(
            "core",
            {"table": "action_results", "filters": {"core__action_events_id": action_id}},
        )
        records = self.records.query_records(read)
        if not records:
            return None, 0
        newest = max(records, key=lambda r: str(r.get("created_at") or ""))
        created_at = newest.get("created_at")
        # Stringify rather than type-guard: providers serialise this column as
        # an ISO string, but a datetime here must still reach the log line —
        # dropping it would report "unknown" for a timestamp we actually have.
        return (None if created_at is None else str(created_at)), len(records)

    def store_action_result(self, action_id: str, result: dict[str, object], process_key: str) -> None:
        """Store the result data in core__action_results table.

        Raises:
            RuntimeError: If storing the result fails
        """
        import json

        result_record = {
            "core__action_events_id": action_id,
            "result_data": json.dumps(result),
            "result_source": process_key,
        }

        store_result = self.state_service.write_state(namespace="core", data={"table": "action_results", "record": result_record})

        if store_result.get("action_status") != "completed":
            raise RuntimeError(f"Failed to store action result for {action_id}: {store_result}")

    def complete_action_token(
        self,
        flow_token_id: str | None,
        blocked: bool,
        result: dict[str, object],
        *,
        owned_job_completion: bool = False,
    ) -> None:
        """Owners retain success resolution; a guarded outcome fails the token."""
        if not flow_token_id:
            return
        if not owned_job_completion and self.records.token_has_linked_jobs(flow_token_id):
            # A fast worker may have completed already; FRG is monotonic.
            self._flow_runtime_graph.update_token_state(flow_token_id, TokenState.WAITING_JOB)
        else:
            result_summary = {"action_status": result.get("action_status", "completed")}
            self._flow_runtime_graph.complete_token(flow_token_id, success=not blocked, result_summary=result_summary)

    def update_action_status_to_failed(
        self,
        action_id: str,
        error_message: str,
        expected_status: ActionStatus = ActionStatus.PROCESSING,
    ) -> None:
        """Fail the action, guarded on its current status (tolerate zero-affected).

        ``expected_status`` is ``processing`` for every claimed row; only the
        pre-claim oversized-payload path passes ``queued``. The guard stops a
        late write from overwriting a row that already reached a terminal state
        elsewhere (review N1 of the iss_30fb08fd fix).
        """
        result = self.state_service.update_state(
            namespace="core",
            query={
                "table": "action_events",
                "filters": {"id": action_id, "status": expected_status.value},
            },
            updates={
                "status": ActionStatus.FAILED.value,
                "error_message": error_message,
            },
        )
        _terminal_write_landed(
            result,
            action_id,
            ActionStatus.FAILED.value,
            expected_status.value,
        )
