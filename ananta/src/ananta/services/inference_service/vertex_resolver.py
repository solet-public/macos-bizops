"""Phase 5 (Seam B) — per-flow inference vertex resolver.

Resolves the inference vertex for a flow BEFORE the configured default
provider runs. An MCP-originating flow is tagged in its ``trigger_data``
with the originating session's durable role (``inference_vertex_role``,
◆R2) and ephemeral instance (``inference_vertex_session_id``); this
resolver reads those tags and decides one of three routings:

- ``PROVIDER`` — a live :class:`SessionInferenceProvider` resolves; the
  vertex method routes to it (emits a bridge-delivery channel event, does
  NOT run the local prompt pipeline).
- ``DEFER`` — the flow is *explicitly bound* to a session that is absent
  right now (role-holder disconnected, or a roleless instance that held a
  provider earlier this lifetime). The service ends the turn as unserved.
- ``DEFAULT`` — no confirmed vertex binding. The service ends the turn as
  unserved when the messaging directory is available and uses its local
  provider when the directory is unavailable.

The resolver is an InferenceService-internal collaborator (NOT a registered
verb — no create-process dual-write per the locked design). It reaches
``AgentMessagingPlugin`` via ``plugin_manager.get_plugin`` (by name, no
import) and calls its public accessors; the role→instance resolution reuses
the plugin's ``agent_role_binding`` authority, never a parallel one.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from ananta.core.domain.types import ActionResult
    from ananta.core.plugins.plugin_manager import PluginManager

logger = logging.getLogger(__name__)

# The registered name of the bridge plugin that owns the peer/role sidecar
# and the outbound vertex tag. Reached by name (not import) to keep the
# core → plugin dependency direction acyclic.
_AGENT_MESSAGING_PLUGIN_NAME = "agent_messaging_plugin"

_TAG_ROLE = "inference_vertex_role"
_TAG_INSTANCE = "inference_vertex_session_id"


class VertexProvider(Protocol):
    """Structural type for a per-session inference vertex.

    Satisfied by ``SessionInferenceProvider``; the two vertex-routed
    methods emit a bridge-delivery event and return an ``ActionResult``.
    """

    def process_error(
        self,
        params: dict[str, object],
        state: dict[str, object],
    ) -> ActionResult: ...

    def process_results(
        self,
        params: dict[str, object],
        state: dict[str, object],
    ) -> ActionResult: ...


@runtime_checkable
class _VertexResolutionDirectory(Protocol):
    """The session inference directory operations the resolver needs."""

    def resolve_role_to_instance(self, role: str) -> str | None: ...

    def get_inference_provider(
        self,
        agent_instance_id: str,
    ) -> VertexProvider | None: ...

    def was_inference_provider_bound(self, agent_instance_id: str) -> bool: ...


@runtime_checkable
class _VertexResolutionPlugin(Protocol):
    """The messaging plugin exposes its session inference directory."""

    @property
    def session_inference(self) -> object: ...


@runtime_checkable
class _FlowRowReader(Protocol):
    """The state-service surface the resolver reads flow ``trigger_data`` with."""

    def read_state(
        self,
        *,
        namespace: str,
        query: dict[str, object],
    ) -> dict[str, object]: ...


class VertexRouting(Enum):
    """How a flow's result/error processing should be routed."""

    PROVIDER = "provider"
    DEFER = "defer"
    DEFAULT = "default"


@dataclass(frozen=True, slots=True)
class VertexResolution:
    """The resolver's verdict for one flow."""

    routing: VertexRouting
    provider: VertexProvider | None
    role: str | None
    agent_instance_id: str | None

    @classmethod
    def default(cls) -> VertexResolution:
        return cls(VertexRouting.DEFAULT, None, None, None)


def _str_or_none(value: object) -> str | None:
    """A non-empty string, or ``None`` (absent / empty / wrong type)."""
    return value if isinstance(value, str) and value else None


