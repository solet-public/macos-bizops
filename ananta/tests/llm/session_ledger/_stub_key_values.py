"""The in-memory key-value store of ``StubStateService``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ananta.services.key_value_operations.value_codec import decode_value, encode_value


@dataclass
class StubKeyValues:
    """The key-value functions and what they store."""

    # In-memory key-value store backing set_key_value/get_key_value, keyed by
    # (namespace, key, scope). Holds the value_codec text the real store keeps, so
    # a read returns the value as written. Backs the LED-01 Lane-1 drain cursor.
    stored_key_values: dict[tuple[str, str, str], object] = field(default_factory=dict)

    def set_key_value(
        self,
        namespace: str,
        key: str,
        value: object,
        scope: str = "GLOBAL",
        ttl: int | None = None,
    ) -> dict[str, Any]:
        """In-memory KV write; mirrors the state-interface envelope shape."""
        del ttl
        try:
            encoded = encode_value(value)
        except (TypeError, ValueError) as error:
            return {
                "action_status": "failed",
                "data": {},
                "actions": [],
                "error": {"code": "kv.set_failed", "message": str(error)},
                "timestamp": "",
            }
        self.stored_key_values[(namespace, key, scope)] = encoded
        return {
            "action_status": "completed",
            "data": {},
            "actions": [],
            "error": None,
            "timestamp": "",
        }

    def get_key_value(
        self,
        namespace: str,
        key: str,
        scope: str = "GLOBAL",
    ) -> dict[str, Any]:
        """In-memory KV read; absent key → ``value`` None and ``found`` False, as the real store answers."""
        stored = self.stored_key_values.get((namespace, key, scope))
        # A smoke may plant a row straight into ``stored_key_values``; text is decoded as the
        # real store decodes it, anything else is returned as planted.
        value = decode_value(stored) if isinstance(stored, str) else stored
        return {
            "action_status": "completed",
            "data": {"namespace": namespace, "key": key, "scope": scope, "value": value, "found": stored is not None},
            "actions": [],
            "error": None,
            "timestamp": "",
        }

    def delete_key_value(self, namespace: str, key: str, scope: str = "GLOBAL") -> dict[str, Any]:
        """Retire derived checkpoint state using the existing KV contract."""
        self.stored_key_values.pop((namespace, key, scope), None)
        return {"action_status": "completed", "data": {}, "actions": [], "error": None, "timestamp": ""}
