"""VaultServiceProxy — caller-bound facade over the vault plugin.

W-VAULT-INTERFACE-EXTEND Phase C (P0 Tier 1, state-service consolidation
campaign): each plugin that consumed `get_service("vault_service")` now
receives a per-plugin proxy instance via lifecycle injection. The proxy
pre-binds the caller plugin name into a server-built `CallContext` at
construction time, then forwards every call to the underlying vault
service WITH that `call_context` applied.

The proxy is the BINDING mechanism. Enforcement (namespace ownership +
operator-only method gating) lives in the concrete vault service
implementation — see master plan §3.3.4 Tier 2 W-VAULT-CALLER-ENFORCE.
Tier 1 lands the binding seam, the CallContext wiring, and the
spoofing-resistance: caller-supplied `call_context` arguments are
dropped on the floor (the proxy always uses its bound context).

Per the dispatch isolation rules:

* Explicit per-method dispatch across THREE layers — Layer 1 (runtime
  `VaultServiceInterface`), Layer 2 (public `VaultServiceAPI`), Layer 3
  (transitional in-process OAuth helpers). NO raw ``__getattr__``
  passthrough for secret-bearing methods — the surface is enumerated
  by hand so the parity smoke catches any drift.
* The ONLY attribute passthrough is ``_oauth_registry`` (Layer 3 marker
  for `agent_messaging_plugin._maybe_get_vault_oauth_registry`). This
  is the migration exception with removal target W-OAUTH-EXTRACT
  (Tier 4); annotated below.
* Backward-compatible signatures: each proxy method matches the
  underlying interface signature 1:1 EXCEPT the proxy never accepts
  a `call_context` kwarg from the caller — the bound context is
  always used. ActionProcessor-injected `call_context` flows by a
  separate path (queued service-interface action; ActionProcessor
  builds + injects directly into the impl).

Reference:
- `ananta/src/ananta/core/services/call_context.py` (foundation).
- the state-service consolidation master plan §3.3 (dev-checkout
  workbench — not part of the shipped tree).
- the tier-1 dispatch plan for Codex signoff v2 §1.B, binding mechanism
  (dev-checkout workbench — not part of the shipped tree).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ananta.core.services.call_context import CallContext
from ananta.services.vault_service.proxy_oauth_clients import OAuthClientsProxy
from ananta.services.vault_service.proxy_stored_values import StoredValuesProxy
from ananta.services.vault_service.proxy_vault_itself import VaultItselfProxy

if TYPE_CHECKING:  # pragma: no cover — typing only
    from ananta.interfaces.vault_service_interface import VaultServiceInterface


# Methods that MUST be present on the underlying vault service for the
# proxy to be fully functional. Used by the parity smoke; the smoke fails
# if any of these surfaces is missing from the bound vault — drift
# protection. The Layer 3 helpers are concrete-impl-only (not in
# `VaultServiceInterface` or `VaultServiceAPI`), so they're flagged
# explicitly here for the smoke's per-layer enumeration.
_LAYER_1_METHODS: frozenset[str] = frozenset(
    {
        "store",
        "retrieve",
        "use",
        "metadata",
        "delete",
        "list",
        "exists",
        "rotate",
        "rename",
        "store_random",
        "status",
        "unlock",
        "lock",
        "oauth_client_register",
        "oauth_client_revoke",
        "oauth_client_list",
        "oauth_client_add_redirect_uri",
    }
)

_LAYER_2_ONLY_METHODS: frozenset[str] = frozenset(
    {
        "store_from_env",
        "store_from_file",
        "store_from_kv_file",
        "store_from_keychain",
        "ensure_encryption_keypair",
        "get_public_key",
        "export_encrypted",
        "import_encrypted",
        # W-VAULT-CALLER-ENFORCE (sub-2) — admin verbs promoted from
        # plugin-process scope to service-interface scope.
        "vault_create_recovery",
        "vault_rotate_passphrase",
    }
)

_LAYER_3_HELPERS: frozenset[str] = frozenset(
    {
        "lookup_oauth_client",
        "verify_oauth_client_credentials",
        "issue_oauth_refresh_token",
        "consume_oauth_refresh_token",
        "record_oauth_client_token_use",
    }
)

# Methods that admin/operator principal kinds must be allowed to call;
# enforcement is Tier 2 (W-VAULT-CALLER-ENFORCE). Listed here so the
# parity smoke + spoofing-negative smoke know which surfaces to assert
# on. Maintain in lockstep with `OPERATOR_ONLY_METHODS` in the
# concrete vault plugins.
OPERATOR_ONLY_METHODS: frozenset[str] = frozenset(
    {
        "unlock",
        "lock",
        "store_from_env",
        "store_from_file",
        "store_from_kv_file",
        "store_from_keychain",
        "ensure_encryption_keypair",
        "get_public_key",
        "export_encrypted",
        "import_encrypted",
        "oauth_client_register",
        "oauth_client_revoke",
        "oauth_client_list",
        "oauth_client_add_redirect_uri",
        "rename",
        # W-VAULT-CALLER-ENFORCE (sub-2) — admin-only verbs promoted from
        # plugin-process scope to service-interface scope (master plan §1.3:
        # `service_interface::vault_service::*` is the ONLY entry surface).
        "vault_create_recovery",
        "vault_rotate_passphrase",
    }
)


class VaultServiceProxy(StoredValuesProxy, VaultItselfProxy, OAuthClientsProxy):
    """Caller-bound proxy over a vault service implementation.

    Each consumer plugin gets its OWN proxy instance, constructed by the
    lifecycle injection seam (`_inject_vault_service` in
    `startup_sequence.py`) with `caller_plugin` baked in. The proxy:

    1. Stores a strong reference to the raw vault service plugin.
    2. Constructs the bound CallContext once at __init__ time via
       `CallContext.for_plugin(caller_plugin)`.
    3. Forwards each call to the underlying service with the bound
       context as `call_context` kwarg.
    4. Drops any caller-supplied `call_context` value — the binding is
       server-side authoritative.

    The transitional `_oauth_registry` attribute is the ONLY attribute
    passthrough; agent_messaging consumes it for OAuth refresh-token
    rotation. Removal target: W-OAUTH-EXTRACT (Tier 4).
    """

    def __init__(
        self,
        vault_service: VaultServiceInterface,
        caller_plugin: str,
    ) -> None:
        if not caller_plugin:
            raise ValueError(
                "VaultServiceProxy requires a non-empty caller_plugin name; the binding mechanism cannot be deferred to call time",
            )
        self._vault_service = vault_service
        self._caller_plugin = caller_plugin
        self._call_context = CallContext.for_plugin(caller_plugin)

    @property
    def caller_plugin(self) -> str:
        """The plugin name this proxy is bound to (read-only)."""
        return self._caller_plugin

    @property
    def call_context(self) -> CallContext:
        """The bound CallContext (read-only)."""
        return self._call_context

    # ─────────────────────────────────────────────────────────────────────
    # Transitional attribute passthrough — MIGRATION EXCEPTION
    #
    # `_oauth_registry` access is the ONLY attribute passthrough this proxy
    # allows. Used by:
    #   plugins/agent_messaging_plugin/src/agent_messaging_plugin/plugin.py:1934
    #   plugins/agent_messaging_plugin/src/agent_messaging_plugin/plugin.py:2297
    # for `_maybe_get_vault_oauth_registry` style direct-registry access.
    #
    # Removal target: W-OAUTH-EXTRACT (Tier 4) — extract the OAuth registry
    # into its own service interface; agent_messaging consumes the
    # service-interface methods rather than reaching into vault's private
    # state.
    # ─────────────────────────────────────────────────────────────────────

    @property
    def _oauth_registry(self) -> Any | None:
        """Transitional pass-through to the vault plugin's OAuth registry.

        See migration note at the top of this section. Returns None when
        the underlying vault service does not expose the registry (e.g.,
        a mock vault used in smoke tests).
        """
        return getattr(self._vault_service, "_oauth_registry", None)


__all__ = [
    "OPERATOR_ONLY_METHODS",
    "VaultServiceProxy",
    "_LAYER_1_METHODS",
    "_LAYER_2_ONLY_METHODS",
    "_LAYER_3_HELPERS",
]
