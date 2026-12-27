"""Constants for ACT-R Memory Plugin."""

import logging
from typing import Final

PLUGIN_NAME = "actr_memory_plugin"

# Retain the ACT-R backend log channel across its implementation modules.
backend_logger = logging.getLogger("actr_memory_plugin.backend")

# Canonical tag on knowledge-base chunks (must match default_knowledge_plugin's
# TAG_DOMAIN_OFFICIAL and the recall-time exclude_tags / purge exemptions). KB
# chunks are stored as EPISODIC memories carrying this tag, so they are pulled
# by consolidate()'s episodic scan and MUST be exempted below — otherwise an
# aged, never-reinforced chunk (recall via score_by_similarity skips the
# retrieval boost, so its strength sits at -10.0) is consolidated away and
# forgotten, silently dropping it out of KB search.
KNOWLEDGE_OFFICIAL_TAG = "knowledge:official"

# Umbrella tag on every agent-memory-passthrough projection record (unified
# memory passthrough, 2026-07-16). These records back a frontier agent's local
# memory dir and are recalled by similarity (score_by_similarity=True skips the
# retrieval boost), so they are NEVER reinforced — identical decay hazard to KB
# chunks: an aged, never-boosted record sinks below the consolidation threshold
# and, once past the 7-day age gate, would be archived + vector-deleted. So the
# tag earns the SAME protection knowledge:official gets, at all three sites
# (consolidation exclusion below, purge exclusion via PURGE_PROTECTED_TAGS, and
# the recall-boost skip that is an intentional no-op). All three move together.
AGENT_MEMORY_TAG = "agent_memory"

# Export/import workspace-root containment (unified-memory-passthrough Slice 1(d),
# 2026-07-16). Mirrors the salesforce / external_postgres export_allowed_roots
# gate: the operator opts workspace roots in via plugin config, and the empty
# default REFUSES every export/import until they do.
CONFIG_KEY_EXPORT_ALLOWED_ROOTS: Final[str] = "export_allowed_roots"
ERROR_EXPORT_PATH_REFUSED: Final[str] = "memory.export_path_refused"

# Schedule intervals
MEMORIZATION_QUEUE_INTERVAL_HOURS = 6
STRENGTH_RECOMPUTE_INTERVAL_HOURS = 24
CONSOLIDATION_INTERVAL_HOURS = 168  # 7 days

# Cron expressions for scheduled operations
MEMORIZATION_QUEUE_CRON = "0 */6 * * *"  # Every 6 hours
STRENGTH_RECOMPUTE_CRON = "0 3 * * *"  # Daily at 3 AM
CONSOLIDATION_CRON = "0 4 * * 0"  # Weekly on Sunday at 4 AM


class ErrorCode:
    """Error codes for the plugin."""

    MEMORY_SERVICE_NOT_AVAILABLE = f"{PLUGIN_NAME}.memory_service_not_available"
    SCHEDULING_SERVICE_NOT_AVAILABLE = f"{PLUGIN_NAME}.scheduling_service_not_available"
    PARAMETER_ERROR = f"{PLUGIN_NAME}.parameter_error"
    OPERATION_FAILED = f"{PLUGIN_NAME}.operation_failed"
    SCHEDULE_SETUP_FAILED = f"{PLUGIN_NAME}.schedule_setup_failed"
