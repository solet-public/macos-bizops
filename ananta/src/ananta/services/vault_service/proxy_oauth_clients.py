"""Caller-bound forwarding of the OAuth client functions."""

from __future__ import annotations

import builtins
from typing import TYPE_CHECKING, Any

from ananta.core.domain.types import ActionResult
from ananta.core.services.call_context import CallContext

if TYPE_CHECKING:  # pragma: no cover — typing only
    from ananta.interfaces.vault_service_interface import VaultServiceInterface


class OAuthClientsProxy:
    """Caller-bound forwarding of the OAuth client functions."""

    _vault_service: VaultServiceInterface
    _call_context: CallContext

    # ─────────────────────────────────────────────────────────────────────
    # Layer 1 — VaultServiceInterface (runtime ABC)
    # ─────────────────────────────────────────────────────────────────────

    def oauth_client_register(
        self,
        client_name: str,
        scopes: builtins.list[str] | None = None,
        redirect_uris: builtins.list[str] | None = None,
        grant_types: builtins.list[str] | None = None,
    ) -> ActionResult:
        return self._vault_service.oauth_client_register(
            client_name,
            scopes,
            redirect_uris,
            grant_types,
            call_context=self._call_context,
        )

    def oauth_client_revoke(self, client_id: str) -> ActionResult:
        return self._vault_service.oauth_client_revoke(
            client_id,
            call_context=self._call_context,
        )

    def oauth_client_list(self) -> ActionResult:
        return self._vault_service.oauth_client_list(
            call_context=self._call_context,
        )

    def oauth_client_add_redirect_uri(
        self,
        client_id: str,
        redirect_uri: str,
    ) -> ActionResult:
        return self._vault_service.oauth_client_add_redirect_uri(
            client_id,
            redirect_uri,
            call_context=self._call_context,
        )

    # ─────────────────────────────────────────────────────────────────────
    # Layer 3 — Transitional in-process OAuth helpers
    #
    # Removal target: W-OAUTH-EXTRACT (Tier 4). Until then, agent_messaging
    # and the OAuth bridge code need these direct-call surfaces.
    # ─────────────────────────────────────────────────────────────────────

    def lookup_oauth_client(self, client_id: str) -> dict[str, Any] | None:
        return self._vault_service.lookup_oauth_client(
            client_id,
            call_context=self._call_context,
        )

    def verify_oauth_client_credentials(
        self,
        client_id: str,
        client_secret: str,
    ) -> dict[str, Any] | None:
        return self._vault_service.verify_oauth_client_credentials(
            client_id,
            client_secret,
            call_context=self._call_context,
        )

    def issue_oauth_refresh_token(
        self,
        *,
        client_id: str,
        scopes: builtins.list[str],
        audience: str,
        ttl_seconds: int,
    ) -> str:
        return self._vault_service.issue_oauth_refresh_token(
            client_id=client_id,
            scopes=scopes,
            audience=audience,
            ttl_seconds=ttl_seconds,
            call_context=self._call_context,
        )

    def consume_oauth_refresh_token(
        self,
        cleartext: str,
    ) -> dict[str, Any] | None:
        return self._vault_service.consume_oauth_refresh_token(
            cleartext,
            call_context=self._call_context,
        )

    def record_oauth_client_token_use(
        self,
        client_id: str,
        *,
        client_ip: str = "",
        user_agent: str = "",
        transport: str = "",
    ) -> bool:
        return self._vault_service.record_oauth_client_token_use(
            client_id,
            client_ip=client_ip,
            user_agent=user_agent,
            transport=transport,
            call_context=self._call_context,
        )
