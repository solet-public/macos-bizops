"""Descriptor-headroom advisory for the local blue-green router.

Each proxied connection holds two descriptors (client and upstream), so a
fleet of long-lived sidecars can exhaust the router's ``RLIMIT_NOFILE``. The
service templates grant the budget; this module measures what is left of it.
It only reports: nothing here refuses a connection, and a value it cannot
read is ``None`` with the reason in ``advisory``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import resource
from dataclasses import dataclass

logger = logging.getLogger("local_blue_green.router.descriptors")

DESCRIPTOR_WARNING_PERCENT: int = 80
DEFAULT_DESCRIPTOR_WATCH_INTERVAL_SECONDS: float = 30.0


@dataclass(frozen=True, slots=True)
class DescriptorSnapshot:
    open: int | None
    soft_limit: int | None
    warning: bool
    advisory: str | None


def descriptor_snapshot() -> DescriptorSnapshot:
    """Measure this process's open descriptors against its soft limit."""
    advisories: list[str] = []
    open_count: int | None = None
    soft_limit: int | None = None
    warning = False
    try:
        soft_limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    except (OSError, ValueError) as exc:
        advisories.append(f"descriptor soft limit unreadable: {exc}")
    try:
        open_count = len(os.listdir("/dev/fd"))
    except OSError as exc:
        # Listing itself needs a descriptor, so it fails at exhaustion.
        warning = True
        advisories.append(f"open descriptors unreadable, the router may have none left: {exc}")
    if open_count is not None and soft_limit is not None and open_count * 100 >= soft_limit * DESCRIPTOR_WARNING_PERCENT:
        warning = True
        advisories.append(f"{open_count} of {soft_limit} descriptors open; new connections fail at the limit (launchd NumberOfFiles, systemd LimitNOFILE)")
    return DescriptorSnapshot(open_count, soft_limit, warning, "; ".join(advisories) or None)


async def watch_descriptors(*, interval: float = DEFAULT_DESCRIPTOR_WATCH_INTERVAL_SECONDS) -> None:
    """Log a warning on every tick while headroom is low, until cancelled."""
    while True:
        snapshot = descriptor_snapshot()
        if snapshot.warning:
            logger.warning("descriptors: %s", snapshot.advisory)
        await asyncio.sleep(interval)
