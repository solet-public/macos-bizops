"""Filesystem-backed blob storage provider."""

from __future__ import annotations

import logging
import os
import re
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ananta.core.plugins.plugin_contracts import ActionResult
from ananta.interfaces.blob_storage_service_interface import BlobStorageServiceInterface
from ananta.interfaces.state_service_protocol import StateServiceProtocol

from ..config import get_blobs_directory
from ..constants import DEFAULT_MAX_FILE_SIZE
from ..errors import (
    BlobStorageErrorCode,
    BlobValidationError,
    create_error_response,
    create_error_response_from_exception,
    create_success_response,
)
from ..validation import (
    normalize_metadata,
    validate_blob_id_format,
    validate_file_content,
    validate_file_metadata,
    validate_search_filters,
)
from . import metadata_prep, search_filters, state_ops


class FilesystemProvider(BlobStorageServiceInterface):
    """Filesystem-backed implementation of BlobStorageServiceInterface."""

    def __init__(
        self,
        app_home: str,
        config: dict[str, Any],
        plugin_name: str = "default_blob_storage_plugin",
    ) -> None:
        self.app_home: str = app_home
        self.config: dict[str, Any] = config
        self.plugin_name: str = plugin_name
        self.blobs_dir: Path = get_blobs_directory(app_home)
        self.max_file_size: int = config.get("max_file_size", DEFAULT_MAX_FILE_SIZE)
        self.state_service: StateServiceProtocol | None = None
        self.blobs_dir.mkdir(parents=True, exist_ok=True)

    def set_state_service(self, state_service: StateServiceProtocol) -> None:
        self.state_service = state_service

    def get_blob_store_root(self) -> Path:
        """Return the configured physical root shared by filesystem consumers."""
        return self.blobs_dir.resolve(strict=True)

    def resolve_blob_path(self, blob_url: str) -> str | None:
        """Resolve a bare blob ID or blob:// URL inside the physical blob root."""
        blob_id = blob_url.removeprefix("blob://")
        if blob_id in {"", ".", ".."} or Path(blob_id).name != blob_id:
            return None
        try:
            root = self.blobs_dir.resolve()
            full_path = (root / blob_id).resolve()
            if full_path.is_relative_to(root) and full_path.is_file():
                return str(full_path)
        except (OSError, RuntimeError, ValueError):
            return None
        return None

    def file_command(
        self,
        command: str,  # pyright: ignore[reportUnusedParameter]  # noqa: ARG002
    ) -> ActionResult:
        """Execute Unix-style file commands - implemented at plugin level."""
        raise NotImplementedError("file_command is a user-facing command implemented at the plugin level, not at the provider level. Use DefaultBlobStoragePlugin.file_command() instead.")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_blob_path(self, blob_id: str) -> Path:
        return self.blobs_dir / blob_id

    def _extract_job_context(self, metadata: dict[str, Any]) -> str:
        tags = metadata.get("tags", "")
        if isinstance(tags, str) and "job_id:" in tags:
            for part in tags.split(","):
                if part.strip().startswith("job_id:"):
                    return part.strip().split(":", 1)[1]
        return "NO_JOB_ID"

    def _write_blob_file(self, content: bytes, generated_id: str, log_prefix: str) -> tuple[Path, Exception | None]:
        logger = logging.getLogger(__name__)
        blob_path = self._get_blob_path(generated_id)
        logger.debug("%s BLOB_PATH: %s", log_prefix, blob_path)
        logger.debug("%s BLOB_WRITE: Writing %d bytes to %s", log_prefix, len(content), blob_path)
        try:
            with open(blob_path, "wb") as f:
                f.write(content)
            logger.debug("%s BLOB_WRITE: SUCCESS", log_prefix)
            return blob_path, None
        except Exception as blob_error:
            logger.error("%s BLOB_WRITE: FAILED - Rolling back metadata", log_prefix)
            return blob_path, blob_error

    def cleanup_orphaned_files(self, *, apply: bool, progress: Callable[[dict[str, int]], None]) -> dict[str, Any]:
        """Scan one directory stream, retaining only counts and a bounded error sample."""
        service = self.state_service
        if service is None or getattr(service, "bootstrap_mode", False):
            raise RuntimeError("Cleanup requires persistent metadata storage")
        counts = {"scanned": 0, "retained": 0, "eligible": 0, "removed": 0, "failed": 0}
        errors: list[str] = []
        directory = os.open(self.blobs_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        outcome = self._inspect_blob(directory, entry.name, service, apply=apply)
                        counts[outcome] += 1
                        if outcome == "removed":
                            counts["eligible"] += 1
                    except (
                        OSError,
                        RuntimeError,
                        ValueError,
                        TypeError,
                        KeyError,
                        AttributeError,
                    ) as exc:
                        counts["failed"] += 1
                        if len(errors) < 10:
                            errors.append(f"{entry.name}: {exc}")
                    counts["scanned"] += 1
                    if counts["scanned"] % 128 == 0:
                        progress(counts.copy())
        finally:
            os.close(directory)
        return {**counts, "errors": errors, "apply": apply}

    @staticmethod
    def _old_single_file(info: os.stat_result, cutoff: int) -> bool:
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_mtime_ns <= cutoff

    def _inspect_blob(self, directory: int, name: str, service: StateServiceProtocol, *, apply: bool) -> str:
        """Publication writes the id row before opening the file, even before blob_id is set."""
        if not re.fullmatch(r"bmd-[0-9a-z]{12,13}", name):
            return "retained"
        first = os.stat(name, dir_fd=directory, follow_symlinks=False)
        cutoff = time.time_ns() - 86_400_000_000_000
        if not self._old_single_file(first, cutoff):
            return "retained"
        if state_ops.has_metadata_reference(service, self.plugin_name, name):
            return "retained"
        # Recheck ownership after the initial eligibility decision, before the final stat.
        if state_ops.has_metadata_reference(service, self.plugin_name, name):
            return "retained"
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not os.path.samestat(first, current) or current.st_ctime_ns != first.st_ctime_ns or not self._old_single_file(current, cutoff):
            return "retained"
        if not apply:
            return "eligible"
        os.unlink(name, dir_fd=directory)
        return "removed"

    # ------------------------------------------------------------------
    # BlobStorageServiceInterface implementation
    # ------------------------------------------------------------------

    def store_blob(self, namespace: str, content: bytes, metadata: dict[str, Any]) -> ActionResult:
        """Store blob with metadata using state service for ID generation."""
        log_prefix = f"[BLOB_STORE {self._extract_job_context(metadata)}]"
        logger = logging.getLogger(__name__)

        try:
            content_size = len(content)
            logger.debug(
                "%s ENTRY: content_size=%d, metadata_keys=%s, tags=%s",
                log_prefix,
                content_size,
                list(metadata.keys()),
                metadata.get("tags", "NONE"),
            )
            validate_file_content(content, self.max_file_size)
            validate_file_metadata(metadata)

            if not self.state_service:
                logger.error("%s ERROR: State service not available", log_prefix)
                return create_error_response(
                    BlobStorageErrorCode.STORAGE_ERROR.value,
                    "State service not available for metadata storage",
                )

            schema_metadata, normalized_metadata = metadata_prep.prepare_metadata_for_storage(metadata, content_size, log_prefix)
            generated_id, error_response = state_ops.store_metadata_with_conflict_check(self.state_service, self.plugin_name, namespace, schema_metadata, log_prefix)
            if error_response:
                return error_response
            assert generated_id is not None

            blob_path, blob_error = self._write_blob_file(content, generated_id, log_prefix)
            if blob_error:
                self.state_service.delete_records(
                    namespace=self.plugin_name,
                    query={"table": "metadata", "filters": {"id": generated_id}},
                )
                raise blob_error

            update_error = state_ops.update_blob_id_in_metadata(self.state_service, self.plugin_name, generated_id, blob_path, log_prefix)
            if update_error:
                return update_error

            logger.debug("%s SUCCESS: Stored with state-generated ID=%s", log_prefix, generated_id)
            relative_path = f"data/plugin_data/default_blob_storage_plugin/blobs/{generated_id}"
            return create_success_response(
                {
                    "blob_id": generated_id,
                    "file_path": relative_path,
                    "metadata": normalized_metadata,
                }
            )

        except BlobValidationError as e:
            logger.error("%s VALIDATION_ERROR: %s - %s", log_prefix, e.error_code, e.message)
            return create_error_response(e.error_code, e.message)
        except Exception as e:
            import traceback

            logger.error("%s EXCEPTION: %s - %s", log_prefix, type(e).__name__, e)
            logger.error("%s TRACEBACK: %s", log_prefix, traceback.format_exc())
            return create_error_response_from_exception(e, "store_file")

    def retrieve_blob(self, blob_id: str) -> ActionResult:
        try:
            validate_blob_id_format(blob_id)

            if not self.state_service:
                return create_error_response(
                    BlobStorageErrorCode.STORAGE_ERROR.value,
                    "State service not available for metadata retrieval",
                )

            metadata = state_ops.find_metadata_by_blob_id(self.state_service, self.plugin_name, blob_id)
            actual_namespace = metadata.get("plugin_namespace", "") if metadata else ""

            if not metadata:
                return create_error_response(BlobStorageErrorCode.BLOB_NOT_FOUND.value, f"Blob not found: {blob_id}")

            blob_path = self._get_blob_path(blob_id)
            if not blob_path.exists():
                return create_error_response(BlobStorageErrorCode.BLOB_NOT_FOUND.value, f"Blob not found: {blob_id}")

            with open(blob_path, "rb") as f:
                content = f.read()

            filename = metadata.get("filename") or metadata.get("original_name") or blob_id
            return create_success_response(
                {
                    "blob_id": blob_id,
                    "content": content.hex(),
                    "metadata": metadata,
                    "namespace": actual_namespace,
                    "filename": filename,
                }
            )

        except BlobValidationError as e:
            return create_error_response(e.error_code, e.message)
        except Exception as e:
            return create_error_response_from_exception(e, "retrieve_blob")

    def update_blob_metadata(self, namespace: str, blob_id: str, metadata: dict[str, Any]) -> ActionResult:
        try:
            validate_blob_id_format(blob_id)
            validate_file_metadata(metadata)

            if not self.state_service:
                return create_error_response(
                    BlobStorageErrorCode.STORAGE_ERROR.value,
                    "State service not available for metadata update",
                )

            existing_metadata = state_ops.get_metadata_from_state(self.state_service, self.plugin_name, namespace, blob_id)
            if not existing_metadata:
                return create_error_response(BlobStorageErrorCode.BLOB_NOT_FOUND.value, f"Blob not found: {blob_id}")

            updated_metadata = {**existing_metadata, **metadata}
            normalized_metadata = normalize_metadata(updated_metadata)
            filtered_metadata = metadata_prep.filter_state_managed_fields(normalized_metadata)

            update_result = self.state_service.update_state(
                namespace=self.plugin_name,
                query={
                    "table": "metadata",
                    "filters": {"blob_id": blob_id, "plugin_namespace": namespace},
                },
                updates=filtered_metadata,
            )

            if update_result.get("action_status") != "completed":
                return create_error_response(
                    BlobStorageErrorCode.METADATA_STORAGE_ERROR.value,
                    f"Failed to update metadata: {update_result.get('error', 'Unknown error')}",
                )

            return create_success_response({"blob_id": blob_id, "metadata": normalized_metadata})

        except BlobValidationError as e:
            return create_error_response(e.error_code, e.message)
        except Exception as e:
            return create_error_response_from_exception(e, "update_blob_metadata")

    def delete_blob(self, namespace: str, blob_id: str) -> ActionResult:
        """Retire metadata before unlink; failures never leave live missing bytes."""
        try:
            validate_blob_id_format(blob_id)

            if not self.state_service:
                return create_error_response(
                    BlobStorageErrorCode.STORAGE_ERROR.value,
                    "State service not available for metadata deletion",
                )

            metadata = state_ops.get_metadata_from_state(self.state_service, self.plugin_name, namespace, blob_id)
            if not metadata:
                return create_error_response(BlobStorageErrorCode.BLOB_NOT_FOUND.value, f"Blob not found: {blob_id}")

            blob_path = self._get_blob_path(blob_id)
            if not blob_path.exists():
                return create_error_response(
                    BlobStorageErrorCode.BLOB_NOT_FOUND.value,
                    f"Blob not found at path: {blob_path}",
                )

            retirement_error = self._retire_blob_metadata(self.state_service, namespace, blob_id)
            if retirement_error is not None:
                return retirement_error

            # A failed unlink now leaves only retired metadata and leftover bytes.
            # Ledger reclaim can retry that unlink without another metadata write.
            blob_path.unlink()

            return create_success_response({"blob_id": blob_id, "deleted": True})

        except BlobValidationError as e:
            return create_error_response(e.error_code, e.message)
        except Exception as e:
            return create_error_response_from_exception(e, "delete_blob")

    def _retire_blob_metadata(self, state: StateServiceProtocol, namespace: str, blob_id: str) -> ActionResult | None:
        try:
            result = state.delete_records(
                namespace=self.plugin_name,
                query={
                    "table": "metadata",
                    "filters": {"blob_id": blob_id, "plugin_namespace": namespace},
                    "soft_delete": True,
                },
            )
        except Exception as exc:
            return create_error_response(
                BlobStorageErrorCode.METADATA_STORAGE_ERROR.value,
                f"Metadata retirement failed; file preserved: {exc}",
            )
        data = result.get("data")
        outcome = data.get("result") if isinstance(data, dict) else None
        deleted = outcome.get("deleted") if isinstance(outcome, dict) else None
        if result.get("action_status") != "completed" or type(deleted) is not int or deleted < 1:
            return create_error_response(
                BlobStorageErrorCode.METADATA_STORAGE_ERROR.value,
                f"Metadata retirement unconfirmed; file preserved: {result}",
            )
        return None

    def search_blobs(self, namespace: str, metadata_filters: dict[str, Any]) -> ActionResult:
        try:
            validate_search_filters(metadata_filters)

            if not self.state_service:
                return create_error_response(
                    BlobStorageErrorCode.STORAGE_ERROR.value,
                    "State service not available for metadata search",
                )

            if "file_hash" in metadata_filters:
                records = state_ops.fetch_records_by_file_hash(
                    self.state_service,
                    self.plugin_name,
                    namespace,
                    str(metadata_filters["file_hash"]),
                )
            else:
                records = state_ops.fetch_namespace_records(self.state_service, self.plugin_name, namespace)
            all_files = search_filters.collect_matching_files(records, metadata_filters)

            limit = metadata_filters.get("limit", 100)
            offset = metadata_filters.get("offset", 0)
            return create_success_response(
                {
                    "files": all_files[offset : offset + limit],
                    "total_count": len(all_files),
                    "limit": limit,
                    "offset": offset,
                }
            )

        except BlobValidationError as e:
            return create_error_response(e.error_code, e.message)
        except Exception as e:
            return create_error_response_from_exception(e, "search_files")

    def get_blob_metadata(self, namespace: str, blob_id: str) -> ActionResult:
        try:
            validate_blob_id_format(blob_id)

            if not self.state_service:
                return create_error_response(
                    BlobStorageErrorCode.STORAGE_ERROR.value,
                    "State service not available for metadata retrieval",
                )

            metadata = state_ops.get_metadata_from_state(self.state_service, self.plugin_name, namespace, blob_id)
            if not metadata:
                return create_error_response(
                    BlobStorageErrorCode.BLOB_NOT_FOUND.value,
                    f"Blob metadata not found: {blob_id}",
                )

            resolved_path = self.resolve_blob_path(f"blob://{blob_id}")
            if resolved_path is None:
                return create_error_response(
                    BlobStorageErrorCode.BLOB_NOT_FOUND.value,
                    f"Blob metadata exists for {blob_id} but its file is missing on disk",
                )

            return create_success_response({"blob_id": blob_id, "metadata": metadata, "resolved_path": resolved_path})

        except BlobValidationError as e:
            return create_error_response(e.error_code, e.message)
        except Exception as e:
            return create_error_response_from_exception(e, "get_blob_metadata")

    def update_metadata(self, namespace: str, blob_id: str, metadata: dict[str, Any]) -> ActionResult:
        return self.update_blob_metadata(namespace, blob_id, metadata)

    def get_metadata(self, namespace: str, blob_id: str) -> ActionResult:
        """Backward compatibility alias for get_blob_metadata."""
        return self.get_blob_metadata(namespace, blob_id)
