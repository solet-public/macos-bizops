"""Verb result envelopes and parameter coercion shared by the plugin's verbs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ananta.core.domain.types import ErrorDetail

# Bridge namespace error tokens for deliver_result / deliver_error.
_ERR_NO_ACTIVE_BRIDGE = "bridge.no_active_bridge"
_ERR_QUEUE_FULL = "bridge.queue_full"
_ERR_PROCESS_CALL_FAILED = "bridge.process_call_failed"

# Standard IO interface error tokens for post_message.
_ERR_SESSION_NOT_BOUND = "session_not_bound"
_ERR_VALIDATION = "ValidationError"


def _coerce_takeover(raw: object) -> bool:
    """Coerce the ``takeover`` parameter FAIL-CLOSED.

    Only a real ``True`` or the exact string ``"true"`` (case-insensitively,
    trimmed) authorizes displacing a live holder. Everything else — including
    the strings ``"false"`` and ``"0"``, ``None``, and any non-boolean type —
    is ``False``.

    A plain truthiness test would be wrong here in the one direction that
    matters: this parameter crosses a JSON transport, so a caller sending
    ``"false"`` as a STRING would take the role, which is the exact opposite of
    what they asked for, on the exact parameter whose purpose is that it must be
    deliberate. Refusing an intended takeover costs one retry with a clear
    message; performing an unintended one silently moves another session's
    deliveries.
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() == "true"
    return False


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _success_result(
    *,
    data: dict[str, object],
    actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a successful ``ActionResult`` dict with all required keys.

    Returns a plain ``dict[str, Any]`` (rather than the
    :class:`ActionResult` TypedDict) so this helper is assignable to
    both the IO interface contract (``dict[str, Any]``) and the
    EDGE/EDGE_SINK ``ActionResult`` callers — the platform validator
    cares about the runtime keys, not the static type. ``actions`` ride
    the poller's Pattern-6a returned-action submission (the INF-02 serve
    verb's resume continuation).
    """
    return {
        "action_status": "completed",
        "data": data,
        "actions": [] if actions is None else actions,
        "error": None,
        "timestamp": _now_iso(),
    }


def _opt_int(raw: object) -> int | None:
    """An optional integer parameter: absent stays absent.

    ``None`` must survive as ``None`` all the way to the column. Coercing it
    to 0 would turn "the reporter did not measure the cache" into "the cache
    read zero tokens", which is the strongest possible cold signal — an
    un-upgraded reporter would start asserting a cold cache on every tick.

    A non-numeric value is also treated as NOT REPORTED rather than coerced:
    a caller sending junk has not measured anything either, and inventing a 0
    from it would produce the same false cold signal by a different route.
    """
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _opt_bool(raw: object) -> bool | None:
    """An optional boolean parameter: absent stays absent, never False.

    The inverse hazard to :func:`_opt_int` and just as silent: coercing None
    to False would have every un-upgraded reporter assert a WARM cache it
    never looked at.
    """
    return None if raw is None else bool(raw)


def _opt_str(raw: object) -> str | None:
    """An optional string parameter: absent stays absent, never "".

    Same family as :func:`_opt_int`/:func:`_opt_bool`. Used for
    ``reporter_surface``, where the hazard is specific: coercing None to ""
    would store an empty surface that reads as "reported, but blank" rather
    than "this reporter predates attribution", and the verb's surface
    validation would then have to accept "" to avoid failing every
    un-upgraded reporter — quietly re-admitting the unattributable row the
    column exists to eliminate. A non-string is treated as NOT REPORTED
    rather than stringified, so a caller bug cannot manufacture a surface
    like "None" that passes for a real one.
    """
    return raw if isinstance(raw, str) and raw.strip() else None


def _failure_result(
    *,
    code: str,
    message: str,
    data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a failed ``ActionResult`` dict with all required keys."""
    timestamp = _now_iso()
    error: ErrorDetail = {
        "type": "agent_messaging_error",
        "code": code,
        "message": message,
        "details": {},
        "severity": "error",
        "timestamp": timestamp,
    }
    return {
        "action_status": "failed",
        "data": dict(data or {}),
        "actions": [],
        "error": error,
        "timestamp": timestamp,
    }


def _provider_get(provider: object, key: str) -> object | None:
    """Read ``key`` from a ConfigProvider-shaped object.

    Returns ``None`` when the provider is absent, has no ``.get`` method,
    or the key is missing. Callers wrap with ``_as_int`` / ``_as_bool`` /
    ``_as_str`` / ``_as_str_tuple`` which carry their own typed defaults.

    The third positional ``default`` parameter was dropped 2026-05-30 as
    part of the plugin-config-defaults unification: yaml's ``config:``
    block now lands as the lowest merge layer in
    ``ConfigManager.get_plugin_config``, so a hardcoded default at the
    ``_provider_get`` callsite duplicates the yaml entry and creates a
    drift surface (see Plugin Authoring Traps §10).
    """
    if provider is None:
        return None
    getter = getattr(provider, "get", None)
    if not callable(getter):
        return None
    return getter(key)


def _as_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in {"1", "true", "yes", "on"}
    return default


def _as_int(value: object, default: int) -> int:
    if isinstance(value, bool):  # bool is a subclass of int — treat as default
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return default


def _as_optional_int(value: object) -> int | None:
    """Like :func:`_as_int` but returns ``None`` when no usable value was given.

    Used for fields whose semantics differ between "unset" (dynamic
    behavior) and "set to N" (explicit override).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return None


def _as_str(value: object, default: str) -> str:
    if isinstance(value, str) and value:
        return value
    return default


def _as_str_tuple(
    value: object,
    *,
    default: tuple[str, ...] = (),
) -> tuple[str, ...]:
    if value is None:
        return default
    if isinstance(value, (list, tuple)):
        items = tuple(str(v) for v in value)
        return items or default
    return (str(value),)


__all__ = [
    "_ERR_NO_ACTIVE_BRIDGE",
    "_ERR_PROCESS_CALL_FAILED",
    "_ERR_QUEUE_FULL",
    "_ERR_SESSION_NOT_BOUND",
    "_ERR_VALIDATION",
    "_as_bool",
    "_as_int",
    "_as_optional_int",
    "_as_str",
    "_as_str_tuple",
    "_coerce_takeover",
    "_failure_result",
    "_now_iso",
    "_opt_bool",
    "_opt_int",
    "_opt_str",
    "_provider_get",
    "_success_result",
]
