"""Poll bridge events and coordinate durable owed-role delivery."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any, Final

from .bridge_transport import CONSECUTIVE_POLL_FAILURES_BEFORE_RECONNECT, is_bridge_gone, log
from .owed_delivery import OwedDeliveryCoordinator

if TYPE_CHECKING:
    from collections.abc import Callable

    from .bridge_connection import BridgeConnection
    from .bridge_identity import BridgeIdentity
    from .bridge_transport import BridgeTransport
    from .event_emitter import EventEmitter


# Backoff after a transient HTTP failure before retrying the poll.
POLL_RETRY_DELAY_S: Final[float] = 2.0


# Wall-clock interval between steady-state re-assertions of the peer binding.
# Registration at open/reconnect is necessary but not sufficient: the binding
# can go missing underneath a perfectly healthy bridge (server-side idle sweep,
# a competing registration under the same label, or a reconnect race).
#
# This MUST be elapsed-time based, never successful-drain-count based. A long
# poll returns immediately when events are queued, so an event burst can produce
# hundreds of successful drains in seconds. The prior "8 drains" scheduler
# therefore collapsed its intended few-minute heartbeat into a ~1.8s register /
# claim burst under INF-06 traffic. A monotonic deadline keeps event volume from
# changing heartbeat frequency and is immune to wall-clock adjustments.
REGISTER_REASSERT_INTERVAL_S: Final[float] = 200.0


class EventPoll:
    """Drive the bridge event poll and owed-role delivery."""

    def __init__(
        self,
        transport: BridgeTransport,
        identity: BridgeIdentity,
        emitter: EventEmitter,
        connection: BridgeConnection,
        monotonic_clock: Callable[[], float],
    ) -> None:
        self._transport = transport
        self._identity = identity
        self._emitter = emitter
        self._connection = connection
        self._monotonic_clock = monotonic_clock
        self._poll_active = False
        self._poll_task: asyncio.Task[None] | None = None
        self._owed_delivery = OwedDeliveryCoordinator(self)

    def start(self) -> None:
        """Start polling and owed-role repair."""
        self._poll_active = True
        self._poll_task = asyncio.create_task(self._long_poll_loop())
        self._owed_delivery.start()

    async def stop(self) -> None:
        """Stop owed-role repair and cancel the poll."""
        self._poll_active = False
        await self._owed_delivery.stop()
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._poll_task

    async def _long_poll_loop(self) -> None:
        """Drain /events forever; emit each as an MCP notification."""
        consecutive_failures = 0
        next_reassert_at = self._monotonic_clock() + REGISTER_REASSERT_INTERVAL_S
        while self._poll_active:
            if self._transport.bridge_id is None:
                await asyncio.sleep(0.5)
                continue
            bridge_id = self._transport.bridge_id
            generation = self._transport.generation
            lifecycle = self._transport.server_lifecycle_id
            try:
                await self.drain_once(bridge_id, generation)
                consecutive_failures = 0
                if self._monotonic_clock() >= next_reassert_at:
                    await self._identity.reassert_identity()
                    next_reassert_at = self._monotonic_clock() + REGISTER_REASSERT_INTERVAL_S
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                consecutive_failures = await self.handle_poll_failure(
                    exc,
                    consecutive_failures,
                    request_bridge_id=bridge_id,
                    request_generation=generation,
                    request_lifecycle_id=lifecycle,
                )

    async def drain_once(self, bridge_id: str, generation: int | None = None) -> None:
        """Fetch one events page, dispatch each event, advance the cursor.

        The page-level ``next_cursor`` advance is the cursor authority here:
        when a role event is dedup-suppressed, it skips ``EventEmitter.emit_event`` (and its
        per-event cursor bump), so this page-level advance is what prevents the
        suppressed event from being re-fetched on the next poll.
        """
        poll_generation = self._transport.generation if generation is None else generation
        events_payload = await self._transport.fetch_events(bridge_id, self._transport.cursor)
        if self._transport.generation != poll_generation:
            log(
                f"discarding stale events page (bridge={bridge_id}, generation={poll_generation}, current_generation={self._transport.generation})",
            )
            return
        events = events_payload.get("events") or []
        if isinstance(events, list):
            for event in events:
                if isinstance(event, dict):
                    await self._dispatch_incoming_event(event)
        next_cursor = events_payload.get("next_cursor")
        if isinstance(next_cursor, int):
            if self._transport.generation != poll_generation:
                log(
                    f"skipping stale page cursor update (bridge={bridge_id}, generation={poll_generation}, current_generation={self._transport.generation})",
                )
                return
            self._transport.cursor = max(self._transport.cursor, next_cursor - 1)

    async def _dispatch_incoming_event(self, event: dict[str, Any]) -> None:
        """Emit one event; route a live role delivery through the owed coordinator.

        A role ``peer_message`` (Control #5 meta keys present) is settled via
        :class:`OwedDeliveryCoordinator` — emitted at most once (dedup) with its
        ``delivered`` flag re-confirmed (M7). Only ROLE deliveries route here on
        the live path; a direct IMPORTANT send's original emission is recorded
        server-side, so its owed rows are handled by the coordinator's repair
        drain, not this live path. Every other event emits on the normal path.
        """
        role_keys = OwedDeliveryCoordinator.role_delivery_keys(event)
        if role_keys is None:
            await self._emitter.emit_event(event)
            return
        external_id, recipient_key = role_keys
        await self._owed_delivery.settle_live(
            event=event,
            external_id=external_id,
            recipient_key=recipient_key,
        )

    async def handle_poll_failure(self, exc: BaseException, failures_so_far: int, *, request_bridge_id: str | None = None, request_generation: int | None = None, request_lifecycle_id: str | None = None) -> int:
        """Decide whether to reconnect or just back off; return updated counter."""
        failures = failures_so_far + 1
        self._transport.diagnostic("failed_poll", exc=exc, count=failures, request_bridge_id=request_bridge_id, request_generation=request_generation, request_lifecycle_id=request_lifecycle_id)
        bridge_gone = is_bridge_gone(exc)
        if bridge_gone or failures >= CONSECUTIVE_POLL_FAILURES_BEFORE_RECONNECT:
            reason = "bridge lost during poll" if bridge_gone else f"{failures} consecutive poll failures"
            log(f"{reason}, reconnecting...")
            self._transport.diagnostic("reconnect_poll", exc=exc, count=failures)
            try:
                await self._connection.reconnect()
                failures = 0
            except Exception as reconnect_exc:  # noqa: BLE001
                log(f"reconnect failed during poll: {reconnect_exc}")
        else:
            log(f"poll error: {exc}")
        await asyncio.sleep(POLL_RETRY_DELAY_S)
        return failures

    @property
    def bridge_ready(self) -> bool:
        """True once a bridge session is open (a ``bridge_id`` exists)."""
        return self._transport.bridge_id is not None

    @property
    def running(self) -> bool:
        """True while the poll loop is active (cleared on ``close``)."""
        return self._poll_active

    async def emit_event(self, event: dict[str, Any]) -> None:
        """Emit one bridge event as an MCP notification (coordinator entry)."""
        await self._emitter.emit_event(event)

    async def drain_page(self, limit: int) -> dict[str, Any]:
        """POST ``/peer/drain``; return the full payload.

        ``{"undelivered": [...role rows], "re_emit_cap": N}``.
        """

        async def call() -> dict[str, Any]:
            return await self._transport.post(self._transport.bridge_path("/peer/drain"), {"limit": limit})

        return await self._connection.call_with_reconnect("peer_drain", call)

    async def flip_delivered(self, *, external_id: str, recipient_key: str) -> None:
        """POST ``/peer/delivered`` to confirm ``delivered=true`` for a ROLE row."""

        async def call() -> dict[str, Any]:
            return await self._transport.post(
                self._transport.bridge_path("/peer/delivered"),
                {"external_id": external_id, "recipient_key": recipient_key},
            )

        await self._connection.call_with_reconnect("peer_delivered", call)
