"""Generating a plan and reworking it."""

from __future__ import annotations

from typing import Any

from ananta.error_handling import FrameworkError

from .constants import TASK_TYPE_PLAN, ErrorCode
from .focused_documents import FocusedDocuments
from .plan_prompt import PlanPrompt
from .plan_store import PlanStore, count_plan_steps, generate_plan_summary
from .platform_access import PlatformAccess
from .thinking_tasks import ThinkingTasks


class PlanWriting:
    """Plans written by the thinking model."""

    def __init__(self, *, platform: PlatformAccess, tasks: ThinkingTasks, prompt: PlanPrompt, focused: FocusedDocuments, plan_store: PlanStore, state_service: Any) -> None:
        self._platform = platform
        self._tasks = tasks
        self._prompt = prompt
        self._focused = focused
        self._plan_store = plan_store
        self._state_service = state_service
        self.logger = platform.logger

    def create_extended_plan(
        self,
        goal: str,
        topic: str | None = None,
        context: str | None = None,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Compile a detailed multi-step execution plan.

        The plan is stored in two places:
        1. **Knowledge base** — full plan with arguments, chunked by ``## Step``
           headers so each step's action definition is individually retrievable.
        2. **Focused memory** — compact summary (no arguments) for navigation,
           pinned in the ACTING session's buffer (JOS-02).
           The model retrieves step arguments from the knowledge base on demand.
        """
        if not goal:
            raise FrameworkError(
                message="goal is required",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        memory_service = self._platform.session_memory(session_id)

        # 1. Generate plan via thinking model
        plan_messages = self._prompt.assemble_plan_prompt(goal, topic=topic, context=context)
        self.logger.info(f"Plan messages: {len(plan_messages)} messages for goal: {goal[:80]}")
        task_result = self._tasks.create_task(
            title=goal,
            prompt=goal,
            task_type=TASK_TYPE_PLAN,
            messages=plan_messages,
        )
        task_id: str = task_result["task_id"]
        plan_content: str = task_result["response"]
        step_count = count_plan_steps(plan_content)

        # 2. Generate plan ID and write full plan to knowledge base.
        #    Each ## Step section becomes a retrievable chunk with arguments.
        plan_id = self._state_service.fields.generate_id(prefix="pln-")
        kb_path = self._plan_store.write_plan_to_knowledge_base(plan_id, plan_content)

        # 3. Store compact summary (no arguments) as focused memory (embed=False).
        #    Set kb_path tag to maintain the two-tier invariant: focused plan
        #    can always trace back to its full KB source.
        plan_summary = generate_plan_summary(plan_content, step_count)
        tags = ["plan", f"plan:{task_id}", f"plan:{plan_id}"]
        if kb_path:
            tags = self._platform.set_kb_path_tag(tags, kb_path)
        remember_result: dict[str, Any] = memory_service.remember(
            content=plan_summary,
            tags=tags,
            embed=False,
        )
        memory_id: str = remember_result.get("memory_id", "")

        # 4. Focus plan (unfocus existing plans first, then focus new one).
        #    Plans are always focused — an unfocused plan is invisible in
        #    subsequent turns and cannot be executed via the ReAct loop.
        focused = self._plan_store.focus_plan(memory_id, memory_service)

        # 5. Update task record with memory_id and plan_id
        task = self._tasks.get_task_record(task_id)
        task["memory_id"] = memory_id
        task["plan_id"] = plan_id
        self._tasks.save_task(task)

        return {
            "plan_id": plan_id,
            "task_id": task_id,
            "memory_id": memory_id,
            "focused": focused,
            "step_count": step_count,
            "kb_written": bool(kb_path),
        }

    def update_plan(
        self,
        task_id: str,
        status_update: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Report progress and get updated plan reasoning."""
        if not status_update:
            raise FrameworkError(
                message="status_update is required",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        memory_service = self._platform.session_memory(session_id)

        # 1. Load task and check memory/focus state
        task = self._tasks.get_task_record(task_id)
        if task.get("task_type") != TASK_TYPE_PLAN:
            raise FrameworkError(
                message=f"Task {task_id} is not a plan (type: {task.get('task_type')})",
                error_code=ErrorCode.PARAMETER_ERROR,
            )

        old_memory_id: str = str(task.get("memory_id") or "")
        was_focused = bool(old_memory_id) and self._focused.is_memory_focused(old_memory_id, memory_service)

        # 2. Continue reasoning
        continue_result = self._tasks.continue_task(task_id, status_update)
        updated_content: str = continue_result["response"]

        # 3. Update memory: forget old, remember new
        new_memory_id = old_memory_id
        if old_memory_id:
            if was_focused:
                memory_service.unfocus(old_memory_id)
            memory_service.forget(old_memory_id)

        remember_result: dict[str, Any] = memory_service.remember(
            content=updated_content,
            tags=["plan", f"plan:{task_id}"],
            embed=False,
        )
        new_memory_id = remember_result.get("memory_id", "")

        # 4. Re-focus if was focused
        refocused = False
        if was_focused and new_memory_id:
            memory_service.focus(new_memory_id)
            refocused = True

        # 5. Update task record
        task["memory_id"] = new_memory_id
        self._tasks.save_task(task)

        return {
            "plan_id": task_id,
            "memory_id": new_memory_id,
            "refocused": refocused,
            "step_count": count_plan_steps(updated_content),
            "content": updated_content,
        }
