"""Caller-bound forwarding of the stored-value functions."""

from __future__ import annotations

import builtins
from typing import TYPE_CHECKING

from ananta.core.domain.types import ActionResult
from ananta.core.services.call_context import CallContext
from ananta.interfaces.credential_contracts import MetadataRequest, MetadataResult, UseRequest, UseResult
from ananta.services.vault_service.interfaces.public import ExternalKeychainReader, ExternalKeychainReadError

if TYPE_CHECKING:  # pragma: no cover — typing only
    from ananta.interfaces.vault_service_interface import VaultServiceInterface


class StoredValuesProxy:
    """Caller-bound forwarding of the stored-value functions."""

    _vault_service: VaultServiceInterface
    _call_context: CallContext

    # ─────────────────────────────────────────────────────────────────────
    # Layer 1 — VaultServiceInterface (runtime ABC)
    # ─────────────────────────────────────────────────────────────────────

    def store(
        self,
        key: str,
        value: str,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> ActionResult:
        return self._vault_service.store(
            key,
            value,
            tags,
            metadata,
            call_context=self._call_context,
        )

    def retrieve(self, key: str) -> ActionResult:
        """Internal migration path; never registered as a session process."""
        return self._vault_service.retrieve(key, call_context=self._call_context)

    def use(self, request: UseRequest) -> UseResult:
        """Resolve and use a reference inside the provider under this caller."""
        return self._vault_service.use(request, call_context=self._call_context)

    def metadata(self, request: MetadataRequest) -> MetadataResult:
        """Project approved metadata under the same bound caller context."""
        return self._vault_service.metadata(request, call_context=self._call_context)

    def read_external_keychain(self, service: str) -> str | None:
        """Read an approved external credential under this bound caller."""
        provider = self._vault_service
        if not isinstance(provider, ExternalKeychainReader):
            raise ExternalKeychainReadError("The bound vault cannot read external Keychain items.")
        return provider.read_external_keychain(service, call_context=self._call_context)

    def delete(self, key: str) -> ActionResult:
        return self._vault_service.delete(key, call_context=self._call_context)

    def list(self, tag: str | None = None) -> ActionResult:
        return self._vault_service.list(tag, call_context=self._call_context)

    def exists(self, key: str) -> ActionResult:
        return self._vault_service.exists(key, call_context=self._call_context)

    def rotate(self, key: str, new_value: str) -> ActionResult:
        return self._vault_service.rotate(
            key,
            new_value,
            call_context=self._call_context,
        )

    def rename(self, old_key: str, new_key: str) -> ActionResult:
        return self._vault_service.rename(
            old_key,
            new_key,
            call_context=self._call_context,
        )

    def store_random(
        self,
        key: str,
        byte_length: int = 32,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> ActionResult:
        return self._vault_service.store_random(
            key,
            byte_length,
            tags,
            metadata,
            call_context=self._call_context,
        )

    # ─────────────────────────────────────────────────────────────────────
    # Layer 2 — VaultServiceAPI public surface
    # ─────────────────────────────────────────────────────────────────────

    def store_from_env(
        self,
        key: str,
        env_var: str,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> ActionResult:
        return self._vault_service.store_from_env(
            key,
            env_var,
            tags,
            metadata,
            call_context=self._call_context,
        )

    def store_from_file(
        self,
        key: str,
        file_path: str,
        strip: bool = True,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> ActionResult:
        return self._vault_service.store_from_file(
            key,
            file_path,
            strip,
            tags,
            metadata,
            call_context=self._call_context,
        )

    def store_from_kv_file(
        self,
        key: str,
        file_path: str,
        field: str,
        format: str | None = None,
        strip: bool = True,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> ActionResult:
        return self._vault_service.store_from_kv_file(
            key,
            file_path,
            field,
            format,
            strip,
            tags,
            metadata,
            call_context=self._call_context,
        )

    def store_from_keychain(
        self,
        key: str,
        service: str,
        account: str | None = None,
        keychain: str | None = None,
        tags: builtins.list[str] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> ActionResult:
        return self._vault_service.store_from_keychain(
            key,
            service,
            account,
            keychain,
            tags,
            metadata,
            call_context=self._call_context,
        )
