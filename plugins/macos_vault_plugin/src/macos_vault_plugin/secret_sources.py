from __future__ import annotations

import builtins
import getpass
import os
import sys
from pathlib import Path

import keyring
from ananta.core.domain.types import ActionResult
from ananta.core.services.call_context import (
    CallContext,
    VaultAccessDeniedError,
)
from ananta.services.vault_service.interfaces.public import (
    ExternalKeychainReadError,
)
from ananta.vault_core import (
    KVFileFieldNotFoundError,
    KVFileFieldNotScalarError,
    KVFileFormatUnknownError,
    KVFileParseError,
    extract_field,
    resolve_format,
)

from . import keychain_interaction, macos_keychain, secret_encoding
from .constants import (
    DARWIN_PLATFORM,
    KEYCHAIN_NOT_FOUND_DARWIN_DETAIL,
    KEYRING_FAIL_BACKEND_MODULE,
    KEYRING_NULL_BACKEND_MODULE,
    ErrorCode,
)
from .keychain import (
    _decode_credential_value,
    read_generic_password_by_service,
)
from .keychain_secrets import KeychainSecrets

_CLAUDE_CLOUD_PLUGIN = "claude_code_cloud_session_source_plugin"
_CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"


class SecretSources:
    def __init__(self, secrets: KeychainSecrets) -> None:
        self._secrets = secrets

    def read_external_keychain(self, service: str, *, call_context: CallContext | None = None) -> str | None:
        """Read the Claude CLI item for the caller bound to cloud backfill."""
        if call_context is None or call_context.principal_kind != "plugin" or call_context.calling_plugin != _CLAUDE_CLOUD_PLUGIN or service != _CLAUDE_KEYCHAIN_SERVICE:
            raise VaultAccessDeniedError("External Keychain access is limited to the Claude cloud backfill credential.")
        try:
            return read_generic_password_by_service(service)
        except Exception:  # noqa: BLE001 — keep native diagnostics out of the job outcome
            raise ExternalKeychainReadError("The macOS Keychain could not read the Claude credential.") from None

    def store_from_env_impl(
        self,
        key: str,
        env_var: str,
        tags: builtins.list[str],
        metadata: dict[str, str],
    ) -> ActionResult:
        """Resolve value from env var, then store via the shared internal path."""
        raw = os.environ.get(env_var)
        if raw is None:
            return secret_encoding.error(
                ErrorCode.ENV_VAR_NOT_SET,
                f"Environment variable '{env_var}' is not set.",
            )
        if len(raw) == 0:
            return secret_encoding.error(
                ErrorCode.ENV_VAR_EMPTY,
                f"Environment variable '{env_var}' is set but empty.",
            )
        return self._secrets.store_impl(key, raw, tags, metadata)

    def store_from_file_impl(
        self,
        key: str,
        file_path: str,
        strip: bool,
        tags: builtins.list[str],
        metadata: dict[str, str],
    ) -> ActionResult:
        """Resolve value from file path, then store via the shared internal path."""
        value = self.read_secret_file(file_path, strip=strip)
        if isinstance(value, dict):
            return value
        return self._secrets.store_impl(key, value, tags, metadata)

    def read_secret_file(self, file_path: str, *, strip: bool = True) -> str | ActionResult:
        """Read a private input file and return value-free errors."""
        path_obj = Path(file_path)
        if not path_obj.is_absolute():
            return secret_encoding.error(
                ErrorCode.FILE_PATH_NOT_ABSOLUTE,
                f"File path must be absolute: {file_path!r}",
            )
        if not path_obj.exists():
            return secret_encoding.error(
                ErrorCode.FILE_NOT_FOUND,
                f"File not found: {file_path!r}",
            )
        try:
            raw = path_obj.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            return secret_encoding.error(
                ErrorCode.FILE_UNREADABLE,
                f"File unreadable: {type(exc).__name__}",
            )

        value = raw.rstrip() if strip else raw
        if len(value) == 0:
            return secret_encoding.error(
                ErrorCode.FILE_EMPTY,
                f"File is empty (or whitespace-only after strip): {file_path!r}",
            )
        return value

    def store_from_kv_file_impl(
        self,
        key: str,
        file_path: str,
        field: str,
        fmt: str | None,
        strip: bool,
        tags: builtins.list[str],
        metadata: dict[str, str],
    ) -> ActionResult:
        """Resolve a value from a kv file's named field, then store it."""
        path_obj = Path(file_path)
        if not path_obj.is_absolute():
            return secret_encoding.error(
                ErrorCode.FILE_PATH_NOT_ABSOLUTE,
                f"File path must be absolute: {file_path!r}",
            )
        if not path_obj.exists():
            return secret_encoding.error(
                ErrorCode.FILE_NOT_FOUND,
                f"File not found: {file_path!r}",
            )
        try:
            text = path_obj.read_text(encoding="utf-8")
        except OSError as exc:
            return secret_encoding.error(
                ErrorCode.FILE_UNREADABLE,
                f"File unreadable: {type(exc).__name__}",
            )

        kv_error = self._extract_kv_value(text, path_obj, field, fmt)
        if isinstance(kv_error, dict):
            return kv_error
        value = kv_error.rstrip() if strip else kv_error
        if len(value) == 0:
            return secret_encoding.error(
                ErrorCode.KV_FILE_FIELD_EMPTY,
                f"Field {field!r} is empty (or whitespace-only after strip).",
            )
        return self._secrets.store_impl(key, value, tags, metadata)

    def _extract_kv_value(
        self,
        text: str,
        path_obj: Path,
        field: str,
        fmt: str | None,
    ) -> str | ActionResult:
        """Extract a named field from kv-file text. Returns value str or ActionResult error."""
        try:
            resolved_format = resolve_format(path_obj, fmt)
            return extract_field(text, resolved_format, field)
        except KVFileFormatUnknownError as exc:
            return secret_encoding.error(ErrorCode.KV_FILE_FORMAT_UNKNOWN, str(exc))
        except KVFileFieldNotFoundError as exc:
            return secret_encoding.error(ErrorCode.KV_FILE_FIELD_NOT_FOUND, str(exc))
        except KVFileFieldNotScalarError as exc:
            return secret_encoding.error(ErrorCode.KV_FILE_FIELD_NOT_SCALAR, str(exc))
        except KVFileParseError as exc:
            return secret_encoding.error(ErrorCode.KV_FILE_PARSE_ERROR, str(exc))

    def store_from_keychain_impl(
        self,
        key: str,
        service: str,
        account: str | None,
        keychain: str | None,
        tags: builtins.list[str],
        metadata: dict[str, str],
    ) -> ActionResult:
        """Resolve a value from the OS keychain, then store it.

        On Darwin, searches both iCloud Keychain (Apple Passwords) and the legacy
        login keychain via the Security framework. On other platforms, uses the
        ``keyring`` library (libsecret on Linux, Credential Manager on Windows).
        """
        if keychain is not None:
            return secret_encoding.error(
                ErrorCode.KEYCHAIN_SELECTION_UNSUPPORTED,
                "Per-keychain selection is reserved for future use; pass keychain=null.",
            )

        resolved_account = account if account is not None else getpass.getuser()
        raw_or_error = self.lookup_keychain_password(service, resolved_account)
        if isinstance(raw_or_error, dict):
            return raw_or_error
        if raw_or_error is None:
            return self._keychain_not_found_error(service, resolved_account)
        value = self._decode_keychain_source(service, raw_or_error)
        if isinstance(value, dict):
            return value
        if not value:
            return secret_encoding.error(
                ErrorCode.KEYCHAIN_ENTRY_EMPTY,
                f"Keychain entry for service={service!r} account={resolved_account!r} is empty.",
            )
        return self._secrets.store_impl(key, value, tags, metadata)

    def _decode_keychain_source(self, service: str, value: str) -> str | ActionResult:
        """Decode the per-credential representation used by this vault."""
        solet = os.environ.get("SOLET_NAME", "").strip()
        scope, _, plugin = service.partition(".")
        if value and solet and scope == solet and plugin and "." not in plugin:
            try:
                return _decode_credential_value(value).decode("utf-8")
            except ValueError:
                return secret_encoding.error(ErrorCode.DECRYPTION_FAILED, "Vault Keychain entry could not be decoded as text.")
        return value

    def lookup_keychain_password(self, service: str, account: str) -> str | None | ActionResult:
        """Look up a keychain password, dispatching by platform.

        Returns the password string (found), ``None`` (not found), or an
        ``ActionResult`` error (backend unavailable / framework load failure).
        """
        if sys.platform == DARWIN_PLATFORM:
            return self._lookup_darwin(service, account)
        return self._lookup_via_keyring(service, account)

    def _lookup_darwin(self, service: str, account: str) -> str | None | ActionResult:
        """Darwin path: query both iCloud and login keychains via Security framework.

        Runs under the no-prompt gate: this is a daemon read, so an item whose
        ACL does not authorize the running binary must fail loud rather than
        block on a SecurityAgent dialog nobody will answer.
        """
        try:
            with keychain_interaction.user_interaction_disallowed():
                return macos_keychain.get_password(service, account)
        except ImportError as exc:
            return secret_encoding.error(
                ErrorCode.KEYCHAIN_UNAVAILABLE,
                f"macOS Security framework unavailable: {exc}.",
            )

    def _lookup_via_keyring(self, service: str, account: str) -> str | None | ActionResult:
        """Non-Darwin path: keyring (libsecret on Linux, Credential Manager on Windows)."""
        backend_module = type(keyring.get_keyring()).__module__
        if backend_module in (KEYRING_FAIL_BACKEND_MODULE, KEYRING_NULL_BACKEND_MODULE):
            return secret_encoding.error(
                ErrorCode.KEYCHAIN_UNAVAILABLE,
                f"No real keychain backend available (active: {backend_module}).",
            )
        return keyring.get_password(service, account)

    def _keychain_not_found_error(self, service: str, account: str) -> ActionResult:
        """Build the keychain_entry_not_found error, with Darwin-specific phrasing."""
        if sys.platform == DARWIN_PLATFORM:
            message = KEYCHAIN_NOT_FOUND_DARWIN_DETAIL.format(service=service, account=account)
        else:
            message = f"No keychain entry for service={service!r} account={account!r}."
        return secret_encoding.error(ErrorCode.KEYCHAIN_ENTRY_NOT_FOUND, message)
