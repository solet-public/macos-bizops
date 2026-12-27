"""State service operations for blob metadata.

Free functions that wrap StateServiceProtocol calls.  Used by FilesystemProvider.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ananta.core.plugins.plugin_contracts import ActionResult
from ananta.interfaces.state_service_protocol import StateServiceProtocol

from ..errors import BlobStorageErrorCode, create_error_response, is_unique_constraint_error


def extract_generated_id(result: ActionResult) -> str | None:
    """Extract auto-generated ID from a state service write_state result."""
    data = result.get("data")
    if not isinstance(data, dict):
        return None
    result_obj = data.get("result")
    if isinstance(result_obj, dict):
        generated_id = result_obj.get("generated_id")
        if isinstance(generated_id, str):
            return generated_id
    return None


def get_metadata_from_state(
    state_service: StateServiceProtocol,
    plugin_name: str,
    namespace: str,
    blob_id: str,
) -> dict[str, Any] | None:
    """Retrieve metadata for a specific blob (namespace-scoped lookup)."""
    result = state_service.read_state(
        namespace=plugin_name,
        query={"table": "metadata", "filters": {"blob_id": blob_id, "plugin_namespace": namespace}},
    )
    if result.get("action_status") == "completed":
        data = result.get("data", {})
        records = data.get("records", [])
        if isinstance(records, list) and records:
            first_record = records[0]
            if isinstance(first_record, dict):
                return first_record
    return None


def find_metadata_by_blob_id(
    state_service: StateServiceProtocol,
    plugin_name: str,
    blob_id: str,
) -> dict[str, Any] | None:
    """Find metadata for a blob by ID only (cross-namespace lookup)."""
    result = state_service.read_state(
        namespace=plugin_name,
        query={"table": "metadata", "filters": {"blob_id": blob_id}},
    )
    if result.get("action_status") == "completed":
        data = result.get("data", {})
        records = data.get("records", [])
        if isinstance(records, list) and records:
            first_record = records[0]
            if isinstance(first_record, dict):
                return first_record
    return None


def store_metadata_to_state(
    state_service: StateServiceProtocol,
    plugin_name: str,
    namespace: str,
    schema_metadata: dict[str, Any],
    log_prefix: str,
) -> tuple[str | None, ActionResult | None]:
    """Store metadata record; return (generated_id, None) or (None, error_response)."""
    logger = logging.getLogger(__name__)
    logger.debug("%s STATE_WRITE: Storing metadata to state service (state will generate ID)", log_prefix)
    schema_metadata["plugin_namespace"] = namespace

    metadata_result = state_service.write_state(
        namespace=plugin_name,
        data={"table": "metadata", "record": schema_metadata},
    )

    action_status = metadata_result.get("action_status")
    logger.debug("%s STATE_WRITE: Response action_status=%s", log_prefix, action_status)

    if action_status != "completed":
        error_details = metadata_result.get("error", "Unknown error")
        logger.error("%s STATE_WRITE: FAILED - %s", log_prefix, error_details)
        return None, create_error_response(
            BlobStorageErrorCode.METADATA_STORAGE_ERROR.value,
            f"Failed to store metadata: {error_details}",
        )

    generated_id = extract_generated_id(metadata_result)
    if not generated_id:
        logger.error("%s ERROR: State service did not return generated ID", log_prefix)
        return None, create_error_response(
            BlobStorageErrorCode.METADATA_STORAGE_ERROR.value,
            "State service did not return generated ID",
        )

    logger.debug("%s STATE_GENERATED_ID: %s", log_prefix, generated_id)
    return generated_id, None


def store_metadata_with_conflict_check(
    state_service: StateServiceProtocol,
    plugin_name: str,
    namespace: str,
    metadata: dict[str, Any],
    log_prefix: str,
) -> tuple[str | None, ActionResult | None]:
    """Store metadata, mapping unique-constraint violations to EXTERNAL_ID_CONFLICT."""
    generated_id, error_result = store_metadata_to_state(state_service, plugin_name, namespace, metadata, log_prefix)
    if error_result is None:
        return generated_id, None

    error_dict: object = error_result.get("error", {})
    error_message = str(error_dict.get("message", "") if isinstance(error_dict, dict) else error_dict)
    if is_unique_constraint_error(error_message):
        external_id = metadata.get("external_id", "<unknown>")
        return None, create_error_response(
            BlobStorageErrorCode.EXTERNAL_ID_CONFLICT.value,
            f"Cannot store blob: external_id '{external_id}' already exists. Use a different name or delete the existing blob.",
        )
    return None, error_result


def rollback_blob_and_metadata(
    state_service: StateServiceProtocol,
    plugin_name: str,
    blob_path: Path,
    generated_id: str,
    log_prefix: str,
) -> None:
    logger = logging.getLogger(__name__)
    if blob_path.exists():
        blob_path.unlink()
        logger.debug("%s ROLLBACK: Deleted blob file", log_prefix)
    state_service.delete_records(
        namespace=plugin_name,
        query={"table": "metadata", "filters": {"id": generated_id}},
    )
    logger.debug("%s ROLLBACK: Deleted metadata record", log_prefix)


def update_blob_id_in_metadata(
    state_service: StateServiceProtocol,
    plugin_name: str,
    generated_id: str,
    blob_path: Path,
    log_prefix: str,
) -> ActionResult | None:
    """Update metadata with blob_id field; rolls back on failure. Returns error or None."""
    logger = logging.getLogger(__name__)
    logger.debug("%s STATE_UPDATE: Adding blob_id to metadata record", log_prefix)
    update_result = state_service.update_state(
        namespace=plugin_name,
        query={"table": "metadata", "filters": {"id": generated_id}},
        updates={"blob_id": generated_id},
    )
    action_status = update_result.get("action_status")
    logger.debug("%s STATE_UPDATE: Response action_status=%s", log_prefix, action_status)

    if action_status != "completed":
        error_details = update_result.get("error", "Unknown error")
        logger.error(
            "%s STATE_UPDATE: FAILED - blob_id field is required for retrieval: %s",
            log_prefix,
            error_details,
        )
        rollback_blob_and_metadata(state_service, plugin_name, blob_path, generated_id, log_prefix)
        return create_error_response(
            BlobStorageErrorCode.METADATA_STORAGE_ERROR.value,
            f"Failed to set blob_id field in metadata: {error_details}",
        )
    return None


def has_metadata_reference(state_service: StateServiceProtocol, plugin_name: str, name: str) -> bool:
    """Only two complete empty pages establish absence, including pending and deleted rows."""
    for key in ("id", "blob_id"):
        result = state_service.query_ordered(
            namespace=plugin_name,
            data={
                "table": "metadata",
                "filters": {key: name},
                "order_by": [["blob_id", "asc"], ["id", "asc"]],
                "limit": 1,
                "include_deleted": True,
            },
        )
        data = result.get("data")
        if result.get("action_status") != "completed" or result.get("error") is not None or not isinstance(data, dict):
            raise RuntimeError(f"Metadata lookup failed for {key}: {result.get('error')}")
        if _reference_page_matches(result, data, key, name):
            return True
    return False


def _reference_matches(records: list[object], key: str, name: str) -> bool:
    if records:
        if len(records) != 1 or not isinstance(records[0], dict) or records[0].get(key) != name:
            raise ValueError(f"Invalid metadata match for {key}")
        return True
    return False


def _reference_page_matches(result: ActionResult, data: dict[str, Any], key: str, name: str) -> bool:
    records = data.get("records")
    if not isinstance(records, list) or any(page.get(flag, False) is not False for page in (result, data) for flag in ("truncated", "has_more", "partial")):
        raise ValueError(f"Incomplete metadata response for {key}")
    if records:
        return _reference_matches(records, key, name)
    if any(page.get("count", 0) != 0 or page.get("next_cursor") is not None for page in (result, data)):
        raise ValueError(f"Inconsistent empty metadata response for {key}")
    return False


def fetch_namespace_records(
    state_service: StateServiceProtocol,
    plugin_name: str,
    namespace: str,
) -> list[Any]:
    """Fetch all metadata records for a namespace (empty namespace = all namespaces)."""
    query_filters: dict[str, Any] = {}
    if namespace:
        query_filters["plugin_namespace"] = namespace
    result = state_service.read_state(
        namespace=plugin_name,
        query={"table": "metadata", "filters": query_filters},
    )
    if result.get("action_status") != "completed":
        return []
    data: dict[str, Any] = result.get("data") or {}
    records = data.get("records", [])
    return records if isinstance(records, list) else []


def fetch_records_by_file_hash(
    state_service: StateServiceProtocol,
    plugin_name: str,
    namespace: str,
    file_hash: str,
) -> list[Any]:
    """Fetch metadata rows through the indexed ``file_hash`` column.

    The ordinary namespace search intentionally refuses to materialize the
    growing metadata table. Content-addressed reuse must stay on the typed
    state-service filter path so PostgreSQL can use ``idx_file_hash``.
    """
    filters: dict[str, Any] = {"file_hash": file_hash, "is_deleted": 0}
    if namespace:
        filters["plugin_namespace"] = namespace
    result = state_service.read_state(
        namespace=plugin_name,
        query={"table": "metadata", "filters": filters, "limit": 1},
    )
    if result.get("action_status") != "completed":
        raise RuntimeError(f"file_hash metadata lookup failed: {result.get('error')!r}")
    data = result.get("data")
    if not isinstance(data, dict):
        raise RuntimeError(f"file_hash metadata lookup returned malformed data: {data!r}")
    records = data.get("records")
    if not isinstance(records, list):
        raise RuntimeError(f"file_hash metadata lookup returned malformed records: {records!r}")
    return records
