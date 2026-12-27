"""OUTPUT events for messages an action posts to the user."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from ananta.core.domain.enums import ActionStatus
from ananta.core.domain.status import is_status_match
from ananta.error_handling import FrameworkError

if TYPE_CHECKING:
    from ananta.core.actions.action_call_context import ActionCallContext
    from ananta.core.actions.action_processor import QueuedActionProtocol
    from ananta.core.actions.action_services import ActionServices
    from ananta.services.context_management.content_storage import FileContextContentStorage
    from ananta.services.context_management.service import ContextManagementService

# Not __name__: log level, handlers and printed name stay the processor's.
logger = logging.getLogger("ananta.core.actions.action_processor")


class ActionOutput:
    """Stores the user-visible text of post_message as an OUTPUT event."""

    def __init__(self, services: ActionServices, call_context: ActionCallContext) -> None:
        self._services = services
        self._call_context = call_context

        self._context_management_service: ContextManagementService | None = None
        self._content_storage: FileContextContentStorage | None = None
        self._context_initialized = False

    def handle_plugin_post_message_output(
        self,
        provider: str,
        method_name: str,
        result: dict[str, object],
        action: QueuedActionProtocol,
    ) -> None:
        """Registered IO plugins only: another plugin may also have a ``post_message``."""
        if method_name != "post_message":
            return

        if self._services.io_interface_registry is None or not self._services.io_interface_registry.is_registered(provider):
            return

        if not is_status_match(result.get("action_status"), ActionStatus.COMPLETED):
            return

        try:
            parameters = json.loads(action.parameters) if action.parameters else {}
        except (json.JSONDecodeError, AttributeError):
            return

        message = parameters.get("message")
        if not message or not isinstance(message, str):
            return

        context_id = action.context_id
        if context_id:
            self._ensure_context_initialized()
            io_metadata = self._get_flow_io_metadata(action)
            io_metadata = self._ensure_session_id_in_metadata(io_metadata, action)
            self._append_output_context_event(context_id, message, io_metadata)
            logger.debug(f"Stored plugin post_message OUTPUT event for {provider}")

    def _append_output_context_event(
        self,
        context_id: str,
        content: str,
        io_metadata: dict[str, str] | None = None,
    ) -> None:
        from ananta.services.context_management.types import (
            ContextActorType,
            ContextEventType,
        )

        self._ensure_context_initialized()

        if not self._context_management_service:
            raise ValueError("Platform mode requires context_management_service but it was not injected")
        if not self._content_storage:
            raise ValueError("Platform mode requires shared content_storage but it was not initialized")

        content_path, char_count = self._content_storage.store_event(context_id, content)

        # Rendered as "destination" for OUTPUT events.
        event_metadata: dict[str, object] = {}
        if io_metadata:
            if io_metadata.get("source_namespace"):
                event_metadata["source_namespace"] = io_metadata["source_namespace"]
            if io_metadata.get("source"):
                event_metadata["source"] = io_metadata["source"]
            if io_metadata.get("session_id"):
                event_metadata["session_id"] = io_metadata["session_id"]
        if not event_metadata:
            event_metadata["source"] = "post_message_output"

        result = self._context_management_service.events.append_event(
            context_id=context_id,
            event_type=ContextEventType.OUTPUT.value,
            actor_type=ContextActorType.AGENT.value,
            content_path=content_path,
            content_char_count=char_count,
            metadata=event_metadata,
        )

        if result.get("action_status") != ActionStatus.COMPLETED.value:
            self._content_storage.delete(content_path)
            raise FrameworkError(
                message=f"Failed to append OUTPUT context event: {result.get('error')}",
                error_code="context_management.event_append_failed",
                details={"context_id": context_id, "error": result.get("error")},
            )

        logger.debug(f"Appended OUTPUT context event for context {context_id}")

        self._check_compaction_after_event(context_id)

    def _check_compaction_after_event(self, context_id: str) -> None:
        from ananta.services.context_management.config import ContextManagementConfig

        if not self._context_management_service:
            raise FrameworkError(
                message="Compaction requires context_management_service but none available",
                error_code="compaction.context_service_required",
            )

        if not self._services.orchestrator:
            raise FrameworkError(
                message="Compaction requires orchestrator but none available",
                error_code="compaction.orchestrator_required",
            )

        inference_svc = self._services.orchestrator.get_service("inference_service")
        if not inference_svc:
            raise FrameworkError(
                message="Compaction requires inference_service but none available",
                error_code="compaction.inference_service_required",
            )

        get_config = getattr(inference_svc, "get_context_management_config", None)
        if not callable(get_config):
            raise FrameworkError(
                message="inference_service missing get_context_management_config method",
                error_code="compaction.config_method_required",
            )

        config = get_config()
        if not isinstance(config, ContextManagementConfig):
            raise FrameworkError(
                message="get_context_management_config returned invalid type",
                error_code="compaction.config_type_error",
                details={"actual_type": type(config).__name__},
            )

        compacted = self._context_management_service.check_and_trigger_compaction(context_id, config)
        if compacted:
            logger.info(f"Compaction triggered for context {context_id}")

    def _ensure_context_initialized(self) -> None:
        if self._context_initialized:
            return

        self._context_initialized = True

        if not self._services.orchestrator:
            return

        ctx_mgmt = self._services.orchestrator.get_service("context_management_service")
        if ctx_mgmt:
            self._context_management_service = ctx_mgmt  # type: ignore[assignment]
            logger.debug("ActionProcessor: context_management_service initialized")

            # The service's own store, so INPUT and OUTPUT content share one location.
            content_storage = getattr(self._context_management_service, "content_storage", None)
            if content_storage:
                self._content_storage = content_storage
                logger.debug("ActionProcessor: using shared content_storage from ContextManagementService")
            else:
                logger.warning("ContextManagementService missing content_storage attribute")

    @staticmethod
    def _ensure_session_id_in_metadata(
        io_metadata: dict[str, str] | None,
        action: QueuedActionProtocol,
    ) -> dict[str, str] | None:
        sid = (io_metadata or {}).get("session_id") or action.session_id or ""
        if not sid:
            return io_metadata
        if io_metadata is None:
            return {"session_id": str(sid)}
        io_metadata["session_id"] = str(sid)
        return io_metadata

    def _get_flow_io_metadata(self, action: QueuedActionProtocol) -> dict[str, str] | None:
        if not action.flow_id:
            return None

        trigger_data = self._call_context.get_flow_trigger_data(action.flow_id)
        if trigger_data is None:
            return None

        return self._extract_io_metadata_fields(trigger_data)

    @staticmethod
    def _extract_io_metadata_fields(trigger_data: dict[str, Any]) -> dict[str, str] | None:
        metadata: dict[str, str] = {}
        source_ns = trigger_data.get("source_namespace", "")
        if source_ns:
            metadata["source_namespace"] = str(source_ns)
        source_addr = trigger_data.get("source", "")
        if source_addr:
            metadata["source"] = str(source_addr)
        session_id = trigger_data.get("session_id", "")
        if session_id:
            metadata["session_id"] = str(session_id)

        return metadata if metadata else None
