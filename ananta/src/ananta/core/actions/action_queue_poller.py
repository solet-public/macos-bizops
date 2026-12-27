"""
ActionQueuePoller - Simple, reliable background service for processing queued actions.

This replaces the complex trigger-based approach with a simple polling mechanism
that checks for queued actions every 1-2 seconds and processes them reliably.

Phase 1 Enhancement: ExecutionContext lifecycle management.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ananta.core.actions import _measured_action_lane as measured_lane
from ananta.core.actions import action_queue_types as queue_types
from ananta.core.actions.action_arguments import ActionArguments
from ananta.core.actions.action_attachments import ActionAttachments
from ananta.core.actions.action_completion import ActionCompletion
from ananta.core.actions.action_execution import ActionExecution
from ananta.core.actions.action_failure import ActionFailure, typed_error_detail
from ananta.core.actions.action_path_liveness import (
    ACTION_PATH_LIVENESS,
    SLOW_ACTION_THRESHOLD_SECONDS,
)
from ananta.core.actions.action_records import ActionRecords
from ananta.core.actions.action_status_writes import ActionStatusWrites
from ananta.core.actions.action_work_products import ActionWorkProducts
from ananta.core.actions.detached_deploys import (
    DETACHED_DEPLOY_PROCESS_KEYS,
    DetachedDeploy,
    DetachedDeploys,
)
from ananta.core.actions.flow_error_routing import FlowErrorRouting
from ananta.core.actions.orphan_reaper import (
    reap_abandoned_pinned_rows,
    reap_orphaned_processing_actions,
)
from ananta.core.actions.queue_reader import QueueReader
from ananta.core.actions.result_templates import ResultTemplates
from ananta.core.actions.returned_actions import ReturnedActions
from ananta.core.state.flow_runtime_graph import FlowRuntimeGraph
from ananta.interfaces.state_service_protocol import StateServiceProtocol
from ananta.services.blob_storage_service import BlobStorageService

if TYPE_CHECKING:
    from ananta.core.orchestration.execution_context import ExecutionContextManager
    from ananta.services.context_management.service import ContextManagementService
    from ananta.services.discovery_service import DiscoveryService

logger = logging.getLogger(__name__)


# How often the D8 orphan reap runs, in poll cycles. At the default 1 s poll
# interval this is roughly every five minutes — far more often than the
# one-hour orphan threshold needs, and rare enough that the extra query is
# invisible against dispatch traffic.
_ORPHAN_REAP_EVERY_N_CYCLES = 300


def _log_if_slow(action: queue_types.QueuedAction, elapsed_seconds: float) -> None:
    """Log loudly when one dispatched action held the serial drain loop too long.

    Every action queued behind it waited that long too; see the action-queue
    fast-return contract and iss_30fb08fd.
    """
    if elapsed_seconds <= SLOW_ACTION_THRESHOLD_SECONDS:
        return
    logger.error(
        "SLOW_ACTION: action %s (%s) held the serial dispatch loop for %.1fs (threshold %.0fs); every queued action waited behind it",
        action.id,
        action.process_key,
        elapsed_seconds,
        SLOW_ACTION_THRESHOLD_SECONDS,
    )


class ActionQueuePoller:
    """
    Background service that polls for queued actions and processes them.

    Much simpler and more reliable than database triggers.
    """

    #: Color-active gate (see ``set_is_active_color_getter``); ``None`` means
    #: always active, including for fixtures that bypass the constructor.
    _is_active_color_getter: Callable[[], bool] | None = None

    def __init__(
        self,
        state_service: StateServiceProtocol,
        action_processor: queue_types.ActionProcessorProtocol,
        flow_runtime_graph: FlowRuntimeGraph,
        action_factory: queue_types.ActionFactoryProtocol,
        execution_context_manager: "ExecutionContextManager | None" = None,
        memory_service: queue_types.MemoryServiceProtocol | None = None,
        blob_storage_service: BlobStorageService | None = None,
        context_management_service: "ContextManagementService | None" = None,
        discovery_service: "DiscoveryService | None" = None,
        io_interface_service: queue_types.IOInterfaceServiceProtocol | None = None,
        app_home: str = "",
        poll_interval: float = 1.0,
        max_actions_per_poll: int = 10,
        inference_model_name: str | None = None,
    ) -> None:
        # FAIL-FAST: blob_storage_service is required for attachment extraction
        if blob_storage_service is None:
            raise RuntimeError("BlobStorageService is required for ActionQueuePoller. Attachment extraction cannot work without it.")

        self.state_service = state_service
        self.poll_interval = poll_interval

        attachments = ActionAttachments(action_factory, blob_storage_service, io_interface_service)
        work_products = ActionWorkProducts(state_service, memory_service)
        records = ActionRecords(state_service)
        result_templates = ResultTemplates(action_factory)
        arguments = ActionArguments(discovery_service, memory_service, work_products)
        self.status_writes = ActionStatusWrites(state_service, flow_runtime_graph, records)
        self.deploys = DetachedDeploys(records)
        flow_errors = FlowErrorRouting(state_service, action_factory, inference_model_name, records, self.status_writes)
        returned_actions = ReturnedActions(action_factory, context_management_service, arguments, attachments, flow_errors)
        self.failure = ActionFailure(flow_runtime_graph, action_factory, records, self.status_writes, flow_errors)
        completion = ActionCompletion(
            state_service,
            flow_runtime_graph,
            memory_service,
            attachments,
            records,
            self.status_writes,
            self.failure,
            flow_errors,
            returned_actions,
            work_products,
            result_templates,
        )
        self.queue_reader = QueueReader(state_service, max_actions_per_poll, records, self.deploys, self.failure)
        self.execution = ActionExecution(
            action_processor,
            execution_context_manager,
            flow_runtime_graph,
            arguments,
            attachments,
            completion,
            self.failure,
            flow_errors,
        )

        # Register cleanup callback with FRG
        flow_runtime_graph.register_completion_callback(attachments.cleanup_pending_attachments)

        self.running = False
        self.poller_task: asyncio.Task[None] | None = None
        # L3 blue-green Slice D: optional color-active gate. When set, the
        # poll loop skips claim/dispatch on each tick where the callable
        # returns False. Default-None means always-active (backward-compat
        # for legacy / no-router deployments). The orchestrator binds this
        # to `lambda: self.is_active_color` in _delegate_action_attributes.
        self._is_active_color_getter: Callable[[], bool] | None = None
        # Metrics
        self.total_actions_processed = 0
        self.total_poll_cycles = 0
        self.last_poll_time: datetime | None = None
        bind_completion = getattr(action_processor, "bind_registered_completion_handler", None)
        if callable(bind_completion):
            bind_completion(completion.complete_registered_job)

    def set_is_active_color_getter(self, getter: Callable[[], bool]) -> None:
        """Wire the orchestrator's color-active flag into the poll loop (L3 Slice D).

        When set, each poll-loop iteration consults the getter; False skips
        the SKIP LOCKED claim and dispatch path while keeping the loop alive
        so resume is instant. Distinct from ``self.running``: ``running=False``
        means stop forever; the getter returning False means temporarily
        quiesce while the active color serves.
        """
        self._is_active_color_getter = getter

    def set_plan_lifecycle_resolver(
        self,
        resolver: Callable[[], object | None],
    ) -> None:
        """Wire lazy plan-lifecycle resolution for deterministic advancement.

        The poller is constructed before plugin bindings exist, so the
        deterministic-continuation path cannot capture the plan-lifecycle
        service at build time. The orchestrator binds this resolver in
        ``_delegate_action_attributes`` (the same site as the color getter);
        action completion consults it at advance time.
        """
        self.execution.completion.plan_lifecycle_resolver = resolver

    async def start(self) -> None:
        """Start the background polling loop"""
        if self.running:
            logger.error("ActionQueuePoller already running")
            return
        self.running = True
        self.poller_task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        """Stop the polling loop gracefully"""
        if not self.running:
            return
        self.running = False

        deploy = self.deploys.running_deploy()
        for task in (self.poller_task, None if deploy is None else deploy.task):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await measured_lane.stop(self.deploys)

    async def _poll_loop(self) -> None:
        """Main polling loop - runs continuously until stopped.

        L3 blue-green Slice D: when the orchestrator's color-active getter
        is bound and returns False, the tick skips ``_poll_once`` so no
        actions get claimed on this color. The loop keeps cycling so the
        deployment plugin can flip back to active without restart.
        """
        while self.running:
            try:
                if self._is_active_color_getter is None or self._is_active_color_getter():
                    await self._poll_once()
                    self.total_poll_cycles += 1
                    self.last_poll_time = datetime.now(UTC)
                    await measured_lane.run_blocking(self._maybe_reap_orphans)

            except Exception as e:
                logger.error(f"Error in polling cycle: {e}", exc_info=True)
                # Continue polling despite errors

            # Wait for next poll cycle
            await asyncio.sleep(self.poll_interval)

    async def _poll_once(self) -> None:
        """Execute one polling cycle"""
        self.deploys.report_stalled_deploy()
        measured_lane.report(self.deploys)
        # Query for queued actions
        queued_actions = await self.queue_reader.get_queued_actions()

        if not queued_actions:
            # D5: stamp the heartbeat on an EMPTY cycle too. If only productive
            # cycles refreshed it, a quiet platform would be indistinguishable
            # from a frozen one and the liveness signal would reproduce the
            # exact ambiguity it exists to remove.
            ACTION_PATH_LIVENESS.record_poll_cycle(queue_depth=0, dispatched=0)
            return

        # Claim and execute ONE row at a time.  Claiming a fetched batch up
        # front used to prevent a concurrent poller from seeing its rows, but
        # it also meant that a stall in the first handler stranded every later
        # row in ``processing`` without ever entering its handler.  The claim
        # below is a conditional update (id + status=queued), so it preserves
        # the concurrent-poller exclusion without claiming work we have not
        # actually begun.
        dispatched = 0
        for action in queued_actions:
            if measured_lane.color_gated_off(self._is_active_color_getter):
                # A swap gated this colour off mid-batch (the deploy's own thread
                # does it). The rest stays queued for the new colour; claiming it
                # here could claim this colour's own complete_swap.
                break
            is_deploy = action.process_key in DETACHED_DEPLOY_PROCESS_KEYS
            running = self.deploys.running_deploy()
            if is_deploy and running is not None:
                # One deploy at a time: this row stays queued, unclaimed.
                self.deploys.note_held_back(running, action.id, action.process_key)
                continue
            if measured_lane.held(self.deploys, action.process_key):
                continue
            if not await measured_lane.run_blocking(self.status_writes.mark_action_processing, action.id):
                # A competing poller or a cancellation transitioned the row
                # after our bounded queue read.  This poller did not acquire
                # it, so it must never execute it.
                continue
            if is_deploy:
                # Not awaited: a deploy is minutes to hours of build and swap,
                # and everything queued behind it would wait that long.
                ACTION_PATH_LIVENESS.begin_detached_deploy(
                    action_id=action.id,
                    process_key=action.process_key,
                )
                self.deploys.detached_deploy = DetachedDeploy(
                    action.id,
                    action.process_key,
                    asyncio.create_task(self._run_detached_deploy(action)),
                )
                dispatched += 1
                continue
            if measured_lane.start(self.deploys, action, lambda queued: self._dispatch_claimed(queued)):
                dispatched += 1
                continue
            # Name the in-flight action for /health before entering it, so a
            # handler that never returns is identified, not just inferred.
            ACTION_PATH_LIVENESS.begin_action(
                action_id=action.id,
                process_key=action.process_key,
            )
            try:
                dispatched += await self._dispatch_claimed(action)
            finally:
                _log_if_slow(action, ACTION_PATH_LIVENESS.end_action())

        # Stamped only after the drain loop returns. That placement is the
        # signal: a handler that holds the GIL (the 2026-08-15 failure mode)
        # never lets this line run, so the age grows and the stall becomes
        # visible from the still-serving HTTP surface.
        ACTION_PATH_LIVENESS.record_poll_cycle(
            queue_depth=self.queue_reader.last_observed_queue_depth,
            dispatched=dispatched,
        )

    async def _dispatch_claimed(self, action: queue_types.QueuedAction) -> int:
        """Run one claimed action; 1 if it dispatched, 0 if it failed (row marked failed)."""
        try:
            await self.execution.process_action(action)
        except Exception as e:
            logger.error(f"Failed to process action {action.id}: {e}", exc_info=True)
            # Mark action as failed, carrying the exception's typing when it
            # has any — str(e) alone discards an AnantaError's error_code.
            await measured_lane.run_blocking(
                self.failure.mark_action_failed,
                action.id,
                str(e),
                error_detail=typed_error_detail(e),
            )
            return 0
        self.total_actions_processed += 1
        return 1

    async def _run_detached_deploy(self, action: queue_types.QueuedAction) -> None:
        """Dispatch a claimed deploy row off the drain loop, with the loop's own semantics."""
        started = time.monotonic()
        try:
            await self._dispatch_claimed(action)
            await self.deploys.wait_owned_deploy_outcome(action, lambda: self.poll_interval)
        except Exception:
            # The failure write itself raised. In the loop that reaches
            # ``_poll_loop``'s handler; nothing awaits this task, so say it here.
            logger.error(
                "DEPLOY_DETACHED_UNRECORDED: action %s (%s) could not be recorded; the row is left processing for the orphan reaper",
                action.id,
                action.process_key,
                exc_info=True,
            )
            return
        finally:
            ACTION_PATH_LIVENESS.end_detached_deploy()
        logger.info(
            "DEPLOY_DETACHED: action %s (%s) ran %.1fs off the serial dispatch loop",
            action.id,
            action.process_key,
            time.monotonic() - started,
        )

    def _maybe_reap_orphans(self) -> None:
        """Run the D8 orphan reap occasionally, never on every cycle.

        Gated on a cycle count rather than run inline because the reap issues
        its own query and the poll loop is serial — a per-cycle reap would add
        a database round trip to the platform's hottest loop for work that only
        matters on the timescale of hours.

        Failures are swallowed with a log: an orphan reap is maintenance, and
        it must never be able to take down the dispatch loop that carries every
        session's work. This is the one place where continuing past an error is
        clearly right.
        """
        if self.total_poll_cycles % _ORPHAN_REAP_EVERY_N_CYCLES != 0:
            return
        try:
            reap_orphaned_processing_actions(
                self.state_service,
                live_action_ids=self.deploys.live_detached_action_ids(),
            )
            reap_abandoned_pinned_rows(
                self.state_service,
                own_instance_id=self.queue_reader.own_instance_id(),
            )
        except Exception as exc:  # noqa: BLE001 — maintenance must not stop dispatch
            logger.error("Orphan reap pass failed: %s", exc, exc_info=True)

    def get_metrics(self) -> dict[str, object]:
        """Get polling metrics for monitoring"""
        return {
            "running": self.running,
            "total_actions_processed": self.total_actions_processed,
            "total_poll_cycles": self.total_poll_cycles,
            # Non-zero means one action row executed more than once while this
            # process was up (adopter issue #9's upstream cause). Every increment
            # has a matching DOUBLE-EXECUTION DETECTED warning carrying the
            # action_id and both timestamps.
            "total_double_executions_detected": self.status_writes.total_double_executions_detected,
            "last_poll_time": self.last_poll_time.isoformat() if self.last_poll_time else None,
            "poll_interval": self.poll_interval,
            "max_actions_per_poll": self.queue_reader.max_actions_per_poll,
        }
