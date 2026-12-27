"""The choreography worker: it submits the start record check."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from .constants import PLUGIN_NAME

if TYPE_CHECKING:
    from ananta.core.state.async_job_manager import AsyncJobManager

__all__ = ["ChoreographyWorker"]

logger = logging.getLogger(__name__)


class ChoreographyWorker:
    """Wait for the job manager and submit the start record check."""

    _CHOREOGRAPHY_POLL_INTERVAL_SECONDS = 2.0

    def __init__(
        self,
        *,
        get_name: Callable[[], str],
        get_job_manager: Callable[[], AsyncJobManager | None],
        submit_start_record_check: Callable[[], None],
    ) -> None:
        self._get_name = get_name
        self._get_job_manager = get_job_manager
        self._submit_start_record_check = submit_start_record_check
        self._choreography_stop_event = threading.Event()
        self._choreography_worker_thread: threading.Thread | None = None

    def _start_choreography_worker(self) -> None:
        """Start the single dedicated worker thread."""
        self._choreography_stop_event.clear()
        self._choreography_worker_thread = threading.Thread(
            target=self._choreography_worker_loop,
            name=f"{PLUGIN_NAME}-choreography-worker",
            daemon=True,
        )
        self._choreography_worker_thread.start()

    def _stop_choreography_worker(self) -> None:
        self._choreography_stop_event.set()
        thread = self._choreography_worker_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=30.0)
            if thread.is_alive():
                logger.error("%s choreography worker did not stop within timeout", self._get_name())
        self._choreography_worker_thread = None

    def _choreography_worker_loop(self) -> None:
        """Submit the start record check once the job manager is there; a
        per-tick ``except Exception`` keeps a failure from killing the loop."""
        while not self._choreography_stop_event.is_set():
            try:
                if self._get_job_manager() is not None:
                    self._submit_start_record_check()
            except Exception:
                logger.exception("%s choreography worker loop error", self._get_name())
            self._choreography_stop_event.wait(self._CHOREOGRAPHY_POLL_INTERVAL_SECONDS)
        logger.debug("%s choreography worker loop exited", self._get_name())
