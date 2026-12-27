"""Thinking tasks: their records, context streams and completions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ananta.core.domain.enums import ActionStatus
from ananta.error_handling import FrameworkError
from ananta.interfaces.inference_service_interface import InferenceRequest
from ananta.services.context_management.types import (
    ContextActorType,
    ContextEventType,
)

from .constants import (
    PLUGIN_NAME,
    STATUS_ACTIVE,
    STATUS_COMPLETED,
    VALID_STATUSES,
    VALID_TASK_TYPES,
    ErrorCode,
)
from .platform_access import PlatformAccess
from .schema import NAMESPACE

if TYPE_CHECKING:
    from ananta.services.context_management.content_storage import (
        FileContextContentStorage,
    )
    from ananta.services.context_management.service import ContextManagementService


# Request-shaping defaults for internal reasoning completions routed
# through the platform inference service (DEP-01 Phase-2b). These are
# NOT a model path: the bound provider owns model choice and transport
# limits. InferenceRequest requires both fields by interface contract,
# mirroring the session-ledger generate_completion consumer's
# per-purpose constants. Temperature 0.0 restores the retired path's
# exact contract — downstream consumers parse the completion
# structurally (count_plan_steps) and had
# load-bearing determinism at temp 0.
_THINKING_COMPLETION_TEMPERATURE = 0.0
_THINKING_COMPLETION_MAX_TOKENS = 16384


# Completion-text locations inside a usable envelope, canonical first
# (``inference_transaction._invoke_and_extract``'s ``data.result.completion``)
# then the vendor-tolerant fallbacks the session-ledger consumer accepts.
_COMPLETION_TEXT_PATHS: tuple[tuple[str, ...], ...] = (
    ("result", "completion"),
    ("completion",),
    ("text",),
    ("message", "content"),
)


def _envelope_data(result: object) -> dict[str, Any] | None:
    """Unwrap a usable ``generate_completion`` envelope to its data dict.

    Returns ``None`` for any unusable envelope per the ActionResult
    contract — an ``error`` payload or a non-completed status — so the
    caller can fail loud with a typed error. (The current LM Studio
    provider RAISES on failure rather than returning such envelopes;
    those exceptions propagate loud through the seam untouched.)
    """
    if not isinstance(result, dict) or result.get("error"):
        return None
    if result.get("action_status") not in (None, "completed"):
        return None
    data = result.get("data") if isinstance(result.get("data"), dict) else result
    return data if isinstance(data, dict) else None


def _text_at(data: dict[str, Any], path: tuple[str, ...]) -> str:
    """Return non-blank string content at ``path`` inside ``data``, else ``""``."""
    node: object = data
    for key in path:
        if not isinstance(node, dict):
            return ""
        node = node.get(key)
    return node if isinstance(node, str) and node.strip() else ""


def _extract_completion_text(result: object) -> str:
    """Pull completion text out of a ``generate_completion`` envelope."""
    data = _envelope_data(result)
    if data is None:
        return ""
    for path in _COMPLETION_TEXT_PATHS:
        text = _text_at(data, path)
        if text:
            return text
    return ""


class ThinkingTasks:
    """Creates, continues and reads thinking tasks."""

    def __init__(self, *, platform: PlatformAccess, state_service: Any, system_prompt: str) -> None:
        self._platform = platform
        self.name = PLUGIN_NAME
        self.logger = platform.logger
        self._state_service = state_service
        self._system_prompt = system_prompt
        self._context_management_service: ContextManagementService | None = None
        self._content_storage: FileContextContentStorage | None = None

    @property
    def orchestrator_ref(self) -> Any:
        return self._platform.orchestrator_ref

    def acquire_context_services(self) -> None:
        """Try to acquire context management services. Non-fatal if unavailable."""
        if self._context_management_service:
            return

        if not self.orchestrator_ref:
            return

        ctx_svc = self.orchestrator_ref.get_service("context_management_service")
        if ctx_svc and hasattr(ctx_svc, "registry"):
            from ananta.services.context_management.service import ContextManagementService

            if isinstance(ctx_svc, ContextManagementService):
                self._context_management_service = ctx_svc
                self._content_storage = ctx_svc.content_storage
                self.logger.debug("Context management services acquired")

    def _require_context_services(
        self,
    ) -> tuple[ContextManagementService, FileContextContentStorage]:
        """Validate and return required context services. Lazy acquisition."""
        if not self._context_management_service:
            self.acquire_context_services()

        if not self._context_management_service:
            raise FrameworkError(
                message="context_management_service not available",
                error_code=ErrorCode.CONTEXT_SERVICES_MISSING,
            )
        if not self._content_storage:
            raise FrameworkError(
                message="content_storage not available",
                error_code=ErrorCode.CONTEXT_SERVICES_MISSING,
            )
        return self._context_management_service, self._content_storage

    def _generate_thinking_completion(
        self,
        messages: list[dict[str, str]],
        *,
        purpose: str,
    ) -> str:
        """Route an internal reasoning request through the inference service.

        The provider binding is the service's concern: on this low-level
        completion path the request serves on the BOUND provider (interim
        behavior, consistent with the operator's D.1 Option-B scoping of
        the autonomic lane to fault-degrade edges; INF-02 tracks an
        autonomic-routed completion surface). Provider-raised errors
        propagate loud; an envelope with no usable completion raises the
        typed ``inference_unusable``. There is no fallback model path in
        this plugin.
        """
        service = self.orchestrator_ref.get_service("inference_service") if self.orchestrator_ref else None
        if service is None:
            raise FrameworkError(
                message="inference_service not available for thinking completion",
                error_code=ErrorCode.BACKEND_NOT_AVAILABLE,
            )
        request = InferenceRequest(
            messages,
            temperature=_THINKING_COMPLETION_TEMPERATURE,
            max_tokens=_THINKING_COMPLETION_MAX_TOKENS,
            # Freeform planning/reasoning prose — no action-JSON schema.
            use_structured_output=False,
            context_metadata={"purpose": purpose},
        )
        self.logger.info(
            "THINKING COMPLETION via inference_service: purpose=%s messages=%d",
            purpose,
            len(messages),
        )
        result = service.generate_completion(request)
        completion = _extract_completion_text(result)
        if not completion:
            raise FrameworkError(
                message=(f"inference_service returned no usable completion for {purpose!r} — the provider envelope carried an error, a non-completed status, or empty text"),
                error_code=ErrorCode.INFERENCE_UNUSABLE,
            )
        return completion

    def _append_context_event(
        self,
        context_id: str,
        content: str,
        event_type: ContextEventType,
        actor_type: ContextActorType,
    ) -> None:
        """Store an event in the task's context stream."""
        ctx_svc, storage = self._require_context_services()

        content_path, char_count = storage.store_event(context_id, content)
        result = ctx_svc.events.append_event(
            context_id=context_id,
            event_type=event_type.value,
            actor_type=actor_type.value,
            content_path=content_path,
            content_char_count=char_count,
            actor_id=self.name,
        )
        if result.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to append context event: {result.get('error')}",
                error_code=f"{PLUGIN_NAME}.event_append_failed",
            )

    def _load_context_messages(self, context_id: str) -> list[dict[str, str]]:
        """Load conversation history from a task's context as messages."""
        ctx_svc, storage = self._require_context_services()
        messages: list[dict[str, str]] = []

        # Check for snapshot first
        snapshot = ctx_svc.snapshots.get_latest_snapshot(context_id)
        if snapshot:
            summary_path = str(snapshot.get("summary_path", ""))
            if summary_path:
                summary_content = storage.read_text(summary_path)
                messages.append({"role": "system", "content": f"[Prior context summary]\n{summary_content}"})
            end_event_id = str(snapshot.get("end_event_id", ""))
            events = ctx_svc.events.list_events_after_snapshot(context_id, end_event_id)
        else:
            events = ctx_svc.events.list_all_events(context_id)

        conversation_types = {ContextEventType.INPUT.value, ContextEventType.OUTPUT.value}
        for event in events:
            event_type_str = str(event.get("event_type", ""))
            if event_type_str not in conversation_types:
                continue

            content_path = str(event.get("content_path", ""))
            if not content_path:
                continue

            content = storage.read_text(content_path)
            # Map event type string to message role
            if event_type_str == ContextEventType.INPUT.value:
                role = "user"
            elif event_type_str == ContextEventType.OUTPUT.value:
                role = "assistant"
            else:
                role = "user"
            messages.append({"role": role, "content": content})

        return messages

    def get_task_record(self, task_id: str) -> dict[str, Any]:
        """Get a task record by ID. Raises on not found."""
        result = self._state_service.read_state(
            namespace=NAMESPACE,
            query={"table": "thinking_task", "filters": {"id": task_id, "is_deleted": 0}},
        )
        rows = result.get("data", {}).get("records", [])
        if not rows:
            raise FrameworkError(
                message=f"Task not found: {task_id}",
                error_code=ErrorCode.TASK_NOT_FOUND,
            )
        return dict(rows[0])

    def save_task(self, record: dict[str, Any]) -> str:
        """Save a task record. Returns the task ID."""
        if "id" in record and record["id"]:
            result = self._state_service.upsert_state(
                namespace=NAMESPACE,
                data={"table": "thinking_task", "record": record, "conflict_columns": ["id"]},
            )
        else:
            result = self._state_service.write_state(
                namespace=NAMESPACE,
                data={"table": "thinking_task", "record": record},
            )

        if result.get("action_status") != ActionStatus.COMPLETED.value:
            raise FrameworkError(
                message=f"Failed to save task: {result.get('error', 'unknown')}",
                error_code=ErrorCode.OPERATION_FAILED,
            )

        # Extract generated ID
        data = result.get("data", {})
        if isinstance(data, dict):
            result_data = data.get("result", {})
            if isinstance(result_data, dict):
                generated_id = result_data.get("generated_id")
                if isinstance(generated_id, str):
                    return generated_id

        return str(record.get("id", ""))

    def create_task(
        self,
        title: str,
        prompt: str,
        task_type: str = "plan",
        messages: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Create a thinking task with its own context.

        Args:
            title: Task title
            prompt: User prompt (also stored as INPUT event)
            task_type: Type of task (plan, analysis, deliberation)
            messages: Optional pre-built message list. When provided, used instead
                of default [system, user] construction. Allows callers to build
                multi-message prompts (e.g., system + identity + assistant + user).
        """
        if not title:
            raise FrameworkError(
                message="title is required",
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        if not prompt:
            raise FrameworkError(
                message="prompt is required",
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        if task_type not in VALID_TASK_TYPES:
            raise FrameworkError(
                message=f"Invalid task_type: {task_type}. Must be one of: {', '.join(sorted(VALID_TASK_TYPES))}",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        # Create context for this task
        ctx_svc, _ = self._require_context_services()
        context_id = ctx_svc.registry.create_context(
            context_type="task",
            label=f"thinking: {title}",
            metadata={"plugin": self.name, "task_type": task_type},
        )

        # Use pre-built messages if provided, otherwise default construction
        if messages is None:
            messages = []
            if self._system_prompt:
                messages.append({"role": "system", "content": self._system_prompt})
            messages.append({"role": "user", "content": prompt})

        # Store INPUT event
        self._append_context_event(context_id, prompt, ContextEventType.INPUT, ContextActorType.HUMAN)

        # Route reasoning through the platform inference service
        completion = self._generate_thinking_completion(
            messages,
            purpose="thinking_task_create",
        )

        # Store OUTPUT event
        self._append_context_event(context_id, completion, ContextEventType.OUTPUT, ContextActorType.AGENT)

        # Save task record
        task_id = self.save_task(
            {
                "title": title,
                "task_type": task_type,
                "status": STATUS_ACTIVE,
                "context_id": context_id,
                "latest_response": completion,
            }
        )

        return {
            "task_id": task_id,
            "context_id": context_id,
            "task_type": task_type,
            "response": completion,
        }

    def continue_task(self, task_id: str, prompt: str) -> dict[str, Any]:
        """Continue reasoning on an existing task."""
        if not prompt:
            raise FrameworkError(
                message="prompt is required",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        task = self.get_task_record(task_id)
        context_id = str(task["context_id"])

        # Load history from context
        history_messages = self._load_context_messages(context_id)

        # Build messages: system prompt + history + new prompt
        messages: list[dict[str, str]] = []
        if self._system_prompt:
            messages.append({"role": "system", "content": self._system_prompt})
        messages.extend(history_messages)
        messages.append({"role": "user", "content": prompt})

        # Store INPUT event
        self._append_context_event(context_id, prompt, ContextEventType.INPUT, ContextActorType.HUMAN)

        # Route reasoning through the platform inference service
        completion = self._generate_thinking_completion(
            messages,
            purpose="thinking_task_continue",
        )

        # Store OUTPUT event
        self._append_context_event(context_id, completion, ContextEventType.OUTPUT, ContextActorType.AGENT)

        # Update task record
        task["latest_response"] = completion
        self.save_task(task)

        return {
            "task_id": task_id,
            "response": completion,
        }

    def get_task(self, task_id: str) -> dict[str, Any]:
        """Get task metadata and latest response."""
        task = self.get_task_record(task_id)
        return {
            "task_id": task.get("id", task_id),
            "title": task.get("title", ""),
            "task_type": task.get("task_type", ""),
            "status": task.get("status", ""),
            "context_id": task.get("context_id", ""),
            "memory_id": task.get("memory_id"),
            "latest_response": task.get("latest_response"),
            "created_at": task.get("created_at", ""),
            "updated_at": task.get("updated_at", ""),
        }

    def list_tasks(
        self,
        task_type: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """List thinking tasks with optional filters."""
        filters: dict[str, Any] = {"is_deleted": 0}
        if task_type:
            if task_type not in VALID_TASK_TYPES:
                raise FrameworkError(
                    message=f"Invalid task_type: {task_type}",
                    error_code=ErrorCode.PARAMETER_ERROR,
                )
            filters["task_type"] = task_type
        if status:
            if status not in VALID_STATUSES:
                raise FrameworkError(
                    message=f"Invalid status: {status}",
                    error_code=ErrorCode.PARAMETER_ERROR,
                )
            filters["status"] = status

        result = self._state_service.read_state(
            namespace=NAMESPACE,
            query={"table": "thinking_task", "filters": filters},
        )
        rows = result.get("data", {}).get("records", [])

        tasks = [
            {
                "task_id": row.get("id", ""),
                "title": row.get("title", ""),
                "task_type": row.get("task_type", ""),
                "status": row.get("status", ""),
                "created_at": row.get("created_at", ""),
            }
            for row in rows
        ]

        return {"tasks": tasks, "count": len(tasks)}

    def archive_task(self, task_id: str) -> dict[str, Any]:
        """Archive a completed or abandoned task."""
        task = self.get_task_record(task_id)
        task["status"] = STATUS_COMPLETED
        self.save_task(task)

        return {
            "task_id": task_id,
            "message": f"Archived task: {task.get('title', task_id)}",
        }
