"""Zuora tenant config loaded from the address book.

The plugin's base_url / client_id / client_secret live in a single
address-book entry named ``zuora_tenant``. ``base_url`` IS the environment
selector (US prod ``rest.zuora.com``, EU prod ``rest.eu.zuora.com``, sandbox
``rest.apisandbox.zuora.com``). The ``client_secret`` field stores a
``vault::<solet>.default_address_book_plugin.zuora_client_secret``
reference (chain-consumed — see :data:`constants.VAULT_KEY_CLIENT_SECRET`);
every other field is a literal.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .constants import (
    ADDRESS_BOOK_ENTRY_DESCRIPTION,
    ADDRESS_BOOK_ENTRY_NAME,
    ADDRESS_BOOK_ENTRY_TYPE,
    ADDRESS_BOOK_FIELD_BASE_URL,
    ADDRESS_BOOK_FIELD_CLIENT_ID,
    ADDRESS_BOOK_FIELD_CLIENT_SECRET,
    ERROR_ADDRESS_BOOK_ENTRY_INCOMPLETE,
    ERROR_ADDRESS_BOOK_ENTRY_MISSING,
    ERROR_ADDRESS_BOOK_NOT_AVAILABLE,
    VAULT_KEY_CLIENT_SECRET,
)

_SECRET_REDACTION = "***"


class AppConfigError(RuntimeError):
    """Raised when an address book entry cannot supply configuration."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, repr=False)
class ZuoraTenantConfig:
    """Resolved Zuora tenant identity + credentials.

    ``repr`` never renders the client id or secret, so logging the object never leaks them.
    """

    base_url: str
    client_id: str
    client_secret: str

    def __repr__(self) -> str:
        # Structural omission: the credential fields are never rendered.
        return f"ZuoraTenantConfig(base_url={self.base_url!r}, client_id {_SECRET_REDACTION}, client_secret {_SECRET_REDACTION})"


class AppConfigLoader:
    """Resolve the Zuora tenant config from ``service_interface::address_book_service``.

    The service is duck-typed so this plugin never imports from
    ``default_address_book_plugin``.
    """

    def __init__(self, address_book_service: Any) -> None:
        if address_book_service is None:
            raise AppConfigError(
                ERROR_ADDRESS_BOOK_NOT_AVAILABLE,
                "address_book_service is required for AppConfigLoader",
            )
        self._address_book = address_book_service

    def load(self) -> ZuoraTenantConfig:
        """Return the resolved Zuora tenant config (vault reference swapped)."""
        result = self._address_book.resolve_with_secrets(name=ADDRESS_BOOK_ENTRY_NAME)
        entries = self._extract_entries(result)
        return self._build_config(entries)

    def resolve_workflow_credentials(self, name: str) -> dict[str, str]:
        """Resolve vendor credential fields only when the worker builds its request."""
        try:
            entries = self._extract_entries(self._address_book.resolve_with_secrets(name=name), name)
        except Exception:
            raise AppConfigError(ERROR_ADDRESS_BOOK_ENTRY_MISSING, "Workflow credentials entry could not be resolved.") from None
        credentials: dict[str, str] = {}
        for entry in entries:
            field, value = entry.get("field_type"), entry.get("value")
            if not isinstance(field, str) or not field or field in credentials or not isinstance(value, str) or not value or value.startswith("vault::"):
                raise AppConfigError(ERROR_ADDRESS_BOOK_ENTRY_INCOMPLETE, "Workflow credentials need distinct field names and resolved values.")
            credentials[field] = value
        if not credentials:
            raise AppConfigError(ERROR_ADDRESS_BOOK_ENTRY_INCOMPLETE, "Workflow credentials entry has no fields.")
        return credentials

    def _extract_entries(self, result: Any, name: str = ADDRESS_BOOK_ENTRY_NAME) -> list[dict[str, Any]]:
        if not isinstance(result, dict) or result.get("action_status") != "completed":
            raise AppConfigError(ERROR_ADDRESS_BOOK_ENTRY_MISSING, _missing_entry_message() if name == ADDRESS_BOOK_ENTRY_NAME else "Address book entry not found.")
        data = result.get("data") or {}
        if not isinstance(data, dict):
            raise AppConfigError(
                ERROR_ADDRESS_BOOK_ENTRY_INCOMPLETE,
                f"Address book entry '{name}' returned no data",
            )
        entries = data.get("entries", [])
        if not isinstance(entries, list):
            raise AppConfigError(
                ERROR_ADDRESS_BOOK_ENTRY_INCOMPLETE,
                f"Address book entry '{name}' has no entries list",
            )
        return [entry for entry in entries if isinstance(entry, dict)]

    def _build_config(self, entries: list[dict[str, Any]]) -> ZuoraTenantConfig:
        base_url = _first_value(entries, ADDRESS_BOOK_FIELD_BASE_URL)
        client_id = _first_value(entries, ADDRESS_BOOK_FIELD_CLIENT_ID)
        client_secret = _first_value(entries, ADDRESS_BOOK_FIELD_CLIENT_SECRET)
        missing = [
            label
            for label, value in (
                (ADDRESS_BOOK_FIELD_BASE_URL, base_url),
                (ADDRESS_BOOK_FIELD_CLIENT_ID, client_id),
                (ADDRESS_BOOK_FIELD_CLIENT_SECRET, client_secret),
            )
            if not value
        ]
        if missing:
            raise AppConfigError(
                ERROR_ADDRESS_BOOK_ENTRY_INCOMPLETE,
                (f"Address book entry '{ADDRESS_BOOK_ENTRY_NAME}' is missing field_type values: {missing}. Register with base_url, client_id, and a client_secret vault-ref."),
            )
        return ZuoraTenantConfig(base_url=base_url.rstrip("/"), client_id=client_id, client_secret=client_secret)


def _first_value(entries: list[dict[str, Any]], field_type: str) -> str:
    for entry in entries:
        if entry.get("field_type") == field_type:
            value = entry.get("value", "")
            return value if isinstance(value, str) else ""
    return ""


def _missing_entry_message() -> str:
    secret_reference = f"vault::{VAULT_KEY_CLIENT_SECRET}"
    return (
        f"Address book entry '{ADDRESS_BOOK_ENTRY_NAME}' not found. "
        "Register it before running any zuora verb. Example:\n"
        "  process_call service_interface::address_book_service::register {\n"
        f'    "name": "{ADDRESS_BOOK_ENTRY_NAME}",\n'
        f'    "address_type": "{ADDRESS_BOOK_ENTRY_TYPE}",\n'
        f'    "description": "{ADDRESS_BOOK_ENTRY_DESCRIPTION}",\n'
        '    "entries": [\n'
        f'      {{"field_type": "{ADDRESS_BOOK_FIELD_BASE_URL}", '
        '"value": "https://rest.zuora.com"}},\n'
        f'      {{"field_type": "{ADDRESS_BOOK_FIELD_CLIENT_ID}", '
        '"value": "<oauth-client-id>"}},\n'
        f'      {{"field_type": "{ADDRESS_BOOK_FIELD_CLIENT_SECRET}", '
        f'"value": "{secret_reference}"}}\n'
        "    ]\n"
        "  }"
    )
