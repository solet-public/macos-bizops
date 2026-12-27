from __future__ import annotations

import logging
from typing import Any

from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.core.services.call_context import (
    CallContext,
)
from ananta.interfaces.state_service_protocol import StateServiceProtocol
from ananta.services.store import Store
from ananta.vault_core import (
    AUDIT_DIRECTION_EXPORT,
    AUDIT_DIRECTION_IMPORT,
    AUDIT_STATUS_ERROR,
    AUDIT_STATUS_SUCCESS,
)
from nacl.exceptions import CryptoError
from nacl.public import PrivateKey, PublicKey, SealedBox

from . import secret_encoding
from .constants import (
    _LEGACY_ENCRYPTION_KEYPAIR_PRIVATE_KEY,
    _LEGACY_ENCRYPTION_KEYPAIR_PUBLIC_KEY,
    ENCRYPTION_KEYPAIR_PRIVATE_KEY,
    ENCRYPTION_KEYPAIR_PUBLIC_KEY,
    X25519_KEY_LENGTH_BYTES,
    ErrorCode,
)
from .errors import (
    VaultKeypairMigrationError,
    VaultLockedError,
)
from .keychain_secrets import KeychainSecrets
from .schema import NAMESPACE as VAULT_NAMESPACE
from .vault_lock import VaultLock


