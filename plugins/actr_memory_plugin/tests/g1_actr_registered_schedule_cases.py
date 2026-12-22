"""Scheduler effects and boot-time receipt checks for ACT-R admission."""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from g1_actr_registered_admission_smoke import Harness


class Schedules:
    """An owned scheduler double: the census context cannot serve the real scheduling service."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.threads: list[str] = []
        self.created: list[str] = []

    def clear_scheduled_actions_by_tag(self, tag: str) -> dict[str, Any]:
        self.threads.append(threading.current_thread().name)
        self.entered.set()
        assert self.release.wait(5), "owned scheduler clear was not released"
        return {"action_status": "completed", "data": {"cleared_count": 0, "tag": tag}}

    def create_cron_schedule(self, **values: Any) -> dict[str, Any]:
        self.created.append(str(values["label"]))
        return {"action_status": "completed", "data": {"schedule_id": f"owned-{len(self.created)}"}}


def parked_schedule_install(harness: Harness) -> None:
    """The boot-time installer must return a receipt while the scheduler clear is parked."""
    schedules = harness.schedules
    schedules.entered.clear()
    schedules.release.clear()
    timer = threading.Timer(0.6, schedules.release.set)
    timer.start()
    try:
        response, elapsed = harness.dispatch("ensure_schedules", {})
        print(json.dumps({"ensure_schedules_handler_ms": elapsed * 1000, "scheduler_clear_reached": schedules.entered.is_set(), "response": response}), flush=True)
        assert elapsed < 0.050 and response["data"]["status"] == "queued", "ensure_schedules ran before returning a receipt"
        assert schedules.entered.wait(1), "the bound scheduler clear was not reached"
        assert not schedules.release.is_set(), "fixture released before the admission proof"
        job_id = response["data"]["job_id"]
        assert harness.runtime.job(job_id)["status"] == "processing", "the receipt did not come back while the scheduler clear was parked"
    finally:
        schedules.release.set()
        timer.cancel()
        timer.join()
    job = harness.terminal(response)
    assert job["result"]["schedules"] == ["memorization_queue", "strength_recompute", "consolidation"] and len(schedules.created) == 3, job
    assert schedules.threads == ["registered-actr_memory_plugin"], schedules.threads
    direct = harness.memory.ensure_schedules()
    assert isinstance(direct, dict) and "job_id" not in direct and direct["message"] == "Schedules already configured", direct
    print("PASS parked ensure_schedules: receipt before the scheduler clear, owner thread, full result in the job, direct callers synchronous")
