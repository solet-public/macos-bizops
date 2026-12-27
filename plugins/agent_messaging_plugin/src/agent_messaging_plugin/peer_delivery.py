"""Peer delivery: native wake, bridge delivery, handover notices and job completions.

:class:`PeerDelivery` is built on demand by ``AgentMessagingPlugin`` over the
bridge collaborators it names; the plugin's verbs stay the public surface. The
instance registered as the ``claude_code`` native wake adapter is one of these.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, Final

from ananta.constants import FRAMEWORK_ASYNC_JOBS_TABLE, FRAMEWORK_NAMESPACE
from ananta.core.state.job_completion_reach import (
    COMPLETION_REACH_KEY,
    REACH_ROLE_INBOX_DELIVERED,
    write_job_metadata,
)
from ananta.llm.session_ledger.trigger_data import extract_authenticated_principal

from .bridge_sessions import (
    BridgeNotFoundError,
    BridgeQueueFullError,
    BridgeSessionManager,
)
from .constants import PLUGIN_NAME
from .peer_dispatch import EVENT_POST_MESSAGE, build_wake_reply_hint
from .session_lifecycle_verbs import DispatchActor, VerbError
from .verb_results import (
    _ERR_NO_ACTIVE_BRIDGE,
    _ERR_PROCESS_CALL_FAILED,
    _ERR_QUEUE_FULL,
    _failure_result,
    _success_result,
)

if TYPE_CHECKING:  # pragma: no cover — type-only references
    from collections.abc import Callable, Mapping

    from ananta.core.orchestration.interfaces import ISessionManager
    from ananta.llm.agent_messaging.service import AgentMessagingService

    from .models import BridgeSessionState
    from .peer_registry import PeerRegistry

logger = logging.getLogger(__name__)


def _extract_message(params: dict[str, Any]) -> str:
    raw = params.get("message")
    return str(raw) if raw is not None else ""


def _find_bridge_by_session(
    manager: BridgeSessionManager,
    session_id: str,
) -> BridgeSessionState | None:
    for bridge in manager.list_active():
        if bridge.session_id == session_id:
            return bridge
    return None


def _find_claude_code_bridge_by_parent_pid(
    *,
    manager: BridgeSessionManager,
    peer_registry: PeerRegistry,
    parent_pid: int,
) -> BridgeSessionState | None:
    """Locate the open ``claude_code`` bridge bound to ``parent_pid``.

    Walks the peer registry to find every binding registered under
    ``agent_id="claude_code"`` whose live bridge has the matching
    ``parent_pid``.  On multiple matches (reconnect leak), prefer the
    most recently created bridge — the older one is almost certainly
    stale.
    """
    bindings = peer_registry.list_agent_ids().get("claude_code", [])
    matches: list[BridgeSessionState] = []
    for binding in bindings:
        bridge = manager.get(binding.bridge_id)
        if bridge is None or bridge.closed:
            continue
        if bridge.parent_pid != parent_pid:
            continue
        matches.append(bridge)
    if not matches:
        return None
    return max(matches, key=lambda b: b.created_at)


JOB_COMPLETION_PAYLOAD_CHAR_BUDGET: Final[int] = 2000
"""How much attached payload travels inside the delivered message.

