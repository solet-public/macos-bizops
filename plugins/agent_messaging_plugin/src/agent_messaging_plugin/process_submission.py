"""Submit bridge process calls and attribute their originating session."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from ananta.core.domain.error_codes import ErrorCode
from ananta.core.result_processing import ErrorProcessorKind, ResultProcessorKind
from ananta.core.state.job_completion_route import BRIDGE_WAIT_ATTACHED_KEY
from ananta.error_handling import FrameworkError

from .bridge_failures import ARGUMENT_ERROR_PASSTHROUGH_CODES, ERR_DEPENDENCIES_NOT_READY, ERR_NO_BRIDGE, ERR_PROCESS_CALL_FAILED, MISSING_ARGUMENTS_ERROR_CODE, BridgeError, log_mcp_failure
from .constants import PLUGIN_NAME
from .role_binding_store import list_roles_for_agent_instance

if TYPE_CHECKING:
    from collections.abc import Callable

    from .bridge_access import BridgeAccess
    from .models import BridgeSessionState
    from .peer_registry import PeerRegistry

logger = logging.getLogger(__name__)


# Process keys for the bridge-delivery EDGE_SINK pair.  Kept here (not in
# constants.py) because the dispatcher contract (process_call's async
# completion path) is local to the bridge surface.
DELIVER_RESULT_PROCESS_KEY: Final[str] = f"plugin::{PLUGIN_NAME}::deliver_result"
DELIVER_ERROR_PROCESS_KEY: Final[str] = f"plugin::{PLUGIN_NAME}::deliver_error"


COMPLETION_ROUTE_ROLE_KEY: Final[str] = "completion_route_role"
"""Flow ``trigger_data`` key naming where this flow's job completion is delivered.

Its READER is ``ananta.core.state.job_completion_route`` (which restates the
literal, matching the ``bridge_process_call`` precedent in
``job_completion_reach``); this module is its sole WRITER.

Deliberately NOT a member of the ``caller_attribution_*`` family, though it is
stamped from the same resolved value at the same instant. That family is
documented as single-consumer — read only by the send verbs' sender-stamping —
so that an attributed CLI call can never re-point a flow's inference vertex, and
a second reader would spend a bright line that is worth more intact than the one
key it saves. The two also carry DIFFERENT predicates: attribution records who
called, this records where a completion should land. They coincide today and are
free to diverge (a caller routing completions to a coordinator lane, or opting
out of push delivery, changes one and not the other).

