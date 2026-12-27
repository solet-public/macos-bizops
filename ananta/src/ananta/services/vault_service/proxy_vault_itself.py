"""Caller-bound forwarding of the functions on the vault itself."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ananta.core.domain.types import ActionResult
from ananta.core.services.call_context import CallContext

if TYPE_CHECKING:  # pragma: no cover — typing only
    from ananta.interfaces.vault_service_interface import VaultServiceInterface


class VaultItselfProxy:
    """Caller-bound forwarding of the functions on the vault itself."""

    _vault_service: VaultServiceInterface
    _call_context: CallContext

    # ─────────────────────────────────────────────────────────────────────
    # Layer 1 — VaultServiceInterface (runtime ABC)
    # ─────────────────────────────────────────────────────────────────────

    def status(self) -> ActionResult:
        return self._vault_service.status(call_context=self._call_context)

    def unlock(self) -> ActionResult:
        return self._vault_service.unlock(
            call_context=self._call_context,
        )

    def lock(self) -> ActionResult:
        return self._vault_service.lock(call_context=self._call_context)

    # ─────────────────────────────────────────────────────────────────────
    # Layer 2 — VaultServiceAPI public surface
    # ─────────────────────────────────────────────────────────────────────

    def ensure_encryption_keypair(self) -> ActionResult:
        return self._vault_service.ensure_encryption_keypair(
            call_context=self._call_context,
        )

    def get_public_key(self) -> ActionResult:
        return self._vault_service.get_public_key(
            call_context=self._call_context,
        )

    def export_encrypted(
        self,
        secret_name: str,
        recipient_pubkey: str,
        recipient_identifier: str | None = None,
    ) -> ActionResult:
        return self._vault_service.export_encrypted(
            secret_name,
            recipient_pubkey,
            recipient_identifier,
            call_context=self._call_context,
        )

    def import_encrypted(
        self,
        name: str,
        ciphertext: str,
        sender_identifier: str | None = None,
        overwrite: bool = False,
    ) -> ActionResult:
        return self._vault_service.import_encrypted(
            name,
            ciphertext,
            sender_identifier,
            overwrite,
            call_context=self._call_context,
        )

    # ─────────────────────────────────────────────────────────────────────
    # Layer 2 — Vault admin (operator-only; promoted from plugin-process
    # scope by W-VAULT-CALLER-ENFORCE sub-2). The proxy still forwards the
    # bound caller context; the concrete impl rejects non-operator
    # principals via @requires_operator_principal.
    # ─────────────────────────────────────────────────────────────────────

    def vault_create_recovery(self, recovery_passphrase_file: str) -> ActionResult:
        return self._vault_service.vault_create_recovery(
            recovery_passphrase_file,
            call_context=self._call_context,
        )

    def vault_rotate_passphrase(
        self,
        new_passphrase_file: str,
    ) -> ActionResult:
        return self._vault_service.vault_rotate_passphrase(
            new_passphrase_file,
            call_context=self._call_context,
        )