A completion payload is unbounded (a Sheets dump, a query result), and an
inbox entry carries the whole message — the same arithmetic that put
``PEER_INBOX_DEFAULT_LIMIT`` at 5. Past this budget the message carries a
truncated head plus the exact verb that returns the whole payload, so the
recipient is never left guessing whether it saw everything.
"""


def _format_job_completion_message(
    *,
    job_id: str,
    provider_name: str,
    status: str,
    payload: dict[str, Any] | None,
) -> str:
    """Render the completion envelope the recipient acts on.

    Names route, content binds: the message states the job id, what produced
    it, its terminal status and the payload itself, so acting on it needs no
    second lookup. Truncation is disclosed IN the message with the verb that
    retrieves the rest — a silently clipped payload would read as a complete
    one.
    """
    origin = provider_name or "unknown provider"
    header = f"Job {job_id} finished with status '{status or 'unknown'}' (from {origin})."
    if not payload:
        body = f'No payload was attached. Full job row: service_interface::job_service::get_job {{"job_id": "{job_id}"}}'
        return f"{header}\n{body}"
    rendered = json.dumps(payload, indent=2, default=str, sort_keys=True)
    label = "Result" if status == "completed" else "Error"
    if len(rendered) > JOB_COMPLETION_PAYLOAD_CHAR_BUDGET:
        head = rendered[:JOB_COMPLETION_PAYLOAD_CHAR_BUDGET]
        return f'{header}\n{label} payload (TRUNCATED at {JOB_COMPLETION_PAYLOAD_CHAR_BUDGET} of {len(rendered)} chars — retrieve the whole payload with service_interface::job_service::get_job {{"job_id": "{job_id}"}}):\n{head}'
    return f"{header}\n{label} payload:\n{rendered}"


def _decode_job_metadata(raw: object) -> dict[str, object]:
    """A job row's ``metadata`` column as a dict (it is TEXT holding JSON)."""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    return {}


def _read_job_metadata(state_service: Any, job_id: str) -> dict[str, object] | None:
    """Current job metadata, or None when the row itself cannot be read.

    None and ``{}`` are deliberately different answers: an unreadable row must
    not be stamped, while a readable row with empty metadata is a fine thing to
    stamp onto.
    """
    result = state_service.read_state(
        namespace=FRAMEWORK_NAMESPACE,
        query={
            "table": FRAMEWORK_ASYNC_JOBS_TABLE,
            "filters": {"id": job_id},
            "limit": 1,
        },
    )
    data = result.get("data") if isinstance(result, dict) else None
    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, list) or not records:
        return None
    record = records[0]
    return _decode_job_metadata(record.get("metadata") if isinstance(record, dict) else None)


def _stamp_role_inbox_delivered(state_service: Any, job_id: str) -> bool:
    """Upgrade the job's completion_reach to role_inbox_delivered.

    Returns whether the stamp was written. Best-effort and LOUD, mirroring
    ``record_completion_reach``: a stamp that cannot be written leaves the
    pre-stamped unreached value in place, so a delivered-but-unstamped job is
    listed in the drain a second time rather than being lost. Over-reporting an
    unreached job is recoverable; silently dropping one is not.
    """
    try:
        metadata = _read_job_metadata(state_service, job_id)
        if metadata is None:
            logger.warning(
                "job %s not readable after delivery; completion_reach left unreached (it will be listed by the drain again)",
                job_id,
            )
            return False
        write_job_metadata(
            state_service,
            FRAMEWORK_NAMESPACE,
            FRAMEWORK_ASYNC_JOBS_TABLE,
            job_id,
            {**metadata, COMPLETION_REACH_KEY: REACH_ROLE_INBOX_DELIVERED},
        )
    except Exception:  # a failed stamp must never undo a delivery
        logger.error(
            "failed to stamp %s for job %s after a successful delivery; the unreached stamp stands and the drain will list it again",
            REACH_ROLE_INBOX_DELIVERED,
            job_id,
            exc_info=True,
        )
        return False
    return True


