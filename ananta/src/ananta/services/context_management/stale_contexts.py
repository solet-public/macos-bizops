"""Clearing of stale plugin root context entries at startup."""

import logging
from typing import TYPE_CHECKING, Any

from .context_registry import ContextRegistryService

if TYPE_CHECKING:
    from ananta.services.state_service import StateService

logger = logging.getLogger(__name__)


def clear_stale_plugin_root_contexts(state_service: "StateService", registry: ContextRegistryService) -> None:
    """Clear stale plugin root context key-value entries at startup.

    When context_streams is cleared (e.g., database reset) but key-value
    entries persist, plugin root context IDs become orphaned. This clears
    any orphaned entries so fresh contexts can be created.
    """
    from .types import NAMESPACE

    logger.debug("STARTUP_CLEANUP: Checking for stale plugin root contexts")

    entries = _get_context_kv_entries(state_service, NAMESPACE)
    logger.debug(f"STARTUP_CLEANUP: Found {len(entries)} key-value entries to check")

    # Log each entry for debugging stale context issues
    # Context entries have values starting with "ctx-" (plugin root contexts)
    context_entries = [e for e in entries if str(e.get("value", "")).startswith("ctx-")]
    if context_entries:
        for entry in context_entries:
            logger.debug(f"STARTUP_CLEANUP: Context entry found - key='{entry.get('key')}', value='{entry.get('value')}'")
    else:
        logger.debug("STARTUP_CLEANUP: No context-referencing entries found in key-value store")

    cleared_count = sum(1 for entry in entries if _clear_if_stale(state_service, registry, entry, NAMESPACE))

    if cleared_count > 0:
        logger.info(f"Startup cleanup: cleared {cleared_count} stale context key-value entries")
    else:
        logger.debug("STARTUP_CLEANUP: No stale context entries to clear")


def _get_context_kv_entries(state_service: "StateService", namespace: str) -> list[dict[str, Any]]:
    """Get all key-value entries from the context namespace."""
    result = state_service.key_values.list_key_values(namespace=namespace, scope="GLOBAL")
    data = result.get("data")
    if not isinstance(data, dict):
        logger.debug("STARTUP_CLEANUP: No data from list_key_values")
        return []
    raw_entries = data.get("entries")
    return list(raw_entries) if isinstance(raw_entries, list) else []


def _clear_if_stale(
    state_service: "StateService",
    registry: ContextRegistryService,
    entry: dict[str, Any],
    namespace: str,
) -> bool:
    """Clear entry if it references a non-existent context. Returns True if cleared."""
    key = entry.get("key", "")
    value = entry.get("value", "")

    if not value:
        return False

    # Plugin root contexts have values starting with "ctx-"
    if not value.startswith("ctx-"):
        return False

    if registry.get_context(str(value)):
        return False  # Context exists, not stale

    _ = state_service.key_values.delete_key_value(namespace, key, "GLOBAL")
    logger.info(f"Cleared stale context key '{key}': {value}")
    return True
