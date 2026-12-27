from __future__ import annotations

import logging
import os
import secrets
from collections.abc import Callable
from pathlib import Path

from ananta.core.domain.types import ActionResult
from ananta.core.services.call_context import (
    CallContext,
)

from . import secret_encoding
from .constants import (
    ErrorCode,
    passphrase_env_var,
)
from .crypto import VaultCrypto
from .errors import (
    InvalidPassphraseError,
    MasterKeyNotConfiguredError,
    VaultLockedError,
    VaultMasterKeyMigrationError,
    VaultNotInitializedError,
)
from .key_manager import VaultKeyManager, get_key_manager


class VaultLock:
    def __init__(self, name: str, logger: logging.Logger, read_secret_file: Callable[[str], str | ActionResult]) -> None:
        self.name = name
        self.logger = logger
        self._read_secret_file = read_secret_file
        self._crypto: VaultCrypto | None = None

    # ─────────────────────────────────────────────────────────────────────
    # Startup-compat migrations.
    #
    # Only the keypair migrator survives: it scales to the
    # ``cutover_secret`` per-row atomic-cutover pattern (P0-A) and the
    # SQL substrate it operates on is the only one we still consult
    # during a single boot. The legacy default_vault_plugin → macos_vault_plugin
    # file rename and the file-bootstrap third-substrate were retired
    # under the ``NO backwards-compatibility code`` rule; their helpers
    # were replaced with fail-loud assertions at the call site so any
    # future drift surfaces immediately.
    # ─────────────────────────────────────────────────────────────────────

    @staticmethod
    def _assert_legacy_vault_substrates_absent() -> None:
        """Fail loud if any pre-Tier-3 vault scaffolding lingers on disk.

        Pre-Tier-3 vault scaffolding (``default_vault_plugin`` config
        dir, file-bootstrap ``secrets/*.enc``) is no longer read by any
        runtime path; a non-empty presence means an old solet's
        state leaked in. The vault refuses to boot rather than silently
        ignore the leak.
        """
        app_home = os.environ.get("APP_HOME", "").strip()
        if not app_home:
            return
        legacy_dir = Path(app_home) / "config" / "plugins" / "default_vault_plugin"
        for stray in ("master-key.enc", "passphrase"):
            stray_path = legacy_dir / stray
            if stray_path.exists():
                raise VaultMasterKeyMigrationError(
                    f"legacy vault scaffolding present at {stray_path}; expected default_vault_plugin/ to be empty after Tier 3 rename. Inspect and remove manually.",
                )
        legacy_secrets = legacy_dir / "secrets"
        if legacy_secrets.is_dir() and any(legacy_secrets.glob("*.enc")):
            raise VaultMasterKeyMigrationError(
                f"legacy file-bootstrap secrets present at {legacy_secrets}; expected default_vault_plugin/secrets/ to be empty (file-bootstrap substrate retired). Inspect and remove manually.",
            )

    def get_key_manager(self) -> VaultKeyManager:
        """Get the global VaultKeyManager instance."""
        return get_key_manager()

    def _passphrase_file_path(self) -> Path | None:
        """Return the persistent local passphrase path when APP_HOME is configured."""
        app_home = os.environ.get("APP_HOME")
        if not app_home:
            return None
        return Path(app_home) / "config" / "plugins" / self.name / "passphrase"

    @staticmethod
    def _stage_rotated_passphrase(passphrase_file: Path, new_passphrase: str) -> Path:
        """Create the replacement passphrase file securely before rewrapping.

        ``O_EXCL`` and mode ``0600`` make the temporary file private at birth;
        the caller publishes it with :func:`os.replace` only after the Keychain
        envelope has been successfully rewrapped.
        """
        staged_file = passphrase_file.with_name(
            f".{passphrase_file.name}.rotate-{secrets.token_hex(16)}",
        )
        descriptor = os.open(
            staged_file,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(new_passphrase)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            staged_file.unlink(missing_ok=True)
            raise
        return staged_file

    def get_passphrase(self) -> str | None:
        """Get vault passphrase from environment or file.

        Priority:
        1. Per-solet environment variable ``<SOLET_NAME>_VAULT_PASSPHRASE``
           (e.g. ``EXAMPLE_VAULT_PASSPHRASE``)
        2. Passphrase file at $APP_HOME/config/plugins/macos_vault_plugin/passphrase

        Returns:
            Passphrase string, or None if not available
        """
        # 1. Environment variable (for CI/automated deployments)
        passphrase = os.environ.get(passphrase_env_var())
        if passphrase:
            return passphrase

        # 2. Passphrase file (for local development)
        passphrase_file = self._passphrase_file_path()
        if passphrase_file is not None and passphrase_file.exists():
            return passphrase_file.read_text().strip()

        return None

    def unlock_configured(self, key_manager: VaultKeyManager) -> None:
        from .keychain import get_keychain

        if getattr(get_keychain(), "direct_master_key", False):
            key_manager.unlock()
            return
        passphrase = self.get_passphrase()
        if not passphrase:
            raise VaultLockedError(f"Vault is locked. Set {passphrase_env_var()} or provide passphrase file.")
        key_manager.unlock(passphrase)

    def get_crypto(self) -> VaultCrypto:
        """Return cached :class:`VaultCrypto` after two-tier key-manager unlock."""
        if self._crypto is not None:
            return self._crypto

        key_manager = self.get_key_manager()
        if not key_manager.is_initialized():
            raise MasterKeyNotConfiguredError(f"Vault not initialized. Configure {passphrase_env_var()} or the passphrase file and start the solet.")

        if not key_manager.is_unlocked():
            self.unlock_configured(key_manager)

        self._crypto = key_manager.get_crypto()
        return self._crypto

    def status(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Get vault status - interface method."""
        key_manager = self.get_key_manager()
        status_data = key_manager.get_status()
        return secret_encoding.success(status_data)

    def unlock(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Unlock using the vault’s configured source."""
        try:
            key_manager = self.get_key_manager()
            self.unlock_configured(key_manager)
            self._crypto = None
            return secret_encoding.success({"message": "Vault unlocked", "unlocked": True})
        except VaultNotInitializedError as e:
            return secret_encoding.error(ErrorCode.VAULT_NOT_INITIALIZED, str(e))
        except VaultLockedError as e:
            return secret_encoding.error(ErrorCode.VAULT_LOCKED, str(e))
        except InvalidPassphraseError:
            return secret_encoding.auth_failed("Invalid passphrase")
        except Exception as e:
            self.logger.error(f"Vault unlock failed: {type(e).__name__}")
            return secret_encoding.error(ErrorCode.DECRYPTION_FAILED, "Failed to unlock vault")

    def lock(
        self,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Lock vault - interface method."""
        key_manager = self.get_key_manager()
        key_manager.lock()
        self._crypto = None
        return secret_encoding.success({"message": "Vault locked", "unlocked": False})

    def vault_create_recovery(
        self,
        recovery_passphrase_file: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Wrap the master key under a recovery passphrase read from a private file."""
        recovery_passphrase = self._read_secret_file(recovery_passphrase_file)
        if isinstance(recovery_passphrase, dict):
            return recovery_passphrase
        try:
            key_manager = self.get_key_manager()
            recovery_path = key_manager.create_recovery_key(recovery_passphrase)
            return secret_encoding.success(
                {
                    "message": ("Recovery key created. Store the passphrase securely offline!"),
                    "recovery_key_path": str(recovery_path),
                },
            )
        except VaultLockedError as e:
            return secret_encoding.error(ErrorCode.VAULT_LOCKED, str(e))
        except Exception as e:
            self.logger.error(f"Recovery key creation failed: {type(e).__name__}")
            return secret_encoding.error(
                ErrorCode.ENCRYPTION_FAILED,
                "Recovery key creation failed",
            )

    def vault_rotate_passphrase(
        self,
        new_passphrase_file: str,
        *,
        call_context: CallContext | None = None,
    ) -> ActionResult:
        """Rotate vault passphrase. Operator-only."""
        if os.environ.get(passphrase_env_var()):
            return secret_encoding.error(
                ErrorCode.PASSPHRASE_MISMATCH,
                f"Passphrase rotation is refused while the vault unlocks from {passphrase_env_var()}; update the persistent environment configuration and restart instead.",
            )
        passphrase_file = self._passphrase_file_path()
        if passphrase_file is None or not passphrase_file.exists():
            return secret_encoding.error(
                ErrorCode.PASSPHRASE_MISMATCH,
                "Passphrase rotation requires the persistent passphrase file at $APP_HOME/config/plugins/macos_vault_plugin/passphrase.",
            )
        old_passphrase = self._read_secret_file(str(passphrase_file.absolute()))
        if isinstance(old_passphrase, dict):
            return old_passphrase
        new_passphrase = self._read_secret_file(new_passphrase_file)
        if isinstance(new_passphrase, dict):
            return new_passphrase
        return self._rotate_configured_passphrase(passphrase_file, old_passphrase.lstrip(), new_passphrase.lstrip())

    def _rotate_configured_passphrase(self, passphrase_file: Path, old_passphrase: str, new_passphrase: str) -> ActionResult:
        try:
            staged_file = self._stage_rotated_passphrase(
                passphrase_file,
                new_passphrase,
            )
        except OSError:
            self.logger.error("Passphrase rotation could not stage passphrase file")
            return secret_encoding.error(
                ErrorCode.ENCRYPTION_FAILED,
                "Passphrase rotation could not prepare its persistent file; no rotation was performed.",
            )
        try:
            key_manager = self.get_key_manager()
            key_manager.rotate_passphrase(old_passphrase, new_passphrase)
            try:
                os.replace(staged_file, passphrase_file)
            except OSError:
                key_manager.rotate_passphrase(new_passphrase, old_passphrase)
                raise
            self._crypto = None
            return secret_encoding.success(
                {
                    "message": ("Passphrase rotated successfully. No secrets were re-encrypted."),
                },
            )
        except VaultNotInitializedError as e:
            return secret_encoding.error(ErrorCode.VAULT_NOT_INITIALIZED, str(e))
        except InvalidPassphraseError:
            return secret_encoding.auth_failed("Invalid passphrase")
        except Exception as e:
            self.logger.error(f"Passphrase rotation failed: {type(e).__name__}")
            return secret_encoding.error(
                ErrorCode.ENCRYPTION_FAILED,
                "Passphrase rotation failed",
            )
        finally:
            staged_file.unlink(missing_ok=True)

    def bootstrap_vault(self) -> None:
        from .keychain import get_keychain

        self._assert_legacy_vault_substrates_absent()

        key_manager = self.get_key_manager()
        keychain = get_keychain()

        if getattr(keychain, "direct_master_key", False):
            # Tenant-isolated SM path: no init, no passphrase.
            key_manager.unlock()
            self._crypto = None
            self.logger.info(
                "Vault unlocked via direct-master-key backend (%s)",
                keychain.__class__.__name__,
            )
        else:
            if not key_manager.is_initialized():
                passphrase = self.get_passphrase()
                if not passphrase:
                    raise RuntimeError(f"{self.name}: vault not initialized and no passphrase available. Set {passphrase_env_var()} or create $APP_HOME/config/plugins/{self.name}/passphrase.")
                key_manager.initialize(passphrase)
                self._crypto = None
                self.logger.info("Vault initialized (first boot)")

        try:
            self.get_crypto()
        except VaultLockedError as exc:
            raise RuntimeError(f"{self.name}: vault locked and cannot be unlocked at start; check passphrase / Secrets Manager configuration: {exc}") from exc
