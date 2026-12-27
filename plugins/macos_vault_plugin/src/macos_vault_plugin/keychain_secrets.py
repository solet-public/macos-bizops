from __future__ import annotations

import builtins
import logging
import os
import secrets
from typing import Any

from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.core.services.call_context import (
    CallContext,
)

from . import secret_encoding
from .constants import (
    PLUGIN_NAME,
    ErrorCode,
)
from .keychain import (
    PerCredentialKeychain,
)


class KeychainSecrets:
    def __init__(self, name: str, keychain: PerCredentialKeychain | None, logger: logging.Logger) -> None:
        self.name = name
        self.keychain = keychain
        self.logger = logger

    def qualify_keychain(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Return bounded evidence that this user's Keychain namespace is readable."""
        del call_context
        if self.keychain is None:
            return secret_encoding.success(
                {
                    "backend": "macos_keychain",
                    "available": False,
                    "current_user_accessible": False,
                }
            )
        try:
            available = self.keychain.is_available()
            if not available:
                return secret_encoding.success(
                    {
                        "backend": "macos_keychain",
                        "available": False,
                        "current_user_accessible": False,
                    }
                )
            self.keychain.list_credentials_under_solet()
        except Exception:
            return secret_encoding.success(
                {
                    "backend": "macos_keychain",
                    "available": True,
                    "current_user_accessible": False,
                }
            )
        return secret_encoding.success(
            {
                "backend": "macos_keychain",
                "available": True,
                "current_user_accessible": True,
            }
        )

    def qualify_round_trip(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Prove the Keychain round trip using a private canary deleted before return."""
        del call_context
        solet = os.environ.get("SOLET_NAME", "").strip()
        if not solet:
            return secret_encoding.success({"stored": False, "retrieved": False, "matched": False, "deleted": False})
        key = f"{solet}.{PLUGIN_NAME}.qualify_round_trip_{secrets.token_hex(16)}"
        value = secrets.token_urlsafe(32)
        stored = False
        retrieved = False
        matched = False
        deleted = False
        try:
            stored = self.store_impl(key, value, [], {}).get("action_status") == ActionStatus.COMPLETED.value
            if stored:
                result = self.retrieve_impl(key)
                retrieved = result.get("action_status") == ActionStatus.COMPLETED.value
                data = result.get("data", {})
                matched = retrieved and data.get("value") == value
        except Exception:
            pass
        finally:
            try:
                result = self.delete_impl(key)
                deleted = result.get("action_status") == ActionStatus.COMPLETED.value
            except Exception:
                deleted = False
        return secret_encoding.success(
            {
                "stored": stored,
                "retrieved": retrieved,
                "matched": matched,
                "deleted": deleted,
            }
        )

    def _parse_scoped_key(self, key: str) -> tuple[str, str] | None:
        """Split a scoped vault key ``<solet>.<plugin>.<credential>`` into ``(plugin_name, credential)``.

        Returns ``None`` when the key isn't in three-segment scoped form.
        Pre-Tier-2-sub-2 callers may still hold flat keys; those take the
        state-service-only path because the per-credential Keychain
        service name needs the plugin segment to scope correctly.
        """
        parts = key.split(".", 2)
        if len(parts) != 3:
            return None
        _solet, plugin_name, credential = parts
        if not plugin_name or not credential:
            return None
        return plugin_name, credential

    def _require_keychain_pair(self, key: str) -> tuple[str, str]:
        """Resolve ``(plugin_name, credential)`` for a scoped key; raise loudly otherwise.

        Substitutes for the old dual-substrate ``_keychain_write_pair``: the
        Keychain is the only substrate now, so absence is an
        unrecoverable readiness failure, not a "fall through to SQL" hint.
        """
        if self.keychain is None:
            raise RuntimeError(
                f"{self.name}: per-credential Keychain substrate not initialized before vault verb dispatched. Check prepare_for_readiness ordering.",
            )
        pair = self._parse_scoped_key(key)
        if pair is None:
            raise ValueError(
                f"{self.name}: key {key!r} is not in scoped form '<solet>.<plugin>.<credential>'. The vault no longer accepts non-scoped keys.",
            )
        return pair

    def store_impl(self, key: str, value: str, tags: builtins.list[str], metadata: dict[str, str]) -> ActionResult:
        """Keychain-only store. ``tags`` / ``metadata`` are not yet persisted (Round 4 kSecAttrGeneric scope)."""
        del tags, metadata  # accepted for interface stability; persisted in Round 4
        pair = self._require_keychain_pair(key)
        if self.keychain is None:  # narrowed for type-checker; _require_keychain_pair already raised
            return secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, "Keychain unavailable")
        if self.keychain.exists_credential(*pair):
            return secret_encoding.error(
                ErrorCode.KEY_EXISTS,
                f"Secret '{key}' already exists. Rename the existing entry, store the replacement under the original name, verify its consumer, then delete the renamed entry.",
            )
        self.keychain.store_credential(pair[0], pair[1], value.encode("utf-8"))
        self.logger.debug("Secret stored: %s", key)
        return secret_encoding.success({"key": key, "version": 1, "message": "Secret stored"})

    def retrieve_impl(self, key: str) -> ActionResult:
        """Keychain-only retrieve. No SQL fallback, no file-bootstrap fallback."""
        pair = self._require_keychain_pair(key)
        if self.keychain is None:
            return secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, "Keychain unavailable")
        value_bytes = self.keychain.retrieve_credential(*pair)
        if value_bytes is None:
            return secret_encoding.not_found(key)
        return secret_encoding.success({"key": key, "value": value_bytes.decode("utf-8")})

    def delete_impl(self, key: str) -> ActionResult:
        """Keychain-only delete."""
        pair = self._require_keychain_pair(key)
        if self.keychain is None:
            return secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, "Keychain unavailable")
        if not self.keychain.exists_credential(*pair):
            return secret_encoding.not_found(key)
        if not self.keychain.delete_credential(*pair) and self.keychain.exists_credential(*pair):
            return secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, f"Could not delete secret '{key}'")
        self.logger.debug("Secret deleted: %s", key)
        return secret_encoding.success({"key": key, "message": "Secret deleted"})

    def exists_impl(self, key: str) -> ActionResult:
        """Keychain-only exists check."""
        pair = self._require_keychain_pair(key)
        if self.keychain is None:
            return secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, "Keychain unavailable")
        return secret_encoding.success(
            {
                "key": key,
                "exists": self.keychain.exists_credential(*pair),
            }
        )

    def list_impl(self, tag: str | None) -> ActionResult:
        """Keychain enumeration via SystemKeychain.list_credentials_under_solet().

        ``tag`` filter currently a no-op because tags+metadata are not
        persisted under the Keychain-only contract until Round 4 adds
        kSecAttrGeneric JSON. Callers passing a tag get an empty result
        until then; this is a known regression vs the SQL substrate's
        tag-indexed list and is documented in
        ``workbench/2026-06-09_p0a_overnight_progress.md``.
        """
        if self.keychain is None:
            return secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, "Keychain unavailable")
        solet = os.environ.get("SOLET_NAME", "").strip()
        if not solet:
            return secret_encoding.error(
                ErrorCode.ENCRYPTION_FAILED,
                "SOLET_NAME env var is required for vault list",
            )
        pairs = self.keychain.list_credentials_under_solet()
        secrets: list[dict[str, Any]] = [
            {
                "key": f"{solet}.{plugin}.{credential}",
                "tags": [],
                "metadata": {},
                "created_at": None,
                "updated_at": None,
                "version": 1,
            }
            for plugin, credential in pairs
        ]
        if tag:
            secrets = [s for s in secrets if tag in s["tags"]]
        return secret_encoding.success({"secrets": secrets, "count": len(secrets)})

    def rename_impl(self, old_key: str, new_key: str) -> ActionResult:
        """Keychain-only rename: read-store-delete sequence on the per-credential surface."""
        if old_key == new_key:
            return secret_encoding.success(
                {
                    "old_key": old_key,
                    "new_key": new_key,
                    "message": "Secret rename is a no-op (old_key == new_key)",
                }
            )
        old_pair = self._require_keychain_pair(old_key)
        new_pair = self._require_keychain_pair(new_key)
        if self.keychain is None:
            return secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, "Keychain unavailable")

        if not self.keychain.exists_credential(*old_pair):
            return secret_encoding.not_found(old_key)
        if self.keychain.exists_credential(*new_pair):
            return secret_encoding.error(
                ErrorCode.KEY_EXISTS,
                f"Target key '{new_key}' already exists. Refusing to overwrite.",
            )

        value_bytes = self.keychain.retrieve_credential(*old_pair)
        if value_bytes is None:
            return secret_encoding.not_found(old_key)
        self.keychain.store_credential(new_pair[0], new_pair[1], value_bytes)
        self.keychain.delete_credential(*old_pair)
        self.logger.debug("Secret renamed: %s -> %s", old_key, new_key)
        return secret_encoding.success(
            {
                "old_key": old_key,
                "new_key": new_key,
                "message": "Secret renamed",
            }
        )

    def rotate_impl(self, key: str, new_value: str) -> ActionResult:
        """Keychain-only rotate: overwrite in place. Version tracking awaits Round 4 kSecAttrGeneric."""
        pair = self._require_keychain_pair(key)
        if self.keychain is None:
            return secret_encoding.error(ErrorCode.ENCRYPTION_FAILED, "Keychain unavailable")
        if not self.keychain.exists_credential(*pair):
            return secret_encoding.not_found(key)
        self.keychain.store_credential(pair[0], pair[1], new_value.encode("utf-8"))
        self.logger.debug("Secret rotated: %s", key)
        return secret_encoding.success(
            {
                "key": key,
                "version": 1,
                "message": "Secret rotated",
            }
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Internal Minting
    #
    # Mints a cryptographically random secret directly inside the vault
    # process and stores it under the named key. The plaintext never
    # leaves the process; the caller only ever sees a fingerprint. Used
    # by first-boot orchestrators that need to seed tokens (admin user
    # token, transport bootstrap tokens, etc.) into a fresh solet
    # without those bytes touching any orchestrator memory or log.
    # ─────────────────────────────────────────────────────────────────────────

    def store_random_impl(
        self,
        key: str,
        byte_length: int,
        tags: builtins.list[str],
        metadata: dict[str, str],
    ) -> ActionResult:
        """Mint ``byte_length`` random bytes, base64-encode, store under ``key``.

        Plaintext lives only on the local frame and inside the encrypted vault
        row at rest. Never returned. The agent / orchestrator that triggered
        this call sees only ``key`` and the one-way ``plaintext_fingerprint``.
        """
        if byte_length < 16:
            return secret_encoding.error(
                ErrorCode.INVALID_BYTE_LENGTH,
                f"byte_length must be >= 16; got {byte_length}",
            )

        raw_bytes = os.urandom(byte_length)
        try:
            value = secret_encoding.b64encode_bytes(raw_bytes)
            fp = secret_encoding.plaintext_fingerprint(value.encode("utf-8"))
            store_result = self.store_impl(key, value, tags, metadata)
        finally:
            del raw_bytes

        if store_result.get("action_status") != ActionStatus.COMPLETED.value:
            return store_result
        return secret_encoding.success(
            {
                "key": key,
                "byte_length": byte_length,
                "plaintext_fingerprint": fp,
                "message": "Random secret minted and stored",
            }
        )

    def store_or_rotate(self, key: str, value: str) -> bool:
        """Persist ``key=value`` via INSERT, falling back to ROTATE on conflict.

        Returns True iff the secret is now stored under the current
        master key.  Used by :meth:`_generate_and_store_keypair` so a
        re-bootstrap after master-key rotation overwrites stale rows
        rather than silently failing on the UNIQUE constraint.
        """
        store_result = self.store_impl(key, value, [], {})
        if store_result.get("action_status") == ActionStatus.COMPLETED.value:
            return True
        # Only auto-rotate on the specific "already exists" path; other
        # failures (encryption error, state-service down) propagate as
        # store failures.
        error: Any = store_result.get("error") or {}
        if error.get("code") != ErrorCode.KEY_EXISTS:
            return False
        rotate_result = self.rotate_impl(key, value)
        return (
            rotate_result.get(
                "action_status",
            )
            == ActionStatus.COMPLETED.value
        )
