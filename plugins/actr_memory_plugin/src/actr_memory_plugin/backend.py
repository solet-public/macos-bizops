"""Compose the ACT-R memory backend from its components."""

from typing import Any

from .consolidation import Consolidation
from .embedder import MemoryEmbedder
from .focus import FocusBuffer
from .ingestion import Ingestion
from .memorization import Memorization
from .purge import MemoryPurge
from .recall import MemoryRecall
from .records import MemoryRecords
from .reports import MemoryReports
from .session_events import SessionEvents
from .transfer import MemoryTransfer
from .vector_upkeep import VectorUpkeep


class ACTRMemoryBackend:
    """Provide the components behind the ACT-R memory plugin."""

    def __init__(
        self,
        state_service: Any,
        vector_service: Any | None = None,
        embedding_service: Any | None = None,
        inference_service: Any | None = None,
        export_allowed_roots: list[str] | None = None,
    ) -> None:
        """Initialize ACTRMemoryBackend.

        Args:
            state_service: State service for database operations (required)
            vector_service: Vector service for embeddings (required for ACT-R)
            embedding_service: Embedding service for generating vectors (required for ACT-R)
            inference_service: Inference service for consolidation summaries (optional)
            export_allowed_roots: Operator-configured workspace roots that
                export_memories / import_memories file paths must be contained
                under. Empty (the default) REFUSES every export/import.
        """
        actr_enabled = vector_service is not None and embedding_service is not None
        embedder = MemoryEmbedder(embedding_service)
        self.session_events = SessionEvents(state_service)
        self.records = MemoryRecords(state_service, vector_service, embedding_service, actr_enabled, embedder)
        self.recall = MemoryRecall(state_service, vector_service, embedding_service, actr_enabled, embedder)
        self.focus = FocusBuffer(state_service)
        self.memorization = Memorization(state_service, actr_enabled, self.records)
        self.ingestion = Ingestion(actr_enabled, self.records, self.memorization)
        self.consolidation = Consolidation(state_service, inference_service, actr_enabled, self.records)
        self.transfer = MemoryTransfer(state_service, vector_service, embedding_service, actr_enabled, embedder, export_allowed_roots)
        self.purge = MemoryPurge(state_service, vector_service, actr_enabled, self.records)
        self.vector_upkeep = VectorUpkeep(state_service, vector_service, actr_enabled, embedder)
        self.reports = MemoryReports(state_service, self.records)
