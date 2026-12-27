"""Read bridge call results, release waiters and retrieve blobs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ananta.core.domain.enums import ActionStatus

from .bridge_failures import ERR_ACTION_RESULT_NOT_FOUND, ERR_BLOB_NOT_FOUND, ERR_BLOB_UNAVAILABLE, ERR_DEPENDENCIES_NOT_READY, ERR_STATE_UNAVAILABLE, BridgeError
from .process_result_job_follow import follow_job_receipt, job_to_follow

if TYPE_CHECKING:
    from ananta.core.state.async_job_manager import AsyncJobManager

    from .bridge_access import BridgeAccess


@dataclass(frozen=True, slots=True)
class DownloadedBlob:
    """In-memory blob payload returned by :meth:`PlatformSurface.download`."""

    content: bytes
    filename: str
    mime_type: str


class ProcessResults:
    """Read action results and their stored blobs."""

    def __init__(
        self,
        state_service: Any | None,
        async_job_manager: AsyncJobManager | None,
        blob_storage_service: Any | None,
        access: BridgeAccess,
    ) -> None:
        self._state_service = state_service
        self._async_job_manager = async_job_manager
        self._blob_storage_service = blob_storage_service
        self._access = access

    def process_result(self, action_id: str, *, follow_job: bool = True) -> dict[str, Any]:
        """Return the latest stored result for ``action_id``."""
        if not action_id:
            raise BridgeError(
                ERR_ACTION_RESULT_NOT_FOUND,
                "action_id must be a non-empty string",
            )
        state_service = self._state_service
        if state_service is None:
            raise BridgeError(
                ERR_STATE_UNAVAILABLE,
                "State service is not available",
            )
        event = self.read_action_event(state_service, action_id)
        if event is None:
            raise BridgeError(
                ERR_ACTION_RESULT_NOT_FOUND,
                f"Action {action_id} not found",
            )
        latest = self.read_latest_action_result(state_service, action_id)
        payload: dict[str, Any] = {
            "action_id": action_id,
            "status": str(event.get("status") or "unknown"),
            "process_key": str(event.get("process_key") or ""),
            "flow_id": str(event.get("core__flows_id") or ""),
            "error_message": event.get("error_message"),
        }
        if latest is not None:
            payload["result"] = latest.get("result_data") or {}
            payload["result_source"] = latest.get("result_source")
            payload["result_created_at"] = latest.get("created_at")
        if job_id := job_to_follow(payload, follow_job):
            return follow_job_receipt(payload, job_id, self._async_job_manager)
        return payload

    def release_job_waiter(self, *, job_id: str, bridge_id: str) -> dict[str, object]:
        """Release only this open bridge's durable waiter, without cancelling work."""
        bridge = self._access.resolve_bridge(bridge_id)
        if self._async_job_manager is None:
            raise BridgeError(ERR_DEPENDENCIES_NOT_READY, "Async job manager is not available for waiter release")
        try:
            return self._async_job_manager.release_bridge_waiter(job_id, bridge_id=bridge.bridge_id, session_id=bridge.session_id)
        except PermissionError as exc:
            raise BridgeError("bridge.waiter_owner_mismatch", str(exc)) from exc
        except ValueError as exc:
            raise BridgeError("bridge.job_not_found", str(exc)) from exc
        except RuntimeError as exc:
            raise BridgeError("bridge.waiter_release_conflict", str(exc)) from exc

    def download(self, blob_id: str) -> DownloadedBlob:
        """Return the bytes + filename + mime-type for ``blob_id``."""
        if not blob_id:
            raise BridgeError(
                ERR_BLOB_NOT_FOUND,
                "blob_id must be a non-empty string",
            )
        if self._blob_storage_service is None:
            raise BridgeError(
                ERR_BLOB_UNAVAILABLE,
                "Blob storage is not available",
            )
        data = self._fetch_blob_data(blob_id)
        return DownloadedBlob(
            content=_decode_blob_content(data.get("content")),
            filename=_resolve_blob_filename(data, blob_id),
            mime_type=_resolve_blob_mime(data),
        )

    def _fetch_blob_data(self, blob_id: str) -> dict[str, object]:
        blob_svc = self._blob_storage_service
        if blob_svc is None:
            raise BridgeError(
                ERR_BLOB_UNAVAILABLE,
                "Blob storage is not available",
            )
        result = blob_svc.retrieve_blob(blob_id)
        if (
            not isinstance(result, dict)
            or result.get(
                "action_status",
            )
            != ActionStatus.COMPLETED.value
        ):
            raise BridgeError(
                ERR_BLOB_NOT_FOUND,
                f"Blob not found: {blob_id}",
            )
        data = result.get("data") or {}
        if not isinstance(data, dict):
            raise BridgeError(
                ERR_BLOB_NOT_FOUND,
                f"Blob payload malformed for {blob_id}",
            )
        return data

    def read_action_event(
        self,
        state_service: Any,
        action_id: str,
    ) -> dict[str, object] | None:
        result = state_service.read_state(
            namespace="core",
            query={"table": "action_events", "filters": {"id": action_id}},
        )
        return self._extract_first_record(result)

    def read_latest_action_result(
        self,
        state_service: Any,
        action_id: str,
    ) -> dict[str, object] | None:
        result = state_service.read_state(
            namespace="core",
            query={
                "table": "action_results",
                "filters": {"core__action_events_id": action_id},
            },
        )
        record = self._latest_record_by_created_at(result)
        if record is None:
            return None
        raw = record.get("result_data")
        if isinstance(raw, str):
            try:
                record["result_data"] = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                record["result_data"] = None
        return record

    @staticmethod
    def _latest_record_by_created_at(
        result: object,
    ) -> dict[str, object] | None:
        records = ProcessResults._extract_record_list(result)
        if not records:
            return None
        return max(records, key=lambda r: str(r.get("created_at") or ""))

    @staticmethod
    def _extract_record_list(result: object) -> list[dict[str, object]]:
        if not isinstance(result, dict):
            return []
        data = result.get("data")
        if not isinstance(data, dict):
            return []
        candidates: object = []
        inner = data.get("result")
        if isinstance(inner, dict):
            candidates = inner.get("records") or []
        if not candidates:
            candidates = data.get("records") or []
        if not isinstance(candidates, list):
            return []
        return [r for r in candidates if isinstance(r, dict)]

    @staticmethod
    def _extract_first_record(result: object) -> dict[str, object] | None:
        # Mirrors the heterogeneous record extraction in FlowManager.
        if not isinstance(result, dict):
            return None
        data = result.get("data")
        if not isinstance(data, dict):
            return None
        inner = data.get("result")
        if isinstance(inner, dict):
            record = ProcessResults._first_record_from_list(
                inner.get("records"),
            )
            if record:
                return record
        record = ProcessResults._first_record_from_list(data.get("records"))
        if record:
            return record
        if data and "records" not in data and "result" not in data:
            return data
        return None

    @staticmethod
    def _first_record_from_list(records: object) -> dict[str, object] | None:
        if not isinstance(records, list) or not records:
            return None
        first = records[0]
        return first if isinstance(first, dict) else None


def _decode_blob_content(content: object) -> bytes:
    return bytes.fromhex(content) if isinstance(content, str) else b""


def _resolve_blob_filename(data: dict[str, object], blob_id: str) -> str:
    metadata_raw = data.get("metadata")
    metadata: dict[str, object] = metadata_raw if isinstance(metadata_raw, dict) else {}
    filename = metadata.get("filename") or data.get("filename")
    return filename if isinstance(filename, str) else f"{blob_id}.bin"


def _resolve_blob_mime(data: dict[str, object]) -> str:
    metadata_raw = data.get("metadata")
    metadata: dict[str, object] = metadata_raw if isinstance(metadata_raw, dict) else {}
    mime = metadata.get("mime_type")
    return mime if isinstance(mime, str) else "application/octet-stream"
