"""The starting actions of a process: read from the config file and submitted at its start."""

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Final

from ananta.constants import CONTEXT_KEY_FLOW_ID, CONTEXT_KEY_SESSION_ID
from ananta.core.actions.instance_pin import CLAIM_PIN_KEY, process_instance_id
from ananta.core.config.config_manager import deletion_hold_reason, get_config
from ananta.core.domain.error_codes import ErrorCode
from ananta.error_handling import FrameworkError

if TYPE_CHECKING:
    from ananta.core.actions.action_factory import ActionFactory

logger = logging.getLogger(__name__)

# The clean-up schedules every solet makes at its start, by schedule tag. The
# start file of an installed solet is written once, so they do not come from it.
# Blob cleanup repairs schedule drift and preserves an owner pause.
CLEANUP_SCHEDULES: Final[dict[str, str]] = {
    "blob_cleanup": "service_interface::blob_storage_service::ensure_blob_cleanup_schedule",
    "log_compaction": "plugin::platform_health_plugin::ensure_log_compaction_schedule",
    "old_records": "plugin::platform_health_plugin::ensure_old_records_schedule",
}
CLEANUP_SCHEDULES_OFF_SETTING: Final[str] = "cleanup_schedules_off"


def cleanup_schedule_actions(named: set[object], process_registry: dict[str, object]) -> list[dict[str, object]]:
    """The start actions of the clean-up schedules that ``named`` does not hold."""
    if deletion_hold_reason() is not None:
        return []
    off = get_config().get_plugin_config_provider("ananta").get(CLEANUP_SCHEDULES_OFF_SETTING, [])
    if not isinstance(off, list):
        logger.warning(
            "%s in config/plugins/ananta.json is not a list; no clean-up schedule is turned off",
            CLEANUP_SCHEDULES_OFF_SETTING,
        )
        off = []
    processes = process_registry.get("processes")
    actions: list[dict[str, object]] = []
    for tag, key in CLEANUP_SCHEDULES.items():
        if key in named or tag in off:
            continue
        if not isinstance(processes, dict) or key not in processes:
            logger.warning("No clean-up schedule %s: %s is not registered on this solet", tag, key)
            continue
        actions.append(
            {
                "name": f"ensure_{tag}_schedule",
                "process_key": key,
                "description": f"Make the clean-up schedule {tag} if there is none.",
            }
        )
    return actions


class StartingActions:
    """Submit the actions of ``config/starting_action_definitions.json``.

    It holds nothing: the factory, the process registry, the session and the
    flow can change, so each call is given them.
    """

    def initialize(
        self,
        state: dict[str, object],
        app_home: str,
        action_factory: "ActionFactory | None",
        process_registry: dict[str, object],
        session_id: str | None,
        flow_id: str | None,
    ) -> dict[str, object]:
        """Initialize starting actions from config file.

        Loads action definitions from starting_action_definitions.json and submits
        them through the standard action submission pipeline (same path as VERTEX outputs).
        """
        config_path = Path(app_home) / "config" / "starting_action_definitions.json"
        action_definitions = self._load_definitions(config_path)

        if action_definitions is None:
            return state

        named = {action.get("process_key") for action in action_definitions}
        action_definitions = [
            *action_definitions,
            *cleanup_schedule_actions(named, process_registry),
        ]
        context = self._build_context(session_id, flow_id)
        self.submit(action_definitions, context, action_factory, process_registry, session_id, flow_id)
        return state

    def submit(
        self,
        action_definitions: list[dict[str, object]],
        context: dict[str, object],
        action_factory: "ActionFactory | None",
        process_registry: dict[str, object],
        session_id: str | None,
        flow_id: str | None,
    ) -> None:
        """Submit each action definition through the standard pipeline.

        Injects flow_id/session_id into each action_def before submission since
        ActionFactory now requires flow_id in action_definition (no context fallback).

        Pins each one to this instance (``instance_pin``): starting actions
        are this process's own boot work (its bridge, its schedules), and the
        queue is shared with any other colour that is running.

        Raises:
            FrameworkError: If flow_id is not available for injection
        """
        assert action_factory is not None, "ActionFactory not initialized"
        action_factory.update_process_registry(process_registry)

        # Fail fast: flow_id is required for all actions
        if not flow_id:
            raise FrameworkError(
                message="Cannot submit starting actions without flow_id",
                error_code="event_orchestrator.flow_id_required",
                details={"action_count": len(action_definitions)},
            )

        for action_def in action_definitions:
            # Inject flow_id/session_id into action_def (required by ActionFactory)
            action_def[CONTEXT_KEY_FLOW_ID] = flow_id
            if session_id:
                action_def[CONTEXT_KEY_SESSION_ID] = session_id
            action_def[CLAIM_PIN_KEY] = process_instance_id()

            name = action_def.get("name") or action_def.get("process_key", "unknown")
            logger.debug(f"EventOrchestrator: Submitting starting action: {name}")
            # submit_action_definition raises on failure
            try:
                action_factory.submit_action_definition(action_def, context)
            except FrameworkError as exc:
                optional_key = "plugin::fleet_maintenance_plugin::ensure_dispatch_schedule"
                if not self._missing_fleet_startup(action_def, exc, process_registry):
                    raise
                logger.warning(
                    "%s: %s; fleet plugin activation is missing; retry on next boot",
                    optional_key,
                    exc.error_code,
                )

    def _load_definitions(self, config_path: Path) -> list[dict[str, object]] | None:
        """Load starting action definitions from config file.

        Returns:
            List of action definitions, or None if file doesn't exist.
        Raises:
            FrameworkError if JSON is invalid or format is wrong.
        """
        if not config_path.exists():
            logger.error(f"No starting_action_definitions.json found at {config_path}")
            return None

        try:
            with open(config_path) as f:
                action_definitions = json.load(f)
        except json.JSONDecodeError as e:
            raise FrameworkError(
                message=f"Invalid JSON in starting_action_definitions.json: {e}",
                error_code="event_orchestrator.invalid_starting_actions_config",
                details={"config_path": str(config_path)},
            ) from e

        if not isinstance(action_definitions, list):
            raise FrameworkError(
                message="starting_action_definitions.json must contain an array of action definitions",
                error_code="event_orchestrator.invalid_starting_actions_format",
                details={
                    "config_path": str(config_path),
                    "got_type": type(action_definitions).__name__,
                },
            )

        return action_definitions

    def _build_context(self, session_id: str | None, flow_id: str | None) -> dict[str, object]:
        """Build context with session and flow IDs for starting actions."""
        context: dict[str, object] = {}
        if session_id:
            context[CONTEXT_KEY_SESSION_ID] = session_id
        if flow_id:
            context[CONTEXT_KEY_FLOW_ID] = flow_id
        return context

    def _missing_fleet_startup(
        self,
        action_def: dict[str, object],
        exc: FrameworkError,
        process_registry: dict[str, object],
    ) -> bool:
        """Only an absent optional plugin registration earns a boot advisory."""
        key = "plugin::fleet_maintenance_plugin::ensure_dispatch_schedule"
        processes = process_registry.get("processes")
        return action_def.get("process_key") == key and exc.error_code == ErrorCode.ACTION_PROCESS_NOT_FOUND and exc.details.get("process_key") == key and isinstance(processes, dict) and key not in processes
