"""Search exported processes and read invocation schemas."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Final

from ananta.core.domain.enums import ActionStatus

from .bridge_failures import ERR_DISCOVERY_UNAVAILABLE, ERR_INVALID_PROCESS_KEY, ERR_PROCESS_NOT_ALLOWED, BridgeError, log_mcp_failure
from .process_exposure import filter_discovery_payload, is_valid_process_key_shape

if TYPE_CHECKING:
    from .bridge_access import BridgeAccess
    from .models import BridgeSessionState
    from .process_exposure import ProcessExportPolicy

logger = logging.getLogger(__name__)


PROCESS_SEARCH_DEFAULT_RESULTS: Final[int] = 10
_PROCESS_SEARCH_MAX_RESULTS: Final[int] = 50
_QUERY_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9]+")


class ProcessLookup:
    """Search and inspect processes visible to a bridge."""

    def __init__(self, discovery_service: Any | None, export_policy: ProcessExportPolicy, access: BridgeAccess) -> None:
        self._discovery_service = discovery_service
        self._export_policy = export_policy
        self._access = access

    def process_search(
        self,
        query: str,
        max_results: int = PROCESS_SEARCH_DEFAULT_RESULTS,
        *,
        bridge_id: str | None = None,
    ) -> dict[str, Any]:
        """Embedding-search the process registry, filtered by export policy.

        M5 §14.5: when ``bridge_id`` is supplied, the result set is
        additionally filtered against the bridge session's per-session
        allowlist. Out-of-allowlist process_keys are dropped from
        search results — never surfaced as "exists but you can't call
        it" (information leak prevention).
        """
        self._access.require_export_enabled()
        if not query.strip():
            raise BridgeError(
                ERR_INVALID_PROCESS_KEY,
                "query must be a non-empty string",
            )
        clamped = max(1, min(int(max_results), _PROCESS_SEARCH_MAX_RESULTS))
        discovery = self._discovery_service
        if discovery is None:
            raise BridgeError(
                ERR_DISCOVERY_UNAVAILABLE,
                "Discovery service is not available",
            )
        search_limit = clamped
        bridge = None
        if bridge_id is not None:
            bridge = self._access.resolve_bridge(bridge_id)
            if bridge.client_id:
                search_limit = _PROCESS_SEARCH_MAX_RESULTS
        payload = discovery.query_process_registry(
            query=query,
            max_results=search_limit,
        )
        if not isinstance(payload, dict):
            raise BridgeError(
                ERR_DISCOVERY_UNAVAILABLE,
                "Discovery service returned an unexpected payload",
            )
        filtered = filter_discovery_payload(payload, self._export_policy)
        if bridge is not None:
            filtered = filter_payload_against_session_policy(filtered, bridge)
            filtered = self._append_matching_session_allowlist_entries(
                filtered,
                bridge=bridge,
                discovery=discovery,
                query=query,
                max_results=clamped,
            )
            filtered = _limit_discovery_payload(filtered, clamped)
        return filtered

    def process_schema(
        self,
        process_key: str,
        *,
        bridge_id: str | None = None,
    ) -> dict[str, Any]:
        """Return the registered invocation schema for ``process_key``.

        M5 §14.5: when ``bridge_id`` is supplied, the request is
        additionally validated against the bridge session's allowlist
        before the discovery lookup runs.
        """
        self._access.require_export_enabled()
        if not is_valid_process_key_shape(process_key):
            raise BridgeError(
                ERR_INVALID_PROCESS_KEY,
                "process_key must be 'provider_type::provider::function_name'",
            )
        if not self._export_policy.is_allowed(process_key):
            raise BridgeError(
                ERR_PROCESS_NOT_ALLOWED,
                f"Process {process_key} is not allowed by export policy",
            )
        if bridge_id is not None:
            bridge = self._access.resolve_bridge(bridge_id)
            self._access.validate_process_against_session_policy(process_key, bridge)
        try:
            discovery = self._discovery_service
            if discovery is None:
                raise BridgeError(
                    ERR_DISCOVERY_UNAVAILABLE,
                    "Discovery service is not available",
                )
            wrapped = discovery.get_process_schema(process_key)
            if not isinstance(wrapped, dict):
                raise BridgeError(
                    ERR_DISCOVERY_UNAVAILABLE,
                    "Discovery service returned an unexpected payload",
                )
            if wrapped.get("action_status") != ActionStatus.COMPLETED.value:
                raise BridgeError(
                    ERR_INVALID_PROCESS_KEY,
                    str(wrapped.get("error") or "Unknown discovery error"),
                )
            data = wrapped.get("data")
            if not isinstance(data, dict):
                raise BridgeError(
                    ERR_DISCOVERY_UNAVAILABLE,
                    "Discovery schema response missing data",
                )
            return data
        except Exception as exc:
            log_mcp_failure(
                logger,
                tool="process_schema",
                arguments={"process_key": process_key},
                recognized_tools=("process_schema",),
                stage="schema_discovery",
                error=exc,
                bridge_id=bridge_id,
            )
            raise

    def _append_matching_session_allowlist_entries(
        self,
        payload: dict[str, Any],
        *,
        bridge: BridgeSessionState,
        discovery: Any,
        query: str,
        max_results: int,
    ) -> dict[str, Any]:
        """Add matching allowlisted process rows that embedding search missed."""
        allowlist = _restricted_allowlist_for_bridge(bridge)
        raw_processes = _payload_process_entries(payload)
        if not allowlist or raw_processes is None or len(raw_processes) >= max_results:
            return payload
        additions = _matching_allowlist_entries(
            discovery=discovery,
            export_policy=self._export_policy,
            allowlist=allowlist,
            existing=_process_keys_in_entries(raw_processes),
            query=query,
            slots=max_results - len(raw_processes),
        )
        if not additions:
            return payload
        return _augment_discovery_payload(payload, raw_processes, additions)


def filter_payload_against_session_policy(
    payload: dict[str, Any],
    bridge: BridgeSessionState,
) -> dict[str, Any]:
    """M5 §14.5: drop discovery results outside the bridge's allowlist.

    Stdio bridges (``bridge.client_id == ""``) get the payload
    untouched — per-session allowlists apply only to OAuth-bound
    bridges (M5.B post-merge hot-fix; matches
    ``BridgeAccess.validate_process_against_session_policy``'s stdio bypass).
    Operator-equivalent bridges (``_UNRESTRICTED`` sentinel) pass the
    payload through untouched. Other OAuth bridges keep only entries
    whose ``process_key`` appears in ``bridge.process_export_allowlist``.
    Search results never surface "exists but you can't call it" — out-
    of-allowlist process_keys are silently dropped.
    """
    # M5.B post-merge hot-fix: stdio bridges (no OAuth principal) get
    # the full search payload without filtering. Allowlist filtering is
    # only meaningful for OAuth-bound bridges (non-empty client_id).
    if not bridge.client_id:
        return payload
    # Late import: bridge_sessions imports models + auth; this module
    # imports models directly. Lazy import keeps the dep DAG acyclic.
    from .bridge_sessions import _UNRESTRICTED  # noqa: PLC0415

    if bridge.process_export_allowlist is _UNRESTRICTED:
        return payload
    allowlist = set(bridge.process_export_allowlist)
    filtered = dict(payload)
    raw_processes = payload.get("processes", [])
    kept: list[dict[str, Any]] = []
    if isinstance(raw_processes, list):
        for entry in raw_processes:
            if not isinstance(entry, dict):
                continue
            key = entry.get("process_key")
            if isinstance(key, str) and key in allowlist:
                kept.append(entry)
    filtered["processes"] = kept
    filtered["process_keys"] = [entry["process_key"] for entry in kept if isinstance(entry.get("process_key"), str)]
    filtered["process_count"] = len(kept)
    return filtered


def _restricted_allowlist_for_bridge(bridge: BridgeSessionState) -> tuple[str, ...]:
    if not bridge.client_id:
        return ()
    from .bridge_sessions import _UNRESTRICTED  # noqa: PLC0415

    if bridge.process_export_allowlist is _UNRESTRICTED:
        return ()
    return tuple(bridge.process_export_allowlist)


def _payload_process_entries(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    raw_processes = payload.get("processes", [])
    if not isinstance(raw_processes, list):
        return None
    return [entry for entry in raw_processes if isinstance(entry, dict)]


def _process_keys_in_entries(entries: list[dict[str, Any]]) -> set[object]:
    return {entry.get("process_key") for entry in entries}


def _matching_allowlist_entries(
    *,
    discovery: Any,
    export_policy: ProcessExportPolicy,
    allowlist: tuple[str, ...],
    existing: set[object],
    query: str,
    slots: int,
) -> list[dict[str, Any]]:
    additions: list[dict[str, Any]] = []
    for process_key in allowlist:
        if len(additions) >= slots:
            break
        if process_key in existing or not export_policy.is_allowed(process_key):
            continue
        entry = _lookup_discovery_entry(discovery, process_key)
        if entry is not None and _entry_matches_query(entry, query):
            additions.append(entry)
    return additions


def _augment_discovery_payload(
    payload: dict[str, Any],
    raw_processes: list[dict[str, Any]],
    additions: list[dict[str, Any]],
) -> dict[str, Any]:
    augmented = dict(payload)
    augmented["processes"] = [*raw_processes, *additions]
    augmented["process_keys"] = [entry["process_key"] for entry in augmented["processes"] if isinstance(entry.get("process_key"), str)]
    augmented["process_count"] = len(augmented["processes"])
    return augmented


def _lookup_discovery_entry(discovery: Any, process_key: str) -> dict[str, Any] | None:
    try:
        wrapped = discovery.get_process_schema(process_key)
    except Exception:  # noqa: BLE001
        logger.debug("allowlist schema lookup failed for %s", process_key, exc_info=True)
        return None
    if not isinstance(wrapped, dict):
        return None
    if wrapped.get("action_status") != ActionStatus.COMPLETED.value:
        return None
    data = wrapped.get("data")
    if not isinstance(data, dict):
        return None
    return _schema_data_to_discovery_entry(process_key, data)


def _schema_data_to_discovery_entry(
    process_key: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    parts = process_key.split("::", 2)
    provider_type, provider, function_name = parts if len(parts) == 3 else ("", "", "")
    return {
        "process_key": str(data.get("process_key") or process_key),
        "provider_type": provider_type,
        "provider": provider,
        "function_name": function_name,
        "description": str(data.get("description") or ""),
        "invocation_schema": data.get("invocation_schema") or {},
        "is_long_running": bool(data.get("is_long_running", False)),
        "deprecation": data.get("deprecation"),
    }


def _entry_matches_query(entry: dict[str, Any], query: str) -> bool:
    tokens = _query_tokens(query)
    if not tokens:
        return False
    haystack = " ".join(str(entry.get(field) or "") for field in ("process_key", "description", "provider", "function_name"))
    haystack_tokens = set(_query_tokens(haystack))
    return all(token in haystack_tokens for token in tokens)


def _query_tokens(text: str) -> tuple[str, ...]:
    return tuple(match.group(0).lower() for match in _QUERY_TOKEN_RE.finditer(text))


def _limit_discovery_payload(
    payload: dict[str, Any],
    max_results: int,
) -> dict[str, Any]:
    """Clamp a discovery payload after policy filtering.

    OAuth sessions may over-fetch from the registry first so allowlisted
    entries are not lost just because forbidden results ranked above them.
    The client still receives only its requested result count.
    """
    limited = dict(payload)
    raw_processes = payload.get("processes", [])
    if not isinstance(raw_processes, list):
        return limited
    kept = [entry for entry in raw_processes[:max_results] if isinstance(entry, dict)]
    limited["processes"] = kept
    limited["process_keys"] = [entry["process_key"] for entry in kept if isinstance(entry.get("process_key"), str)]
    limited["process_count"] = len(kept)
    return limited
