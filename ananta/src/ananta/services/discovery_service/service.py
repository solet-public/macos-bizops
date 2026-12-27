import logging
from dataclasses import asdict
from typing import Any

from ananta.config.schema_factory import get_standardized_schema
from ananta.core.domain.constants import (
    KEY_ACTION_STATUS,
    KEY_DATA,
    KEY_ERROR,
    STATUS_COMPLETED,
    STATUS_ERROR,
)
from ananta.interfaces.embedding_service_interface import EmbeddingServiceInterface
from ananta.interfaces.state_service_protocol import StateServiceProtocol
from ananta.interfaces.vector_service_interface import VectorServiceInterface
from ananta.services.discovery_service.confidence_engine import (
    ConfidenceThresholds,
    DiscoveryConfidenceEngine,
)
from ananta.services.discovery_service.discovery_results import (
    KEY_DESCRIPTION,
    KEY_INVOCATION_SCHEMA,
    ServiceHealth,
)
from ananta.services.discovery_service.process_search import ProcessSearch
from ananta.services.discovery_service.process_vectors import ProcessVectors
from ananta.types.column_types import ColumnType
from ananta.types.schema_types import ColumnDefinition, SchemaDefinition, TableSchema

logger = logging.getLogger(__name__)

# Metadata keys for discovery results
KEY_PROCESS_KEY = "process_key"


# Static schema definition for discovery_processes namespace
# This is registered during startup (step 7) before DiscoveryService is instantiated (step 10)
def get_discovery_schema_definitions(embedding_dimensions: int) -> list[SchemaDefinition]:
    """Get schema definitions for discovery service vector storage.

    This function is called during schema initialization (startup step 7) to create
    the discovery_processes namespace and its __embeddings table. The table structure
    matches what the pgvector plugin expects when storing discovery process vectors.

    Returns:
        List containing schema definition for discovery_processes namespace
    """
    embeddings_table = TableSchema(
        table_name="embeddings",  # Will become discovery_processes__embeddings
        id_prefix="dpe",  # discovery_processes_embeddings
        columns={
            "embedding": ColumnDefinition(
                type=ColumnType.VECTOR,
                type_params={"dimension": embedding_dimensions},
                not_null=True,
                description="Vector embedding for semantic process search",
            ),
            "dimension": ColumnDefinition(
                type=ColumnType.INTEGER,
                not_null=True,
                description="Vector dimension for validation",
            ),
            "metadata": ColumnDefinition(
                type=ColumnType.TEXT,
                not_null=False,
                description="Process metadata (JSON) for filtering and display",
            ),
            "distance_metric": ColumnDefinition(
                type=ColumnType.TEXT,
                not_null=False,
                description="Distance metric used for similarity search",
            ),
            # NOTE: external_id is NOT defined here - uses platform standard which has unique=True
            # The process_key is stored in external_id via _store_vector()
        },
        description="Vector embeddings for semantic discovery of processes",
    )

    return [
        SchemaDefinition(
            namespace="discovery_processes",
            tables={"embeddings": embeddings_table},
            description="Discovery service vector storage for process semantic search",
        )
    ]