class PeerDelivery:
    """Delivery to peers over the live bridge collaborators it was built with."""

    def __init__(
        self,
        *,
        bridge_manager: BridgeSessionManager | None,
        peer_registry: PeerRegistry | None,
        session_manager: ISessionManager | None,
        plugin_name: str,
        get_state_service: Callable[[], Any],
        require_service: Callable[[], AgentMessagingService],
    ) -> None:
        self._bridge_manager = bridge_manager
        self._peer_registry = peer_registry
        self._session_manager = session_manager
        self.name = plugin_name
        self._get_state_service = get_state_service
        self._require_service = require_service

    def _handover_service(self) -> Any:
        """The messaging service the REL-04 notices dispatch through, or ``None``.

        ``_require_service`` builds the service on first use, so the raw
        ``_service`` attribute is not a substitute for it. Only built when the
        bridge collaborators exist: without them a notice cannot be dispatched
        at all, and building the service would be wasted work that can raise on
        a plugin whose orchestrator is not injected.
        """
        if self._bridge_manager is None or self._peer_registry is None:
            return None
        return self._require_service()

    def _claimant_session_id(self, agent_instance_id: str) -> str:
        """A session's stable id from its live ``peer_binding`` row (REL-07(1)).

        ``peer_holds_role`` reads it here rather than trusting a caller-supplied
        session id — the whole point of that verb is that it compares PULL-TRUTH.
        The claim path sources the same value inside
        :func:`role_claim.claim_role_for_session`, from the same registry.
        Returns ``""`` when the bridge is not started or the instance is
        unregistered.
        """
        if self._peer_registry is None:
            return ""
        return self._peer_registry.agent_session_id_for_instance(agent_instance_id)

    def _dispatch_actor_from_state(self, state: dict[str, Any]) -> DispatchActor:
        """Derive managed-dispatch authority from a server-derived identity."""
        try:
            principal = extract_authenticated_principal(state)
        except PermissionError as exc:
            instance_id = str(state.get("inference_vertex_session_id") or state.get("caller_attribution_instance_id") or "").strip()
            if not instance_id:
                raise VerbError("dispatch_authentication_required", str(exc)) from exc
            session_id = self._claimant_session_id(instance_id)
            if not session_id:
                raise VerbError(
                    "dispatch_identity_unregistered",
                    "Registered local bridge identity has no live peer binding.",
                ) from exc
            return DispatchActor(
                agent_instance_id=instance_id,
                agent_session_id=session_id,
                authority_source="live_peer_binding",
            )
        instance_id = principal.agent_instance_id.strip()
        session_id = self._claimant_session_id(instance_id)
        if not instance_id or not session_id:
            raise VerbError(
                "dispatch_identity_unregistered",
                "Authenticated caller has no registered durable session identity.",
            )
        return DispatchActor(
            agent_instance_id=instance_id,
            agent_session_id=session_id,
            authority_source="oauth_principal",
        )

    # ------------------------------------------------------------------
    # NativeWakeAdapter — claude_code self-wake
    # ------------------------------------------------------------------

    def wake(
        self,
        *,
        recipient_parent_pid: int | None,
        delivered_prose: str,
        sender_agent_id: str,
        sender_agent_instance_id: str,
        sender_session_label: str,
        thread_id: str,
        message_id: str,
        reply_to_role: str = "",
        sender_agent_session_id: str = "",
        delivery_meta: Mapping[str, object] | None = None,
    ) -> str:
        """Implement NativeWakeAdapter for agent_id='claude_code'.

        Pairs the recipient's bridge by ``parent_pid`` and appends a
        post_message event carrying an envelope that embeds the sender's
        identity (native channel is text-only — no meta field rides
        along, so the receiver reconstructs targeted-reply args from the
        prose).  ``delivery_meta`` (v10 Control #5 / Q3-revised) is merged onto
        the bridge-event meta — for a role send it carries the role keys so the
        holder's forwarder confirms delivery (this wake is the SAME bridge queue
        as queued_notification, NOT a direct push). Raises on failure — the loop-prevention
        contract treats IMPORTANT delivery as a hard promise, so silent drops
        are not acceptable.
        """
        manager = self._bridge_manager
        registry = self._peer_registry
        if manager is None or registry is None:
            raise RuntimeError(
                "claude_code wake: bridge interface is not started",
            )
        if recipient_parent_pid is None:
            raise RuntimeError(
                "claude_code wake requires recipient parent_pid; the recipient bridge has no parent_pid (older client build)",
            )
        bridge = _find_claude_code_bridge_by_parent_pid(
            manager=manager,
            peer_registry=registry,
            parent_pid=recipient_parent_pid,
        )
        if bridge is None:
            raise RuntimeError(
                f"no open claude_code bridge with parent_pid={recipient_parent_pid}",
            )
        label_segment = f' "{sender_session_label}"' if sender_session_label else ""
        reply_hint = build_wake_reply_hint(
            reply_to_role=reply_to_role,
            sender_agent_id=sender_agent_id,
            sender_agent_instance_id=sender_agent_instance_id,
            thread_id=thread_id,
            message_id=message_id,
            # A2: the sender's stable session key, so a reply still resolves once
            # the instance id in this hint has rotated.
            sender_agent_session_id=sender_agent_session_id,
        )
        envelope = f"[peer:{sender_agent_id}{label_segment} instance={sender_agent_instance_id}] {delivered_prose}"
        # An empty hint (the scheduler sentinel has no address to reply to) leaves
        # the envelope bare rather than ending in a blank line.
        if reply_hint:
            envelope = f"{envelope}\n\n{reply_hint}"
        # Synthetic flow_id keeps the bridge subprocess emitting a
        # non-empty meta.flow_id on the resulting channel notification.
        meta: dict[str, object] = {
            "flow_id": f"peer-wake-{message_id}",
            "thread_id": thread_id,
            "message_id": message_id,
        }
        # v10 Control #5: a role send merges its role keys so the holder's
        # forwarder recognises the role delivery on /events and confirms it.
        if delivery_meta:
            meta.update(delivery_meta)
        manager.append_event(
            bridge.bridge_id,
            EVENT_POST_MESSAGE,
            envelope,
            meta=meta,
        )
        manager.touch(bridge.bridge_id)
        return bridge.bridge_id

    def _mint_session_id(self, solet_name: str) -> str:
        if self._session_manager is None:
            raise RuntimeError(
                f"{self.name}: session_manager not injected; cannot mint session_id for bridge open",
            )
        session_id = self._session_manager.create_session(
            namespace=PLUGIN_NAME,
            context_type="bridge",
        )
        return session_id

    # ------------------------------------------------------------------
    # Internals — bridge-delivery shared body
    # ------------------------------------------------------------------

    def _deliver_payload(
        self,
        *,
        event_type: str,
        payload_key: str,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        manager = self._bridge_manager
        if manager is None:
            return _failure_result(
                code=_ERR_NO_ACTIVE_BRIDGE,
                message="bridge interface is not started",
            )
        bridge_id = str(params.get("bridge_id") or "")
        if not bridge_id:
            return _failure_result(
                code=_ERR_NO_ACTIVE_BRIDGE,
                message="bridge_id missing from delivery params",
            )
        payload = params.get(payload_key)
        if not isinstance(payload, dict):
            return _failure_result(
                code=_ERR_PROCESS_CALL_FAILED,
                message=(f"{payload_key} must be a dict; got {type(payload).__name__}"),
            )
        # ``QueuedEvent.content`` is a string field; structured payloads
        # are JSON-serialized so the MCP client can decode the
        # event_type-discriminated body on receipt.
        import json  # keep heavy imports local to the path

        content_json = json.dumps(
            {
                "payload": dict(payload),
                "source_process_key": str(
                    params.get("source_process_key") or "",
                ),
            },
            default=str,
        )
        try:
            manager.append_event(
                bridge_id,
                event_type,
                content_json,
                meta={
                    "flow_id": state.get("flow_id"),
                    "session_id": state.get("session_id"),
                    "source_process_key": str(
                        params.get("source_process_key") or "",
                    ),
                },
            )
        except BridgeNotFoundError:
            # A bridge-delivery action is terminal by contract. Once the
            # originating bridge is gone there is no caller left to receive
            # either this payload or an inference-formatted explanation.
            # Log the transport drop and complete with zero continuation
            # actions so a failed delivery cannot trigger another delivery.
            logger.warning(
                "%s: dropping %s for closed or missing bridge %s (source_process_key=%s)",
                self.name,
                event_type,
                bridge_id,
                str(params.get("source_process_key") or ""),
            )
            return _success_result(data={"status": "dropped_bridge_gone"})
        except BridgeQueueFullError:
            return _failure_result(
                code=_ERR_QUEUE_FULL,
                message="Bridge event queue is full",
            )
        return _success_result(data={"status": "queued"})


__all__ = [
    "PeerDelivery",
    "_extract_message",
    "_find_bridge_by_session",
    "_format_job_completion_message",
    "_stamp_role_inbox_delivered",
]