class InferenceProviderResolver:
    """Resolve the per-flow inference vertex from a flow's ``trigger_data``."""

    def __init__(
        self,
        *,
        plugin_manager: PluginManager,
        state_service: object | None,
    ) -> None:
        self._plugin_manager = plugin_manager
        self._state_service = state_service

    def resolve(self, state: dict[str, object]) -> VertexResolution:
        """Classify a flow's vertex routing from its ``state`` dict.

        ``state`` carries ``flow_id``; the vertex tags live
        on the flow row's ``trigger_data`` column, not in ``state``.
        """
        flow_id = _str_or_none(state.get("flow_id"))
        if flow_id is None:
            return VertexResolution.default()
        trigger_data = self._read_trigger_data(flow_id)
        if trigger_data is None:
            return VertexResolution.default()

        role = _str_or_none(trigger_data.get(_TAG_ROLE))
        instance = _str_or_none(trigger_data.get(_TAG_INSTANCE))
        if role is None and instance is None:
            return VertexResolution.default()

        directory = self._get_inference_directory()
        if directory is None:
            # The bridge layer is unreachable — cannot route to a session at
            # all. Degrade to the default provider rather than deferring into
            # a hole; a missing messaging plugin is a whole-solet fault.
            logger.warning(
                "vertex resolver: agent_messaging_plugin unavailable; flow=%s falls back to default provider",
                flow_id,
            )
            return VertexResolution.default()

        if role is not None:
            return self._resolve_by_role(directory, role, instance)
        if instance is not None:
            return self._resolve_by_instance(directory, instance)
        return VertexResolution.default()

    def _resolve_by_role(
        self,
        directory: _VertexResolutionDirectory,
        role: str,
        instance: str | None,
    ) -> VertexResolution:
        """Role-tagged flows resolve BY ROLE and NEVER fall to default.

        A role tag means the originating session was explicitly bound; the
        durable ``agent_role_binding`` row is the resolution authority. If it
        resolves to a live provider → route; otherwise (holder disconnected
        or binding vacant) → DEFER, which the service reports as unserved.

        N3 (Rev-C): the role→instance lookup reads ``agent_role_binding``
        and can raise (same DB-read class as B1). A role-bound flow must
        NEVER crash the vertex or fall to the default model on a transient
        read fault — degrade to DEFER (loud), symmetric with
        ``_get_inference_directory``. Role-tagged flows only ever return
        PROVIDER or DEFER.
        """
        try:
            current_instance = directory.resolve_role_to_instance(role)
            if current_instance is not None:
                provider = directory.get_inference_provider(current_instance)
                if provider is not None:
                    return VertexResolution(
                        VertexRouting.PROVIDER,
                        provider,
                        role,
                        current_instance,
                    )
            return VertexResolution(
                VertexRouting.DEFER,
                None,
                role,
                current_instance or instance,
            )
        except Exception:  # noqa: BLE001 — role-bound: DEFER on any lookup fault, never crash/Qwen
            logger.warning(
                "vertex resolver: role→instance lookup failed for role=%r; DEFERring (role-bound path never falls to the default model)",
                role,
                exc_info=True,
            )
            return VertexResolution(VertexRouting.DEFER, None, role, instance)

    def _resolve_by_instance(
        self,
        directory: _VertexResolutionDirectory,
        instance: str,
    ) -> VertexResolution:
        """Roleless (instance-only) flows: live → route; bound-then-gone →
        DEFER; never-bound-this-lifetime → default.

        N3 (Rev-C): if a lookup raises, the binding is unconfirmable — a
        roleless instance has no durable identity to recover, so we cannot
        safely DEFER (that would risk black-holing a genuinely never-bound /
        streamable flow that R6/D-IF11 require to route DEFAULT). Degrade to
        DEFAULT (loud). DEFER stays reserved for the case where we KNOW the
        instance was bound this lifetime (tombstone hit).
        """
        try:
            provider = directory.get_inference_provider(instance)
            if provider is not None:  # case 3a
                return VertexResolution(
                    VertexRouting.PROVIDER,
                    provider,
                    None,
                    instance,
                )
            if directory.was_inference_provider_bound(instance):  # case 3b
                return VertexResolution(VertexRouting.DEFER, None, None, instance)
            return VertexResolution.default()  # case 3c
        except Exception:  # noqa: BLE001 — roleless + unconfirmable binding → DEFAULT (loud)
            logger.warning(
                "vertex resolver: instance lookup failed for instance=%r; binding unconfirmed",
                instance,
                exc_info=True,
            )
            return VertexResolution.default()

    def has_inference_directory(self) -> bool:
        """Whether the session inference directory is available to route vertices."""
        return self._get_inference_directory() is not None

    def _get_inference_directory(self) -> _VertexResolutionDirectory | None:
        try:
            plugin = self._plugin_manager.get_plugin(_AGENT_MESSAGING_PLUGIN_NAME)
            if isinstance(plugin, _VertexResolutionPlugin):
                directory = plugin.session_inference
                if isinstance(directory, _VertexResolutionDirectory):
                    return directory
        except Exception:  # noqa: BLE001 — any lookup fault → default fallback
            return None
        return None

    def _read_trigger_data(self, flow_id: str) -> dict[str, object] | None:
        """Read the flow row's parsed ``trigger_data`` dict, or ``None``.

        Mirrors ``FlowErrorRouting._extract_trigger_data_from_flow_row``
        so the resolver reads the tag anchor the same way the poller does,
        without threading a new dependency.
        """
        if not isinstance(self._state_service, _FlowRowReader):
            return None
        result = self._state_service.read_state(
            namespace="core",
            query={"table": "flows", "filters": {"id": flow_id}},
        )
        data = result.get("data")
        if not isinstance(data, dict):
            return None
        records = data.get("records")
        if not isinstance(records, list) or not records:
            return None
        first = records[0]
        if not isinstance(first, dict):
            return None
        raw = first.get("trigger_data")
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                return None
            return parsed if isinstance(parsed, dict) else None
        return None


__all__ = [
    "InferenceProviderResolver",
    "VertexProvider",
    "VertexResolution",
    "VertexRouting",
]
