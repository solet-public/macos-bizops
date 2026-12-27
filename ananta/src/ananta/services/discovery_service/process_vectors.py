"""The vector of each registered process: computed, kept while it fits, deleted when it does not."""

import json
import logging
from collections.abc import Callable
from typing import cast

from ananta.core.domain.constants import (
    KEY_ACTION_STATUS,
    KEY_DATA,
    KEY_ERROR,
    KEY_RESULT,
    STATUS_COMPLETED,
)
from ananta.core.domain.enums import InputType
from ananta.core.domain.types import ActionResult
from ananta.interfaces.embedding_service_interface import EmbeddingServiceInterface
from ananta.interfaces.state_service_protocol import StateServiceProtocol
from ananta.interfaces.vector_service_interface import VectorServiceInterface

logger = logging.getLogger(__name__)


class ProcessVectors:
    """Keeps the stored vectors in step with the process list."""

    def __init__(
        self,
        state_service: StateServiceProtocol,
        embedding_service: EmbeddingServiceInterface | object | None,
        vector_service: VectorServiceInterface | object | None,
        vector_namespace: str,
        find_process: Callable[[str], dict[str, object] | None],
    ):
        self.state_service = state_service
        # Store as object, cast where used
        self.embedding_service = embedding_service
        self.vector_service = vector_service
        self.vector_namespace = vector_namespace
        self._find_process = find_process
        # Read at each load; a vector stored without it is computed again at the next.
        self._model_name = ""

    def clear_process_vectors(self) -> None:
        """Hard-clear process embeddings via the vector_service abstraction.

        Symmetric with `_store_vector`, which writes through the same
        abstraction. The previous implementation went through
        `state_service.delete_records` with a `{is_deleted: 0}` filter and
        silently matched zero rows, because the platform's standardized rows
        carry NULL in that column for active records — the count was
        misleading but never raised.
        """
        if self.vector_service is None:
            return
        vector_service = cast(VectorServiceInterface, self.vector_service)
        result = vector_service.delete_all_in_namespace(namespace=self.vector_namespace)
        if result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
            raise RuntimeError(f"Failed to clear process embeddings: {result.get(KEY_ERROR)}")
        data = result.get(KEY_DATA, {})
        deleted = data.get("deleted_count", 0) if isinstance(data, dict) else 0
        logger.info(f"Cleared {deleted} existing process embeddings for rebuild")

    def drop_stale_vectors(self) -> set[str]:
        """Delete stored vectors of processes gone, not due, or changed in text or model; return the kept keys."""
        if self.embedding_service is None or self.vector_service is None:
            return set()
        self._model_name = self._read_model_name()
        read = self.state_service.read_state(namespace=self.vector_namespace, query={"table": "embeddings", "unbounded": True})
        if read.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
            raise RuntimeError(f"Failed to read process embeddings: {read.get(KEY_ERROR)}")
        rows = cast(list[dict[str, str]], cast(dict[str, object], read[KEY_DATA])["records"])
        current = {row["external_id"] for row in rows if self._is_current(row["external_id"], row["metadata"])}
        stale = [row["external_id"] for row in rows if row["external_id"] not in current]
        if stale:
            deleted = cast(VectorServiceInterface, self.vector_service).delete_by_external_ids(namespace=self.vector_namespace, external_ids=stale)
            if deleted.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
                raise RuntimeError(f"Failed to delete stale process embeddings: {deleted.get(KEY_ERROR)}")
        return current

    def store_vector_if_due(self, process_key: str, process_data: dict[str, object]) -> None:
        """Store a vector for a process that semantic search should return."""
        if self._is_due(process_data):
            self._store_process_vector(process_key, process_data)

    def _read_model_name(self) -> str:
        """The embedding model in use, or "" when the service cannot say."""
        answer = cast(EmbeddingServiceInterface, self.embedding_service).get_embedding_dimension()
        answer_data = cast(dict[str, dict[str, object]], answer.get(KEY_DATA) or {})
        model = str(answer_data.get(KEY_RESULT, {}).get("model") or "")
        if not model:
            logger.warning(f"Embedding model name unknown, computing every process vector: {answer.get(KEY_ERROR)}")
        return model

    def _is_current(self, process_key: str, metadata_json: str) -> bool:
        """The stored vector was made from this process's present text by the present model."""
        process_data = self._find_process(process_key)
        if process_data is None or not self._is_due(process_data) or not self._model_name:
            return False
        metadata = json.loads(metadata_json)
        wanted = (self._generate_process_embedding_text(process_key, process_data), self._model_name)
        return (metadata.get("text"), metadata.get("model")) == wanted

    @staticmethod
    def _is_due(process_data: dict[str, object]) -> bool:
        """Semantic search returns it: discoverable, and not already in the system prompt."""
        return bool(process_data.get("is_discoverable", True)) and not process_data.get("include_in_system_prompt", False)

    def _store_process_vector(self, process_key: str, process_data: dict[str, object]) -> None:
        """Generate and store vector embedding for semantic search."""
        try:
            embedding_service = self.embedding_service
            vector_service = self.vector_service

            if embedding_service is None or vector_service is None:
                return

            # Cast to interface types - duck typing ensures compatibility
            typed_embedding_service = cast(EmbeddingServiceInterface, embedding_service)
            typed_vector_service = cast(VectorServiceInterface, vector_service)

            embeddings, dimension = self._generate_embedding(typed_embedding_service, process_key, process_data)
            if embeddings is None:
                return

            self._store_vector(typed_vector_service, process_key, process_data, embeddings, dimension)

        except Exception as e:
            logger.error(f"Error storing vector for {process_key}: {e}")

    def _generate_embedding(
        self,
        embedding_service: EmbeddingServiceInterface,
        process_key: str,
        process_data: dict[str, object],
    ) -> tuple[list[object] | None, int]:
        """Generate embedding for process."""
        text = self._generate_process_embedding_text(process_key, process_data)
        result = embedding_service.generate_embeddings(inputs=[text], input_type=InputType.TEXT.value)

        if result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
            logger.error(f"Failed to generate embedding for {process_key}: {result.get(KEY_ERROR)}")
            return None, 0

        extracted = self._extract_embedding_data(result, process_key)
        return extracted

    def _extract_embedding_data(self, result: ActionResult, process_key: str) -> tuple[list[object] | None, int]:
        """Extract embeddings and dimension from result."""
        data_obj = result.get(KEY_DATA)
        if not isinstance(data_obj, dict):
            logger.error(f"Invalid data structure for {process_key}")
            return None, 0

        result_obj = data_obj.get(KEY_RESULT)
        if not isinstance(result_obj, dict):
            logger.error(f"Invalid result structure for {process_key}")
            return None, 0

        embeddings_obj = result_obj.get("embeddings")
        dimension_obj = result_obj.get("dimension")
        if not isinstance(embeddings_obj, list) or not isinstance(dimension_obj, int):
            logger.error(f"Invalid embedding result structure for {process_key}")
            return None, 0

        return embeddings_obj, dimension_obj

    def _store_vector(
        self,
        vector_service: VectorServiceInterface,
        process_key: str,
        process_data: dict[str, object],
        embeddings: list[object],
        dimension: int,
    ) -> None:
        """Store vector in vector service."""
        vector_result = vector_service.store_vectors(
            namespace=self.vector_namespace,
            vectors=[
                {
                    "external_id": process_key,
                    "vector": embeddings[0],
                    "dimension": dimension,
                    "metadata": {
                        "process_key": process_key,
                        "name": process_data.get("name", ""),
                        "text": self._generate_process_embedding_text(process_key, process_data),
                        "model": self._model_name,
                    },
                }
            ],
        )

        if vector_result.get(KEY_ACTION_STATUS) == STATUS_COMPLETED:
            pass
        else:
            logger.error(f"Failed to store vector for {process_key}: {vector_result.get(KEY_ERROR)}")

    def _generate_process_embedding_text(self, process_key: str, process_data: dict[str, object]) -> str:
        """Generate searchable text from process metadata for embedding.

        Uses 'clustering:' prefix for nomic-embed-text-v1.5 instruction tuning.
        NOTE: This prefix is model-specific - remove when changing embedding models.

        Two-description architecture:
        - embedding_description (200-400 chars): Keyword-dense for semantic matching
        - description (350-800 chars): Technical explanation for LLM usage

        We use embedding_description for search if available, falling back to description
        during migration. NO FALLBACK after migration completes.
        """
        parts: list[str] = []
        parts.append(process_key)

        if name := process_data.get("name"):
            parts.append(str(name))

        # Prefer embedding_description for search (keyword-dense, optimized for semantic matching)
        # Fall back to description only during migration period
        if embedding_desc := process_data.get("embedding_description"):
            parts.append(str(embedding_desc))
        elif description := process_data.get("description"):
            # Fallback for migration - remove after all processes have embedding_description
            parts.append(str(description))

        text = " ".join(parts)
        return f"clustering: {text}"
