"""Apply process export and bridge-session policy."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .bridge_failures import ERR_BRIDGE_DISABLED, ERR_INVALID_PROCESS_KEY, ERR_NO_BRIDGE, ERR_PROCESS_NOT_ALLOWED, BridgeError
from .process_exposure import is_valid_process_key_shape

if TYPE_CHECKING:
    from .bridge_sessions import BridgeSessionManager
    from .models import BridgeSessionState
    from .process_exposure import ProcessExportPolicy


class BridgeAccess:
    """Resolve bridge sessions and validate process access."""

    def __init__(self, bridge_manager: BridgeSessionManager, export_policy: ProcessExportPolicy) -> None:
        self.bridge_manager = bridge_manager
        self.export_policy = export_policy

    def require_export_enabled(self) -> None:
        if not self.export_policy.enabled:
            raise BridgeError(
                ERR_BRIDGE_DISABLED,
                "Process export is disabled by plugin configuration",
            )

    def resolve_bridge(self, bridge_id: str) -> BridgeSessionState:
        bridge = self.bridge_manager.get(bridge_id)
        if bridge is None or bridge.closed:
            raise BridgeError(
                ERR_NO_BRIDGE,
                f"Bridge {bridge_id} not found or closed",
            )
        return bridge

    def validate_process_call_inputs(
        self,
        process_key: object,
        arguments: object,
    ) -> None:
        if not isinstance(process_key, str) or not is_valid_process_key_shape(
            process_key,
        ):
            raise BridgeError(
                ERR_INVALID_PROCESS_KEY,
                "process_key must be 'provider_type::provider::function_name'",
            )
        if not self.export_policy.is_allowed(process_key):
            raise BridgeError(
                ERR_PROCESS_NOT_ALLOWED,
                f"Process {process_key} is not allowed by export policy",
            )
        if not isinstance(arguments, dict):
            raise BridgeError(
                ERR_INVALID_PROCESS_KEY,
                "arguments must be an object",
            )

    def validate_process_against_session_policy(
        self,
        process_key: str,
        bridge: BridgeSessionState,
    ) -> None:
        """M5 §14.5: enforce per-session allowlist after bridge resolution.

        Per the bridge_sessions sentinel scheme:
        * Stdio bridges (``bridge.client_id == ""``) bypass the check
          entirely — they predate the OAuth-principal model; per-session
          allowlists semantically apply only to OAuth-bound bridges where
          the policy resolver minted a real allowlist from the bearer's
          client_id. Skipping here keeps stdio MCP working without
          weakening the OAuth path.
        * ``_UNRESTRICTED`` (identity-checked) bypasses the membership test —
          operator-equivalent OAuth clients get every allowed process.
        * Any other tuple is membership-checked; out-of-allowlist
          process_keys are rejected with ``ERR_PROCESS_NOT_ALLOWED``.

        ``EMPTY_ALLOWLIST = ()`` (fail-closed) rejects everything; that's
        the correct outcome for an OAuth bridge with no resolved policy
        (a client neither operator_equivalent nor paired-shipper).
        """
        # Late import to avoid circular: bridge_sessions imports models +
        # auth; this module imports models directly. Importing the policy
        # lazily keeps the dep DAG acyclic.
        from .bridge_sessions import bridge_allows_process  # noqa: PLC0415

        if not bridge_allows_process(bridge, process_key):
            raise BridgeError(
                ERR_PROCESS_NOT_ALLOWED,
                (f"Process {process_key} is not in the bridge session's per-session allowlist"),
            )
