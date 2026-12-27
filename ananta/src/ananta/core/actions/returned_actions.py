"""Submit actions returned by a completed action."""

import ast
import json
import logging
from typing import TYPE_CHECKING

from ananta.constants import (
    CONTEXT_KEY_DATE,
    CONTEXT_KEY_FLOW_ID,
    CONTEXT_KEY_SESSION_ID,
    CONTEXT_KEY_TIME,
    CONTEXT_KEY_TIMESTAMP,
    CONTEXT_KEY_TIMEZONE,
    CONTEXT_KEY_TIMEZONE_OFFSET,
    NOTES_MAX_LENGTH,
    TEMPLATE_VAR_NOTES,
)
from ananta.core.actions import action_queue_types as queue_types
from ananta.core.actions.action_arguments import ActionArguments
from ananta.core.actions.action_attachments import ActionAttachments
from ananta.core.actions.flow_error_routing import FlowErrorRouting
from ananta.core.contexts.normalization import normalize_flow_id, normalize_session_id

if TYPE_CHECKING:
    from ananta.services.context_management.service import ContextManagementService

logger = logging.getLogger(__name__)


class ReturnedActions:
    def __init__(
        self,
        action_factory: queue_types.ActionFactoryProtocol,
        context_management_service: "ContextManagementService | None",
        arguments: ActionArguments,
        attachments: ActionAttachments,
        flow_errors: FlowErrorRouting,
    ) -> None:
        self.action_factory = action_factory
        self._context_management_service = context_management_service
        self.arguments = arguments
        self.attachments = attachments
        self.flow_errors = flow_errors

    def submit_returned_actions(
        self,
        result: dict[str, object],
        notes: str | None,
        session_id: str | None,
        flow_id: str | None,
        context_id: str | None,
    ) -> bool:
        """Submit actions returned by a plugin to the action queue (Pattern 6a support)."""
        actions_list = result.get("actions")

        if not isinstance(actions_list, list) or not actions_list:
            return False

        # Fail fast: flow_id is required for action submission
        if not flow_id:
            raise ValueError("Cannot submit returned actions without flow_id")

        compilation_context = self._build_timestamp_context(session_id, flow_id)

        for i, action_def in enumerate(actions_list):
            success = self._submit_single_returned_action(
                action_def,
                i,
                len(actions_list),
                notes,
                session_id,
                flow_id,
                context_id,
                compilation_context,
            )
            if not success:
                return False
        return True

    def _submit_single_returned_action(
        self,
        action_def: object,
        index: int,
        total: int,
        notes: str | None,
        session_id: str | None,
        flow_id: str,
        context_id: str | None,
        compilation_context: dict[str, object],
    ) -> bool:
        """Submit a single returned action to the queue.

        Returns:
            True if action was submitted successfully, False if it failed
            and was routed to process_error.
        """
        if not isinstance(action_def, dict):
            raise ValueError(f"Invalid action definition at index {index}: expected dict, got {type(action_def)}")

        # Fail-fast: post_message requires context_id in platform mode
        # Without context_id, OUTPUT events cannot be written to conversation history.
        # Check both the inherited parent context_id AND the action_def's own context_id
        # (the inference plugin sets context_id directly on generated actions).
        effective_context_id = context_id or action_def.get("context_id")
        if self._context_management_service is not None and self.attachments.is_io_post_message_action(action_def) and effective_context_id is None:
            raise ValueError(f"post_message action at index {index} requires context_id in platform mode. Without context_id, ASSISTANT messages cannot be added to conversation history.")

        self._inject_context_fields(action_def, session_id, flow_id, context_id, notes)
        self._expand_json_arguments(action_def)

        try:
            self.action_factory.submit_action_definition(action_def, context=compilation_context)
            return True
        except Exception as e:
            process_key = str(action_def.get("process_key", "unknown"))
            failed_args = action_def.get("arguments")
            canonical_schema = self.arguments.get_canonical_arguments_schema(process_key)
            logger.error(f"Invalid LLM-returned action {index + 1}/{total}: {e}. Routing to process_error.")
            self.flow_errors.route_failed_edge_to_inference(
                error_message=f"Action submission failed: {e}",
                process_key=process_key,
                failed_arguments=failed_args if isinstance(failed_args, dict) else None,
                notes=notes,
                session_id=session_id,
                flow_id=flow_id,
                context_id=context_id,
                canonical_schema=canonical_schema,
            )
            return False

    def _inject_context_fields(
        self,
        action_def: dict[str, object],
        session_id: str | None,
        flow_id: str,
        context_id: str | None,
        notes: str | None,
    ) -> None:
        """Inject session_id, flow_id, context_id, and notes into action definition.

        Args:
            action_def: Action definition to inject fields into
            session_id: Optional session ID
            flow_id: Required flow ID (all actions require flow context)
            context_id: Platform context ID for OUTPUT event correlation
            notes: Optional notes to attach
        """
        if session_id and CONTEXT_KEY_SESSION_ID not in action_def:
            action_def[CONTEXT_KEY_SESSION_ID] = session_id
        # NOTE: session_id is NOT injected into arguments — the model reads it from
        # the user message metadata trailer and passes it explicitly when needed
        # (e.g., post_message). Non-IO actions (search, discovery) don't need it.
        # flow_id: inject the parent flow ONLY when absent — an explicit stamp
        # is intentional routing (the joseki run driver stamps its own run
        # flow; the unconditional overwrite silently re-homed the whole chain
        # onto the caller's flow, starving the run-flow-scoped reconciler —
        # Track-A first production run, 2026-07-05). Model-generated actions
        # can never carry flow_id (output schema: additionalProperties false),
        # so the parent-flow default still applies to every inference action.
        if CONTEXT_KEY_FLOW_ID not in action_def:
            action_def[CONTEXT_KEY_FLOW_ID] = flow_id
        # context_id for platform OUTPUT events - inherit from parent action
        if context_id and "context_id" not in action_def:
            action_def["context_id"] = context_id

        # Inject parent notes only if action doesn't already have its own notes.
        if notes and TEMPLATE_VAR_NOTES not in action_def:
            action_def[TEMPLATE_VAR_NOTES] = notes[:NOTES_MAX_LENGTH]

    def _build_timestamp_context(self, session_id: str | None, flow_id: str | None) -> dict[str, object]:
        """Build compilation context with timestamp variables."""
        import time
        from datetime import UTC, datetime

        now_utc = datetime.now(UTC)
        now_local = datetime.now()

        if time.daylight:
            tz_offset = time.altzone
            tz_name = time.tzname[1]
        else:
            tz_offset = time.timezone
            tz_name = time.tzname[0]

        tz_hours = -tz_offset // 3600
        tz_sign = "+" if tz_hours >= 0 else "-"
        tz_str = f"UTC{tz_sign}{abs(tz_hours)}"

        # Normalize IDs - only include if valid (never empty strings)
        normalized_session_id = normalize_session_id(session_id)
        normalized_flow_id = normalize_flow_id(flow_id)

        context: dict[str, object] = {
            CONTEXT_KEY_TIMESTAMP: now_utc.isoformat(),
            CONTEXT_KEY_DATE: now_local.strftime("%Y-%m-%d"),
            CONTEXT_KEY_TIME: now_local.strftime(f"%H:%M:%S {tz_name}"),
            CONTEXT_KEY_TIMEZONE: tz_name,
            CONTEXT_KEY_TIMEZONE_OFFSET: tz_str,
        }

        # Only include IDs if they're valid - prevents empty string propagation
        # Use canonical lowercase keys (CONTEXT_KEY_*) for consistent resolution
        if normalized_session_id:
            context[CONTEXT_KEY_SESSION_ID] = normalized_session_id
        if normalized_flow_id:
            context[CONTEXT_KEY_FLOW_ID] = normalized_flow_id

        return context

    def _expand_json_arguments(self, action_def: dict[str, object]) -> None:
        """Merge JSON-encoded argument payloads into the argument dict."""
        arguments = action_def.get("arguments")
        if not isinstance(arguments, dict) or not arguments:
            return

        query_value = arguments.get("query")

        # Handle dict (already parsed) or string payloads
        parsed_payload: dict[str, object] | None = None
        if isinstance(query_value, dict):
            parsed_payload = query_value
        elif isinstance(query_value, str):
            parsed_payload = self._parse_query_json(query_value)

        if not parsed_payload:
            return

        for key, value in parsed_payload.items():
            if key not in arguments or arguments[key] is None:
                arguments[key] = value

    def _parse_query_json(self, payload: str) -> dict[str, object] | None:
        """Parse string payload as JSON dict if it looks like structured arguments."""
        candidate = payload.strip()
        if not candidate or not candidate.startswith("{") or "}" not in candidate:
            return None

        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            try:
                parsed = ast.literal_eval(candidate)
            except (ValueError, SyntaxError):
                return None

        return parsed if isinstance(parsed, dict) else None