class SecretTransfer:
    def __init__(self, name: str, secrets: KeychainSecrets, lock: VaultLock, audit_store: Store | None, state_service: StateServiceProtocol | None, logger: logging.Logger) -> None:
        self.name = name
        self._secrets = secrets
        self._lock = lock
        self.audit_store = audit_store
        self.state_service = state_service
        self.logger = logger

    # ─────────────────────────────────────────────────────────────────────────
    # Cross-Solet Sealed-Box Secret Transfer
    #
    # libsodium anonymous-sender sealed boxes (X25519). Each solet owns
    # an X25519 identity keypair stored as two regular vault secrets, so the
    # private key never bypasses AES-256-GCM-at-rest. Transfer protocol:
    #
    #   1. recipient.get_public_key()
    #   2. sender.export_encrypted(secret_name, recipient_pubkey)
    #   3. recipient.import_encrypted(name, ciphertext)
    #
    # Returned `plaintext_fingerprint`s on (2) and (3) must match — that is
    # how the agent confirms intact transfer without ever seeing plaintext.
    # ─────────────────────────────────────────────────────────────────────────

    def migrate_legacy_keypair_if_present(self) -> None:
        """Rename pre-Tier-3 self-owned X25519 keypair rows to the new scoped form.

        Runs in ``_bootstrap_vault_and_keypair`` BEFORE
        ``ensure_keypair_internal``. If legacy rows are present but the
        rename fails, raises so the existing ``ensure_keypair_internal``
        never runs — that's how we refuse to silently mint a fresh keypair
        and rotate the solet's cross-solet sealed-box identity.
        """
        self._migrate_legacy_keypair_secret(
            _LEGACY_ENCRYPTION_KEYPAIR_PRIVATE_KEY,
            ENCRYPTION_KEYPAIR_PRIVATE_KEY,
            "private key",
        )
        self._migrate_legacy_keypair_secret(
            _LEGACY_ENCRYPTION_KEYPAIR_PUBLIC_KEY,
            ENCRYPTION_KEYPAIR_PUBLIC_KEY,
            "public key",
        )

    def _migrate_legacy_keypair_secret(
        self,
        old_key: str,
        new_key: str,
        label: str,
    ) -> None:
        """Atomic state-service rename of one keypair row from old to new scoped name."""
        if self._get_by_key(old_key) is None:
            return
        if self._get_by_key(new_key) is not None:
            raise VaultKeypairMigrationError(
                f"detected legacy {label} row {old_key!r} AND new-form row {new_key!r}; ambiguous state, refusing to migrate. Operator must reconcile manually (likely one is stale from an aborted prior migration).",
            )
        state_error = self._state_rename_secret(old_key, new_key)
        if state_error is not None:
            raise VaultKeypairMigrationError(
                f"detected legacy {label} row at {old_key!r} but rename to {new_key!r} failed; REFUSING to mint fresh keypair (would silently rotate sealed-box identity).",
            )
        self.logger.info(
            "Migrated legacy keypair %s: %s -> %s",
            label,
            old_key,
            new_key,
        )

    def _get_by_key(self, secret_key: str) -> dict[str, Any] | None:
        """Get secret record by key."""
        if not self.state_service:
            return None

        result = self.state_service.read_state(
            namespace=VAULT_NAMESPACE,
            query={"table": "secret", "filters": {"secret_key": secret_key}},
        )

        data = result.get("data", {})
        records = data.get("records", [])
        if not isinstance(records, list) or not records:
            return None
        first_row = records[0]
        if not isinstance(first_row, dict):
            return None
        return first_row

    def ensure_encryption_keypair(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Bootstrap the X25519 identity keypair if absent. Idempotent."""
        try:
            self._lock.get_crypto()
        except VaultLockedError as exc:
            return secret_encoding.error(ErrorCode.VAULT_LOCKED, str(exc))

        public_bytes, created = self.ensure_keypair_internal()
        return secret_encoding.success(
            {
                "created": created,
                "public_key": secret_encoding.b64encode_bytes(public_bytes),
            },
        )

    def get_public_key(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Return the local X25519 public key; assumes readiness loaded the keypair."""
        try:
            self._lock.get_crypto()
        except VaultLockedError as exc:
            return secret_encoding.error(ErrorCode.VAULT_LOCKED, str(exc))

        public_bytes = self._get_stored_public_key_bytes()
        if public_bytes is None:
            raise RuntimeError(
                f"{self.name}: encryption keypair not loaded after prepare_for_readiness; call ensure_encryption_keypair explicitly or check startup_sequence ordering.",
            )
        return secret_encoding.success({"public_key": secret_encoding.b64encode_bytes(public_bytes)})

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

        try:
            recipient_pub_bytes = secret_encoding.b64decode_str(recipient_pubkey)
        except ValueError:
            return secret_encoding.error(
                ErrorCode.INVALID_PUBKEY,
                "recipient_pubkey is not valid base64",
            )
        if len(recipient_pub_bytes) != X25519_KEY_LENGTH_BYTES:
            return secret_encoding.error(
                ErrorCode.INVALID_PUBKEY,
                f"recipient_pubkey must decode to {X25519_KEY_LENGTH_BYTES} bytes; got {len(recipient_pub_bytes)}",
            )
        peer_fp = secret_encoding.pubkey_fingerprint(recipient_pub_bytes)

        try:
            self._lock.get_crypto()
        except VaultLockedError as exc:
            return secret_encoding.error(ErrorCode.VAULT_LOCKED, str(exc))

        retrieve_result = self._secrets.retrieve_impl(secret_name)
        if retrieve_result.get("action_status") != ActionStatus.COMPLETED.value:
            return retrieve_result
        plaintext_value = retrieve_result.get("data", {}).get("value")
        if not isinstance(plaintext_value, str):
            self._audit_transfer(
                direction=AUDIT_DIRECTION_EXPORT,
                secret_name=secret_name,
                peer_identifier=recipient_identifier,
                peer_pubkey_fingerprint=peer_fp,
                plaintext_fingerprint="",
                status=AUDIT_STATUS_ERROR,
                error_message="secret_not_found",
            )
            return secret_encoding.error(
                ErrorCode.SECRET_NOT_FOUND,
                f"no secret named {secret_name!r} in vault",
            )

        plaintext_bytes = plaintext_value.encode("utf-8")
        try:
            ciphertext_bytes = SealedBox(PublicKey(recipient_pub_bytes)).encrypt(
                plaintext_bytes,
            )
            plaintext_fp = secret_encoding.plaintext_fingerprint(plaintext_bytes)
        finally:
            del plaintext_bytes  # belt-and-braces; the local frame drops it anyway

        self._audit_transfer(
            direction=AUDIT_DIRECTION_EXPORT,
            secret_name=secret_name,
            peer_identifier=recipient_identifier,
            peer_pubkey_fingerprint=peer_fp,
            plaintext_fingerprint=plaintext_fp,
            status=AUDIT_STATUS_SUCCESS,
            error_message=None,
        )
        return secret_encoding.success(
            {
                "ciphertext": secret_encoding.b64encode_bytes(ciphertext_bytes),
                "plaintext_fingerprint": plaintext_fp,
            },
        )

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

        try:
            self._lock.get_crypto()
        except VaultLockedError as exc:
            return secret_encoding.error(ErrorCode.VAULT_LOCKED, str(exc))

        private_bytes = self._get_stored_private_key_bytes()
        if private_bytes is None:
            raise RuntimeError(
                f"{self.name}: encryption keypair not loaded after prepare_for_readiness; call ensure_encryption_keypair explicitly or check startup_sequence ordering.",
            )
        local_pub_fp = secret_encoding.pubkey_fingerprint(
            self._get_stored_public_key_bytes() or b"",
        )

        try:
            ciphertext_bytes = secret_encoding.b64decode_str(ciphertext)
        except ValueError:
            return secret_encoding.error(
                ErrorCode.INVALID_CIPHERTEXT,
                "ciphertext is not valid base64",
            )

        # Reject the no-overwrite-against-existing case BEFORE decrypting — no
        # reason to bring plaintext into memory only to throw it away. The
        # audit record on this path omits plaintext_fingerprint because the
        # plaintext was never observed.
        existing = self._get_by_key(name)
        if existing and not overwrite:
            self._audit_transfer(
                direction=AUDIT_DIRECTION_IMPORT,
                secret_name=name,
                peer_identifier=sender_identifier,
                peer_pubkey_fingerprint=local_pub_fp,
                plaintext_fingerprint="",
                status=AUDIT_STATUS_ERROR,
                error_message="secret_already_exists",
            )
            del private_bytes
            return secret_encoding.error(
                ErrorCode.SECRET_ALREADY_EXISTS,
                f"secret {name!r} already exists; pass overwrite=true to replace",
            )

        try:
            plaintext_bytes = SealedBox(PrivateKey(private_bytes)).decrypt(
                ciphertext_bytes,
            )
        except CryptoError:
            self._audit_transfer(
                direction=AUDIT_DIRECTION_IMPORT,
                secret_name=name,
                peer_identifier=sender_identifier,
                peer_pubkey_fingerprint=local_pub_fp,
                plaintext_fingerprint="",
                status=AUDIT_STATUS_ERROR,
                error_message="decrypt_failed",
            )
            return secret_encoding.error(
                ErrorCode.DECRYPT_FAILED,
                "sealed-box decryption failed (wrong recipient or corrupted ciphertext)",
            )
        finally:
            del private_bytes

        try:
            plaintext_str = plaintext_bytes.decode("utf-8")
            store_result = self._secrets.rotate_impl(name, plaintext_str) if existing else self._secrets.store_impl(name, plaintext_str, [], {})
            plaintext_fp = secret_encoding.plaintext_fingerprint(plaintext_bytes)
        finally:
            del plaintext_bytes

        if store_result.get("action_status") != ActionStatus.COMPLETED.value:
            self._audit_transfer(
                direction=AUDIT_DIRECTION_IMPORT,
                secret_name=name,
                peer_identifier=sender_identifier,
                peer_pubkey_fingerprint=local_pub_fp,
                plaintext_fingerprint=plaintext_fp,
                status=AUDIT_STATUS_ERROR,
                error_message="storage_failed",
            )
            return store_result

        self._audit_transfer(
            direction=AUDIT_DIRECTION_IMPORT,
            secret_name=name,
            peer_identifier=sender_identifier,
            peer_pubkey_fingerprint=local_pub_fp,
            plaintext_fingerprint=plaintext_fp,
            status=AUDIT_STATUS_SUCCESS,
            error_message=None,
        )
        return secret_encoding.success({"ok": True, "plaintext_fingerprint": plaintext_fp})

    def _state_rename_secret(self, old_key: str, new_key: str) -> ActionResult | None:
        """State-service-side atomic rename — keypair migrator's only client.

        Preserved (NOT a runtime fallback) because the startup
        keypair migration pattern at _migrate_legacy_keypair_secret needs
        to rename pre-Tier-3 legacy keypair rows from
        ``<solet>.default_vault_plugin.identity__encryption_*_key`` to
        ``<solet>.macos_vault_plugin.identity__encryption_*_key`` if the
        legacy rows still exist on any solet. On this solet
        the rename completed via Phase 1 of the P0-A data migration —
        this method is a no-op-in-practice but stays load-bearing for
        first-cold-boot of any future solet that's still on the
        legacy substrate.
        """
        if not self.state_service:
            return secret_encoding.error(
                ErrorCode.ENCRYPTION_FAILED,
                "State service not available",
            )
        result = self.state_service.update_state(
            namespace=VAULT_NAMESPACE,
            query={"table": "secret", "filters": {"secret_key": old_key}},
            updates={"secret_key": new_key, "updated_at": secret_encoding.now()},
        )
        if result.get("action_status") != "completed":
            return secret_encoding.error(
                ErrorCode.ENCRYPTION_FAILED,
                "Failed to rename secret in state service",
            )
        return None

    def _audit_transfer(
        self,
        *,
        direction: str,
        secret_name: str,
        peer_identifier: str | None,
        peer_pubkey_fingerprint: str,
        plaintext_fingerprint: str,
        status: str,
        error_message: str | None,
    ) -> None:
        """Append one row to the secret_transfer_audit Store.

        Never writes plaintext or ciphertext — only the fingerprints,
        peer identifier (free-text label, not the pubkey), and outcome.
        Standard ``id``/``created_at``/``updated_at`` columns are
        auto-filled by the Store backend.

        The Store is opened in ``prepare_for_readiness``; reaching this
        method before then is a programming error and raises
        ``RuntimeError``.
        """
        if self.audit_store is None:
            raise RuntimeError(f"{self.name}: _audit_transfer called before prepare_for_readiness opened _audit_store")
        self.audit_store.insert(
            {
                "direction": direction,
                "secret_name": secret_name,
                "peer_identifier": peer_identifier,
                "peer_pubkey_fingerprint": peer_pubkey_fingerprint,
                "plaintext_fingerprint": plaintext_fingerprint,
                "status": status,
                "error_message": error_message,
            }
        )

    def _get_stored_public_key_bytes(self) -> bytes | None:
        """Return the locally-stored X25519 public key, or None if absent."""
        result = self._secrets.retrieve_impl(ENCRYPTION_KEYPAIR_PUBLIC_KEY)
        value = result.get("data", {}).get("value")
        if not isinstance(value, str):
            return None
        return secret_encoding.b64decode_str(value)

    def _get_stored_private_key_bytes(self) -> bytes | None:
        """Return the locally-stored X25519 private key, or None if absent.

        Caller MUST treat the returned bytes as a local variable only — never
        assign to ``self`` and never include in returned dicts or log fields.
        """
        result = self._secrets.retrieve_impl(ENCRYPTION_KEYPAIR_PRIVATE_KEY)
        value = result.get("data", {}).get("value")
        if not isinstance(value, str):
            return None
        return secret_encoding.b64decode_str(value)

    def _generate_and_store_keypair(self) -> bytes:
        """Generate a fresh X25519 keypair, store both halves, return public bytes.

        Private and public both go through the existing AES-256-GCM-at-rest
        store path — the private key is never written to a plugin attribute
        and goes out of scope at function exit.

        When the secret rows already exist from a prior boot (e.g., the
        master-key wrap file was lost and ``_get_stored_*_key_bytes``
        couldn't decrypt the existing values, so the caller is
        regenerating), fall through to ``_rotate_impl`` to replace the
        rows in place.  Without this, the UNIQUE constraint on
        ``secret_key`` causes the INSERT to fail silently, the new
        keypair never lands in the database, and every subsequent
        ``get_public_key`` call regenerates another doomed in-memory
        keypair.
        """
        sk = PrivateKey.generate()
        private_bytes = bytes(sk)
        public_bytes = bytes(sk.public_key)

        if not self._secrets.store_or_rotate(
            ENCRYPTION_KEYPAIR_PRIVATE_KEY,
            secret_encoding.b64encode_bytes(private_bytes),
        ):
            return public_bytes  # caller surfaces store failure; refuse to lose pub
        self._secrets.store_or_rotate(
            ENCRYPTION_KEYPAIR_PUBLIC_KEY,
            secret_encoding.b64encode_bytes(public_bytes),
        )
        return public_bytes

    def ensure_keypair_internal(self) -> tuple[bytes, bool]:
        """Idempotent keypair bootstrap. Returns (public_bytes, created).

        Used by the public ``ensure_encryption_keypair`` action and as the
        lazy-init helper inside ``get_public_key`` / ``import_encrypted`` so
        callers do not have to remember to bootstrap first.
        """
        existing = self._get_stored_public_key_bytes()
        if existing is not None:
            return existing, False
        public_bytes = self._generate_and_store_keypair()
        return public_bytes, True
