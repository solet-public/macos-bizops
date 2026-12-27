"""The ``capability_report`` keys and values shared code reads a runtime's behaviour from.

A leaf module: the drivers that declare them and the registry that reads them both
import it, so neither has to import the other.
"""

from __future__ import annotations

from typing import Final

PICKUP_MODEL_CAPABILITY: Final = "pickup_model"
"""How a runtime picks up a delivery that found it busy (a ``capability_report`` key)."""
PICKUP_FIRST_DOORBELL: Final = "first_doorbell"
"""One doorbell per message, then the durable pickup waits for the session's own read."""
PICKUP_SCHEDULED: Final = "scheduled_drain"
"""The delivery drive schedules bounded idle doorbells, drained through a drain channel."""

GENERATION_WITNESS_CAPABILITY: Final = "generation_witness"
"""What proves a cleared or rotated session began a new turn (a ``capability_report`` key)."""
WITNESS_SESSION_MAPPING: Final = "session_mapping"
"""A new session mapping row appears for the instance."""
WITNESS_CHANNEL_ACKNOWLEDGED: Final = "channel_acknowledged"
"""The driver channel's own acknowledgement of the send is the witness."""

PROVIDER_ENV_CAPABILITY: Final = "applies_provider_env"
"""The host applies a per-spawn ``provider_env`` overlay (a ``capability_report`` key)."""

TURN_END_WORK_REPORT_CAPABILITY: Final = "reports_turn_end_work"
"""The runtime's turn-end hook reports running and scheduled work."""
