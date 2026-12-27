"""Register the bridge's session identity and keep its role binding current."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Final

from .bridge_transport import BRIDGE_CONNECT_RETRY_S, log

if TYPE_CHECKING:
    from .bridge_transport import BridgeTransport


# Attempts at the peer/register POST before giving up. Bounded, unlike the
# unbounded bridge-open retry, because an open bridge that never registers is
# still useful for process calls -- so this must not block startup forever --
# but a SINGLE attempt loses the peer identity permanently on any transient
# error, leaving a session that works for process_call and is invisible to
# every peer. That half-alive state presents to operators as "that agent is
# ignoring me", never as a registration error.
REGISTER_IDENTITY_ATTEMPTS: Final[int] = 5


UNCLAIMED_AGENT_SESSION_ID: Final[str] = "__unclaimed__"


_ROLE_CLAIM_ACTIONS: Final[frozenset[str]] = frozenset(
    {"claimed", "updated", "displaced"},
)


def _role_claim_succeeded(payload: dict[str, Any]) -> bool:
    """Return whether the claim response confirms a landed role binding.

    Reads the SYNCHRONOUS ``peer/claim_role`` body — the outcome is the
    response, so there is no receipt to resolve and no ``status`` envelope to
    unwrap. The three actions are the complete set the shared claim body can
    return on success: ``claimed`` (fresh), ``updated`` (idempotent
    self-re-claim, the steady-state case), ``displaced`` (took it from another
    session). Matching the set explicitly rather than "no error key" keeps an
    unrecognised action loud instead of passing as success.
    """
    return str(payload.get("action") or "") in _ROLE_CLAIM_ACTIONS


class BridgeIdentity:
    """Own the session identity declared to the bridge server."""

    def __init__(
        self,
        transport: BridgeTransport,
        agent_id: str,
        agent_instance_id: str,
        agent_session_id: str,
        session_label: str,
        session_role: str,
        parent_pid: int,
        provides_inference: bool,
        wake_capable: bool,
    ) -> None:
        self._transport = transport
        self._agent_id = agent_id
        self.agent_instance_id = agent_instance_id
        self.agent_session_id = agent_session_id
        self.session_label = session_label
        self._session_role = session_role
        # The server refreshes this on every peer/register response.
        self.session_role_held = "unknown"
        self.parent_pid = parent_pid
        self.provides_inference = provides_inference
        self.wake_capable = wake_capable

    async def register_identity(self) -> str | None:
        """Replace the peer-registry binding for this bridge subprocess.

        Returns the **effective** ``session_label`` from the server's
        response — the preserve-on-empty path (2026-06-01 §4.2) may
        restore a previously-stored label even when this subprocess's
        cached ``self.session_label`` is empty. Returns ``None`` on
        registration failure (logged) so callers can decide whether
        to suppress the reconnect announcement.
        """
        if self._transport.bridge_id is None:
            return None
        body = {
            "agent_id": self._agent_id,
            "agent_instance_id": self.agent_instance_id,
            "agent_session_id": self.agent_session_id,
            "session_label": self.session_label,
            "parent_pid": self.parent_pid,
            "harness_pid": self.parent_pid,
            "provides_inference": self.provides_inference,
            "wake_capable": self.wake_capable,
            "session_role": self._session_role,
        }
        for attempt in range(1, REGISTER_IDENTITY_ATTEMPTS + 1):
            try:
                payload = await self._transport.post(
                    f"/api/v1/bridge/{self._transport.bridge_id}/peer/register",
                    body,
                )
            except Exception as exc:  # noqa: BLE001
                self._transport.diagnostic("register_failed", exc=exc, attempt=attempt)
                log(
                    f"peer identity registration failed (attempt {attempt}/{REGISTER_IDENTITY_ATTEMPTS}): {exc}",
                )
                if attempt == REGISTER_IDENTITY_ATTEMPTS:
                    log(
                        f"PEER IDENTITY UNREGISTERED after {REGISTER_IDENTITY_ATTEMPTS} attempts: this session can call processes but is INVISIBLE to peer_list/peer_send and cannot receive peer messages. Recover with the peer_register tool.",
                    )
                    return None
                await asyncio.sleep(BRIDGE_CONNECT_RETRY_S)
                continue
            effective_label_raw = payload.get("session_label")
            effective_label = str(effective_label_raw) if isinstance(effective_label_raw, str) else ""
            self.cache_effective_agent_session_id(payload)
            self._cache_session_role_held(payload)
            self._transport.diagnostic("identity_bound", attempt=attempt)
            log(
                f'peer identity registered: {self._agent_id}/{self.agent_instance_id} (label="{effective_label}")',
            )
            return effective_label
        return None

    async def reassert_identity(self) -> None:
        """Steady-state re-assert of the peer binding from the poll loop.

        Single attempt, deliberately: this runs every few minutes forever, so a
        retry storm here would be worse than the missed window it papers over —
        the next tick is the retry. Failure is logged and otherwise ignored; the
        bridge stays useful for process calls either way, and `EventPoll.handle_poll_failure`
        owns the reconnect decision.

        Silent on the happy path. Logging every few minutes would bury the
        `peer identity registered` line that actually matters at open/reconnect.

        The role re-claim is CONDITIONAL (`claim_needed`): register itself is an
        INFRA route, but the claim runs through MODEL_INITIATED `/process/call`,
        so an unconditional re-claim here stamped model activity with no model
        turn every few minutes forever — silently consuming owed wakes to an idle
        session. When the register response confirms the role is still held there
        is nothing to recover, so the claim is skipped entirely.
        """
        if self._transport.bridge_id is None:
            return
        try:
            payload = await self._transport.post(
                f"/api/v1/bridge/{self._transport.bridge_id}/peer/register",
                {
                    "agent_id": self._agent_id,
                    "agent_instance_id": self.agent_instance_id,
                    "agent_session_id": self.agent_session_id,
                    "session_label": self.session_label,
                    "parent_pid": self.parent_pid,
                    "harness_pid": self.parent_pid,
                    "provides_inference": self.provides_inference,
                    "wake_capable": self.wake_capable,
                    "session_role": self._session_role,
                },
            )
            self.cache_effective_agent_session_id(payload)
            self._cache_session_role_held(payload)
            if self.claim_needed():
                await self.claim_session_role()
        except Exception as exc:  # noqa: BLE001
            log(f"steady-state peer identity re-assert failed (will retry): {exc}")

    async def claim_session_role(self) -> bool:
        """Claim the configured standing role for this registered bridge identity."""
        if not self._session_role:
            return True
        if self._transport.bridge_id is None:
            return False
        if not self.agent_session_id:
            log(
                f'ROLE UNCLAIMED: "{self._session_role}" requires a non-empty agent_session_id',
            )
            return False

        try:
            # The INFRA transport, and the reason this method no longer polls.
            # Claiming through MODEL_INITIATED /process/call stamped model
            # activity for a claim no model made — silently consuming owed
            # IMPORTANT wakes — and, being an EDGE process, delivered its
            # outcome as a bridge_delivery_result notification on every tick.
            # This route runs the same shared body synchronously and answers in
            # the response, so neither happens. Identity is taken from this
            # bridge's registered binding server-side; only the role name is
            # sent. A genuine /rename claim still uses /process/call and still
            # stamps, which is correct.
            payload = await self._transport.post(
                f"/api/v1/bridge/{self._transport.bridge_id}/peer/claim_role",
                {"name": self._session_role},
            )
        except Exception as exc:  # noqa: BLE001
            log(f'ROLE UNCLAIMED: "{self._session_role}" claim failed: {exc}')
            return False

        if not _role_claim_succeeded(payload):
            log(
                f'ROLE UNCLAIMED: "{self._session_role}" claim returned {payload!r}',
            )
            return False
        log(
            f'peer role claimed: "{self._session_role}" for {self._agent_id}/{self.agent_instance_id}',
        )
        return True

    def claim_needed(self) -> bool:
        """Should the configured role be (re-)claimed after a registration?

        ``False`` only when the server just confirmed we STILL hold the role.
        The claim runs through ``/process/call``, a MODEL_INITIATED route, so
        a claim issued outside a model turn phantom-stamps
        ``last_model_activity_at`` and can mark an owed wake to an idle session
        consumed. Skipping a claim that would change nothing removes that stamp
        from the steady state; every other verdict still claims, so a genuine
        recovery is never suppressed.
        """
        return self.session_role_held != "held"

    def _cache_session_role_held(self, payload: dict[str, Any]) -> None:
        """Adopt the register response's ``session_role_held`` verdict.

        Absent or non-string (a server predating the field) reads as
        ``"unknown"`` — the caller then claims exactly as it always did.
        """
        raw = payload.get("session_role_held")
        self.session_role_held = raw if isinstance(raw, str) else "unknown"

    def cache_effective_agent_session_id(self, payload: dict[str, Any]) -> None:
        """Adopt a server-preserved logical session id from /peer/register."""
        raw_agent_session_id = payload.get("agent_session_id")
        if not isinstance(raw_agent_session_id, str):
            return
        if not raw_agent_session_id or raw_agent_session_id == UNCLAIMED_AGENT_SESSION_ID or raw_agent_session_id == self.agent_session_id:
            return
        self.agent_session_id = raw_agent_session_id
