"""Prepare and embed ACT-R memory content."""

from collections.abc import Sequence
from typing import Any, Final

from ananta.core.domain.enums import ActionStatus
from ananta.error_handling import FrameworkError
from ananta.interfaces.embedding_service_interface import TokenBudget

from .constants import KNOWLEDGE_OFFICIAL_TAG
from .vector_segments import (
    split_embedding_input,
)

# The knowledge indexer prepends these metadata lines to every chunk
# (default_knowledge_plugin.kb_indexing.build_chunk_preamble). They are generic,
# identical across articles, and take a large share of a short chunk's embedding,
# so a knowledge chunk is EMBEDDED without them while the stored text keeps them
# (search results, the layer post-filter and title detection parse the stored text).
_KB_PREAMBLE_LINE_PREFIXES: Final[tuple[str, ...]] = ("Source: ", "Article Layer:", "Article Role:", "Article Tags:")


def _without_kb_preamble(content: str) -> str:
    """``content`` minus its leading indexer-preamble lines; unchanged when it has none or nothing else.

    Only the leading block goes: it ends at the first line that is none of the
    four preamble line types. A chunk that is nothing but preamble is returned
    as stored, since an empty string is not a valid embedder input.
    """
    lines = content.split("\n")
    leading = 0
    while leading < len(lines) and lines[leading].startswith(_KB_PREAMBLE_LINE_PREFIXES):
        leading += 1
    remainder = "\n".join(lines[leading:])
    return remainder if leading and remainder.strip() else content


def embedder_text(content: str, tags: Sequence[str] | None) -> str:
    """The text the embedder receives for a memory's ``content``.

    A ``knowledge:official`` memory goes without its leading indexer preamble; everything else,
    including a query (no ``tags``), goes as stored. Segments are cut from this text, so the stored
    content never changes.
    """
    return _without_kb_preamble(content) if tags is not None and KNOWLEDGE_OFFICIAL_TAG in tags else content


class MemoryEmbedder:
    """Prepare and embed ACT-R memory content."""

    def __init__(self, embedding_service: Any | None) -> None:
        self.embedding_service = embedding_service

    def generate_embedding(self, content: str, *, tags: Sequence[str] | None = None) -> list[float]:
        """Generate embedding for content. Raises FrameworkError on failure.

        The one place the embedder input is built. A memory tagged
        ``knowledge:official`` is embedded without its leading indexer preamble;
        everything else, including a query (no ``tags``), is embedded as given.
        """
        if self.embedding_service is None:
            raise FrameworkError(
                message="Embedding service not available",
                error_code="memory.embedding_unavailable",
            )

        text = embedder_text(content, tags)
        embedding_result = self.embedding_service.generate_embeddings(inputs=[text])

        # Check for error response from embedding service
        if embedding_result.get("action_status") == ActionStatus.ERROR.value:
            error_info = embedding_result.get("error", {})
            error_msg = error_info.get("message", str(error_info)) if isinstance(error_info, dict) else str(error_info)
            raise FrameworkError(
                message=f"Embedding service error: {error_msg}",
                error_code="memory.embedding_error",
            )

        embedding: list[float] = embedding_result.get("data", {}).get("result", {}).get("embeddings", [[]])[0]
        if not embedding:
            embedding = embedding_result.get("data", {}).get("embeddings", [[]])[0]

        # Fail fast if embedding is empty
        if not embedding:
            raise FrameworkError(
                message=f"Embedding service returned empty embedding. Response: {embedding_result}",
                error_code="memory.embedding_empty",
            )

        return embedding

    def embedding_budget(self) -> TokenBudget | None:
        """The bound provider's input budget (``None``: it declares none). Segments are sized by its own counter, never a constant here."""
        if self.embedding_service is None:
            raise FrameworkError(
                message="Embedding service not available",
                error_code="memory.embedding_unavailable",
            )
        return self.embedding_service.input_token_budget()

    def embed_segments(self, content: str, *, tags: Sequence[str] | None) -> list[list[float]]:
        """One embedding per budgeted segment of ``content``, in order; the whole text is covered, none truncated.

        A memory that fits yields a single embedding. Each segment is embedded as given: the preamble
        strip for ``knowledge:official`` memories has already been applied to the text that was cut.
        """
        windows = split_embedding_input(embedder_text(content, tags), self.embedding_budget())
        return [self.generate_embedding(window) for window in windows]
