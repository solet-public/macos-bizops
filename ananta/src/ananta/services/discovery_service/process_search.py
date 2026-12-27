"""Search of the process list by meaning: embed the query, find near vectors, keep what is confident."""

import logging
from collections.abc import Callable
from typing import cast

from ananta.core.domain.constants import (
    KEY_ACTION_STATUS,
    KEY_DATA,
    KEY_RESULT,
    KEY_RESULTS,
    STATUS_COMPLETED,
)
from ananta.core.domain.enums import InputType
from ananta.interfaces.embedding_service_interface import EmbeddingServiceInterface
from ananta.interfaces.vector_service_interface import VectorServiceInterface
from ananta.services.discovery_service.confidence_engine import (
    DiscoveryConfidence,
    DiscoveryConfidenceEngine,
    ProcessScore,
)
from ananta.services.discovery_service.discovery_results import (
    KEY_DESCRIPTION,
    KEY_INVOCATION_SCHEMA,
    DiscoveryResult,
    DiscoveryServiceError,
    DiscoveryServiceUnavailableError,
    ProcessMatch,
)

logger = logging.getLogger(__name__)

# Garbage cutoff threshold: return no_matches for low-confidence results below this score
# Prevents garbage results from polluting prompts (e.g., "go ahead!" matching random processes)
# See: knowledge_base/2026-01-13_bad_example_prevention_implementation.md
GARBAGE_CUTOFF_THRESHOLD = 0.55

# Processes defined in system prompt - always available, never need discovery
# These are excluded from discovery results to avoid redundant descriptions
# Note: IO plugin post_message is injected dynamically and excluded via
# the include_in_system_prompt flag, not this set.
SYSTEM_PROMPT_PROCESSES: frozenset[str] = frozenset(
    {
        "service_interface::discovery_service::query_process_registry",
        "service_interface::discovery_service::get_process_schema",
    }
)


