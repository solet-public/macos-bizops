"""Session inference providers and disconnect tombstones."""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from .role_binding_store import RoleBindingVacantError, resolve_role_binding
from .session_inference_provider import SessionInferenceProvider

if TYPE_CHECKING:
    from collections.abc import Callable

    from .bridge_sessions import BridgeSessionManager
    from .peer_registry import PeerRegistry

logger = logging.getLogger(__name__)


# ◆R2 (Phase 5): bound on the disconnected-inference-instance tombstone.
# The tombstone records agent_instance_ids that HELD a SessionInferenceProvider
# earlier in this process lifetime but whose bridge has since dropped, so the
# vertex resolver can DEFER (never silent-Qwen) a flow explicitly bound to a
# now-disconnected roleless session, distinguishing it from a never-bound flow.
# LRU-bounded so a long-running process with churny reconnects can't leak.
# N1 (Rev-C ruling 2026-07-02): eviction past this cap is a DOCUMENTED,
# principled tradeoff — for a ROLELESS instance (no durable ◆R2 identity),
# "never silent-Qwen a bound session" and "never-bound/streamable MUST go
# DEFAULT" are irreconcilable under bounded memory. Role-bound flows are
# IMMUNE (the ◆R2 durable path never DEFAULTs). Eviction is made LOUD (see
# _clear_inference_providers_for_bridge) so the rare roleless-aged-out case
# is VISIBLE. 2048 (small strings) widens the practical roleless window.
_INFERENCE_TOMBSTONE_CAP = 2048


