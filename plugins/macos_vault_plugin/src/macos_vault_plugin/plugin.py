"""Default Vault Plugin - Secure credential storage with AES-256-GCM encryption.

Security:
- Two-tier key management: passphrase -> KEK -> Master Key
- AES-256-GCM authenticated encryption
- PBKDF2 key derivation (1.2M iterations)
- Per-secret unique salt and nonce
- Passphrase rotation without re-encrypting secrets
- NEVER logs plaintext secrets or keys
"""

from __future__ import annotations

import builtins
import logging
from typing import Any, cast

from ananta.core.config.config_provider import ConfigProvider
from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_base import PluginBase
from ananta.core.services.call_context import (
    CallContext,
    VaultAccessDeniedError,  # noqa: F401  # pyright: ignore[reportUnusedImport]
    VaultKeyMalformedError,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)
from ananta.interfaces.state_service_protocol import StateServiceProtocol
from ananta.interfaces.vault_qualification_interface import VaultQualificationInterface
from ananta.interfaces.vault_service_interface import VaultServiceInterface
from ananta.logging_setup import configure_plugin_logging
from ananta.services.store import open_store
from ananta.services.vault_service.enforcement import (
    enforce_namespace,
    requires_operator_principal,
    serialized_vault_operation,
)
from ananta.services.vault_service.interfaces.public import (
    VaultQualificationAPI,
    VaultServiceAPI,
)
from ananta.types.schema_types import SchemaDefinition
from ananta.vault_core import (
    VaultOAuthRegistry,
    get_audit_schema,
)

from .constants import (
    ENCRYPTION_KEYPAIR_PRIVATE_KEY,
    ENCRYPTION_KEYPAIR_PUBLIC_KEY,
    PLUGIN_NAME,
    passphrase_env_var,
)
from .keychain import (
    SystemKeychain,
)
from .keychain_secrets import KeychainSecrets
from .oauth_clients import OAuthClients
from .schema import NAMESPACE as VAULT_NAMESPACE
from .schema import (
    get_oauth_client_schema,
    get_oauth_refresh_token_schema,
)
from .secret_sources import SecretSources
from .secret_transfer import SecretTransfer
from .vault_lock import VaultLock


