"""Builds the parts of the thinking plugin. The one place that knows their order."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .artifact_storage import ArtifactStorage
from .focused_documents import FocusedDocuments
from .joseki_cards import JosekiCards
from .pipeline_specs import PipelineSpecs
from .plan_cursors import PlanCursors
from .plan_grafting import PlanGrafting
from .plan_progress import PlanProgress
from .plan_prompt import PlanPrompt
from .plan_store import PlanStore
from .plan_writing import PlanWriting
from .platform_access import PlatformAccess
from .thinking_tasks import ThinkingTasks
from .work_breakdowns import WorkBreakdowns


@dataclass(frozen=True)
class ThinkingParts:
    """The parts the plugin's public functions pass their calls to."""

    tasks: ThinkingTasks
    prompt: PlanPrompt
    focused: FocusedDocuments
    progress: PlanProgress
    writing: PlanWriting
    storage: ArtifactStorage
    specs: PipelineSpecs
    breakdowns: WorkBreakdowns
    grafting: PlanGrafting
    joseki: JosekiCards


def build_thinking_parts(
    *,
    get_orchestrator: Callable[[], Any],
    logger: logging.Logger,
    state_service: Any,
    system_prompt: str,
    identity_text: str,
    cursors: PlanCursors,
    register_authored_work_breakdown_structure: Callable[..., dict[str, Any]],
    upsert_plan: Callable[..., dict[str, Any]],
) -> ThinkingParts:
    """Make the platform access, the plan store and then the parts."""
    platform = PlatformAccess(get_orchestrator=get_orchestrator, logger=logger)
    # Plan store adapter — delegates plan persistence to extracted module.
    plan_store = PlanStore(
        get_memory_service=platform.get_memory_service,
        get_knowledge_service=platform.get_knowledge_service,
        state_service=state_service,
        cursor_holder=cursors,
    )
    tasks = ThinkingTasks(platform=platform, state_service=state_service, system_prompt=system_prompt)
    prompt = PlanPrompt(platform=platform, system_prompt=system_prompt, identity_text=identity_text)
    focused = FocusedDocuments(plan_store=plan_store, logger=logger)
    progress = PlanProgress(platform=platform, cursors=cursors, focused=focused, plan_store=plan_store, state_service=state_service)
    writing = PlanWriting(platform=platform, tasks=tasks, prompt=prompt, focused=focused, plan_store=plan_store, state_service=state_service)
    # Artifact/WBS authoring services are constructed PER CALL with a
    # session-bound focus manager (JOS-02) — see
    # artifact_authoring_service / _wbs_authoring_service. The services
    # are stateless dependency holders; per-call construction mirrors the
    # _pull_execution_service precedent.
    storage = ArtifactStorage(platform=platform, focused=focused, state_service=state_service)
    specs = PipelineSpecs(platform=platform, storage=storage, state_service=state_service)
    breakdowns = WorkBreakdowns(platform=platform, focused=focused, specs=specs, state_service=state_service)
    grafting = PlanGrafting(platform=platform, cursors=cursors, focused=focused, breakdowns=breakdowns, plan_store=plan_store, state_service=state_service)
    joseki = JosekiCards(
        platform=platform,
        state_service=state_service,
        register_authored_work_breakdown_structure=register_authored_work_breakdown_structure,
        upsert_plan=upsert_plan,
    )
    return ThinkingParts(
        tasks=tasks,
        prompt=prompt,
        focused=focused,
        progress=progress,
        writing=writing,
        storage=storage,
        specs=specs,
        breakdowns=breakdowns,
        grafting=grafting,
        joseki=joseki,
    )
