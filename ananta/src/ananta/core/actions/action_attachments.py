"""Collect action attachments and prepare them for delivery."""

import json
import logging
import os

from ananta.core.actions import action_queue_types as queue_types
from ananta.core.tracking.attachment_extractor import (
    AttachmentExtractionError,
    AttachmentExtractor,
)
from ananta.interfaces.attachment_schema import AttachmentFields, MetadataFields
from ananta.services.blob_storage_service import BlobStorageService
from ananta.utils.naming import NamingError, normalize_name

logger = logging.getLogger(__name__)


class ActionAttachments:
    def __init__(
        self,
        action_factory: queue_types.ActionFactoryProtocol,
        blob_storage_service: BlobStorageService,
        io_interface_service: queue_types.IOInterfaceServiceProtocol | None,
    ) -> None:
        self.action_factory = action_factory
        self._io_interface_service = io_interface_service
        # IO post_message detection: build frozenset from registry at init time
        if io_interface_service is not None:
            io_namespaces = io_interface_service.registry.get_namespaces()
            self._io_post_message_keys: frozenset[str] = frozenset(f"plugin::{ns}::post_message" for ns in io_namespaces)
        else:
            self._io_post_message_keys = frozenset()

        # Attachment extraction support
        self._attachment_extractor = AttachmentExtractor(blob_storage_service)
        self._pending_attachments: dict[str, dict[str, dict[str, object]]] = {}

    def cleanup_pending_attachments(self, flow_id: str) -> None:
        """Clean up pending attachments when a flow completes."""
        if flow_id in self._pending_attachments:
            del self._pending_attachments[flow_id]
            logger.debug("Cleaned up pending attachments for flow %s", flow_id)

    def _has_blob_fields(self, customizations: dict[str, object] | None) -> bool:
        """Check if customizations has blob_fields or blob_fields_list."""
        if not customizations:
            return False
        return bool(customizations.get("blob_fields") or customizations.get("blob_fields_list"))

    def extract_and_store_attachments(
        self,
        process_key: str,
        result: dict[str, object],
        flow_id: str | None,
    ) -> list[dict[str, object]]:
        """Extract attachments from action result and store in pending buffer.

        After extraction, injects available_attachments into result["data"]
        so the LLM knows which attachment names are available for selection.

        Args:
            process_key: The process key for looking up customizations
            result: The action result containing data with blob_id fields
            flow_id: The flow ID for keying pending attachments

        Raises:
            AttachmentExtractionError: If extraction fails
        """
        if not flow_id:
            return []

        customizations = self.action_factory.get_process_customizations(process_key)
        has_blobs = self._has_blob_fields(customizations)
        if not has_blobs:
            return []

        # Extract attachments using blob_fields mapping
        attachments = self._attachment_extractor.extract(result, customizations)  # type: ignore[arg-type]
        if not attachments:
            # Even with no attachments, inject empty list so schema can be constrained
            # This prevents LLM from hallucinating attachment names
            self._inject_available_attachments_if_possible(result, [])
            return []

        # Store attachments keyed by external_id
        if flow_id not in self._pending_attachments:
            self._pending_attachments[flow_id] = {}

        external_ids: list[str] = []
        for att in attachments:
            metadata = att.get(AttachmentFields.ADDITIONAL_METADATA)
            if not isinstance(metadata, dict):
                raise AttachmentExtractionError("Attachment missing additional_metadata after extraction")
            external_id = metadata.get(MetadataFields.EXTERNAL_ID)
            if not isinstance(external_id, str):
                raise AttachmentExtractionError("Attachment missing external_id after extraction")
            self._pending_attachments[flow_id][external_id] = att
            external_ids.append(external_id)

        # Inject available_attachments into result["data"]
        self._inject_available_attachments(result, external_ids)

        logger.debug("Extracted %d attachments for flow %s: %s", len(attachments), flow_id, external_ids)
        return attachments

    def _inject_available_attachments(self, result: dict[str, object], external_ids: list[str]) -> None:
        """Inject available_attachments into result['data'].

        Raises:
            AttachmentExtractionError: If result['data'] is not a dict
        """
        data = result.get("data")
        if not isinstance(data, dict):
            raise AttachmentExtractionError(f"Cannot inject available_attachments: result['data'] is not a dict, got {type(data).__name__}. This violates the plugin result contract.")
        data[AttachmentFields.AVAILABLE_ATTACHMENTS] = external_ids

    def _inject_available_attachments_if_possible(self, result: dict[str, object], external_ids: list[str]) -> None:
        """Inject available_attachments into result['data'] if possible.

        Unlike _inject_available_attachments, this silently skips if result['data']
        is not a dict. Used when injecting empty list for schema constraint.
        """
        data = result.get("data")
        if isinstance(data, dict):
            data[AttachmentFields.AVAILABLE_ATTACHMENTS] = external_ids

    def is_io_post_message_action(self, action_def: dict[str, object]) -> bool:
        """Check if action is an IO interface plugin post_message action.

        Uses registry-derived frozenset for exact matching. Does NOT match
        non-IO plugins that happen to have a method named post_message.
        """
        process_key = action_def.get("process_key")
        if isinstance(process_key, str):
            return process_key in self._io_post_message_keys
        # Check nested process object (internal/programmatic actions)
        process = action_def.get("process")
        if isinstance(process, dict):
            fn = process.get("function_name")
            provider = process.get("provider")
            return fn == "post_message" and isinstance(provider, str) and self._io_interface_service is not None and self._io_interface_service.registry.is_registered(provider)
        return False

    def _is_io_post_message_queued(self, action: queue_types.QueuedAction) -> bool:
        """Check if a QueuedAction is an IO interface post_message action."""
        return action.process_key in self._io_post_message_keys

    def _resolve_attachments_for_execution(self, action: queue_types.QueuedAction) -> None:
        """Resolve LLM-provided attachment name strings to full attachment objects.

        Called AFTER schema validation passes, BEFORE action execution.
        Modifies action.parameters in-place to replace name strings with
        resolved blob objects that the IO interface can deliver.

        This must happen at execution time (not submission time) because:
        - Validation runs on stored parameters and expects raw name strings
        - Resolution transforms strings → blob dicts, which would fail validation
        """
        if not self._is_io_post_message_queued(action):
            return

        if not action.flow_id:
            return

        try:
            parameters = json.loads(action.parameters) if action.parameters else {}
        except json.JSONDecodeError:
            return  # Let execution handle parse errors

        raw_attachments = parameters.get(AttachmentFields.ATTACHMENTS)

        # Nothing to resolve: missing, empty, or already-resolved (plugin-sourced)
        if not raw_attachments or not isinstance(raw_attachments, list):
            return
        if isinstance(raw_attachments[0], dict):
            return

        # Resolve name strings to full attachment objects
        validated_names = self._validate_attachment_names(raw_attachments)
        if validated_names is None:
            parameters[AttachmentFields.ATTACHMENTS] = []
        else:
            resolved = self._resolve_refs_to_attachments(validated_names, action.flow_id)
            parameters[AttachmentFields.ATTACHMENTS] = resolved

        # Update action parameters with resolved attachments
        action.parameters = json.dumps(parameters)

    # Internal ID prefixes that should never be used as attachment names
    _INTERNAL_ID_PREFIXES = ("flow-", "sess-", "ctx-", "ae-", "act-")

    def _normalize_attachment_name(self, name: str) -> str | None:
        """Normalize a single attachment name to external_id format.

        Args:
            name: Raw attachment name from LLM

        Returns:
            Normalized external_id, or None if name should be skipped

        Raises:
            ValueError: If name is an internal ID or invalid
        """
        # Strip leading dots - LLM sometimes uses jq-like path syntax (.field)
        normalized = name.lstrip(".")
        if not normalized:
            return None

        # Reject internal ID prefixes - MUST happen BEFORE normalize_name
        # Otherwise "flow-123" becomes "flow123" and bypasses rejection
        if normalized.startswith(self._INTERNAL_ID_PREFIXES):
            raise ValueError(f"Invalid attachment name: '{normalized}' is an internal ID, not an attachment. Only use names from available_attachments.")

        # Normalize to external_id rules (lowercase, underscores, strip extension)
        base_name, _ = os.path.splitext(normalized)
        if base_name:
            try:
                normalized = normalize_name(base_name)
            except NamingError as e:
                raise ValueError(f"Invalid attachment name '{name}': {e}") from e

        return normalized

    def _validate_attachment_names(self, names: object) -> list[str] | None:
        """Validate attachment names and return list of strings or None."""
        if names is None:
            return None
        if not isinstance(names, list):
            raise ValueError(f"attachments must be a list, got {type(names).__name__}")
        if not names:
            return None

        validated: list[str] = []
        for name in names:
            if not isinstance(name, str):
                raise ValueError(f"attachments items must be strings, got {type(name).__name__}")
            normalized = self._normalize_attachment_name(name)
            if normalized:
                validated.append(normalized)

        return validated or None

    def _resolve_refs_to_attachments(self, refs: list[str], flow_id: str) -> list[dict[str, object]]:
        """Resolve refs to attachment objects from pending buffer.

        Fails fast on unknown refs - the schema constraint should prevent this,
        so any failure here indicates a bug that needs to be fixed.
        """
        pending = self._pending_attachments.get(flow_id, {})
        attachments: list[dict[str, object]] = []
        for ref in refs:
            if ref not in pending:
                available = list(pending.keys()) if pending else "none"
                raise ValueError(f"Unknown attachment ref '{ref}'. Available: {available}")
            attachments.append(pending[ref])
        return attachments

    def _resolve_job_result_ref(self, action: queue_types.QueuedAction) -> None:
        """Resolve job_result_ref to attachments for IO post_message actions.

        When a post_message action has job_result_ref but no attachments,
        builds attachments from the async job payload using IOInterfaceService
        helpers. Checks target plugin capabilities — if plugin lacks file upload,
        formats a text fallback instead.

        Reads job_result_ref from the explicit QueuedAction field (populated from
        the job_result_ref column on core__action_events).

        Modifies action.parameters in-place.
        """
        if self._io_interface_service is None:
            return

        if not action.job_result_ref:
            return

        try:
            parameters = json.loads(action.parameters) if action.parameters else {}
        except json.JSONDecodeError:
            return

        # Only resolve if attachments are empty/absent (model didn't provide them)
        existing_attachments = parameters.get(AttachmentFields.ATTACHMENTS)
        if existing_attachments:
            return

        try:
            resolved_attachments = self._io_interface_service.attachments_from_job(action.job_result_ref)
            if resolved_attachments:
                parameters[AttachmentFields.ATTACHMENTS] = resolved_attachments
                action.parameters = json.dumps(parameters)
                logger.debug(f"Resolved {len(resolved_attachments)} attachments from job_result_ref for {action.process_key}")
        except Exception as e:
            logger.warning(f"Failed to resolve job_result_ref for {action.process_key}: {e}")

    def _inject_session_id_if_missing(self, action: queue_types.QueuedAction) -> None:
        """Inject session_id into IO post_message arguments from flow context.

        The model sometimes omits session_id from post_message arguments.
        The flow's session_id (from trigger_data) is the authoritative source,
        so we inject it when the model didn't provide it.

        Modifies action.parameters in-place.
        """
        if not action.session_id:
            return

        try:
            parameters = json.loads(action.parameters) if action.parameters else {}
        except json.JSONDecodeError:
            return

        if parameters.get("session_id"):
            return

        parameters["session_id"] = action.session_id
        action.parameters = json.dumps(parameters)
        logger.info(
            "Injected session_id from flow context into %s arguments",
            action.process_key,
        )

    def resolve_io_context(self, action: queue_types.QueuedAction) -> None:
        # Post-validation: resolve attachment name strings to full objects for post_message
        # Must happen AFTER validation (which checks raw arguments) and BEFORE execution
        self._resolve_attachments_for_execution(action)

        # Resolve job_result_ref for IO post_message actions (reads from explicit field)
        if self._is_io_post_message_queued(action):
            self._resolve_job_result_ref(action)
            self._inject_session_id_if_missing(action)
