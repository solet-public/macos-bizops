"""F2: slow successful/failed state calls must leave the runtime loop responsive.

These tests exercise the shipped async entrypoints with deliberately slow I/O
seams and a ticker on the same loop. The old synchronous bodies stall it for
300 ms. Selected actions may overtake ordinary actions only under Main's
explicit allowlist ruling; ingest retains its serial completion fence.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import unittest
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

# Imports intentionally follow path selection: the shared editable venv must
# never silently substitute master's production modules for the tested lane.
from ananta.core.actions import _measured_action_lane as lane  # noqa: E402
from ananta.core.actions.action_attachments import ActionAttachments  # noqa: E402
from ananta.core.actions.action_completion import ActionCompletion  # noqa: E402
from ananta.core.actions.action_execution import ActionExecution  # noqa: E402
from ananta.core.actions.action_failure import ActionFailure  # noqa: E402
from ananta.core.actions.action_queue_poller import ActionQueuePoller  # noqa: E402
from ananta.core.actions.action_queue_types import QueuedAction  # noqa: E402
from ananta.core.actions.action_records import ActionRecords  # noqa: E402
from ananta.core.actions.action_status_writes import ActionStatusWrites  # noqa: E402
from ananta.core.actions.detached_deploys import DetachedDeploys  # noqa: E402
from ananta.core.actions.flow_error_routing import FlowErrorRouting  # noqa: E402
from ananta.core.actions.queue_reader import QueueReader  # noqa: E402
from ananta.core.orchestration.managers.process_registry_manager import ProcessRegistryManager  # noqa: E402
from ananta.error_handling import FrameworkError  # noqa: E402

assert Path(lane.__file__).resolve().is_relative_to(REPO_ROOT), lane.__file__

SLOW = 0.3
HEAVY = "service_interface::embedding_service::list_models"
FAST = "plugin::agent_messaging_plugin::report_alive"
INGEST = "service_interface::session_ledger_service::ingest_raw_chunk"


class _Backend:
    """Only the synchronous state boundary is replaced, including its envelope."""

    def __init__(self, delay: float, fail: bool = False, *, gated: bool = False, hang_guard: float = 30) -> None:
        self.delay, self.fail = delay, fail
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.gated = gated
        self.hang_guard = hang_guard
        self.ticks_observed_during_call: int | None = None
        self._tick_count: Callable[[], int] | None = None

    def observe_ticks(self, tick_count: Callable[[], int]) -> None:
        self._tick_count = tick_count

    def call(self, **kwargs: Any) -> dict[str, Any]:
        self.entered.set()
        if self.gated:
            if not self.release.wait(timeout=self.hang_guard):
                raise AssertionError("event loop blocked while the backend was held")
        else:
            time.sleep(self.delay)
        if self._tick_count is not None:
            self.ticks_observed_during_call = self._tick_count()
        self.calls.append((threading.current_thread().name, kwargs))
        if self.fail:
            raise RuntimeError("slow backend failed")
        record = {
            "action_name": "example",
            "description": "description",
            "default_parameters": "{}",
            "state_data": {"value": 1},
            "status": "completed",
            "duration_ms": 1,
            "duration_seconds": 0.001,
            "started_at": datetime.now(UTC).isoformat(),
        }
        return {
            "action_status": "completed",
            "actions": [],
            "error": None,
            "data": {"records": [record], "result": {"records": [record], "updated": 1}},
        }


def _action(action_id: str, key: str = FAST) -> QueuedAction:
    return QueuedAction(action_id, key, "{}", "", "")


class PollerResponsivenessTests(unittest.IsolatedAsyncioTestCase):
    def _assert_no_backend_progress(self, backend: _Backend | None, operation_ticks: int) -> None:
        if backend is None:
            self.assertGreater(operation_ticks, 0, "loop made no progress during operation")

    async def _responsive(
        self,
        operation: Callable[[], Awaitable[Any]],
        backend: _Backend | None = None,
        *,
        require_progress: bool = False,
    ) -> Any:
        stopped = asyncio.Event()
        tick_advanced = asyncio.Event()
        gaps: list[float] = []
        tick_count = 0
        operation_ticks = 0

        async def ticker() -> None:
            nonlocal tick_count
            previous = time.monotonic()
            while not stopped.is_set():
                await asyncio.sleep(0 if backend is None else 0.005)
                now = time.monotonic()
                gaps.append(now - previous)
                tick_count += 1
                tick_advanced.set()
                previous = now

        tick = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        if backend is not None:
            backend.observe_ticks(lambda: tick_count)

        async def measured_operation() -> Any:
            nonlocal operation_ticks
            ticks_before = tick_count
            try:
                return await operation()
            finally:
                # Capture before the completed task gives the ticker another turn.
                operation_ticks = tick_count - ticks_before

        operation_task = asyncio.create_task(measured_operation())
        try:
            if backend is not None:
                entered = await asyncio.wait_for(asyncio.to_thread(backend.entered.wait), timeout=30)
                self.assertTrue(entered, "backend call entered")
                if backend.gated:
                    ticks_before_release = tick_count
                    trivial_task = asyncio.create_task(asyncio.sleep(0))
                    await trivial_task
                    tick_advanced.clear()
                    await asyncio.wait_for(tick_advanced.wait(), timeout=30)
                    self.assertGreater(tick_count, ticks_before_release, "ticker advanced while backend was held")
                    backend.release.set()
            result = await operation_task
            if backend is not None and (backend.gated or require_progress):
                self.assertGreater(
                    backend.ticks_observed_during_call or 0,
                    0,
                    "backend did not observe loop progress while blocked",
                )
            self._assert_no_backend_progress(backend, operation_ticks)
            return result
        finally:
            if backend is not None:
                backend.release.set()
            if not operation_task.done():
                operation_task.cancel()
                await asyncio.gather(operation_task, return_exceptions=True)
            stopped.set()
            await tick
            print(f"F2_TICKER_MAX_GAP={max(gaps, default=0):.6f}s")

    async def test_inline_backend_negative_control_fails(self) -> None:
        backend = _Backend(0.12)

        async def inline_call() -> dict[str, Any]:
            return backend.call()

        with self.assertRaisesRegex(AssertionError, "backend did not observe loop progress"):
            await self._responsive(inline_call, backend, require_progress=True)

    async def test_gated_inline_backend_negative_control_fails(self) -> None:
        backend = _Backend(0, gated=True, hang_guard=0.1)

        async def inline_call() -> dict[str, Any]:
            return backend.call()

        with self.assertRaisesRegex(AssertionError, "event loop blocked while the backend was held"):
            await self._responsive(inline_call, backend)

    async def test_no_backend_loop_stall_negative_control_fails(self) -> None:
        async def inline_call() -> None:
            time.sleep(0.12)

        with self.assertRaisesRegex(AssertionError, "loop made no progress"):
            await self._responsive(inline_call)

    def _poller(self, actions: list[QueuedAction], delay_at: str = "", fail_at: str = "", *, fail_handler: bool = False) -> tuple[Any, list[str]]:
        p = cast(Any, ActionQueuePoller.__new__(ActionQueuePoller))
        p.deploys = object.__new__(DetachedDeploys)
        p.execution = object.__new__(ActionExecution)
        p.execution.attachments = object.__new__(ActionAttachments)
        p.execution.completion = object.__new__(ActionCompletion)
        p.execution.flow_errors = object.__new__(FlowErrorRouting)
        p.failure = object.__new__(ActionFailure)
        p.queue_reader = object.__new__(QueueReader)
        p.status_writes = object.__new__(ActionStatusWrites)
        p.status_writes.records = object.__new__(ActionRecords)
        p.execution.failure = p.failure
        p.execution.completion.status_writes = p.status_writes
        p.execution.completion.records = p.status_writes.records
        p.execution.completion.attachments = p.execution.attachments
        p.execution.completion.failure = p.failure
        p.execution.completion.flow_errors = p.execution.flow_errors
        p.failure.status_writes = p.status_writes
        p.failure.records = p.status_writes.records
        p.failure.flow_errors = p.execution.flow_errors
        p.queue_reader.deploys = p.deploys
        p.queue_reader.records = p.status_writes.records
        p.queue_reader.failure = p.failure
        p.deploys.records = p.status_writes.records
        p.execution.flow_errors.records = p.status_writes.records
        p.execution.flow_errors.status_writes = p.status_writes
        events: list[str] = []

        def boundary(name: str) -> None:
            if name == delay_at:
                time.sleep(SLOW)
            events.append(name)
            if name == fail_at:
                raise RuntimeError("slow backend failed")

        def claim(action_id: str) -> bool:
            boundary("claim")
            return action_id != "lost"

        def prepare(action: QueuedAction) -> bool:
            boundary("prepare")
            return True

        def complete(*args: object, **kwargs: Any) -> None:
            boundary("complete")
            kwargs["on_status_written"]()

        def execute(action: QueuedAction) -> dict[str, object]:
            if action.process_key in lane.HEAVY_PROCESS_KEYS:
                time.sleep(SLOW)
            boundary("handler:" + action.id)
            return {"success": not fail_handler, "data": {"id": action.id}}

        p.queue_reader.get_queued_actions = AsyncMock(return_value=actions)
        p.status_writes.mark_action_processing = claim
        p.execution.flow_errors.is_terminated_flow_sibling = lambda action: False
        p.execution._prepare_action_for_execution = prepare
        p.execution.attachments.resolve_io_context = lambda action: boundary("context")
        p.execution.completion.mark_action_completed = complete
        p.failure.mark_action_failed = lambda *args, **kwargs: boundary("failed")
        p.execution.action_processor = SimpleNamespace(execute_action=execute)
        p.total_actions_processed = 0
        p.queue_reader.last_observed_queue_depth = len(actions)
        return p, events

    async def test_poller_state_edges_success_and_failure(self) -> None:
        for phase in ("claim", "prepare", "context", "complete", "failed"):
            for failed in (False, True):
                with self.subTest(phase=phase, failed=failed):
                    p, events = self._poller([_action("action")], phase, phase if failed else "", fail_handler=phase == "failed")

                    async def run(p: Any = p, phase: str = phase, failed: bool = failed) -> None:
                        try:
                            await p._poll_once()
                        except RuntimeError:
                            if phase not in {"claim", "failed"} or not failed:
                                raise

                    await self._responsive(run)
                    self.assertIn(phase, events)
                    if not failed and phase != "failed":
                        self.assertEqual(events, ["claim", "prepare", "context", "handler:action", "complete"])

    async def test_main_thread_name_substrings_do_not_inline_handlers(self) -> None:
        p, events = self._poller([_action("action", "plugin::terminal_tools::vscode_status")], "handler:action")  # wint:negative-fixture -- adversarial name must not select inline execution
        await self._responsive(p._poll_once)
        self.assertEqual(events[-1], "complete")

    async def test_orphan_maintenance_success_and_failure(self) -> None:
        for failed in (False, True):
            p, _ = self._poller([])
            p.running = True
            p.total_poll_cycles = 299
            p.poll_interval = 0
            p._poll_once = AsyncMock()

            def reap(p: Any = p, failed: bool = failed) -> None:
                time.sleep(SLOW)
                p.running = False
                if failed:
                    raise RuntimeError("maintenance backend failed")

            p._maybe_reap_orphans = reap
            await self._responsive(p._poll_loop)
            self.assertEqual(p.total_poll_cycles, 300)

    async def test_discovery_load_order_success_and_failure(self) -> None:
        expected = ["schema", "build", "store", "count", "rebuild"]
        for phase in ("fast", *expected):
            for failed in (False, True):
                if phase == "fast" and failed:
                    continue
                with self.subTest(phase=phase, failed=failed):
                    events: list[str] = []

                    def step(name: str, events: list[str] = events, phase: str = phase, failed: bool = failed) -> None:
                        events.append(name)
                        if name == phase:
                            time.sleep(SLOW)
                            if failed:
                                raise RuntimeError("discovery backend failed")

                    def build(plugin_manager: object) -> dict[str, object]:
                        step("build")
                        return {"processes": {FAST: {"description": "example"}}}

                    manager = cast(Any, ProcessRegistryManager.__new__(ProcessRegistryManager))
                    manager.plugin_manager = object()
                    manager.schema_manager = SimpleNamespace(initialize_schemas=lambda definitions: step("schema"))
                    manager.discovery_service = SimpleNamespace(
                        load_processes=lambda processes: step("store"),
                        get_process_count=lambda: step("count"),
                        rebuild_index=lambda: step("rebuild"),
                    )

                    async def invoke(manager: Any = manager, failed: bool = failed, phase: str = phase) -> None:
                        if phase == "fast":
                            await asyncio.sleep(0)
                        if failed:
                            with self.assertRaises(FrameworkError) as caught:
                                await manager.load_into_discovery_service()
                            self.assertEqual(str(caught.exception.__cause__), "discovery backend failed")
                        else:
                            await manager.load_into_discovery_service()

                    with patch("ananta.core.orchestration.managers.process_registry_manager.build_process_registry", side_effect=build):
                        await self._responsive(invoke)
                    self.assertEqual(events, expected[: expected.index(phase) + 1] if failed else expected)

    async def test_bounded_state_admission_and_cancellation(self) -> None:
        release = threading.Event()
        invoked: list[int] = []

        def work(index: int) -> int:
            release.wait()
            invoked.append(index)
            return index

        async def invoke() -> None:
            tasks = [asyncio.create_task(lane.run_blocking(work, index)) for index in range(40)]
            try:
                await asyncio.sleep(0.02)
                self.assertEqual(lane._state_outstanding, lane.STATE_PENDING)
                for task in tasks[-4:]:
                    task.cancel()
                await asyncio.sleep(SLOW)
            finally:
                release.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            self.assertEqual(results[:36], list(range(36)))
            self.assertTrue(all(isinstance(value, asyncio.CancelledError) for value in results[36:]))
            self.assertEqual(invoked, list(range(36)))
            self.assertEqual(lane._state_outstanding, 0)

        await self._responsive(invoke)

    async def test_submitted_state_write_drains_on_cancellation_with_context(self) -> None:
        entered, finished = threading.Event(), threading.Event()
        context: ContextVar[str] = ContextVar("state-test-context", default="missing")
        context.set("request identity")
        observed: list[str] = []

        def write() -> None:
            entered.set()
            time.sleep(SLOW)
            observed.append(context.get())
            finished.set()

        async def invoke() -> None:
            task = asyncio.create_task(lane.run_blocking(write))
            while not entered.is_set():
                await asyncio.sleep(0.005)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(finished.is_set(), "cancellation cannot abandon an in-flight write")
            self.assertEqual(observed, ["request identity"])
            self.assertEqual(lane._state_outstanding, 0)

        await self._responsive(invoke)

    async def test_heavy_bypasses_report_alive_but_ingest_stays_serial(self) -> None:
        self.assertNotIn(FAST, lane.PROCESS_KEYS)
        self.assertNotIn(INGEST, lane.PROCESS_KEYS)
        self.assertNotIn("plugin::agent_messaging_plugin::deliver_result", lane.PROCESS_KEYS)
        for key in sorted(lane.HEAVY_PROCESS_KEYS):
            with self.subTest(key=key):
                p, events = self._poller([_action("heavy", key), _action("heartbeat", FAST)])

                async def poll_once_with_checkpoint(p: Any = p) -> None:
                    await asyncio.sleep(0)
                    await p._poll_once()

                await self._responsive(poll_once_with_checkpoint)
                self.assertIn("handler:heartbeat", events)
                self.assertNotIn("handler:heavy", events)
                await lane.stop(p.deploys)
                self.assertEqual(events.count("handler:heavy"), 1)
                self.assertEqual(events.count("complete"), 2)
                self.assertEqual(lane.live_ids(p.deploys), frozenset())

        seal = _action("seal", "plugin::seed_factory_plugin::validate_and_seal_seed_bundle")
        publish = _action("publish", "plugin::seed_factory_plugin::publish_seed")
        p, events = self._poller([seal, publish, _action("heartbeat", FAST)])
        await p._poll_once()
        self.assertNotIn("handler:publish", events)
        self.assertEqual(events.count("claim"), 2, "held seed successor stays queued before CAS")
        await lane.stop(p.deploys)
        p.queue_reader.get_queued_actions = AsyncMock(return_value=[publish])
        await p._poll_once()
        await lane.stop(p.deploys)
        self.assertLess(events.index("handler:seal"), events.index("handler:publish"))

        p, events = self._poller([_action("first", INGEST), _action("next", FAST)], "handler:first")
        await self._responsive(p._poll_once)
        self.assertLess(events.index("handler:first"), events.index("handler:next"))
        self.assertEqual(events.count("complete"), 2)
        p, events = self._poller([_action("lost", HEAVY), _action("next", FAST)])
        await p._poll_once()
        self.assertNotIn("handler:lost", events, "a lost queued-status CAS must never execute")

    async def test_queue_read_and_namespaces(self) -> None:
        for phase in ("read", "namespace"):
            for failed in (False, True):
                with self.subTest(phase=phase, failed=failed):
                    p, _ = self._poller([])
                    backend = _Backend(SLOW if phase == "read" else 0, failed and phase == "read")

                    def read(namespace: str, data: dict[str, object], backend: _Backend = backend) -> dict[str, object]:
                        backend.call(namespace=namespace, data=data)
                        return {"action_status": "completed", "data": {"records": [{"id": "queued", "process_key": FAST}]}}

                    def namespaces(rows: list[dict[str, object]], phase: str = phase, failed: bool = failed) -> dict[str, str]:
                        if phase == "namespace":
                            time.sleep(SLOW)
                            if failed:
                                raise RuntimeError("namespace backend failed")
                        return {}

                    p.state_service = SimpleNamespace(query_ordered=read)
                    p.queue_reader.state_service = p.state_service
                    p.status_writes.records.state_service = p.state_service
                    p.queue_reader._claims_own_rows_only = lambda: False
                    p.queue_reader._claimable = lambda row: True
                    p.deploys.held_back_behind_deploy = lambda row: False
                    p.queue_reader._fetch_session_namespaces = namespaces
                    p.queue_reader._warn_if_dispatch_starved = lambda *args: None
                    p.queue_reader.max_actions_per_poll = 10
                    p.queue_reader._build_queued_action = lambda row, namespace: _action(str(row["id"]))
                    result = await self._responsive(lambda p=p: QueueReader.get_queued_actions(p.queue_reader))
                    self.assertEqual([action.id for action in result], [] if failed else ["queued"])


if __name__ == "__main__":
    unittest.main()
