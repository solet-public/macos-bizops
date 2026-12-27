from __future__ import annotations

import builtins
import logging
import os
from collections.abc import Mapping
from typing import Any, cast

from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.core.services.call_context import (
    CallContext,
)
from ananta.services.store import Store
from ananta.vault_core import (
    OauthClientNotFoundError,
    OauthGrantValidationError,
    VaultOAuthRegistry,
)
from ananta.vault_core.oauth_clients import is_minted_oauth_client_id, oauth_client_secret_key

from . import secret_encoding
from .constants import (
    ErrorCode,
)
from .keychain_secrets import KeychainSecrets


class OAuthClients:
    def __init__(self, secrets: KeychainSecrets, clients_store: Store | None, refresh_tokens_store: Store | None, logger: logging.Logger) -> None:
        self._secrets = secrets
        self.clients_store = clients_store
        self.refresh_tokens_store = refresh_tokens_store
        self.logger = logger

    def prepare_registry(self) -> None:
        # Compose the OAuth registry over the two stores so all
        # OAuth-domain logic lives in vault_core and the plugin
        # becomes thin platform-process glue (Task #31 Boy Scout).
        self._oauth_registry: VaultOAuthRegistry = VaultOAuthRegistry(
            client_storage=_StoreOAuthClientStorage(cast(Store, self.clients_store)),
            refresh_store=_StoreRefreshTokenStorage(
                cast(Store, self.refresh_tokens_store),
            ),
            b64_encode=secret_encoding.b64encode_bytes,
            b64_decode=secret_encoding.b64decode_str,
            logger=self.logger,
        )

    @property
    def registry(self) -> VaultOAuthRegistry:
        try:
            return self._oauth_registry
        except AttributeError:
            raise AttributeError("'MacosVaultPlugin' object has no attribute '_oauth_registry'") from None

    def oauth_client_register(
        self,
        client_name: str,
        scopes: builtins.list[str] | None = None,
        redirect_uris: builtins.list[str] | None = None,
        grant_types: builtins.list[str] | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Register an operator-approved OAuth client.

        Defaults the per-client grant_types to
        ``["authorization_code", "refresh_token"]`` — the standard
        claude.ai connector shape. Pass an explicit list (e.g.
        ``["client_credentials"]``) for machine-to-machine clients.
        Values outside the allowlist {authorization_code,
        client_credentials, refresh_token} are rejected.

        Per Task #31, every minted client is operator_approved=True —
        the MCP transport refuses to issue tokens otherwise. The
        response includes the key of the locally stored credential.
        """
        if self.clients_store is None:
            return secret_encoding.error(
                ErrorCode.OAUTH_CLIENT_STORE_UNAVAILABLE,
                "OAuth client store not opened; check vault initialization",
            )
        params: dict[str, Any] = {
            "client_name": client_name,
            "scopes": scopes or ["mcp:read", "mcp:write"],
            "redirect_uris": redirect_uris or [],
            "grant_types": (grant_types if grant_types is not None else ["authorization_code", "refresh_token"]),
        }
        try:
            outcome = self.registry.register_client(params)
        except OauthGrantValidationError as exc:
            return secret_encoding.error(
                ErrorCode.OAUTH_CLIENT_INVALID_NAME,
                str(exc),
            )
        client_id = outcome["client_id"]
        key = oauth_client_secret_key(os.environ.get("SOLET_NAME", "").strip(), client_id)
        try:
            stored = self._secrets.store_impl(key, outcome.pop("client_secret"), [], {})
        except Exception:
            stored = secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, "Could not store OAuth client credential")
        if stored.get("action_status") != ActionStatus.COMPLETED.value:
            try:
                self.registry.revoke_client(client_id)
            except Exception:
                return secret_encoding.error(
                    ErrorCode.ENCRYPTION_FAILED,
                    f"Credential storage and rollback failed for OAuth client {client_id}",
                )
            error = stored.get("error")
            return secret_encoding.error(
                error["code"] if error else ErrorCode.ENCRYPTION_FAILED,
                "Could not store OAuth client credential",
            )
        outcome["client_secret_vault_key"] = key
        return secret_encoding.success(outcome)

    def oauth_client_revoke(
        self,
        client_id: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Revoke an OAuth client and remove its managed vault entry."""
        if self.clients_store is None:
            return secret_encoding.error(
                ErrorCode.OAUTH_CLIENT_STORE_UNAVAILABLE,
                "OAuth client store not opened; check vault initialization",
            )
        if not client_id:
            return secret_encoding.error(
                ErrorCode.OAUTH_CLIENT_INVALID_NAME,
                "client_id must be a non-empty string",
            )
        removed = self.registry.revoke_client(client_id)
        if is_minted_oauth_client_id(client_id):
            key = oauth_client_secret_key(os.environ.get("SOLET_NAME", "").strip(), client_id)
            try:
                deleted = self._secrets.delete_impl(key)
            except Exception:
                return secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, f"Could not remove OAuth client credential {key}")
            if deleted.get("action_status") != ActionStatus.COMPLETED.value:
                return deleted
        return secret_encoding.success(
            {"client_id": client_id, "removed": removed},
        )

    def oauth_client_list(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """List OAuth clients with public metadata only (registry delegation)."""
        if self.clients_store is None:
            return secret_encoding.error(
                ErrorCode.OAUTH_CLIENT_STORE_UNAVAILABLE,
                "OAuth client store not opened; check vault initialization",
            )
        return secret_encoding.success({"clients": self.registry.list_clients()})

    def oauth_client_add_redirect_uri(
        self,
        client_id: str,
        redirect_uri: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Idempotently append a redirect_uri (registry delegation)."""
        if self.clients_store is None:
            return secret_encoding.error(
                ErrorCode.OAUTH_CLIENT_STORE_UNAVAILABLE,
                "OAuth client store not opened; check vault initialization",
            )
        if not client_id:
            return secret_encoding.error(
                ErrorCode.OAUTH_CLIENT_INVALID_NAME,
                "client_id must be a non-empty string",
            )
        if not redirect_uri:
            return secret_encoding.error(
                ErrorCode.OAUTH_CLIENT_INVALID_NAME,
                "redirect_uri must be a non-empty string",
            )
        try:
            return secret_encoding.success(
                self.registry.add_redirect_uri(client_id, redirect_uri),
            )
        except OauthClientNotFoundError:
            return secret_encoding.error(
                ErrorCode.OAUTH_CLIENT_NOT_FOUND,
                f"OAuth client {client_id!r} is not registered",
            )

    def issue_oauth_refresh_token(
        self,
        *,
        client_id: str,
        scopes: builtins.list[str],
        audience: str,
        ttl_seconds: int,
        call_context: CallContext | None = None,
    ) -> str:
        """Mint a fresh cleartext refresh token; thin registry delegation."""
        return self.registry.issue_refresh_token(
            client_id=client_id,
            scopes=scopes,
            audience=audience,
            ttl_seconds=ttl_seconds,
        )

    def consume_oauth_refresh_token(
        self,
        cleartext: str,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any] | None:
        """Single-use consume + rotation; thin registry delegation."""
        return self.registry.consume_refresh_token(cleartext)

    def lookup_oauth_client(
        self,
        client_id: str,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any] | None:
        """Public-metadata lookup by ``client_id``; thin registry delegation.

        Used by ``/authorize`` (RFC 6749 §4.1.1). Returns the projected
        public metadata or ``None`` if the id is unknown. Not a
        ``@platform_process``.
        """
        return self.registry.lookup_client(client_id)

    def record_oauth_client_token_use(
        self,
        client_id: str,
        *,
        client_ip: str = "",
        user_agent: str = "",
        transport: str = "",
        call_context: CallContext | None = None,
    ) -> bool:
        """Record last-use evidence after a successful token issuance.

        Thin registry delegation, called in-process by
        ``/oauth/token`` on every success (initial grant and silent
        refresh alike). Not a ``@platform_process``. Returns True iff
        a client row matched; a miss is logged by the registry and
        never raised, because the token is already issued by then.
        """
        return self.registry.record_token_use(
            client_id,
            client_ip=client_ip,
            user_agent=user_agent,
            transport=transport,
        )

    def verify_oauth_client_credentials(
        self,
        client_id: str,
        client_secret: str,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any] | None:
        """Constant-time secret verify; thin registry delegation.

        Returns the projected public metadata on a successful
        verification, ``None`` if the client_id is unknown OR the
        secret does not hash to the stored value. Not a
        ``@platform_process``; used in-process by ``/oauth/token``
        only.
        """
        return self.registry.verify_client_credentials(
            client_id,
            client_secret,
        )


class _StoreOAuthClientStorage:
    """OAuthClientStorage adapter backed by a state-service Store.

    Used by MacosVaultPlugin (local Postgres). The cloud SM vault
    has a different adapter that mutates the SM bundle dict instead.
    """

    def __init__(self, store: Store) -> None:
        self._store = store

    def get_client(self, client_id: str) -> Mapping[str, Any] | None:
        return self._store.read_one({"client_id": client_id})

    def insert_client(self, record: dict[str, Any]) -> None:
        self._store.insert(record)

    def delete_client(self, client_id: str) -> int:
        return self._store.delete({"client_id": client_id}, soft_delete=False)

    def list_clients(self) -> list[Mapping[str, Any]]:
        return list(self._store.read())

    def update_client_redirect_uris(
        self,
        client_id: str,
        redirect_uris: list[str],
    ) -> bool:
        return bool(
            self._store.update(
                {"client_id": client_id},
                {"redirect_uris": redirect_uris},
            ),
        )

    def record_client_token_use(
        self,
        client_id: str,
        fields: Mapping[str, str],
    ) -> bool:
        return bool(
            self._store.update({"client_id": client_id}, dict(fields)),
        )


class _StoreRefreshTokenStorage:
    """RefreshTokenStorage adapter backed by a state-service Store.

    Shared between both vault plugins because both back the
    refresh-token registry with an identical Postgres table (the
    SM vault keeps refresh tokens local; only the bundle holds
    OAuth client records).
    """

    def __init__(self, store: Store) -> None:
        self._store = store

    def insert_token(self, row: dict[str, Any]) -> None:
        self._store.insert(row)

    def consume_token(self, token_hash: str) -> Mapping[str, Any] | None:
        row = self._store.read_one({"token_hash": token_hash})
        if row is None:
            return None
        # Single-use: delete regardless of expiry so an expired token
        # doesn't accumulate as dead state. The registry checks expiry
        # AFTER consume and returns None for expired claims.
        self._store.delete({"token_hash": token_hash}, soft_delete=False)
        return row