class ProcessSearch:
    """Semantic search over the stored process vectors. It runs no model inference."""

    def __init__(
        self,
        embedding_service: EmbeddingServiceInterface | object | None,
        vector_service: VectorServiceInterface | object | None,
        vector_namespace: str,
        min_similarity_threshold: float | None,
        confidence_engine: DiscoveryConfidenceEngine,
        find_process: Callable[[str], dict[str, object] | None],
    ):
        # Store as object, cast where used
        self.embedding_service = embedding_service
        self.vector_service = vector_service
        self.vector_namespace = vector_namespace

        # Minimum similarity threshold for vector search results.
        # Results below this threshold are considered "no match" and not returned.
        # Cosine similarity: 1.0 = identical, 0.0 = orthogonal, -1.0 = opposite
        self._min_similarity_threshold = min_similarity_threshold

        # Confidence engine for intelligent result filtering
        self.confidence_engine = confidence_engine
        self._find_process = find_process

    def query_process_registry(
        self,
        query: str,
        exclude_tags: list[str] | None = None,
        include_tags: list[str] | None = None,
        max_results: int = 10,
        state: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Query process registry with semantic search.

        IMPORTANT: This method must NOT run model inference.
        It is called *by* the model inside a ReAct loop. Any disambiguation or
        conversation-context resolution should be done in the model; discovery here
        is a deterministic semantic search over the process registry.

        Args:
            query: Natural language description of what user wants to accomplish
            exclude_tags: DEPRECATED - raises ValueError if provided
            include_tags: DEPRECATED - raises ValueError if provided
            max_results: Maximum number of results to return
            state: Optional runtime state (unused). This may be injected by the
                ActionProcessor for session correlation, but discovery does not
                perform additional inference or require conversation context.

        Note: exclude_tags and include_tags parameters are removed - fail if provided.
        Discovery is now based purely on semantic embeddings (no fallback).
        """
        self._validate_query_params(exclude_tags, include_tags)

        # Handle empty query gracefully — return empty result instead of erroring.
        # Model sometimes calls query_process_registry with empty query from process_results.
        if not query.strip():
            logger.info("🔍 DISCOVERY: empty query — returning direct_response")
            return {
                "action_status": "completed",
                "success": True,
                "match_type": "direct_response",
                "directive": ("No process execution needed. Respond directly to the user via post_message."),
                "original_input": query,
            }

        logger.debug(f"🔍 DISCOVERY_INPUT: query='{query[:100]}...'")

        # NOTE: discovery is a semantic search tool; do not perform additional inference here.
        # Even if this service is constructed with an inference_service, query_process_registry
        # must not call it. Nested inference breaks the ReAct loop by hiding tool results behind
        # additional routing decisions.
        search_query = query
        logger.debug(f"🔍 DISCOVERY_SEARCH: query='{search_query[:100]}...'")

        logger.debug(f"🔍 DISCOVERY_001: query_process_registry called with query='{search_query}', max_results={max_results}")

        # Vector semantic search - no fallback, fail fast on errors
        embedding_service, vector_service = self._validate_discovery_services()
        query_embedding = self._generate_query_embedding(embedding_service, search_query)
        results_list = self._search_vectors(vector_service, query_embedding, max_results)

        return self._process_vector_results(results_list, search_query, max_results)

    def execute_embeddings_search(
        self,
        query: str,
        original_input: str,
        max_results: int = 10,
        state: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Execute vector embeddings search for process discovery.

        Args:
            query: Abstract operation query (e.g., 'generate audio')
            original_input: User's original input for context
            max_results: Maximum number of results to return
            state: Application state (injected by action processor, unused)

        Returns:
            Discovery results with matched processes
        """
        if not query.strip():
            raise ValueError("Embeddings search query cannot be empty")

        logger.info(f"🔍 EMBEDDINGS_SEARCH: query='{query[:100]}...'")

        # Vector semantic search - no fallback, fail fast on errors
        embedding_service, vector_service = self._validate_discovery_services()
        query_embedding = self._generate_query_embedding(embedding_service, query)
        results_list = self._search_vectors(vector_service, query_embedding, max_results)

        result = self._process_vector_results(results_list, query, max_results)

        # Add original_input to result for downstream use
        result["original_input"] = original_input

        logger.info(f"🔍 EMBEDDINGS_RESULT: {result.get('process_count', 0)} processes found")
        return result

    def _validate_query_params(self, exclude_tags: list[str] | None, include_tags: list[str] | None) -> None:
        """Validate query parameters. Raises ValueError for invalid inputs."""
        if exclude_tags or include_tags:
            raise ValueError("Tag-based filtering is removed. Use semantic query only.")

    def _process_vector_results(
        self,
        results_list: list[dict[str, object]],
        enhanced_query: str,
        max_results: int,
    ) -> dict[str, object]:
        """Process vector search results and return discovery result."""
        if not results_list:
            logger.debug("🔍 DISCOVERY_005: No vector matches")
            logger.info("🔍 DISCOVERY_NO_RESULTS: vector search returned empty list")
            return self._build_no_matches_result(enhanced_query)

        text_matches = self._convert_to_process_matches(results_list)
        logger.debug(f"🔍 DISCOVERY_006: Found {len(text_matches)} semantic matches")
        # Log converted matches with scores
        for i, match in enumerate(text_matches[:10]):
            logger.debug(f"🔍 DISCOVERY_CONVERTED[{i}]: key='{match.process_key}', score={match.score:.4f}")

        filtered_matches = self._apply_threshold_filter(text_matches)
        filtered_matches = self._exclude_system_prompt_processes(filtered_matches)

        if not filtered_matches:
            logger.debug("🔍 DISCOVERY_005b: Semantic matches below threshold or all excluded")
            logger.info("🔍 DISCOVERY_ALL_FILTERED: no matches after threshold/exclusion filtering")
            return self._build_no_matches_result(enhanced_query)

        return self._apply_confidence_and_build_result(filtered_matches, enhanced_query, max_results)

    def _exclude_system_prompt_processes(self, matches: list[ProcessMatch]) -> list[ProcessMatch]:
        """Exclude system prompt processes from discovery results.

        System prompt processes (post_message, query_process_registry, get_process_schema)
        are always available in the system prompt, so we exclude them from discovery
        results to avoid redundant descriptions.
        """
        before_count = len(matches)
        filtered = [m for m in matches if m.process_key not in SYSTEM_PROMPT_PROCESSES]

        if (excluded_count := before_count - len(filtered)) > 0:
            logger.debug(f"Excluded {excluded_count} system prompt processes from discovery")

        return filtered

    def _build_no_matches_result(self, query: str) -> dict[str, object]:
        """Build result dict for no matches case."""
        logger.debug("🔍 DISCOVERY_007: No matches from vector search")
        return DiscoveryResult(processes=[], query=query, match_type="no_matches").to_dict()

    def _validate_discovery_services(
        self,
    ) -> tuple[EmbeddingServiceInterface, VectorServiceInterface]:
        """Validate and return embedding and vector services."""
        embedding_service = self.embedding_service
        vector_service = self.vector_service

        if not embedding_service or not vector_service:
            raise DiscoveryServiceUnavailableError("Vector or embedding service not available for discovery")
        # Cast to interface types - duck typing ensures compatibility
        return cast(EmbeddingServiceInterface, embedding_service), cast(VectorServiceInterface, vector_service)

    def _generate_query_embedding(self, embedding_service: EmbeddingServiceInterface, query: str) -> list[float]:
        """Generate embedding for query string.

        Uses 'search_query:' prefix for nomic-embed-text-v1.5 instruction tuning.
        NOTE: This prefix is model-specific - remove when changing embedding models.
        """
        logger.debug("🔍 DISCOVERY_002: Generating query embedding")
        prefixed_query = f"search_query: {query}"
        logger.debug(f"🔍 DISCOVERY_EMBED_INPUT: prefixed_query='{prefixed_query[:100]}...'")
        embedding_result = embedding_service.generate_embeddings(inputs=[prefixed_query], input_type=InputType.TEXT.value)

        if embedding_result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
            error_msg = embedding_result.get(KEY_RESULT, "Unknown error")
            raise DiscoveryServiceError(f"Failed to generate query embedding: {error_msg}")

        data_obj = embedding_result.get(KEY_DATA)
        if not isinstance(data_obj, dict):
            raise DiscoveryServiceError("Invalid embedding result: missing data")
        result_obj = data_obj.get(KEY_RESULT)
        if not isinstance(result_obj, dict):
            raise DiscoveryServiceError("Invalid embedding result: missing result")
        embeddings_obj = result_obj.get("embeddings")
        if not isinstance(embeddings_obj, list) or len(embeddings_obj) == 0:
            raise DiscoveryServiceError("Invalid embedding result: missing or empty embeddings")
        first_embedding = embeddings_obj[0]
        if not isinstance(first_embedding, list):
            raise DiscoveryServiceError("Invalid embedding result: embedding is not a list")
        # Log embedding fingerprint for debugging (first 5 values)
        embed_fingerprint = [round(v, 4) for v in first_embedding[:5]]
        logger.debug(f"🔍 DISCOVERY_EMBED_OUTPUT: dim={len(first_embedding)}, fingerprint={embed_fingerprint}")
        return first_embedding

    def _search_vectors(self, vector_service: VectorServiceInterface, query_embedding: list[float], max_results: int) -> list[dict[str, object]]:
        """Search for similar vectors and return results list."""
        logger.debug("🔍 DISCOVERY_003: Searching for similar vectors")
        logger.debug(f"🔍 DISCOVERY_SEARCH_PARAMS: namespace='{self.vector_namespace}', top_k={max_results * 2}, embed_dim={len(query_embedding)}")
        search_result = vector_service.search_similar(
            namespace=self.vector_namespace,
            query_vector=query_embedding,
            top_k=max_results * 2,
        )

        if search_result.get(KEY_ACTION_STATUS) != STATUS_COMPLETED:
            error_msg = search_result.get(KEY_RESULT, "Unknown error")
            raise DiscoveryServiceError(f"Vector search failed: {error_msg}")

        search_data_obj = search_result.get(KEY_DATA)
        if not isinstance(search_data_obj, dict):
            raise DiscoveryServiceError("Invalid search result: missing data")
        search_result_obj = search_data_obj.get(KEY_RESULT)
        if not isinstance(search_result_obj, dict):
            raise DiscoveryServiceError("Invalid search result: missing result")
        results_list_obj = search_result_obj.get(KEY_RESULTS)
        if not isinstance(results_list_obj, list):
            raise DiscoveryServiceError("Invalid search result: missing or invalid results")

        logger.debug(f"🔍 DISCOVERY_004: Found {len(results_list_obj)} vector matches")
        # Log raw vector search results with scores for debugging
        for i, result in enumerate(results_list_obj[:10]):
            external_id = result.get("external_id", "unknown")
            distance = result.get("distance", -1)
            similarity = 1 - distance if isinstance(distance, int | float) else "N/A"
            logger.debug(f"🔍 DISCOVERY_RAW_RESULT[{i}]: external_id='{external_id}', distance={distance:.4f}, similarity={similarity:.4f}" if isinstance(similarity, float) else f"🔍 DISCOVERY_RAW_RESULT[{i}]: external_id='{external_id}', distance={distance}, similarity={similarity}")
        return results_list_obj

    def _convert_to_process_matches(self, results_list: list[dict[str, object]]) -> list[ProcessMatch]:
        """Convert vector search results to ProcessMatch objects."""
        matches = []
        for result in results_list:
            metadata_obj = result.get("metadata", {})
            if not isinstance(metadata_obj, dict):
                continue
            process_key = metadata_obj.get("process_key")

            if not process_key or not isinstance(process_key, str):
                continue

            # A vector of a process that is no longer registered is not a result.
            if self._find_process(process_key) is None:
                continue

            distance_obj = result.get("distance", 0.0)
            distance = float(distance_obj) if isinstance(distance_obj, int | float) else 0.0
            similarity_score = 1.0 - distance
            enriched_metadata = self._build_enriched_metadata(process_key)

            matches.append(
                ProcessMatch(
                    process_key=process_key,
                    score=similarity_score,
                    match_type="vector_semantic",
                    matched_fields=["embedding"],
                    metadata=enriched_metadata,
                )
            )
        return matches

    def _build_enriched_metadata(self, process_key: str) -> dict[str, object]:
        """Build metadata for discovery including full invocation schema.

        Returns fields needed for process selection AND invocation:
        - description: What the process does (for LLM to choose the right process)
        - invocation_schema: Full JSON schema for constructing valid action arguments
        - is_long_running: Whether to notify user before execution

        The invocation_schema includes all parameter definitions, types, and validation
        constraints - no separate get_process_schema call needed.
        """
        full_process_data = self._find_process(process_key) or {}

        invocation_schema = full_process_data.get(KEY_INVOCATION_SCHEMA, {})

        return {
            KEY_DESCRIPTION: full_process_data.get(KEY_DESCRIPTION, ""),
            KEY_INVOCATION_SCHEMA: invocation_schema if isinstance(invocation_schema, dict) else {},
            "is_long_running": full_process_data.get("is_long_running", False),
        }

    def _apply_threshold_filter(self, matches: list[ProcessMatch]) -> list[ProcessMatch]:
        """Filter matches below similarity threshold."""
        # Threshold is guaranteed non-None by constructor validation when inference_service is provided
        assert self._min_similarity_threshold is not None
        below_threshold = [m for m in matches if m.score < self._min_similarity_threshold]
        filtered = [m for m in matches if m.score >= self._min_similarity_threshold]
        logger.debug(f"🔍 DISCOVERY_006b: After threshold filtering ({self._min_similarity_threshold}): {len(filtered)} of {len(matches)} matches")
        if below_threshold:
            logger.info(f"🔍 DISCOVERY_BELOW_THRESHOLD: dropped {len(below_threshold)} matches (threshold={self._min_similarity_threshold}): {[(m.process_key, f'{m.score:.4f}') for m in below_threshold[:5]]}")
        return filtered

    def _apply_confidence_and_build_result(self, matches: list[ProcessMatch], query: str, max_results: int) -> dict[str, object]:
        """Apply confidence engine and build final discovery result."""
        logger.debug(f"🔍 DISCOVERY_007: Applying confidence engine to {len(matches)} matches")

        process_scores = [ProcessScore(process_key=m.process_key, score=m.score) for m in matches]
        assessment = self.confidence_engine.assess(process_scores)

        logger.debug(f"🔍 DISCOVERY_008: Confidence assessment: {assessment.confidence.value} (top={assessment.top_score:.3f}, gap={assessment.score_gap or 0:.3f}, recommended={assessment.recommended_results}) - {assessment.reasoning}")

        # Garbage cutoff: return no_matches for low-confidence results below threshold
        # This prevents garbage queries (like "go ahead!") from polluting prompts
        if assessment.confidence == DiscoveryConfidence.LOW and assessment.top_score < GARBAGE_CUTOFF_THRESHOLD:
            logger.debug(f"🔍 DISCOVERY_008c: Garbage cutoff triggered (confidence={assessment.confidence.value}, top_score={assessment.top_score:.3f} < {GARBAGE_CUTOFF_THRESHOLD})")
            return DiscoveryResult(processes=[], query=query, match_type="no_matches").to_dict()

        effective_limit = min(assessment.recommended_results, max_results)
        final_results = matches[:effective_limit]
        logger.debug(f"🔍 DISCOVERY_008b: After confidence filtering: {len(final_results)} results (recommended={assessment.recommended_results}, max={max_results})")

        process_keys = [p.process_key for p in final_results]
        logger.debug(f"🔍 DISCOVERY_009: Returning process keys: {process_keys}")

        match_type = f"confidence_{assessment.confidence.value}"

        result = DiscoveryResult(processes=final_results, query=query, match_type=match_type)
        logger.debug(f"🔍 DISCOVERY_010: Created DiscoveryResult with {len(result.processes)} processes (confidence={assessment.confidence.value})")
        # Log final result summary
        logger.info(f"🔍 DISCOVERY_FINAL_RESULT: match_type='{match_type}', process_count={len(final_results)}, top_keys={process_keys[:5]}")
        return result.to_dict()