class SessionInferenceDirectory:
    """Track inference-capable sessions and their bridge lifecycle."""

    def __init__(
        self,
        *,
        get_state_service: Callable[[], Any],
        get_bridge_manager: Callable[[], BridgeSessionManager | None],
        get_peer_registry: Callable[[], PeerRegistry | None],
    ) -> None:
        self._get_state_service = get_state_service
        self._get_bridge_manager = get_bridge_manager
        self._get_peer_registry = get_peer_registry
        # D-IF7/D-IF8 sidecar: per-bridge SessionInferenceProvider keyed
        # by agent_instance_id. Populated post-success in the stdio
        # peer_register route when ``provides_inference=True``; cleared
        # post-success in close_bridge via ``PeerRegistry.list_by_bridge``.
        # Streamable peer_register paths DO NOT populate this sidecar per
        # v4 D-IF11 (scope-out for v1 — fallback to default_inference_plugin
        # via the wrapper's None-handling path).
        self._inference_providers: dict[str, SessionInferenceProvider] = {}
        self._inference_providers_lock: threading.Lock = threading.Lock()
        # ◆R2 tombstone (case 3b): agent_instance_ids that were bound to a
        # provider earlier in this lifetime but whose bridge has dropped.
        # Guarded by ``_inference_providers_lock`` (same critical section as
        # the sidecar it shadows). LRU-bounded via _INFERENCE_TOMBSTONE_CAP.
        self._inference_provider_tombstones: OrderedDict[str, None] = OrderedDict()

    def get_inference_provider(
        self,
        agent_instance_id: str,
    ) -> SessionInferenceProvider | None:
        """Public accessor for the per-bridge inference vertex sidecar.

        Returns the :class:`SessionInferenceProvider` registered for
        ``agent_instance_id``, or ``None`` when no provider is bound
        (streamable peers, stdio peers that did not pass
        ``provides_inference=True``, or peers that have since
        unregistered). A bound flow with a missing provider ends as unserved.

        INF-01 bridge-open gate (option b): the sidecar is cleared only on the
        UNREGISTER path (``_clear_inference_providers_for_bridge``), so an
        idle-swept / closed bridge leaves a STALE entry whose ``append_event``
        would raise ``BridgeNotFoundError`` (bridge popped from ``_bridges``).
        Cross-check the provider's bridge is OPEN before returning it, so the
        Phase-5 resolver DEFERs (never routes to a dead bridge) instead of
        erroring. REL-09 removes the stale entry at the source
        (``sweep_idle``/``close`` → the full unregister cleanup); this gate makes
        the resolver's PROVIDER verdict robust to swept holders meanwhile.
        """
        with self._inference_providers_lock:
            provider = self._inference_providers.get(agent_instance_id)
        if provider is None:
            return provider
        bridge_manager = self._get_bridge_manager()
        if bridge_manager is None:
            return provider
        bridge = bridge_manager.get(provider.bridge_id)
        if bridge is None or bridge.closed:
            return None
        return provider

    def resolve_role_to_instance(self, role: str) -> str | None:
        """◆R2 resolve-by-role: current instance holding ``role``, or ``None``.

        The durable ``agent_role_binding`` table (via ``peer_claim_role``) is
        the sole resolution authority — ``agent_instance_id`` is minted fresh
        per bridge launch, so the Phase-5 vertex resolver binds by role and
        maps role → current instance here at delivery time. Returns ``None``
        when the role has no binding (vacant / never claimed) or the bound
        row carries no instance id. This is the read-only reverse of the
        outbound tag write in ``process_submission`` and reuses the same
        ``role_binding_store`` authority as ``peer_send_by_name`` — never a
        parallel resolution path.
        """
        if not role:
            return None
        state_service = self._get_state_service()
        if state_service is None:
            return None
        try:
            resolved = resolve_role_binding(state_service, role)
        except RoleBindingVacantError:
            return None
        return resolved.agent_instance_id or None

    def _register_inference_provider(
        self,
        *,
        bridge_id: str,
        agent_instance_id: str,
        agent_id: str,
        session_label: str | None,
    ) -> None:
        """Sidecar mutation: bind a provider for the (bridge, agent_instance) pair.

        Pop-then-insert semantics per v4 §4 — the post-register hook
        replaces any prior entry under the same ``agent_instance_id`` so
        a stale binding from a crashed predecessor cannot survive a
        legitimate re-register.
        """
        bridge_manager = self._get_bridge_manager()
        if bridge_manager is None:
            logger.warning(
                "_register_inference_provider called before start_interface; skipping for agent_instance_id=%s",
                agent_instance_id,
            )
            return
        provider = SessionInferenceProvider(
            bridge_id=bridge_id,
            agent_instance_id=agent_instance_id,
            agent_id=agent_id,
            session_label=session_label,
            bridge_manager=bridge_manager,
        )
        with self._inference_providers_lock:
            self._inference_providers.pop(agent_instance_id, None)
            self._inference_providers[agent_instance_id] = provider
            # Live again — drop any disconnected tombstone for this instance.
            self._inference_provider_tombstones.pop(agent_instance_id, None)

    def _clear_inference_providers_for_bridge(
        self,
        bridge_id: str,
    ) -> int:
        """Sidecar cleanup: drop every provider tied to ``bridge_id``.

        Caller MUST snapshot the per-bridge bindings via
        :meth:`PeerRegistry.list_by_bridge` BEFORE invoking
        :meth:`PeerRegistry.unregister`; this method walks that snapshot
        and removes any matching sidecar entry. Silent no-op for
        agent_instance_ids that have no provider (streamable peers,
        stdio peers that did not pass ``provides_inference=True``).
        """
        peer_registry = self._get_peer_registry()
        if peer_registry is None:
            return 0
        bindings = peer_registry.list_by_bridge(bridge_id)
        cleared = 0
        with self._inference_providers_lock:
            for binding in bindings:
                if self._inference_providers.pop(binding.agent_instance_id, None) is not None:
                    cleared += 1
                    # ◆R2 case 3b: tombstone the disconnected instance so the
                    # resolver DEFERs (not silent-Qwen) a flow explicitly bound
                    # to it. LRU-evict the oldest tombstone past the cap.
                    self._inference_provider_tombstones.pop(
                        binding.agent_instance_id,
                        None,
                    )
                    self._inference_provider_tombstones[binding.agent_instance_id] = None
                    while len(self._inference_provider_tombstones) > _INFERENCE_TOMBSTONE_CAP:
                        evicted, _ = self._inference_provider_tombstones.popitem(last=False)
                        # N1 (Rev-C): LOUD eviction — a roleless bound instance
                        # aging out means its stale flows now route DEFAULT.
                        logger.warning(
                            "inference-provider tombstone evicted roleless bound instance %s (cap=%d): its stale in-flight flows will now route DEFAULT (default model), not DEFER. Role-bound sessions are immune (◆R2 durable path). Claim a role to get durable vertex protection.",
                            evicted,
                            _INFERENCE_TOMBSTONE_CAP,
                        )
        return cleared

    def was_inference_provider_bound(self, agent_instance_id: str) -> bool:
        """◆R2 case 3b: True if ``agent_instance_id`` held a provider earlier
        in this process lifetime but its bridge has since disconnected.

        Lets the vertex resolver distinguish an *explicitly-bound-but-absent*
        roleless session (→ DEFER, never silent-Qwen) from a never-bound /
        post-restart / streamable instance (→ DEFAULT).

        GOVERNING-RULE SCOPE (N1, Rev-C ruling 2026-07-02) — the precise
        limit of "never silent-Qwen anything explicitly bound this lifetime":
        - For ROLE-BOUND sessions the rule holds ABSOLUTELY — the ◆R2 durable
          ``agent_role_binding`` path (``resolve_role_to_instance``) never
          returns DEFAULT, so a role-bound flow always PROVIDER-or-DEFERs
          regardless of this tombstone.
        - For ROLELESS sessions the rule holds WITHIN tombstone capacity
          (``_INFERENCE_TOMBSTONE_CAP``): a roleless instance is LRU-evicted
          after that many subsequent inference-provider disconnects, after
          which its stale flows degrade to DEFAULT. This is the principled,
          leak-free tradeoff — a roleless session has no durable identity, and
          "never silent-Qwen a bound session" vs "never-bound/streamable MUST
          go DEFAULT" (R6 / D-IF11) are irreconcilable under bounded memory.
          Eviction is LOUD (WARNING) so the rare aged-out case is visible;
          claiming a role is the escape from the bound. Loud eviction is
          OBSERVABILITY, not a routing fix.
        """
        with self._inference_providers_lock:
            return agent_instance_id in self._inference_provider_tombstones
