"""The platform services and knowledge bases the thinking plugin reaches."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ananta.core.plans.session_scoped_memory import SessionScopedMemory
from ananta.error_handling import FrameworkError

from .constants import (
    KB_AUTHORED_JOSEKI,
    KB_PLAN_TEMPLATES,
    KB_THINKING_PLANS,
    ErrorCode,
)


class PlatformAccess:
    """Services and knowledge bases, looked up on the orchestrator at each use."""

    def __init__(self, *, get_orchestrator: Callable[[], Any], logger: logging.Logger) -> None:
        self._get_orchestrator = get_orchestrator
        self.logger = logger

    @property
    def orchestrator_ref(self) -> Any:
        return self._get_orchestrator()

    def get_memory_service(self) -> Any:
        """Get memory service from orchestrator. Fails fast."""
        if not self.orchestrator_ref:
            raise FrameworkError(
                message="orchestrator_ref not available",
                error_code=ErrorCode.BACKEND_NOT_AVAILABLE,
            )
        svc = self.orchestrator_ref.get_service("memory_service")
        if not svc:
            raise FrameworkError(
                message="memory_service not available",
                error_code=ErrorCode.BACKEND_NOT_AVAILABLE,
            )
        return svc

    def session_memory(self, session_id: str) -> SessionScopedMemory:
        """The acting session's view of the focus surface (JOS-02).

        Every focus-buffer read/write in this plugin goes through a bound
        view so writes cannot drift across sessions; construction fails fast
        on an empty session.
        """
        return SessionScopedMemory(
            memory_service=self.get_memory_service(),
            session_id=session_id,
        )

    def get_discovery_service(self) -> Any:
        """Get discovery service from orchestrator. Fails fast."""
        if not self.orchestrator_ref:
            raise FrameworkError(
                message="orchestrator_ref not available",
                error_code=ErrorCode.BACKEND_NOT_AVAILABLE,
            )
        svc = self.orchestrator_ref.get_service("discovery_service")
        if not svc:
            raise FrameworkError(
                message="discovery_service not available",
                error_code=ErrorCode.BACKEND_NOT_AVAILABLE,
            )
        return svc

    def get_knowledge_service(self) -> Any | None:
        """Get knowledge service from orchestrator, if available."""
        if not self.orchestrator_ref:
            return None
        return self.orchestrator_ref.get_service("knowledge_service")

    @staticmethod
    def set_kb_path_tag(tags: list[str], kb_path: str) -> list[str]:
        """Delegate to plan_store module function."""
        from .plan_store import set_kb_path_tag

        return set_kb_path_tag(tags, kb_path)

    def require_blob_storage_service(self) -> Any:
        """Look up the blob storage service or raise a clear error."""
        if self.orchestrator_ref is None:
            raise FrameworkError(
                message="orchestrator_ref not available; blob storage unreachable",
                error_code=ErrorCode.INTERNAL_ERROR,
            )
        service = self.orchestrator_ref.get_service("blob_storage_service")
        if service is None:
            raise FrameworkError(
                message="blob_storage_service is not registered",
                error_code=ErrorCode.INTERNAL_ERROR,
            )
        return service

    def read_from_thinking_plans_kb(self, path: str) -> str:
        """Read a file from the thinking_plans knowledge base."""
        knowledge_service = self.get_knowledge_service()
        if knowledge_service is None:
            return ""
        try:
            result = knowledge_service.read_file(
                name=KB_THINKING_PLANS,
                path=path,
            )
            return str(result.get("content", "")) if isinstance(result, dict) else ""
        except FileNotFoundError:
            return ""

    def write_to_thinking_plans_kb(
        self,
        path: str,
        content: str,
    ) -> None:
        """Write or update a file in the thinking_plans knowledge base."""
        self._write_to_kb(KB_THINKING_PLANS, path, content)

    def read_from_authored_joseki_kb(self, path: str) -> str:
        """Read a card from the authored_joseki knowledge base (empty if absent)."""
        knowledge_service = self.get_knowledge_service()
        if knowledge_service is None:
            return ""
        try:
            result = knowledge_service.read_file(
                name=KB_AUTHORED_JOSEKI,
                path=path,
            )
            return str(result.get("content", "")) if isinstance(result, dict) else ""
        except FileNotFoundError:
            return ""

    def write_to_authored_joseki_kb(
        self,
        path: str,
        content: str,
    ) -> None:
        """Write or update a file in the authored_joseki knowledge base.

        Dedicated SEMANTICALLY-SEARCHABLE home for authored-by-value joseki
        — see ``KB_AUTHORED_JOSEKI`` in constants for why these cards must
        NOT land in the search-excluded thinking_plans KB.
        """
        self._write_to_kb(KB_AUTHORED_JOSEKI, path, content)

    def read_from_plan_templates_kb(self, path: str) -> str:
        """Read a card from the plan_templates knowledge base (empty if absent)."""
        knowledge_service = self.get_knowledge_service()
        if knowledge_service is None:
            return ""
        try:
            result = knowledge_service.read_file(
                name=KB_PLAN_TEMPLATES,
                path=path,
            )
            return str(result.get("content", "")) if isinstance(result, dict) else ""
        except FileNotFoundError:
            return ""

    def write_to_plan_templates_kb(
        self,
        path: str,
        content: str,
    ) -> None:
        """Write or update a card in the plan_templates knowledge base.

        Dedicated SEMANTICALLY-SEARCHABLE home for plan-template cards — a
        template is searched like a joseki card, and its curation-lifecycle
        state lives in the card's front-matter (SUB-01, POR §4.5). Same
        rationale as ``KB_AUTHORED_JOSEKI``: NOT the search-excluded
        thinking_plans KB.
        """
        self._write_to_kb(KB_PLAN_TEMPLATES, path, content)

    def _write_to_kb(
        self,
        kb_name: str,
        path: str,
        content: str,
    ) -> None:
        """Write or update a file in a named knowledge base."""
        knowledge_service = self.get_knowledge_service()
        if knowledge_service is None:
            self.logger.warning(
                "%s knowledge base not installed — skipping",
                kb_name,
            )
            return
        try:
            knowledge_service.create_file(
                name=kb_name,
                path=path,
                content=content,
            )
        except FileExistsError:
            knowledge_service.edit_file(
                name=kb_name,
                path=path,
                content=content,
            )

    def get_knowledge_base_roots(self) -> list[tuple[str, Path]]:
        """Return (kb_name, root_path) for all installed knowledge bases."""
        app_home = getattr(self.orchestrator_ref, "APP_HOME", "") or ""
        kb_parent = Path(app_home).parent / "knowledge_bases"
        if not kb_parent.is_dir():
            return []
        roots: list[tuple[str, Path]] = []
        for manifest in kb_parent.rglob("manifest.yaml"):
            kb_dir = manifest.parent
            roots.append((kb_dir.name, kb_dir))
        return roots
