"""Read a vault value through one seam that never mistakes a failure for a miss.

Every consumer of a vault ``retrieve`` call goes through :func:`retrieved_value`,
so a malformed or failed envelope raises :class:`VaultEnvelopeError` in every
caller instead of being read as an absent key.
"""

from __future__ import annotations

from typing import Any

from ananta.core.domain.enums import ActionStatus


class VaultEnvelopeError(RuntimeError):
    """Raised by :func:`retrieved_value` when a vault ``retrieve``
    call returns anything other than a well-formed hit or a well-formed
    miss — a REAL vault error (``action_status == "error"``, e.g. keychain
    unavailable) or an unrecognized envelope shape. This is deliberately
    NOT swallowed into "key absent": a caller treating a malformed/error
    envelope as a miss is exactly the vault-read envelope bug this seam
    exists to close (Dax Part 36 §36.2) — a weird envelope must never
    silently trigger a read-or-create caller's mint-and-store path."""


def retrieved_value(vault: Any, name: str) -> str | None:
    """Single seam for every vault ``retrieve`` consumer.

    Keys on the REAL ``macos_vault_plugin`` ``ActionResult`` envelope
    (``plugin.py::_success``/``_not_found``): ``action_status`` is
    ``"completed"`` for BOTH a hit and a genuine miss — the vault never
    returns a top-level ``"status"`` key, so a caller keyed on that (the
    §36.2 bug) never recognizes a hit and re-mints on every read. A hit
    and a miss are distinguished by ``data`` shape instead: a hit carries
    a present, non-empty string ``data["value"]``; a well-formed miss
    carries ``data["found"] is False`` (``_not_found``'s exact shape,
    no ``"value"`` key at all).

    Returns the stored string value on a well-formed hit, ``None`` on a
    well-formed miss, and raises :class:`VaultEnvelopeError` on anything
    else — fast-fail, no silent fallback.
    """
    retrieved = vault.retrieve(name)
    if not isinstance(retrieved, dict):
        raise VaultEnvelopeError(
            f"vault.retrieve({name!r}) returned {type(retrieved).__name__}, not a dict envelope",
        )
    if retrieved.get("action_status") != ActionStatus.COMPLETED.value:
        raise VaultEnvelopeError(
            f"vault.retrieve({name!r}) did not complete: action_status={retrieved.get('action_status')!r}, error={retrieved.get('error')!r}",
        )
    data = retrieved.get("data")
    if not isinstance(data, dict):
        raise VaultEnvelopeError(
            f"vault.retrieve({name!r}) returned action_status='completed' with a non-dict data payload: {data!r}",
        )
    value = data.get("value")
    if isinstance(value, str) and value:
        return value
    if data.get("found") is False:
        return None
    raise VaultEnvelopeError(
        f"vault.retrieve({name!r}) returned action_status='completed' with an unrecognized data shape (neither a hit with a non-empty 'value' nor a well-formed miss with found=False): {data!r}",
    )


__all__ = [
    "VaultEnvelopeError",
    "retrieved_value",
]
