"""IO Interface Service - Makes attachments from the result of a job.

The IOInterfaceRegistry maps namespace → plugin.
"""

from __future__ import annotations

import logging

from ananta.core.domain.enums import ActionStatus
from ananta.core.state.async_job_manager import AsyncJobManager

from .registry import IOInterfaceRegistry

logger = logging.getLogger(__name__)


class IOInterfaceService:
    """Makes attachments from the result of a job."""

    def __init__(
        self,
        registry: IOInterfaceRegistry,
        async_job_manager: AsyncJobManager | None = None,
    ) -> None:
        """Initialize IOInterfaceService.

        Args:
            registry: Registry of IO interface plugins by namespace
        """
        self.registry = registry
        self.async_job_manager = async_job_manager

    def attachments_from_job(self, job_result_ref: str | None) -> list[dict[str, object]]:
        """Derive attachments from async job payload."""
        if not job_result_ref:
            return []

        derived = self._build_attachments_from_job(job_result_ref)
        if not derived:
            # No artifacts in job - log warning but don't fail, message will be sent without attachments
            logger.error(f"No artifacts found for job {job_result_ref}, sending message without attachments")
            return []
        return derived

    def _build_attachments_from_job(self, job_id: str) -> list[dict[str, object]]:
        """Fetch async job payload and convert artifacts/images to attachment dicts."""
        if not self.async_job_manager:
            raise RuntimeError("AsyncJobManager not configured for IOInterfaceService")

        payload = self._fetch_job_payload(job_id)

        namespace = self._resolve_job_namespace(job_id)
        attachments = self._extract_attachments_from_payload(payload, namespace)

        logger.debug(f"Extracted {len(attachments)} attachments from job {job_id}")

        return [self._validate_attachment_structure(item, namespace) for item in attachments]

    def _fetch_job_payload(self, job_id: str) -> dict[str, object]:
        """Fetch and validate job payload from async job manager."""
        # async_job_manager is guaranteed non-None by caller (_build_attachments_from_job)
        assert self.async_job_manager is not None
        payload_result = self.async_job_manager.get_job_payload(job_id, "result")
        logger.debug(f"Job payload result for {job_id}: action_status={payload_result.get('action_status')}")

        if payload_result.get("action_status") != ActionStatus.COMPLETED.value:
            logger.error(f"Unable to load job payload for {job_id}: {payload_result.get('error')}")
            raise ValueError(f"Unable to load job payload for {job_id}")

        data = payload_result.get("data") or {}
        if not isinstance(data, dict):
            raise ValueError(f"Job payload for {job_id} missing data")

        payload = data.get("payload") or {}
        if not isinstance(payload, dict):
            raise ValueError(f"Job payload for {job_id} malformed")

        return payload

    def _resolve_job_namespace(self, job_id: str) -> str:
        """Resolve namespace (plugin name) responsible for the async job."""
        if not self.async_job_manager:
            return "unknown"

        job_result = self.async_job_manager.get_job(job_id)
        if job_result.get("action_status") != ActionStatus.COMPLETED.value:
            return "unknown"

        data = job_result.get("data") or {}
        job = data.get("job") if isinstance(data, dict) else None
        if not isinstance(job, dict):
            return "unknown"

        provider_name = job.get("provider_name")
        if isinstance(provider_name, str) and provider_name:
            namespace = provider_name.split(".", 1)[0]
            if namespace:
                return namespace

        return "unknown"

    def _extract_attachments_from_payload(self, payload: dict[str, object], namespace: str) -> list[dict[str, object]]:
        """Extract standardized attachment dicts from stored job payload."""
        artifacts = payload.get("artifacts")
        attachments: list[dict[str, object]] = []

        if isinstance(artifacts, list) and artifacts:
            for artifact in artifacts:
                if isinstance(artifact, dict):
                    normalized = dict(artifact)
                    normalized.setdefault("namespace", namespace)
                    attachments.append(normalized)
            if attachments:
                return attachments

        images = payload.get("images")
        if isinstance(images, list) and images:
            attachments.extend(self._convert_images_to_attachments(images, payload, namespace))

        return attachments

    def _convert_images_to_attachments(
        self,
        images: list[dict[str, object]],
        payload: dict[str, object],
        namespace: str,
    ) -> list[dict[str, object]]:
        """Convert legacy image payloads into attachment dicts."""
        description = self._extract_image_description(payload)
        tags = ["image_generation", namespace]

        attachments: list[dict[str, object]] = []
        for idx, image in enumerate(images):
            attachment = self._convert_single_image(image, idx, namespace, description, tags)
            if attachment:
                attachments.append(attachment)

        return attachments

    def _extract_image_description(self, payload: dict[str, object]) -> str:
        """Extract description from payload prompt."""
        prompt = payload.get("prompt")
        if isinstance(prompt, str) and prompt:
            return f"Prompt: {prompt[:200]}"
        return "Generated image"

    def _convert_single_image(
        self,
        image: object,
        idx: int,
        namespace: str,
        description: str,
        tags: list[str],
    ) -> dict[str, object] | None:
        """Convert a single image dict to attachment format."""
        if not isinstance(image, dict):
            return None

        blob_id = image.get("blob_id")
        if not isinstance(blob_id, str) or not blob_id:
            return None

        return {
            "namespace": namespace,
            "artifact_type": "image",
            "blob_id": blob_id,
            "media_type": self._infer_media_type(image),
            "size_bytes": self._coerce_int(image.get("file_size")),
            "caption": self._get_image_caption(image, idx),
            "description": description,
            "tags": tags,
            "additional_metadata": self._extract_image_metadata(image),
        }

    def _get_image_caption(self, image: dict[str, object], idx: int) -> str:
        """Get caption from image or generate default."""
        caption = image.get("caption")
        if isinstance(caption, str) and caption:
            return caption
        return f"Image {idx + 1}"

    def _extract_image_metadata(self, image: dict[str, object]) -> dict[str, object]:
        """Extract non-None metadata fields from image."""
        metadata = {
            "image_blob_key": image.get("image_blob_key"),
            "quality_score": image.get("quality_score"),
            "quality_passed": image.get("quality_passed"),
            "original_filename": image.get("original_filename"),
        }
        return {k: v for k, v in metadata.items() if v is not None}

    def _infer_media_type(self, image: dict[str, object]) -> str:
        """Derive media type from legacy image payload."""
        mime_type = image.get("mime_type")
        if isinstance(mime_type, str) and mime_type:
            return mime_type

        fmt = image.get("format")
        if isinstance(fmt, str) and fmt:
            fmt = fmt.lower()
            if "/" in fmt:
                return fmt
            return f"image/{fmt}"

        return "application/octet-stream"

    def _coerce_int(self, value: object) -> int:
        """Best-effort conversion to integer bytes."""
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        if isinstance(value, str) and value.isdigit():
            return int(value)
        return 0

    def _validate_attachment_structure(self, attachment: dict[str, object], namespace_fallback: str | None = None) -> dict[str, object]:
        """Ensure attachment dict adheres to canonical schema."""
        normalized = dict(attachment)
        self._validate_attachment_namespace(normalized, namespace_fallback)
        self._validate_attachment_required_fields(normalized)
        self._validate_attachment_size_bytes(normalized)
        self._normalize_attachment_tags(normalized)
        addl_metadata = self._normalize_attachment_metadata(normalized)
        normalized["blob_id"] = self._ensure_blob_url(normalized.get("blob_id"), addl_metadata)

        return normalized

    def _validate_attachment_namespace(self, normalized: dict[str, object], namespace_fallback: str | None) -> None:
        """Validate and set namespace field."""
        namespace = normalized.get("namespace") or namespace_fallback
        if not isinstance(namespace, str) or not namespace:
            raise ValueError("Attachment missing namespace")
        normalized["namespace"] = namespace

    def _validate_attachment_required_fields(self, normalized: dict[str, object]) -> None:
        """Validate required string fields."""
        for key in ("artifact_type", "media_type"):
            if key not in normalized or not isinstance(normalized[key], str) or not normalized[key]:
                raise ValueError(f"Attachment missing required field '{key}'")

    def _validate_attachment_size_bytes(self, normalized: dict[str, object]) -> None:
        """Validate and normalize size_bytes field."""
        size_bytes = normalized.get("size_bytes")
        # Coerce size_bytes to int (handles string numbers, floats, etc.)
        normalized["size_bytes"] = self._coerce_int(size_bytes)

    def _normalize_attachment_tags(self, normalized: dict[str, object]) -> None:
        """Normalize tags field to list of strings."""
        tags = normalized.get("tags")
        if tags is None:
            normalized["tags"] = []
        elif not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("Attachment tags must be a list of strings")

    def _normalize_attachment_metadata(self, normalized: dict[str, object]) -> dict[str, object]:
        """Normalize additional_metadata field, auto-populating required fields.

        Consumer conversion (prepare_consumer_attachments) requires 'name' and
        'external_id' in additional_metadata.  When these are absent — common for
        attachments derived from async-job artifacts — derive them from the
        attachment's own blob_id and filename so the consumer pipeline never fails.
        """
        addl_metadata = normalized.get("additional_metadata")
        if addl_metadata is None:
            addl_metadata = {}
        elif not isinstance(addl_metadata, dict):
            raise ValueError("additional_metadata must be an object")

        # Derive external_id from raw blob_id (before blob:// normalization)
        if "external_id" not in addl_metadata:
            blob_id = normalized.get("blob_id")
            if isinstance(blob_id, str) and blob_id:
                addl_metadata["external_id"] = blob_id.removeprefix("blob://")

        # Derive name from filename
        if "name" not in addl_metadata:
            filename = normalized.get("filename")
            if isinstance(filename, str) and filename:
                addl_metadata["name"] = filename

        normalized["additional_metadata"] = addl_metadata
        return addl_metadata

    def _ensure_blob_url(
        self,
        blob_identifier: object,
        metadata: dict[str, object] | None,
    ) -> str:
        """Normalize blob identifiers so plugins always receive blob:// URLs."""
        if self._is_blob_url(blob_identifier):
            return blob_identifier  # type: ignore[return-value]

        candidate = self._find_blob_url_in_metadata(metadata)
        if not candidate:
            candidate = self._build_blob_url(blob_identifier)

        if not candidate:
            raise ValueError("Attachment missing valid blob reference")

        return candidate

    def _is_blob_url(self, value: object) -> bool:
        """Check if value is already a blob:// URL."""
        return isinstance(value, str) and value.startswith("blob://")

    def _find_blob_url_in_metadata(self, metadata: dict[str, object] | None) -> str | None:
        """Extract blob URL from metadata if present."""
        if not isinstance(metadata, dict):
            return None

        blob_url = metadata.get("image_blob_key") or metadata.get("blob_url")
        if self._is_blob_url(blob_url):
            return blob_url  # type: ignore[return-value]
        return None

    def _build_blob_url(self, blob_identifier: object) -> str | None:
        """Build blob:// URL from identifier."""
        if isinstance(blob_identifier, str) and blob_identifier:
            return f"blob://{blob_identifier}"
        return None


__all__ = ["IOInterfaceService", "IOInterfaceRegistry"]