class MacosVaultPlugin(
    PluginBase,
    VaultServiceInterface,
    VaultQualificationInterface,
    VaultServiceAPI,
    VaultQualificationAPI,
):
    """Secure credential storage with AES-256-GCM encryption.

    Implements both the runtime service interface (VaultServiceInterface, returning
    ActionResult dicts) and the AI-discoverable interface (VaultServiceAPI, used
    for process registry indexing). Both contracts have the same method names and
    are satisfied by a single concrete implementation that returns ActionResult
    (which is a dict[str, Any]-compatible TypedDict).
    """

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.name = PLUGIN_NAME
        self.config = config or {}
        self.logger: logging.Logger = logging.getLogger(self.name)

        self.config_provider: ConfigProvider | None = None

        # Injected dependencies
        self.state_service: StateServiceProtocol | None = None

        # Per-credential OS Keychain substrate (W-VAULT-LOCAL-KEYCHAIN
        # Tier 3, 2026-06-07). Initialized HERE in ``__init__`` so the
        # substrate is reachable as soon as the plugin instance exists —
        # specifically, before any consumer plugin's launch-key gate
        # fires ``vault_service.exists(...)`` through the
        # ``VaultServiceProxy`` (the proxy holds the instance reference
        # from plugin discovery, not from readiness). This is B-fix-1
        # from the 2026-06-08 wholesale re-eval memo §6.6; ER-13's
        # B-fix-2 (substrate-provider startup-ordering mechanism) is
        # the eventual architectural fix. Tests inject a ``FakeKeychain``
        # by overwriting ``self._secrets.keychain`` after construction.
        self._secrets = KeychainSecrets(self.name, None, self.logger)
        self._init_per_credential_keychain()
        self._sources = SecretSources(self._secrets)
        self._lock = VaultLock(self.name, self.logger, self._sources.read_secret_file)
        # Postgres-backed Store over the secret_transfer_audit table; opened
        # in prepare_for_readiness once state_service is resolved. The
        # _audit_transfer helper writes one row per export/import call,
        # success or failure.
        # Postgres-backed Store over the oauth_client table; opened in
        # prepare_for_readiness alongside the audit store.  Backs the
        # ``oauth_client_register / _revoke / _list`` processes and the
        # in-process ``verify_oauth_client_credentials`` helper that the
        # Streamable HTTP MCP transport's ``/oauth/token`` endpoint uses.
        # Postgres-backed Store over the oauth_refresh_token table.
        # Single-use rotation: each consume deletes the row and the
        # caller (OAuth router) mints a fresh row alongside the new
        # access token, per OAuth 2.1 §4.3.1.

        self._transfer = SecretTransfer(self.name, self._secrets, self._lock, None, self.state_service, self.logger)
        self._oauth = OAuthClients(self._secrets, None, None, self.logger)

    # ------------------------------------------------------------------
    # VaultKeysProvider — W-PLUGIN-LAUNCH-KEYS (P0 Tier 2 sub-1, 2026-06-07)
    # ------------------------------------------------------------------

    def get_required_vault_keys(self) -> list[str]:
        """Self-owned X25519 keypair is LAZY-CREATED, not required.

        ``ensure_encryption_keypair`` mints the identity keypair on
        first bootstrap (operator-initiated for the local profile, or
        spawned by the bridge HTTP server during cross-solet
        sealed-box transfer setup). The plugin must load with no
        keypair row present so the bootstrap helper can mint it.
        Returns empty list per W-CLASSIFY §A.2.3 + brief §3.6.
        """
        return []

    def get_declared_vault_keys(self) -> list[str]:
        """Self-owned vault keys this plugin reads or writes.

        Tier 1 W-ADDRESS-BOOK-RENAME migrated the keypair constants to
        scoped form per W-CLASSIFY §A.2.3. Tier 3 W-VAULT-LOCAL-KEYCHAIN
        further migrated the plugin segment to ``macos_vault_plugin``
        (constants at ``constants.py:92-97``: ``<solet>.macos_vault_plugin.identity__encryption_(private|public)_key``).
        Legacy rows under ``<solet>.default_vault_plugin.identity__encryption_*``
        are renamed at startup by ``SecretTransfer.migrate_legacy_keypair_if_present``
        BEFORE ``SecretTransfer.ensure_keypair_internal`` runs, so the W-INT Cycle 2
        static gate sees only the new scoped names in
        ``KeychainSecrets.retrieve_impl(ENCRYPTION_KEYPAIR_*)`` call sites.
        """
        return [ENCRYPTION_KEYPAIR_PRIVATE_KEY, ENCRYPTION_KEYPAIR_PUBLIC_KEY]

    def get_schema_definitions(self) -> list[SchemaDefinition]:
        """Return schema definitions for the vault tables.

        Tables: default_vault_plugin__secret, default_vault_plugin__audit,
        default_vault_plugin__oauth_client, default_vault_plugin__oauth_refresh_token.
        The audit schema is shared with vault_core; this plugin owns its instance.
        """
        from .schema import get_vault_schema

        return [
            get_vault_schema(),
            SchemaDefinition(
                namespace=VAULT_NAMESPACE,
                tables={"audit": get_audit_schema()},
            ),
        ]

    def prepare_for_readiness(self) -> None:
        """Initialize plugin. Fail-fast if dependencies unavailable.

        Uses Service Registry pattern: plugin REQUESTS services from orchestrator.
        See: ananta_build/2025-12-06_service_binding_architecture.md
        """
        if not self.orchestrator_ref:
            raise RuntimeError(f"{self.name}: orchestrator_ref not injected")

        APP_HOME = getattr(self.orchestrator_ref, "APP_HOME", None)
        if not APP_HOME:
            raise RuntimeError(f"{self.name}: Application directory not configured - plugin cannot initialize")

        self.config_provider = ConfigProvider(self.name, self.config or {})
        self.logger = configure_plugin_logging(APP_HOME, self.name, self.config_provider)
        self._secrets.logger = self.logger
        self._lock.logger = self.logger
        self._transfer.logger = self.logger
        self._oauth.logger = self.logger
        self.logger.debug(f"Initializing {self.name}")

        # Request state_service - plugin decides it needs this
        self.state_service = cast(StateServiceProtocol | None, self.orchestrator_ref.get_service("state_service"))
        if self.state_service is None:
            raise RuntimeError(f"{self.name}: state_service not available")
        self._transfer.state_service = self.state_service
        self.logger.debug("state_service acquired from orchestrator")

        # Open the Postgres-backed Store for the secret_transfer_audit table.
        # The Postgres backend self-registers on import; we touch the module
        # explicitly so the backend is registered no matter what plugin
        # load order the runtime picked.
        from macos_vault_plugin.postgres_backend import (  # noqa: PLC0415
            store as _pg_store_module,
        )

        _ = _pg_store_module
        self._transfer.audit_store = open_store(
            get_audit_schema(),
            namespace=VAULT_NAMESPACE,
            backend="postgres",
            state_service=self.state_service,
        )
        self._oauth.clients_store = open_store(
            get_oauth_client_schema(),
            namespace=VAULT_NAMESPACE,
            backend="postgres",
            state_service=self.state_service,
        )
        self._oauth.refresh_tokens_store = open_store(
            get_oauth_refresh_token_schema(),
            namespace=VAULT_NAMESPACE,
            backend="postgres",
            state_service=self.state_service,
        )
        self._oauth.prepare_registry()

        # Per-credential Keychain substrate is initialized in ``__init__``
        # (B-fix-1, see __init__ comment) so it's reachable before any
        # consumer plugin's launch-key gate fires.

        # First-boot bootstrap. Initializes the vault if absent (needs a
        # passphrase from env or file), then materializes the X25519
        # identity keypair so every external caller can rely on
        # ``get_public_key`` returning a stable value from the first
        # request after startup. Fail-fast: no fallback paths.
        self._bootstrap_vault_and_keypair()

    def _init_per_credential_keychain(self) -> None:
        """Construct the per-credential :class:`SystemKeychain` for runtime use.

        Called from :meth:`__init__` so the substrate is reachable
        before any consumer's launch-key gate fires (B-fix-1, see
        ``__init__`` comment). Fail-soft on Keychain unavailability:
        ``self._secrets.keychain`` stays ``None`` and any runtime verb that
        reaches ``KeychainSecrets._require_keychain_pair`` raises with a clear
        ordering hint. Tests inject a ``FakeKeychain`` by overwriting
        ``self._secrets.keychain`` after construction.
        """
        candidate = SystemKeychain()
        if candidate.is_available():
            self._secrets.keychain = candidate
            self.logger.debug("Per-credential Keychain substrate ACTIVE")
        else:
            self.logger.warning(
                "Per-credential Keychain substrate INACTIVE — runtime vault verbs will raise. Local profile requires macOS Keychain per [[solet-locality]].",
            )

    def _bootstrap_vault_and_keypair(self) -> None:
        """Initialize the vault on first boot, then ensure the X25519 keypair.

        Runs once from ``prepare_for_readiness`` — explicit start-time
        bootstrap, not a lazy ``ensure`` scattered through action methods.

        Two boot paths depending on the active keychain backend:

        1. **Direct master key** (Secrets Manager / tenant-isolated cloud).
           The active keychain backend reports ``direct_master_key=True``
           (e.g. ``secrets_manager_vault_plugin``); the 32-byte master
           key is pre-provisioned out of band. No passphrase, no init
           call, no first-boot creation path — the plugin only unlocks.

        2. **Passphrase-wrapped master key** (local docker-compose /
           dev box). First boot generates a master key, wraps it with a
           passphrase, and writes the envelope to the file/system
           keychain. Subsequent boots unlock with the same passphrase.

        W-VAULT-LOCAL-KEYCHAIN Tier 3 startup-compat migrations run FIRST,
        before any key_manager call: the master-key file moves from the
        old ``default_vault_plugin`` directory to ``macos_vault_plugin``,
        and (after crypto is unlocked) the self-owned keypair rows are
        renamed from the legacy scoped form to the new scoped form. Both
        refuse to mint fresh on failure — a silent fresh-mint would lose
        the solet's encrypted state (master-key) or sealed-box
        identity (keypair).
        """
        self._lock.bootstrap_vault()
        self._transfer.migrate_legacy_keypair_if_present()
        _, created = self._transfer.ensure_keypair_internal()
        self.logger.info(
            "Encryption keypair %s",
            "created (first boot)" if created else "already present",
        )

    # _ensure_schema retired 2026-06-09 (P0-A Round 5) — the no-op lazy
    # flag-setter was vestigial; schema tables are created during the
    # platform's startup sequence via ``get_schema_definitions()`` before
    # any actions execute, so callers in this file had no work to gate.

    # NOTE: set_state_service() REMOVED (2025-12-06)
    # Plugin now requests state_service in prepare_for_readiness() via orchestrator.get_service()
    # See: ananta_build/2025-12-06_service_binding_architecture.md

    @property
    def service_interfaces(self) -> tuple[type, ...]:
        """Declare that this plugin implements VaultServiceInterface.

        As a ServiceProvider, the vault is:
        - Registered under service_interface:: namespace instead of plugin::
        - Validated at load time to ensure it inherits from VaultServiceInterface
        - Accessed via service_interface::vault_service::* process keys
        """
        return (VaultServiceInterface, VaultQualificationInterface)

    @property
    def supported_interface_versions(self) -> dict[type, str]:
        return {
            VaultServiceInterface: VaultServiceInterface.INTERFACE_VERSION,
            VaultQualificationInterface: VaultQualificationInterface.INTERFACE_VERSION,
        }

    def get_config_schema(self) -> dict[str, object]:
        """Declare configuration schema for the vault plugin.

        Returns JSON Schema for setup flow to generate UI/prompts.
        """
        return {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "title": "Default Vault Plugin",
            "description": "Secure credential storage with AES-256-GCM encryption and two-tier key management",
            "type": "object",
            "required": [],
            "properties": {
                "passphrase": {
                    "type": "string",
                    "title": "Vault Passphrase",
                    "description": f"Passphrase for unlocking the vault. Can also be set via the per-solet environment variable {passphrase_env_var()} or passphrase file at $APP_HOME/config/plugins/macos_vault_plugin/passphrase",
                    "x-secret": True,
                    "x-group": "security",
                    "x-order": 1,
                },
            },
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Interface Methods (direct calls)
    # ─────────────────────────────────────────────────────────────────────────

    def store(
        self,
        key: str,
        value: str,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Store secret - interface method."""
        enforce_namespace(key, call_context)
        return self._secrets.store_impl(key, value, tags or [], metadata or {})

    def retrieve(
        self,
        key: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Retrieve secret - interface method."""
        enforce_namespace(key, call_context)
        return self._secrets.retrieve_impl(key)

    def read_external_keychain(self, service: str, *, call_context: CallContext | None = None) -> str | None:
        """Read the Claude CLI item for the caller bound to cloud backfill."""
        return self._sources.read_external_keychain(service, call_context=call_context)

    def delete(
        self,
        key: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Delete secret - interface method."""
        enforce_namespace(key, call_context)
        return self._secrets.delete_impl(key)

    def list(
        self,
        tag: str | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """List secrets - interface method."""
        return self._secrets.list_impl(tag)

    def exists(
        self,
        key: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Check if secret exists - interface method."""
        enforce_namespace(key, call_context)
        return self._secrets.exists_impl(key)

    def qualify_keychain(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Return bounded evidence that this user's Keychain namespace is readable."""
        return self._secrets.qualify_keychain(call_context=call_context)

    def qualify_round_trip(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Prove the Keychain round trip using a private canary deleted before return."""
        return self._secrets.qualify_round_trip(call_context=call_context)

    def rotate(
        self,
        key: str,
        new_value: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Rotate secret - interface method."""
        enforce_namespace(key, call_context)
        return self._secrets.rotate_impl(key, new_value)

    @requires_operator_principal
    def rename(
        self,
        old_key: str,
        new_key: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Rename secret server-side - interface method.

        W-PLUGIN-LAUNCH-KEYS sub-1 (Q1 unblock): canonical no-leak path
        for flat-to-scoped vault-key migrations. Reads the encrypted
        row under old_key, rewrites the secret_key column to new_key
        atomically via state_service.update_state, preserving the
        ciphertext + version + tags + metadata. Plaintext never leaves
        the vault process. Operator-only enforcement activated in
        W-VAULT-CALLER-ENFORCE sub-2 via @requires_operator_principal.
        """
        enforce_namespace(old_key, call_context)
        enforce_namespace(new_key, call_context)
        return self._secrets.rename_impl(old_key, new_key)

    def store_random(
        self,
        key: str,
        byte_length: int = 32,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Mint a random secret and store it - interface method."""
        enforce_namespace(key, call_context)
        return self._secrets.store_random_impl(key, byte_length, tags or [], metadata or {})

    def status(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Get vault status - interface method."""
        return self._lock.status(call_context=call_context)

    @requires_operator_principal
    def unlock(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Unlock using the vault’s configured source."""
        return self._lock.unlock(call_context=call_context)

    @requires_operator_principal
    def lock(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Lock vault - interface method."""
        return self._lock.lock(call_context=call_context)

    # ─────────────────────────────────────────────────────────────────────────
    # Vault admin (operator-only; promoted from plugin-process scope by
    # W-VAULT-CALLER-ENFORCE sub-2 — master plan §1.3:
    # service_interface::vault_service::* is the ONLY entry surface).
    # ─────────────────────────────────────────────────────────────────────────

    @requires_operator_principal
    def vault_create_recovery(
        self,
        recovery_passphrase_file: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Wrap the master key under a recovery passphrase read from a private file."""
        return self._lock.vault_create_recovery(recovery_passphrase_file, call_context=call_context)

    @requires_operator_principal
    def vault_rotate_passphrase(
        self,
        new_passphrase_file: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Rotate vault passphrase. Operator-only."""
        return self._lock.vault_rotate_passphrase(new_passphrase_file, call_context=call_context)

    # ─────────────────────────────────────────────────────────────────────────
    # Sealed-box + OAuth interface methods — match VaultServiceAPI abstract
    # signatures. W-VAULT-CALLER-ENFORCE sub-2: bodies lifted from the
    # deleted @platform_process *_action wrappers; @requires_operator_principal
    # gates the operator-only verbs (lockstep with
    # vault_service_proxy.OPERATOR_ONLY_METHODS).
    # ─────────────────────────────────────────────────────────────────────────

    @requires_operator_principal
    def ensure_encryption_keypair(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Bootstrap the X25519 identity keypair if absent. Idempotent."""
        return self._transfer.ensure_encryption_keypair(call_context=call_context)

    @requires_operator_principal
    def get_public_key(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Return the local X25519 public key; assumes readiness loaded the keypair."""
        return self._transfer.get_public_key(call_context=call_context)

    @requires_operator_principal
    def export_encrypted(
        self,
        secret_name: str,
        recipient_pubkey: str,
        recipient_identifier: str | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Seal a local secret for a recipient's X25519 public key.

        The plaintext is fetched from the local vault, encrypted with the
        recipient's pubkey, and the plaintext goes out of scope at function
        exit. Returns ciphertext + plaintext fingerprint only.
        """
        return self._transfer.export_encrypted(secret_name, recipient_pubkey, recipient_identifier, call_context=call_context)

    @requires_operator_principal
    def import_encrypted(
        self,
        name: str,
        ciphertext: str,
        sender_identifier: str | None = None,
        overwrite: bool = False,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Decrypt a sealed-box payload and store the plaintext in the local vault.

        The plaintext is decrypted, stored via the existing AES-256-GCM-at-rest
        path, and goes out of scope at function exit. Returns `{ok, fingerprint}`
        only — the plaintext is never returned.
        """
        return self._transfer.import_encrypted(name, ciphertext, sender_identifier, overwrite, call_context=call_context)

    @requires_operator_principal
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
        return self._oauth.oauth_client_register(client_name, scopes, redirect_uris, grant_types, call_context=call_context)

    @requires_operator_principal
    def oauth_client_revoke(
        self,
        client_id: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Revoke an OAuth client and remove its managed vault entry."""
        return self._oauth.oauth_client_revoke(client_id, call_context=call_context)

    @requires_operator_principal
    def oauth_client_list(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """List OAuth clients with public metadata only (registry delegation)."""
        return self._oauth.oauth_client_list(call_context=call_context)

    @requires_operator_principal
    def oauth_client_add_redirect_uri(
        self,
        client_id: str,
        redirect_uri: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Idempotently append a redirect_uri (registry delegation)."""
        return self._oauth.oauth_client_add_redirect_uri(client_id, redirect_uri, call_context=call_context)

    @property
    def _oauth_registry(self) -> VaultOAuthRegistry:
        return self._oauth.registry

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
        return self._oauth.issue_oauth_refresh_token(client_id=client_id, scopes=scopes, audience=audience, ttl_seconds=ttl_seconds, call_context=call_context)

    def consume_oauth_refresh_token(
        self,
        cleartext: str,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any] | None:
        """Single-use consume + rotation; thin registry delegation."""
        return self._oauth.consume_oauth_refresh_token(cleartext, call_context=call_context)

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
        return self._oauth.lookup_oauth_client(client_id, call_context=call_context)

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
        return self._oauth.record_oauth_client_token_use(client_id, client_ip=client_ip, user_agent=user_agent, transport=transport, call_context=call_context)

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
        return self._oauth.verify_oauth_client_credentials(client_id, client_secret, call_context=call_context)

    # ─────────────────────────────────────────────────────────────────────────
    # Credential Ingestion (interface methods)
    #
    # Each method resolves a value from a local source the agent named, then
    # delegates to KeychainSecrets.store_impl. The plaintext never leaves the platform process.
    # ─────────────────────────────────────────────────────────────────────────

    @requires_operator_principal
    def store_from_env(
        self,
        key: str,
        env_var: str,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Read a value from an env var and store it - interface method."""
        enforce_namespace(key, call_context)
        return self._sources.store_from_env_impl(key, env_var, tags or [], metadata or {})

    @requires_operator_principal
    def store_from_file(
        self,
        key: str,
        file_path: str,
        strip: bool = True,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Read a value from a file and store it - interface method."""
        enforce_namespace(key, call_context)
        return self._sources.store_from_file_impl(key, file_path, strip, tags or [], metadata or {})

    @requires_operator_principal
    def store_from_kv_file(
        self,
        key: str,
        file_path: str,
        field: str,
        format: str | None = None,
        strip: bool = True,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Read a named field from a kv file and store it - interface method."""
        enforce_namespace(key, call_context)
        return self._sources.store_from_kv_file_impl(key, file_path, field, format, strip, tags or [], metadata or {})

    @requires_operator_principal
    def store_from_keychain(
        self,
        key: str,
        service: str,
        account: str | None = None,
        keychain: str | None = None,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Read a value from the OS keychain and store it - interface method."""
        enforce_namespace(key, call_context)
        return self._sources.store_from_keychain_impl(key, service, account, keychain, tags or [], metadata or {})


# One shared whole-operation guard, including direct S1 migration calls and
# bounded OAuth mutations. No method admits a worker or changes its result.
# Reentrant composition (metadata/use -> exists/list/status/retrieve) keeps the
# same guard; only ActionProcessor's explicit registered selection makes jobs.
_SERIAL_VAULT_OPERATIONS = frozenset(
    {
        "store",
        "retrieve",
        "read_external_keychain",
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
        "store_from_env",
        "store_from_file",
        "store_from_kv_file",
        "store_from_keychain",
        "ensure_encryption_keypair",
        "get_public_key",
        "export_encrypted",
        "import_encrypted",
        "vault_create_recovery",
        "vault_rotate_passphrase",
        "qualify_keychain",
        "qualify_round_trip",
        "lookup_oauth_client",
        "verify_oauth_client_credentials",
        "issue_oauth_refresh_token",
        "consume_oauth_refresh_token",
        "record_oauth_client_token_use",
    }
)
for _operation_name in _SERIAL_VAULT_OPERATIONS:
    setattr(MacosVaultPlugin, _operation_name, serialized_vault_operation(getattr(MacosVaultPlugin, _operation_name)))