ABSENT means unaddressable and is never guessed: written only when a durable
role was actually resolved, so completion delivery reads presence as permission.
"""


def _role_for_instance(
    state_service: Any,
    agent_instance_id: str,
    *,
    purpose: str,
) -> str:
    """The durable role held by ``agent_instance_id``, or "" — degrade-silent.

    Single lookup shared by the two role tags a ``process_call`` flow carries:
    the originating bridge's own role (``inference_vertex_role``) and, for an
    unregistered caller, the role of the session its §34.6 attribution key
    resolved to (``caller_attribution_role``). ``purpose`` names the caller in
    the degrade log so the two stay distinguishable in a fault trace.

    Module-level rather than a method so it depends on the state service alone
    — the surface's own methods are bound onto minimal duck-typed harnesses in
    the smokes, and a method-to-method call would couple those to the whole
    class.
    """
    if state_service is None or not agent_instance_id:
        return ""
    try:
        roles = list_roles_for_agent_instance(state_service, agent_instance_id)
    except Exception:  # noqa: BLE001 — degrade to roleless; never break dispatch
        logger.warning(
            "role lookup for %s failed (agent_instance_id=%s); degrading to roleless tag — process_call dispatch proceeds",
            purpose,
            agent_instance_id,
            exc_info=True,
        )
        return ""
    return roles[0] if roles else ""


@dataclass(frozen=True, slots=True)
class CallerAttribution:
    """§34.6: SERVER-DERIVED sender provenance for an unregistered caller.

    An unregistered caller (the local CLI's one-shot bridge) asserts only an
    opaque ``agent_session_id``; every field here is read out of the peer
    registry row that key resolved to, never out of the request. All-empty is
    the honest "could not resolve" state, and the send path treats it exactly
    as it treats a caller that supplied nothing — the system sentinel.
    """

    agent_id: str = ""
    agent_instance_id: str = ""
    session_label: str = ""
    role: str = ""

    def as_trigger_fields(self) -> dict[str, object]:
        """The ``caller_attribution_*`` keys for a flow's ``trigger_data``.

        Deliberately a SEPARATE key family from ``inference_vertex_*``: that
        one is consumed by the inference-vertex resolver to bind a per-bridge
        ``SessionInferenceProvider``, so reusing it would route a CLI-triggered
        flow's INFERENCE to the attributed session — far outside attribution.
        """
        return {
            "caller_attribution_agent_id": self.agent_id,
            "caller_attribution_instance_id": self.agent_instance_id,
            "caller_attribution_label": self.session_label,
            "caller_attribution_role": self.role,
        }


class ProcessSubmission:
    """Dispatch and attribute calls from bridge sessions."""

    def __init__(
        self,
        action_factory: Any,
        flow_manager: Any,
        compilation_context_builder: Any,
        state_service: Any | None,
        peer_registry: PeerRegistry | None,
        access: BridgeAccess,
    ) -> None:
        self._action_factory = action_factory
        self._flow_manager = flow_manager
        self._compilation_context_builder = compilation_context_builder
        self._state_service = state_service
        self._peer_registry = peer_registry
        self._access = access
        # B1 Finding-B: vault lookup wired after readiness. Until then, callers resolve as non-operators.
        self._operator_equivalent_check: Callable[[str], bool] | None = None

    def process_call(
        self,
        process_key: str,
        arguments: dict[str, Any],
        *,
        trigger_data: dict[str, Any] | None = None,
        deliver_to_bridge: bool = True,
    ) -> dict[str, Any]:
        """Submit a process invocation against a bridge-bound session.

        ``trigger_data`` is required to carry ``bridge_id`` and
        ``session_id``; the HTTP route layer is responsible for sourcing
        both from its bridge lookup before delegating here.

        M5 §14.5: bridge is resolved BEFORE per-session policy check
        so the check operates on bridge state (client_id + allowlist),
        not on global export policy alone.
        """
        self._access.require_export_enabled()
        self._require_dispatch_dependencies()
        self._access.validate_process_call_inputs(process_key, arguments)

        ctx = trigger_data or {}
        bridge_id = ctx.get("bridge_id")
        session_id = ctx.get("session_id")
        if not isinstance(bridge_id, str) or not isinstance(session_id, str):
            raise BridgeError(
                ERR_NO_BRIDGE,
                "trigger_data must include bridge_id and session_id",
            )
        bridge = self._access.resolve_bridge(bridge_id)
        bridge.touch()
        # M5 §14.5: enforce per-session allowlist after bridge is resolved.
        self._access.validate_process_against_session_policy(process_key, bridge)

        reason_raw = ctx.get("reason")
        reason = str(reason_raw) if isinstance(reason_raw, str) and reason_raw.strip() else f"Direct process call: {process_key}"
        try:
            return self.submit_process_call(
                bridge=bridge,
                process_key=process_key,
                arguments=arguments,
                reason=reason,
                deliver_to_bridge=deliver_to_bridge,
                bridge_wait_attached=ctx.get(BRIDGE_WAIT_ATTACHED_KEY) is True,
            )
        except Exception as exc:
            log_mcp_failure(
                logger,
                tool="process_call",
                arguments={"process_key": process_key},
                recognized_tools=("process_call",),
                stage="call_submission",
                error=exc,
                bridge_id=bridge.bridge_id,
            )
            raise

    def submit_process_call(
        self,
        *,
        bridge: BridgeSessionState,
        process_key: str,
        arguments: dict[str, Any],
        reason: str,
        deliver_to_bridge: bool,
        bridge_wait_attached: bool = False,
    ) -> dict[str, Any]:
        # Fire-and-forget dispatch — the result flows back through the
        # bridge-delivery dispatcher to deliver_result / deliver_error,
        # never through inference.
        session_id = bridge.session_id

        def create_flow_for_call(parent: str) -> str:
            return self._flow_manager.create_flow(
                session_id=parent,
                trigger_type="bridge_process_call",
                trigger_data=self.build_process_call_trigger_data(
                    bridge=bridge,
                    process_key=process_key,
                    reason=reason,
                    inference_vertex_role=self.resolve_originating_role(bridge),
                    operator_equivalent=self.resolve_operator_equivalent(bridge),
                    caller_attribution=self.resolve_caller_attribution(bridge),
                    bridge_wait_attached=bridge_wait_attached,
                ),
                priority=5,
            )

        try:
            flow_id = create_flow_for_call(session_id)
        except FrameworkError as exc:
            if exc.error_code != "flow_manager.session_missing":
                raise
            session_id = self._access.bridge_manager.renew_session(bridge, session_id)
            logger.info("Renewed expired session for bridge %s", bridge.bridge_id)
            flow_id = create_flow_for_call(session_id)
        action_def: dict[str, Any] = {
            "process_key": process_key,
            "arguments": arguments,
            "notes": reason,
            "session_id": session_id,
            "flow_id": flow_id,
        }
        if deliver_to_bridge:
            action_def.update(
                {
                    "result_processor_kind": ResultProcessorKind.BRIDGE_DELIVERY.value,
                    "error_processor_kind": ErrorProcessorKind.BRIDGE_DELIVERY.value,
                },
            )
        else:
            action_def.update(
                {
                    "result_processor": None,
                    "error_processor": None,
                    "result_processor_kind": None,
                    "error_processor_kind": None,
                },
            )
        try:
            compilation_context = self._compilation_context_builder.build_context(
                session_id=session_id,
                flow_id=flow_id,
            )
            action_id = self._action_factory.submit_action_definition(
                action_definition=action_def,
                context=compilation_context,
            )
        except Exception as exc:
            self._flow_manager.update_flow_status(flow_id, "failed")
            logger.error("process_call dispatch failed: %s", exc, exc_info=True)
            error_code = getattr(exc, "error_code", None)
            if isinstance(error_code, str) and error_code in ARGUMENT_ERROR_PASSTHROUGH_CODES:
                raise BridgeError(error_code, str(exc)) from exc
            raise BridgeError(ERR_PROCESS_CALL_FAILED, str(exc), status=self._caller_error_status(error_code, process_key)) from exc
        return {
            "status": "queued",
            "action_id": action_id,
            "flow_id": flow_id,
            "process_key": process_key,
        }

    def _require_dispatch_dependencies(self) -> None:
        missing: list[str] = []
        if self._flow_manager is None:
            missing.append("flow_manager")
        if self._action_factory is None:
            missing.append("action_factory")
        if self._compilation_context_builder is None:
            missing.append("compilation_context_builder")
        if missing:
            raise BridgeError(
                ERR_DEPENDENCIES_NOT_READY,
                f"Required services not injected: {', '.join(missing)}",
            )

    def _caller_error_status(self, error_code: object, process_key: str) -> int | None:
        """The 4xx for a refusal that is the caller's mistake, else ``None`` (a server fault, 500).

        An unknown process and a missing required argument keep the generic
        ``bridge.process_call_failed`` code and message (the seed-factory CI
        matches that body), so the HTTP status is the only thing that tells the
        caller its own request was wrong. An unknown process is the caller's
        mistake only when the registry is intact and lacks the key; a registry
        that is not a dict, or whose entry for the key is malformed, is a fault.
        """
        if error_code == MISSING_ARGUMENTS_ERROR_CODE:
            return 400
        if error_code == ErrorCode.ACTION_PROCESS_NOT_FOUND:
            registered = self._action_factory.process_registry.get("processes")
            if isinstance(registered, dict) and process_key not in registered:
                return 404
        return None

    def resolve_originating_role(self, bridge: BridgeSessionState) -> str:
        """◆R2: the durable role name held by the originating bridge, or "".

        Reverse-lookup over ``agent_role_binding`` (the sole resolution
        authority) via ``role_binding_store`` — the same table
        ``peer_send_by_name`` routes over, never a parallel path. The role
        is written into the flow's ``trigger_data`` so the Phase-5 vertex
        resolver can bind BY ROLE (agent_instance_id is minted fresh per
        bridge launch and cannot survive a restart / reconnect; the durable
        role can). v1 assumes a session holds at most one inference-vertex
        role; the first (sorted) is chosen deterministically. Empty string
        when the bridge holds no role, has no instance identity yet, or no
        state service is bound — all of which the resolver treats as the
        roleless / instance-only path.

        B1 (Rev-C): the role tag is ANCILLARY — role="" still routes
        correctly via the instance path. This lookup runs as an argument to
        ``create_flow`` on the PRIMARY MCP surface (every bridge
        ``process_call``), OUTSIDE the caller's error envelope, so any
        ``query_state`` fault (e.g. a transient PoolTimeout under scram)
        MUST degrade to roleless here rather than break dispatch. Tag write
        can degrade, never break — swallow ANY lookup error and return "".
        """
        return _role_for_instance(
            self._state_service,
            bridge.agent_instance_id or "",
            purpose="inference_vertex_role",
        )

    def resolve_caller_attribution(
        self,
        bridge: BridgeSessionState,
    ) -> CallerAttribution:
        """§34.6: derive sender provenance for an UNREGISTERED caller, or empty.

        The local CLI opens a one-shot bridge and deliberately never registers
        a peer identity (registering would sweep its own session's registry row
        by ``session_label`` and delete it again at close), so
        ``bridge.agent_instance_id`` is empty and every CLI-originated send was
        stamped ``System (Scheduler)``. The caller instead supplies the opaque
        launcher-exported ``agent_session_id`` at ``bridge/open``; the identity
        is read HERE, out of the peer-registry row that key resolves to — the
        caller asserts a routing key, the server binds the content.

        Skipped entirely for a bridge that HAS registered: its own registered
        identity already flows through ``inference_vertex_*`` and is strictly
        better evidence than a key the caller typed.

        Degrade-silent on every fault, matching
        :meth:`resolve_originating_role`: this runs outside the caller's error
        envelope on every ``process_call``, and
        ``resolve_by_agent_session_id`` raises ``PeerSessionAmbiguousError``
        when one session id somehow carries two live bindings. Attribution is
        best-effort provenance — never a precondition for dispatch.
        """
        if bridge.agent_instance_id or not bridge.caller_agent_session_id:
            return CallerAttribution()
        if self._peer_registry is None:
            return CallerAttribution()
        try:
            binding = self._peer_registry.resolve_by_agent_session_id(
                bridge.caller_agent_session_id,
            )
        except Exception:  # noqa: BLE001 — degrade to unattributed; never break dispatch
            logger.warning(
                "caller attribution lookup failed (agent_session_id=%s); degrading to the system sentinel — dispatch proceeds",
                bridge.caller_agent_session_id,
                exc_info=True,
            )
            return CallerAttribution()
        if binding is None:
            return CallerAttribution()
        return CallerAttribution(
            agent_id=binding.agent_id,
            agent_instance_id=binding.agent_instance_id,
            session_label=binding.session_label,
            role=_role_for_instance(
                self._state_service,
                binding.agent_instance_id,
                purpose="caller_attribution_role",
            ),
        )

    def set_operator_equivalent_check(
        self,
        callback: Callable[[str], bool],
    ) -> None:
        """Wire the vault ``is_operator_equivalent`` lookup (post-readiness).

        Mirrors ``SessionLedgerService.set_operator_equivalent_check`` — the
        bridge plugin calls this once the vault OAuth registry is live, so a
        VERIFIED operator_equivalent client keeps operator authority
        (``for_operator_equivalent``) after the no-auth flip. Until wired, the
        check resolves to non-operator (the safe default).
        """
        self._operator_equivalent_check = callback

    def resolve_operator_equivalent(self, bridge: BridgeSessionState) -> bool:
        """Whether the bridge's OAuth client is operator_equivalent in the vault.

        B1 Finding-B: authority derives from the AUTHORITATIVE
        ``oauth_client.operator_equivalent`` record (via the wired vault
        lookup), never from the export-policy allowlist. Degrade-safe like
        :meth:`resolve_originating_role`: an unset callback, an empty
        client_id (stdio / no-auth bridge), or a throwing lookup all resolve to
        False — the stamp is an authority TAG that can degrade, never break
        dispatch, and False (non-operator) is the safe default.
        """
        if self._operator_equivalent_check is None or not bridge.client_id:
            return False
        try:
            return bool(self._operator_equivalent_check(bridge.client_id))
        except Exception:  # noqa: BLE001 — degrade to non-operator; never break dispatch
            logger.warning(
                "operator_equivalent check threw for client_id=%s; degrading to non-operator (dispatch proceeds)",
                bridge.client_id,
                exc_info=True,
            )
            return False

    @staticmethod
    def build_process_call_trigger_data(
        *,
        bridge: BridgeSessionState,
        process_key: str,
        reason: str,
        inference_vertex_role: str,
        operator_equivalent: bool,
        caller_attribution: CallerAttribution = CallerAttribution(),  # noqa: B008 — frozen+slots dataclass, immutable shared default
        bridge_wait_attached: bool = False,
    ) -> dict[str, object]:
        """Build the per-call trigger_data carried through the flow service.

        M5 §14.8: includes ``authenticated_principal`` so service handlers
        can do server-side authz on bridge identity. The principal is
        lifted into the handler's ``state`` dict by
        :meth:`ActionCallContext.inject_session_context` at dispatch time.
        Empty client_id (stdio bridges) carries an absent principal —
        handlers that require it raise ``PermissionError`` per the
        ``acknowledge_quarantine`` precedent in M1.
        """
        trigger: dict[str, object] = {
            "source_namespace": PLUGIN_NAME,
            "bridge_id": bridge.bridge_id,
            "session_id": bridge.session_id,
            "process_key": process_key,
            "reason": reason,
            "bridge_plugin_namespace": PLUGIN_NAME,
            "deliver_result_process_key": DELIVER_RESULT_PROCESS_KEY,
            "deliver_error_process_key": DELIVER_ERROR_PROCESS_KEY,
            # D-IF7 / v4 §6 + CR-v3-3: tag the flow with the originating
            # bridge's agent_instance_id so the inference-service wrapper
            # can look up a per-bridge SessionInferenceProvider via
            # AgentMessagingPlugin.session_inference.get_inference_provider(...). Empty
            # string when the bridge has not yet registered a peer
            # identity — the wrapper treats absent / empty / unknown
            # identically (fallback to default_inference_plugin).
            "inference_vertex_session_id": bridge.agent_instance_id or "",
            # ◆R2 (Phase 5): the DURABLE role held by the originating
            # session. agent_instance_id is ephemeral (minted per bridge
            # launch) so a flow tagged with a now-dead instance cannot
            # resolve to a restarted session; the role can. The resolver
            # binds BY ROLE first (role → current instance via
            # agent_role_binding), falling back to the instance tag only
            # for roleless sessions. Empty string when the bridge holds no
            # role.
            "inference_vertex_role": inference_vertex_role,
            # §34.6: SERVER-DERIVED provenance for an unregistered caller (the
            # local CLI). A separate key family from ``inference_vertex_*`` on
            # purpose — only the send verbs' sender-stamping reads these, so an
            # attributed CLI call can never re-point the flow's inference
            # vertex at the attributed session. All-empty for every registered
            # caller and for an unresolvable key.
            **caller_attribution.as_trigger_fields(),
        }
        # Lane W: the completion-delivery ROUTE, stamped here from the same
        # already-resolved attribution value rather than re-derived at
        # completion time. Conditional on purpose — see
        # COMPLETION_ROUTE_ROLE_KEY: presence IS the permission to push, so a
        # roleless caller must leave the key absent rather than carry "".
        if caller_attribution.role:
            trigger[COMPLETION_ROUTE_ROLE_KEY] = caller_attribution.role
        if bridge_wait_attached:
            trigger[BRIDGE_WAIT_ATTACHED_KEY] = True
        if bridge.client_id:
            trigger["authenticated_principal"] = {
                "client_id": bridge.client_id,
                "agent_id": bridge.agent_instance_id or "",
                "agent_instance_id": bridge.agent_instance_id or "",
                "bridge_id": bridge.bridge_id,
                "session_id": bridge.session_id,
                # B1 Finding-B: a VERIFIED operator_equivalent OAuth client
                # resolves to for_operator_equivalent (is_operator_like) in
                # build_call_context, preserving operator authority after the
                # no-auth flip. Default False → for_external (non-operator).
                "operator_equivalent": operator_equivalent,
            }
        return trigger
