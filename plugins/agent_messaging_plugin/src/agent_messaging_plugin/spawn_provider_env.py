"""Per-spawn Claude provider overlay: the host-applicability rule and the host spec entry.

``spawn_session`` accepts an optional ``provider_env`` object that selects the Claude
provider backend for one worker. This module holds the rule that decides whether a
resolved host can apply it, and the single helper that places it on the host spawn
spec. Nothing here touches the ledger: the overlay may carry credentials, so it is
never written to ManagedSessionSpec, the ledger row or the spawn detail.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from .session_hosts import PROVIDER_ENV_CAPABILITY, resolve_host_driver, runtime_capability
from .verb_errors import VerbError

if TYPE_CHECKING:
    from .session_lifecycle_verbs import SpawnSessionRequest


def refuse_unapplied_provider_env(req: SpawnSessionRequest, resolved_host: str) -> None:
    """Refuse a per-spawn provider overlay the resolved host cannot apply.

    Called after host resolution and before any worktree, ledger or dispatch side
    effect. A non-empty overlay passes only when the resolved host's driver declares
    ``applies_provider_env``. The refusal names the overlay KEYS and the host only,
    never values, which may be credentials.
    """
    if not req.provider_env:
        return
    keys = sorted(req.provider_env)
    if runtime_capability(req.agent_runtime, PROVIDER_ENV_CAPABILITY) is not True:
        raise VerbError(
            "provider_unsupported_for_runtime",
            f"provider_env selects a provider backend; agent_runtime={req.agent_runtime!r} does not accept it (keys={keys}).",
        )
    driver, _host = resolve_host_driver(resolved_host, req.agent_runtime)
    if driver.capability_report().get(PROVIDER_ENV_CAPABILITY) is not True:
        raise VerbError(
            "provider_selection_not_applied_by_host",
            f"provider_env (keys={keys}) is not applied by host {resolved_host!r}; spawn on a host that applies it, or omit provider_env.",
        )


def provider_env_host_spec(req: SpawnSessionRequest) -> Mapping[str, object]:
    """The host spawn spec entry carrying the overlay, or nothing for an ordinary spawn.

    The driver reads this key from the host spec only. It is never placed on the
    ledger row, the spawn detail or any register record.
    """
    if not req.provider_env:
        return {}
    return {"provider_env": dict(req.provider_env)}
