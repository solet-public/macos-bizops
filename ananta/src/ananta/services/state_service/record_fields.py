import logging
import secrets
import time
from typing import Protocol, runtime_checkable

from ananta.core.domain.types import ActionResult
from ananta.error_handling import FrameworkError
from ananta.services.string_generation_operations import (
    StringGenerationService,
)

logger = logging.getLogger(__name__)

_ID_EPOCH_MS = 1577836800000  # 2020-01-01, so that the time part of an id stays short


@runtime_checkable
class SchemaManagerProtocol(Protocol):
    """Protocol for SchemaManager to avoid circular imports."""

    def get_schema(self, namespace: str) -> object | None:
        """Get SchemaDefinition for namespace, or None if not found."""
        ...


class RecordFields:
    def __init__(self, string_generation_service: StringGenerationService) -> None:
        self._string_generation_service = string_generation_service

        # SchemaManager reference for looking up table metadata like id_prefix
        # Set after SchemaManager is created in startup sequence
        self._schema_manager: SchemaManagerProtocol | None = None

    def prepare_record(
        self,
        namespace: str,
        table_name: str,
        record: dict[str, object],
    ) -> dict[str, object]:
        """Copy and populate standard fields before a transactional record insert."""
        return self._populate_standard_fields_in_record(record, namespace, table_name)

    def add_standard_field_values_to_data(self, data: dict[str, object], namespace: str) -> dict[str, object]:
        """
        ARCHITECTURAL CONTROL #1: StateService populates standard field values
        Plugin receives data with all standard field values already populated
        """
        enhanced_data = dict(data)

        # Extract table name for ID generation
        table_name = enhanced_data.get("table")
        logger.debug(f"STANDARD-FIELDS: Processing namespace={namespace}, table={table_name}")

        # Handle both single record and multiple records
        if "record" in enhanced_data:
            # Single record
            record_obj = enhanced_data["record"]
            if isinstance(record_obj, dict):
                record = dict(record_obj)
                logger.debug(f"STANDARD-FIELDS: Before populate - record has id={record.get('id')}")
                record = self._populate_standard_fields_in_record(record, namespace, str(table_name) if table_name else None)
                logger.debug(f"STANDARD-FIELDS: After populate - record has id={record.get('id')}")
                enhanced_data["record"] = record
        elif "records" in enhanced_data:
            # Multiple records
            records_obj = enhanced_data["records"]
            if isinstance(records_obj, list):
                records: list[dict[str, object]] = []
                for record_item in records_obj:
                    if isinstance(record_item, dict):
                        enhanced_record = dict(record_item)
                        enhanced_record = self._populate_standard_fields_in_record(enhanced_record, namespace, str(table_name) if table_name else None)
                        records.append(enhanced_record)
                enhanced_data["records"] = records

        return enhanced_data

    def _populate_standard_fields_in_record(self, record: dict[str, object], namespace: str, table_name: str | None = None) -> dict[str, object]:
        """Populate standard field values in a single record."""
        enhanced_record = dict(record)
        self._ensure_namespace(enhanced_record, namespace)
        self._ensure_id(enhanced_record, namespace, table_name)
        self._ensure_name_from_id(enhanced_record)
        self._ensure_audit_fields(enhanced_record)
        return enhanced_record

    def _ensure_namespace(self, record: dict[str, object], namespace: str) -> None:
        """Add namespace if missing (required NOT NULL field)."""
        if "namespace" not in record:
            record["namespace"] = namespace

    def _ensure_id(self, record: dict[str, object], namespace: str, table_name: str | None) -> None:
        """Generate ID if missing and table context is available."""
        if "id" in record and record.get("id") is not None:
            return

        logger.debug(f"STANDARD-FIELDS: ID is missing, table_name={table_name}")
        if table_name:
            generated_id = self._generate_table_id(namespace, table_name)
            logger.debug(f"STANDARD-FIELDS: Generated ID={generated_id} for {namespace}__{table_name}")
            record["id"] = generated_id
        else:
            logger.error("STANDARD-FIELDS: Cannot generate ID - no table_name provided")

    def _ensure_name_from_id(self, record: dict[str, object]) -> None:
        """Default name to ID if not provided (standard table behavior)."""
        if "name" in record and record.get("name") is not None:
            return
        if "id" in record and record.get("id") is not None:
            record["name"] = record["id"]

    def _ensure_audit_fields(self, record: dict[str, object]) -> None:
        """Add created_by/updated_by audit fields if not present."""
        if "created_by" not in record:
            record["created_by"] = "ananta.services.state_service"
        if "updated_by" not in record:
            record["updated_by"] = "ananta.services.state_service"

    def _generate_table_id(self, namespace: str, table_name: str) -> str:
        """Generate ID using id_prefix from schema.

        Core table prefixes are hardcoded (available at compile time).
        Plugin table prefixes are looked up from schema registry.
        """
        # Core table prefixes - hardcoded because they're needed before
        # schema registry is available at startup
        CORE_TABLE_PREFIXES = {
            "job": "job",
            "job_payload": "jpl",
            "asynchronous_jobs": "ajb",
            "process_registry": "proc",
            "action_definitions": "ad",
            "action_metrics": "am",
            "schema_registry": "sr",
            "key_value_store": "kv",
            "logs": "log",
            "sessions": "sess",
            "flows": "flow",
            "flow_tokens": "ft",
            "action_events": "ae",
            "orchestrator_state": "orch",
            "workflow_patterns": "wp",
            "process_chains": "pc",
            "event_bus_events": "evt",
            "usage_stats": "stat",
            "action_results": "ar",
            "result_processing_violations": "rpv",
            "test_runs": "tr",
            "test_results": "tres",
            "memory_events": "me",
            # Context management tables
            "context_streams": "ctx",
            "context_events": "ctxe",
            "context_sessions": "cs",
            "context_snapshots": "cxs",
        }

        # Create full table name (namespace__table)
        full_table_name = f"{namespace}__{table_name}" if not table_name.startswith(f"{namespace}__") else table_name

        # Check core tables first (by table_name, not full_table_name)
        prefix = CORE_TABLE_PREFIXES.get(table_name) if namespace == "core" else None

        # For non-core tables, look up id_prefix from schema registry
        if prefix is None:
            prefix = self._get_table_id_prefix(namespace, table_name)
            if prefix is None:
                raise FrameworkError(
                    message=f"No id_prefix defined for table '{full_table_name}'",
                    error_code="state_service.missing_id_prefix",
                    details={"namespace": namespace, "table": table_name},
                )

        # Random component (5 chars in base36 = ~60M possibilities)
        random_b36 = self._string_generation_service.to_base36(secrets.randbits(26)).zfill(5)[:5]

        return f"{self.id_start(prefix, time.time())}{random_b36}"

    def id_start(self, prefix: str, when: float) -> str:
        """What every id made at ``when`` (seconds since 1970) starts with.

        Ids made later sort after it, so it bounds a table by age without an
        index on ``created_at``. An id given by the caller need not follow this.
        """
        milliseconds = int(when * 1000) - _ID_EPOCH_MS
        return f"{prefix}-{self._string_generation_service.to_base36(milliseconds).zfill(8)}"

    def _get_table_id_prefix(self, namespace: str, table_name: str) -> str | None:
        """Look up id_prefix for a table from SchemaManager's registry.

        Args:
            namespace: Plugin namespace
            table_name: Table name within namespace

        Returns:
            The id_prefix if defined, None otherwise
        """
        if self._schema_manager is None:
            return None

        # SchemaManager.get_schema returns SchemaDefinition with tables dict
        schema_def = self._schema_manager.get_schema(namespace)
        if schema_def is None:
            return None

        # Access tables attribute from SchemaDefinition
        tables = getattr(schema_def, "tables", None)
        if not isinstance(tables, dict):
            return None

        # Get TableSchema for the table
        table_schema = tables.get(table_name)
        if table_schema is None:
            return None

        # Access id_prefix from TableSchema
        id_prefix = getattr(table_schema, "id_prefix", None)
        return id_prefix if isinstance(id_prefix, str) else None

    def generate_id(self, length: int = 13, prefix: str = "") -> str:
        """Generate a unique ID string.

        Convenience method that returns the string directly instead of ActionResult.
        Raises RuntimeError on failure.

        Args:
            length: Length of random portion (1-64 chars, default: 13)
            prefix: Optional prefix for the ID (e.g., "voice-", "flow-")

        Returns:
            Generated ID string, optionally prefixed

        Raises:
            RuntimeError: If string generation fails
        """
        result = self.generate_unique_string(length=length, encoding="base36")

        if result.get("action_status") != "completed":
            error_msg: object = result.get("error", {})
            raise RuntimeError(f"Failed to generate ID: {error_msg}")

        data = result.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("Invalid response format from generate_unique_string")

        random_string = data.get("random_string")
        if not isinstance(random_string, str) or not random_string:
            raise RuntimeError("Missing or invalid random_string in response")

        return f"{prefix}{random_string}" if prefix else random_string

    def generate_unique_string(self, length: int = 13, encoding: str = "base36") -> ActionResult:
        """Generate cryptographically secure random string using StringGenerationService.

        Delegates to StringGenerationService which handles string generation with
        proper validation, encoding support, and cryptographic security.

        Args:
            length: Length of random string (1-64 chars, default: 13 to match existing patterns)
            encoding: Encoding format ('base36', 'hex', or 'uuid')

        Returns:
            ActionResult with generated random string and metadata

        Security:
            Uses secrets module for cryptographically secure random generation
        """
        return self._string_generation_service.generate_unique_string(length, encoding)

    def set_schema_manager(self, schema_manager: SchemaManagerProtocol) -> None:
        """Set the SchemaManager reference for looking up table metadata like id_prefix.

        Called by startup sequence after SchemaManager is created.
        """
        self._schema_manager = schema_manager