class DiscoveryService:
    """Discovery service for process registry search and semantic matching."""

    def __init__(
        self,
        app_home: str,
        state_service: StateServiceProtocol,
        plugin_manager: object | None = None,
        process_registry: dict[str, object] | None = None,
        embedding_service: EmbeddingServiceInterface | object | None = None,
        vector_service: VectorServiceInterface | object | None = None,
        confidence_thresholds: ConfidenceThresholds | None = None,
        min_similarity_threshold: float | None = None,
    ):
        self.app_home = app_home
        self.state_service = state_service
        self.plugin_manager = plugin_manager
        # Store as object, cast where used
        self.vector_service: VectorServiceInterface | object | None = vector_service

        self.namespace = "core"
        vector_namespace = "discovery_processes"

        # Process storage for deterministic internal lookups
        self.processes: dict[str, dict[str, object]] = {}

        # The parts ask get_process_by_key at each use: publish_processes replaces the whole list.
        self.vectors = ProcessVectors(state_service, embedding_service, vector_service, vector_namespace, self.get_process_by_key)
        self.search = ProcessSearch(embedding_service, vector_service, vector_namespace, min_similarity_threshold, DiscoveryConfidenceEngine(confidence_thresholds), self.get_process_by_key)

        # Ensure required tables exist
        self._ensure_usage_stats_table()

        if process_registry:
            self._load_processes(process_registry)

    def _ensure_usage_stats_table(self) -> None:
        try:
            logger.debug("🔧 USAGE_TABLE_001: Creating usage_stats table with proper schema constraints")

            # Use standardized schema from SchemaFactory which includes proper system fields
            usage_stats_schema = get_standardized_schema("usage_stats")

            # Convert TableSchema objects to dictionary format expected by state service
            schema: dict[str, object] = {"tables": {}}
            for table_name, table_schema in usage_stats_schema.tables.items():
                column_definitions: dict[str, str] = {}
                for col_name, col_def in table_schema.columns.items():
                    # Use the ColumnDefinition.to_sql() method to generate complete SQL with constraints
                    full_sql_definition = col_def.to_sql(col_name)

                    # Extract just the type and constraints part (without column name)
                    parts = full_sql_definition.split(" ", 1)
                    if len(parts) > 1:
                        column_sql = parts[1]  # Everything after column name
                    else:
                        column_sql = col_def.type.value  # Fallback to just type

                    column_definitions[col_name] = column_sql

                # Build table definition with id_prefix and columns
                table_def: dict[str, object] = {
                    "id_prefix": table_schema.id_prefix,
                    "columns": column_definitions,
                }
                schema["tables"] = {table_name: table_def}

            # Create schema with proper unique constraint on process_key
            result = self.state_service.schemas.create_schema(
                namespace=self.namespace,
                schema=schema,
            )

            if result.get("action_status") == "completed":
                logger.debug("🔧 USAGE_TABLE_002: usage_stats table created successfully with unique constraints")
            else:
                logger.debug(f"🔧 USAGE_TABLE_003: Table creation result: {result}")

        except Exception:
            # Table might already exist - this is fine, fail gracefully
            pass

    # ===== INTERNAL DETERMINISTIC INTERFACE =====
    # These methods provide deterministic process storage/lookup for framework internal use
    # Used by: orchestrator and other framework components

    def clear_process_vectors(self) -> None:
        """Clear all process embeddings, so that the next load computes every one.

        For a deliberate rebuild only; a start keeps the vectors that still fit.
        """
        self.vectors.clear_process_vectors()

    def publish_processes(self, processes: dict[str, object]) -> None:
        """Put the whole process list in place at once, without vectors.

        Lookups by key are right from here on. Until the vectors are rebuilt, a
        search may still match the text of the version before. That is meant.
        """
        loaded: dict[str, dict[str, object]] = {}
        for process_key, process_data in processes.items():
            if not isinstance(process_data, dict):
                logger.error(f"Skipping non-dict process data for {process_key}")
                continue
            loaded[process_key] = process_data.copy()
        self.processes = loaded

    def load_processes(self, processes: dict[str, object]) -> None:
        """Publish the whole process list, then compute the vectors that are not stored."""
        self.publish_processes(processes)
        current = self.vectors.drop_stale_vectors()
        for process_key, process_data in list(self.processes.items()):
            if process_key not in current:
                self.vectors.store_vector_if_due(process_key, process_data)

    def _is_valid_process_key_format(self, process_key: str) -> bool:
        """Validate that process_key follows expected format.

        Process keys must be 'provider_type::provider::function_name'.
        This validation prevents the model from using query text as process_key.

        Args:
            process_key: The key to validate

        Returns:
            True if format is valid, False otherwise
        """
        if not process_key:
            return False

        # Must have exactly 2 '::' separators (3 parts)
        parts = process_key.split("::")
        if len(parts) != 3:
            return False

        provider_type, provider, function_name = parts

        # All parts must be non-empty
        if not provider_type or not provider or not function_name:
            return False

        # provider_type must be 'service_interface' or 'plugin'
        if provider_type not in ("service_interface", "plugin"):
            return False

        return True

    def get_process_by_key(self, process_key: str) -> dict[str, object] | None:
        return self.processes.get(process_key)

    def get_process_by_name(self, name: str) -> dict[str, object] | None:
        for process_data in self.processes.values():
            if process_data.get("name") == name:
                return process_data
        return None

    def get_all_processes(self) -> dict[str, dict[str, object]]:
        return self.processes.copy()

    def get_system_prompt_processes(self) -> list[dict[str, object]]:
        """Get all processes that should be included in the system prompt.

        Queries the in-memory process registry for processes where
        include_in_system_prompt=True.

        Returns:
            List of process dicts with process_key, description, and invocation_schema
            for injection into the system prompt "Built-in Processes" block.
        """
        result: list[dict[str, object]] = []

        for process_key, process_data in self.processes.items():
            if not process_data.get("include_in_system_prompt", False):
                continue

            result.append(
                {
                    "process_key": process_key,
                    "description": process_data.get("description", ""),
                    "invocation_schema": process_data.get("invocation_schema", {}),
                }
            )

        logger.debug(f"Found {len(result)} system prompt processes")
        return result

    def get_process_count(self) -> int:
        return len(self.processes)

    def get_process_schemas(self, max_processes: int = 200) -> str:
        """
        Get structured process metadata including parameter schemas.

        Returns JSON array of process metadata with exact parameter_schema for each process.
        This enables LLMs to use correct parameter names without guessing.

        Args:
            max_processes: Maximum number of processes to include (default: 200)

        Returns:
            JSON string with array of {process_key, description, parameter_schema, return_value_schema}
        """
        import json

        if not self.processes:
            return "[]"

        # No tag-based filtering - use all processes
        filtered_processes = self.processes

        if not filtered_processes:
            return "[]"

        top_processes = list(filtered_processes)[:max_processes]

        # Build structured metadata array
        schemas = []
        for process_key in top_processes:
            process_data = filtered_processes[process_key]
            schema_entry = {
                "process_key": process_key,
                "description": process_data.get("description", ""),
                "invocation_schema": process_data.get("invocation_schema", {}),
            }
            schemas.append(schema_entry)

        return json.dumps(schemas)

    # ===== EXTERNAL NON-DETERMINISTIC INTERFACE =====
    # These methods provide intelligent search and are NON-DETERMINISTIC
    # Used by: user-facing actions via inference providers ONLY

    def query_process_registry(
        self,
        query: str,
        exclude_tags: list[str] | None = None,
        include_tags: list[str] | None = None,
        max_results: int = 10,
        state: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Query process registry with semantic search; see ProcessSearch."""
        return self.search.query_process_registry(query, exclude_tags, include_tags, max_results, state)

    def execute_embeddings_search(
        self,
        query: str,
        original_input: str,
        max_results: int = 10,
        state: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Execute vector embeddings search for process discovery; see ProcessSearch."""
        return self.search.execute_embeddings_search(query, original_input, max_results, state)

    def get_service_health(self) -> dict[str, Any]:
        # SELECT COUNT(*), written as one. This previously read the ENTIRE
        # usage_stats table with `filters: {}` and no limit purely to call len()
        # on the rows — shipping every row across the boundary to compute a
        # number the database can produce as a scalar. `count` runs the
        # aggregate inside the owner plugin and returns only that scalar.
        #
        # It was also reading a key that does not exist: it looked for
        # data["result"]["records"], but read_state's envelope is
        # {records, count, namespace, table} with no "result". So
        # total_usage_records was structurally 0 no matter what the table held —
        # a whole-table fetch whose result was then discarded. The bound and the
        # navigation are fixed together here because bounding a read whose
        # result is thrown away would leave the site just as broken.
        result = self.state_service.count(namespace=self.namespace, data={"table": "usage_stats", "filters": {}})

        total_usage_records = 0
        # count reports its scalar at data.result.value (this envelope DOES have
        # a "result" key — read_state's does not; they are different shapes).
        data_obj = result.get("data")
        if isinstance(data_obj, dict):
            result_obj = data_obj.get("result")
            if isinstance(result_obj, dict):
                value_obj = result_obj.get("value")
                if isinstance(value_obj, int):
                    total_usage_records = value_obj

        # Check if vector services are available
        vector_service = self.vector_service
        is_healthy = vector_service is not None

        health = ServiceHealth(
            is_healthy=is_healthy,
            index_last_built="vector-based",
            total_processes=len(self.processes),
            total_usage_records=total_usage_records,
        )
        return asdict(health)

    def get_process_schema(self, process_key: str) -> dict[str, object]:
        """Retrieve the full invocation schema for a process.

        This is Step 2 of the two-step discovery workflow:
        1. query_process_registry - find matching processes (lightweight metadata)
        2. get_process_schema - get full schema for selected process

        Args:
            process_key: The process key (format: 'provider_type::provider::function_name')

        Returns:
            ActionResult with process_key, description, and invocation_schema
        """
        # Validate process_key format to prevent query-as-key regression
        # Process keys must be 'provider_type::provider::function_name'
        # See: knowledge_base/2026-01-13_bad_example_prevention_implementation.md
        if not self._is_valid_process_key_format(process_key):
            return {
                KEY_ACTION_STATUS: STATUS_ERROR,
                KEY_ERROR: (f"Invalid process_key format: '{process_key}'. Process keys must follow 'service_interface::provider::function_name' or 'plugin::provider::function_name' format. Use query_process_registry to find valid process keys first."),
            }

        full_process = self.get_process_by_key(process_key)
        if not full_process:
            return {
                KEY_ACTION_STATUS: STATUS_ERROR,
                KEY_ERROR: (f"Process not found: {process_key}" if self.processes else f"The process list is still being loaded, so {process_key} cannot be looked up yet."),
            }

        return {
            KEY_ACTION_STATUS: STATUS_COMPLETED,
            KEY_DATA: {
                KEY_PROCESS_KEY: process_key,
                KEY_DESCRIPTION: full_process.get(KEY_DESCRIPTION, ""),
                KEY_INVOCATION_SCHEMA: full_process.get(KEY_INVOCATION_SCHEMA, {}),
                "is_long_running": full_process.get("is_long_running", False),
                # Phase 6 §4.6: surface the deprecation tombstone (replacement_key,
                # superseded_date, migration_note, active_retrieval) to a migrating
                # agent. The block is set on the entry by the Tier-2 overlay
                # (apply_deprecation); this projection previously dropped it, so an
                # agent inspecting a schema could not see the replacement. None when
                # the process is not deprecated.
                "deprecation": full_process.get("deprecation"),
            },
        }

    def rebuild_index(self, process_registry: dict[str, object] | None = None) -> None:
        """Rebuild vector embeddings for all processes."""
        if process_registry:
            # Load from provided registry format
            processes_data_obj = process_registry.get("processes", {})
            # Type narrowing: verify processes_data is a dict
            if isinstance(processes_data_obj, dict):
                self.load_processes(processes_data_obj)

        logger.debug(f"Rebuilt discovery index with {len(self.processes)} processes")

    def _load_processes(self, process_registry: dict[str, object]) -> None:
        """Load processes from registry and generate vector embeddings."""
        processes_data_obj = process_registry.get("processes", {})
        # Type narrowing: verify processes_data is a dict
        if isinstance(processes_data_obj, dict):
            self.load_processes(processes_data_obj)

        logger.debug(f"Loaded {len(self.processes)} processes into discovery service")
