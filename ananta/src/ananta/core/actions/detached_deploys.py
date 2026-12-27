"""Track deploys that run off the serial action drain loop."""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

from ananta.core.actions import _measured_action_lane as measured_lane
from ananta.core.actions import action_queue_types as queue_types
from ananta.core.actions.action_path_liveness import (
    ACTION_PATH_LIVENESS,
    DEPLOY_REAP_EXEMPTION_CEILING_SECONDS,
    DEPLOY_STALL_THRESHOLD_SECONDS,
)
from ananta.core.actions.action_records import ActionRecords

logger = logging.getLogger(__name__)


# Process keys whose handler is a whole candidate build, restart and blue-green
# swap (apply_manifest reaches the same swap through ``_delegate_restart``).
# The drain loop starts these as a background task instead of awaiting them, so
# queued actions keep dispatching while a deploy runs (wgr_5de9baf3). At most one
# is in flight; another deploy row stays queued until it finishes.
DETACHED_DEPLOY_PROCESS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "service_interface::lifecycle_management_service::apply_manifest",
        "service_interface::self_deployment_service::restart_with_manifest",
        "service_interface::local_self_deployment_service::rollback_release",
        "service_interface::local_self_deployment_service::cutover_release",
    }
)


@dataclass
class DetachedDeploy:
    """The one deploy running off the drain loop, and what has been said about it."""

    action_id: str
    process_key: str
    task: asyncio.Task[None]
    #: Deploy rows already reported as held back behind this one (logged once each).
    held_back: set[str] = field(default_factory=set)
    #: When ``DEPLOY_STALLED`` was last logged, so it repeats once per interval.
    stall_logged_monotonic: float | None = None


class DetachedDeploys:
    #: The one deploy running off the drain loop; see
    #: ``DETACHED_DEPLOY_PROCESS_KEYS``. Class-level ``None`` so a poller built
    #: without ``__init__`` (smokes) starts with no deploy in flight.
    detached_deploy: DetachedDeploy | None = None

    def __init__(
        self,
        records: ActionRecords,
    ) -> None:
        self.records = records

    async def wait_owned_deploy_outcome(self, action: queue_types.QueuedAction, poll_interval: Callable[[], float]) -> None:
        """Keep the existing deploy slot through its exact owner's terminal write."""
        if not action.flow_token_id:
            return
        warned = False
        while True:
            try:
                job = await measured_lane.run_blocking(self.records.linked_job_for_token, action.flow_token_id)
                if job is None or job.get("status") in {"completed", "error", "cancelled"}:
                    return
            except Exception:
                if not warned:
                    logger.warning(
                        "DEPLOY_OWNER_UNMEASURED: retaining action %s until its owner outcome can be read",
                        action.id,
                        exc_info=True,
                    )
                    warned = True
            await asyncio.sleep(poll_interval())

    def running_deploy(self) -> DetachedDeploy | None:
        """The deploy still running off the loop, or ``None``."""
        deploy = self.detached_deploy
        return None if deploy is None or deploy.task.done() else deploy

    def note_held_back(self, deploy: DetachedDeploy, action_id: str, process_key: str) -> None:
        """Say once per row that a deploy row waits behind the in-flight deploy."""
        if action_id in deploy.held_back:
            return
        deploy.held_back.add(action_id)
        logger.warning(
            "DEPLOY_HELD_BACK: deploy action %s (%s) stays queued behind deploy %s (%s), in flight %.0fs; one deploy runs at a time",
            action_id,
            process_key,
            deploy.action_id,
            deploy.process_key,
            ACTION_PATH_LIVENESS.detached_deploy_age_seconds() or 0.0,
        )

    def report_stalled_deploy(self) -> None:
        """Log ``DEPLOY_STALLED`` at ERROR while the detached deploy is past the stall threshold.

        Once per threshold interval, not per cycle. A hung deploy no longer
        stops the poll cycle, so this and ``/health`` are how it is seen.
        """
        deploy = self.running_deploy()
        age = ACTION_PATH_LIVENESS.detached_deploy_age_seconds()
        if deploy is None or age is None or age <= DEPLOY_STALL_THRESHOLD_SECONDS:
            return
        now = time.monotonic()
        last = deploy.stall_logged_monotonic
        if last is not None and now - last < DEPLOY_STALL_THRESHOLD_SECONDS:
            return
        deploy.stall_logged_monotonic = now
        logger.error(
            "DEPLOY_STALLED: deploy action %s (%s) has been in flight %.0fs (stall threshold %.0fs); later deploy rows stay queued behind it, and the orphan reaper stops exempting it at %.0fs. A naturally completing task releases its slot; reaping its row does not cancel a hung task, whose slot requires process restart to release.",
            deploy.action_id,
            deploy.process_key,
            age,
            DEPLOY_STALL_THRESHOLD_SECONDS,
            DEPLOY_REAP_EXEMPTION_CEILING_SECONDS,
        )

    def live_detached_action_ids(self) -> frozenset[str]:
        """Ids of rows this process is running right now, off the drain loop.

        A deploy past ``DEPLOY_REAP_EXEMPTION_CEILING_SECONDS`` is not listed:
        the reaper then fails its row loudly instead of exempting it forever.
        """
        deploy = self.running_deploy()
        age = ACTION_PATH_LIVENESS.detached_deploy_age_seconds()
        if deploy is None or age is None or age > DEPLOY_REAP_EXEMPTION_CEILING_SECONDS:
            return measured_lane.live_ids(self)
        return frozenset({deploy.action_id}) | measured_lane.live_ids(self)

    def held_back_behind_deploy(self, row: dict[str, object]) -> bool:
        """True for a deploy row while a deploy runs, so it takes no dispatch slot.

        Left in the batch it would be skipped each cycle while still counting
        toward ``max_actions_per_poll``: enough retried deploy rows would
        starve everything behind them, the original defect again.
        """
        running = self.running_deploy()
        process_key = row.get("process_key")
        if running is None or process_key not in DETACHED_DEPLOY_PROCESS_KEYS:
            return False
        self.note_held_back(running, str(row.get("id")), str(process_key))
        return True
