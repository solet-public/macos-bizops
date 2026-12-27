"""Authored documents: intake state, work manifests and movement designs."""

from __future__ import annotations

from typing import Any

from .artifact_authoring import ArtifactAuthoringService
from .focused_documents import FocusedDocuments, PluginFocusManager
from .platform_access import PlatformAccess
from .platform_adapters import PluginKnowledgeWriter, PluginStateStore
from .schema import NAMESPACE


class ArtifactStorage:
    """Session-bound authoring of the documents before a work breakdown."""

    def __init__(self, *, platform: PlatformAccess, focused: FocusedDocuments, state_service: Any) -> None:
        self._platform = platform
        self._focused = focused
        self._state_service = state_service

    def artifact_authoring_service(
        self,
        session_id: str,
    ) -> ArtifactAuthoringService:
        """Per-call, session-bound artifact authoring service (JOS-02)."""
        return ArtifactAuthoringService(
            knowledge_writer=PluginKnowledgeWriter(self._platform),
            state_store=PluginStateStore(self._state_service, NAMESPACE),
            focus_manager=PluginFocusManager(self._focused, self._platform.session_memory(session_id)),
            namespace=NAMESPACE,
        )

    def create_resolved_intake_state(
        self,
        intake_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Persist an authored-by-value Resolved Intake State artifact."""
        return self.artifact_authoring_service(session_id).create_resolved_intake_state(
            intake_id,
            content,
        )

    def create_work_manifest(
        self,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Persist an authored-by-value Work Manifest document.

        The manifest_id is derived deterministically from the focused
        Complete Brief Form; the caller never authors it.
        """
        return self.artifact_authoring_service(session_id).create_work_manifest(content)

    def patch_work_manifest(
        self,
        manifest_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Revise an existing Work Manifest document."""
        return self.artifact_authoring_service(session_id).patch_work_manifest(
            manifest_id,
            content,
        )

    def create_movement_design(
        self,
        manifest_id: str,
        movement_type: str,
        packet_content: str,
        ledger_content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Persist an authored Movement Design Packet and Phrase Design Ledger."""
        return self.artifact_authoring_service(session_id).create_movement_design(
            manifest_id,
            movement_type,
            packet_content,
            ledger_content,
        )
