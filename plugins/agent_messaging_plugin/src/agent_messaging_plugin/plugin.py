"""``agent_messaging_plugin`` — consolidated bridge plugin.

This plugin wears three hats (see plugin.yaml for the headline summary):

1. **AgentMessagingServiceInterface** — durable ``core__agent_thread`` /
   ``core__agent_message`` schema host for peer messaging and the
   session-ledger's unscoped thread/message reads.
2. **IOInterfacePlugin** — ``start_interface`` / ``stop_interface`` /
   ``post_message`` / ``get_supported_capabilities``.  The solet
   delivers prose to Claude Code (or any MCP-connected peer) through this surface.
3. **Bridge service** — FastAPI HTTP API on a dynamically allocated
   port, peer registry with multi-instance routing, bridge sessions
   with long-poll event queues, native-wake adapter for
   ``agent_id="claude_code"``, and the bridge-delivery EDGE_SINK pair
   (``deliver_result`` / ``deliver_error``).

The plugin intentionally does NOT register through the service-binding
system (``ServiceName`` enum + ``service_bindings.json``).  Bound
ServiceProviders are skipped from the ``plugin::<name>::*`` registry
namespace by ``process_registry/builder.py::_should_skip_plugin``,
which would hide ``peer_send`` / ``peer_send_by_name`` / the
session-lifecycle EDGE processes from ``submit_action_definition``.
``AgentMessagingServiceInterface`` is satisfied by structural
delegation; callers resolve us via
``plugin_manager.plugins["agent_messaging_plugin"]`` and call our
public methods directly.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import secrets
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from ananta.core.actions.action_metadata import (
    ContextHandling,
    MergeErrorProcessorCustomizations,
    MergeResultProcessorCustomizations,
    ParameterMetadata,
    ParameterType,
    ReturnValueSchema,
    platform_process,
)
from ananta.core.domain.enums import ProcessorPolicyCategory
from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_base import ServicePlugin
from ananta.core.runtime import write_routerless_bridge_port_file
from ananta.interfaces.agent_messaging_service_interface import (
    AgentMessagingServiceInterface,
    ScheduleTarget,
    ScheduleTargetObservation,
)
from ananta.interfaces.edge_process_provider import (
    EdgeProcessDefinition,
    EdgeProcessProvider,
)
from ananta.interfaces.io_capabilities import IOCapability
from ananta.interfaces.io_interface_plugin import IOInterfacePlugin
from ananta.llm.agent_messaging.models import PeerInbox, PeerInboxRequest, TextPart
from ananta.llm.agent_messaging.role_binding import is_system_role
from ananta.llm.agent_messaging.schema import (
    get_agent_direct_wake_schema,
    get_agent_messaging_schema,
    get_agent_role_message_schema,
    get_role_covered_mark_schema,
    get_role_read_schema,
)
from ananta.llm.agent_messaging.service import (
    AgentMessagingError,
    AgentMessagingService,
    AgentRequestInvalidError,
)
from ananta.llm.session_ledger.trigger_data import caller_instance_id

from . import choreography_jobs, fleet_qualification, plugin_startup, session_spawn_params
from ._permission_prompt_state import permission_prompt_state
from .bridge_diagnostics import BridgeDiagnostics
from .bridge_http_server import BridgeServers
from .bridge_lifecycle import (
    BridgeLifecycleSweeper,
    purge_preboot_bindings,
)
from .bridge_runtime_config import (
    _AA_API_KEY_VAULT_NAME,
    _build_bridge_runtime_config,
    _build_session_lifecycle_policy_config,
    _resolve_config_provider,
    _resolve_solet_name,
)
from .bridge_sessions import (
    BridgeNotFoundError,
    BridgeQueueFullError,
    BridgeSessionManager,
)
from .caller_provenance import (
    CallerProvenanceError,
)
from .caller_provenance import (
    resolve_caller_provenance as lifecycle_resolve_caller_provenance,
)
from .channel_support import channel_carries_message
from .choreography_verbs import (
    check_choreography_job_status as lifecycle_check_choreography_job_status,
)
from .constants import (
    PLUGIN_NAME,
    SYSTEM_AGENT_ID,
    SYSTEM_SCHEDULER_ID,
)
from .context_status_verbs import report_context_status as lifecycle_report_context_status
from .context_status_verbs import session_context_status as lifecycle_session_context_status
from .delivery_drive import (
    CodexPickupStore,
    get_delivery_pickup_schema,
    start_delivery_drives,
    stop_delivery_drives,
)
from .dispatch_tier_selection import TierSelectionError
from .fleet_status import FleetStatusError
from .fleet_status import fleet_status as lifecycle_fleet_status
from .gauge_series import (
    session_context_status_history as gauge_session_context_status_history,
)
from .inference_directory import SessionInferenceDirectory
from .model_capability_store import CatalogError
from .model_capability_verbs import (
    read_model_capability_catalog as catalog_read,
)
from .model_capability_verbs import (
    read_model_capability_history as catalog_history,
)
from .model_capability_verbs import (
    read_pool_readings_view as pool_reading_read,
)
from .model_capability_verbs import (
    record_model_capability_cell as catalog_record_cell,
)
from .model_capability_verbs import (
    record_pool_reading as pool_reading_record,
)
from .model_capability_verbs import (
    reinstate_model_capability_cell as catalog_reinstate_cell,
)
from .model_capability_verbs import (
    retract_pool_reading as pool_reading_retract,
)
from .model_capability_verbs import (
    select_dispatch_tier as catalog_select_tier,
)
from .model_capability_verbs import (
    withdraw_model_capability_cell as catalog_withdraw_cell,
)
from .model_cell_enablement import read_model_cell_policy, set_model_cells_enabled
from .model_kind_rule_layer import NoRuleServesError
from .model_kind_rule_layer import select_model_cell_for_kind as select_kind_cell
from .operation_jobs import JOB_RETURN_SCHEMA, AsyncJobs, RegisteredOperations
from .peer_delivery import (
    PeerDelivery,
    _extract_message,
    _find_bridge_by_session,
    _format_job_completion_message,
    _stamp_role_inbox_delivered,
)
from .peer_direct_reads import (
    PEER_INBOX_DEFAULT_LIMIT,
    PeerInboxReadRefusedError,
    read_holds_role,
    read_peer_inbox_for_session,
)
from .peer_dispatch import (
    NativeWakeError,
    binding_is_live,
    dispatch_peer_send,
    dispatch_role_send,
)
from .peer_list_view import serialize_peer_list
from .peer_registry import (
    PeerAmbiguousError,
    PeerRegistry,
    PeerSessionAmbiguousError,
    PeerUnreachableError,
)
from .peer_send_outcome import read_peer_send_outcome
from .platform_surface import PlatformSurface
from .release_identity import running_release_id
from .retired_role_registry import (
    RetiredRoleRegistryError,
    read_retired_role_registry,
    retire_role_for_caller,
)
from .role_binding_store import (
    RoleBindingMalformedError,
    RoleBindingVacantError,
    holds_role,
    release_role_binding_v4,
    resolve_role_binding,
    resolve_role_binding_v4,
    run_cutover_migration_at_readiness,
    sole_role_for_reply_address,
)
from .role_claim import (
    RoleClaimFailure,
    RoleClaimOrigin,
    claim_role_for_session,
)
from .role_send_sender import (
    _coerce_role_receipt_candidates,
    _live_holder_label,
    _resolve_role_send_sender,
    _retire_role_call,
    _retired_role_refusal,
    _sender_principal_kind_from_state,
)
from .schema import (
    get_accepted_authorization_schema_definition,
    get_agent_role_binding_schema_definition,
    get_peer_binding_schema_definition,
    get_role_model_schema_definition,
    get_session_lifecycle_schema_definition,
)
from .sender_provenance import (
    SENDER_PRINCIPAL_KIND_SYSTEM,
)
from .session_claude_mapping_ingest import (
    drain_session_claude_mapping_spool as lifecycle_drain_session_claude_mapping_spool,
)
from .session_claude_mapping_store import (
    list_session_claude_mappings as lifecycle_list_session_claude_mappings,
)
from .session_context_status_store import GAUGE_HISTORY_RETENTION
from .session_end import (
    SessionEndError,
    end_reported_session,
    finish_quiet_session,
    on_host_session_closed,
)
from .session_input_state import InputStateError, set_needs_input
from .session_launch_adapters import submit_launch
from .session_launch_jobs import SessionLaunchJobs
from .session_launch_store import get_session_launch_schema_definition
from .session_lifecycle_control import report_teardown
from .session_lifecycle_store import format_directed_by
from .session_lifecycle_verbs import (
    LIST_SESSIONS_DEFAULT_LIMIT,
    LIST_SESSIONS_MAX_LIMIT,
    VerbError,
)
from .session_lifecycle_verbs import clear_session as lifecycle_clear_session
from .session_lifecycle_verbs import compact_session as lifecycle_compact_session
from .session_lifecycle_verbs import drive_session as lifecycle_drive_session
from .session_lifecycle_verbs import list_sessions as lifecycle_list_sessions
from .session_lifecycle_verbs import report_alive as lifecycle_report_alive
from .session_lifecycle_verbs import retire_session as lifecycle_retire_session
from .session_lifecycle_verbs import session_status as lifecycle_session_status
from .session_limits import LimitError, get_session_limit_schema_definition, list_limits, set_limit
from .session_output_store import get_session_output_schema_definition
from .session_role_claim_store import delete_session_role_claim_if_still_holds
from .session_stop import StopRequestError
from .session_supply_result import CallIdentity, ReadPort
from .session_supply_result import read_accepted_user_turn as supply_read_accepted_user_turn
from .session_supply_result import read_session_supply as supply_read_session_supply
from .session_supply_result import submit_session_output as supply_submit_session_output
from .session_supply_start import SupplyFailure, SupplyPort
from .session_supply_start import ensure_session as supply_ensure_session
from .session_supply_store import get_session_supply_schema_definition
from .session_sweep import (
    SessionRoleClaimPruner,
)
from .session_usage_verbs import (
    UsageVerbError,
)
from .session_usage_verbs import (
    read_label_usage as lifecycle_read_label_usage,
)
from .session_usage_verbs import (
    read_session_usage_window as lifecycle_read_session_usage_window,
)
from .streamable_server import _BEARER_HMAC_KEY_VAULT_NAME, resolve_oauth_session_policy
from .supply_read import _kind as validate_supply_kind
from .supply_read import empty_supply_answer
from .supply_read import read_supply as read_supply_answer
from .system_slots import (
    validate_system_slot_declarations,
)
from .verb_results import (
    _ERR_SESSION_NOT_BOUND,
    _ERR_VALIDATION,
    _coerce_takeover,
    _failure_result,
    _now_iso,
    _opt_bool,
    _opt_int,
    _opt_str,
    _success_result,
)

if TYPE_CHECKING:  # pragma: no cover — type-only references
    from ananta.core.config.config_provider import ConfigProvider
    from ananta.core.state.async_job_manager import AsyncJobManager
    from ananta.llm.agent_messaging.models import (
        AgentThreadMessagesPage,
        AgentThreadsPage,
        ListAgentThreadsRequest,
        PeerSendRequest,
        PeerSendResult,
        ReadThreadMessagesRequest,
    )
    from ananta.types.schema_types import SchemaDefinition


logger = logging.getLogger(__name__)
SYSTEM_JOB_COMPLETION_ID: Final[str] = "system:job-completion"
"""Sender sentinel for a job completion pushed into a role inbox (Lane W).

Deliberately NOT :data:`SYSTEM_SCHEDULER_ID`. Two reasons, both load-bearing:
a completion is not scheduler-originated and labelling it so would be a false
provenance claim; and peer threads are keyed on
``(sender_bridge_id, peer_instance)``, so its own sentinel gives completions
their own thread per recipient instead of interleaving them with scheduler
traffic.
"""
SYSTEM_JOB_COMPLETION_LABEL: Final[str] = "System (Job Completion)"


_ALLOWANCE_READING_PROPERTIES: dict[str, ParameterMetadata] = {
    "profile_id": ParameterMetadata(type=ParameterType.STRING),
    "pool_id": ParameterMetadata(type=ParameterType.STRING),
    "consumed": ParameterMetadata(type=ParameterType.FLOAT, description="Percent of the window consumed."),
    "remaining": ParameterMetadata(type=ParameterType.FLOAT, description="Percent of the window remaining."),
    "as_of": ParameterMetadata(type=ParameterType.STRING, description="When the reading was taken, ISO-8601 UTC."),
    "next_reset_at": ParameterMetadata(
        type=ParameterType.STRING,
        description="Window reset instant; null when only expires_at was given.",
    ),
    "expires_at": ParameterMetadata(
        type=ParameterType.STRING,
        description="Explicit expiry; null when only next_reset_at was given.",
    ),
    "effective_expiry": ParameterMetadata(
        type=ParameterType.STRING,
        description="The earlier of next_reset_at and expires_at; the reading stops counting then.",
    ),
    "state": ParameterMetadata(type=ParameterType.STRING, description="current or expired, judged at call time."),
    "source": ParameterMetadata(type=ParameterType.STRING),
    "recorded_by": ParameterMetadata(type=ParameterType.STRING),
    "recorded_at": ParameterMetadata(type=ParameterType.STRING),
    "history_appended": ParameterMetadata(
        type=ParameterType.BOOLEAN,
        description="Whether the immutable history snapshot was appended.",
    ),
    "history_error": ParameterMetadata(
        type=ParameterType.STRING,
        description="History append failure; the current reading write stood.",
    ),
}


class AgentMessagingPlugin(
    RegisteredOperations,
    ServicePlugin,
    IOInterfacePlugin,
    EdgeProcessProvider,
    AgentMessagingServiceInterface,
):
    """Consolidated bridge plugin (IO + bridge + agent messaging).

    Implements ``AgentMessagingServiceInterface`` by delegating to an
    underlying :class:`AgentMessagingService`; implements
    :class:`IOInterfacePlugin` directly via ``start_interface`` /
    ``stop_interface`` / ``post_message`` / ``get_supported_capabilities``.
    Exposes ``peer_send``, the session-lifecycle EDGE processes,
    and the bridge-delivery and IO EDGE_SINK processes through
    ``@platform_process`` decorators.

    NOTE: This plugin intentionally does NOT declare
    ``service_interfaces`` (the property would mark it as a
    ServiceProvider).  Bound ServiceProviders are skipped from the
    ``plugin::<name>::*`` registry namespace
    (process_registry/builder.py::_should_skip_plugin), which would
    hide those EDGE processes from ``submit_action_definition``.
    Instead, callers resolve us via
    ``plugin_manager.plugins["agent_messaging_plugin"]`` and use our
    public methods directly.
    """

    name: str = PLUGIN_NAME

    def __init__(self) -> None:
        super().__init__()
        self.name = PLUGIN_NAME
        self._service: AgentMessagingService | None = None
        self._start_state = plugin_startup.StartState()
        # VaultServiceProxy injected via set_vault_service (W-VAULT-INTERFACE-EXTEND
        # Phase D-2, 2026-06-07). Proxy is caller-bound to this plugin's name.
        self._vault_service: object | None = None
        # Bridge / IO runtime state — populated by start_interface.
        self._bridge_manager: BridgeSessionManager | None = None
        self._peer_registry: PeerRegistry | None = None
        self._platform_surface: PlatformSurface | None = None
        self._inference = SessionInferenceDirectory(
            get_state_service=lambda: self._get_state_service(),
            get_bridge_manager=lambda: self._bridge_manager,
            get_peer_registry=lambda: self._peer_registry,
        )
        # The bridge and streamable servers, built once with their handles.
        self._servers = BridgeServers(owner=self)
        self._active: bool = True
        # The choreography worker waits for the job manager and submits the start record check.
        self._operation_jobs = AsyncJobs()
        self._async_job_manager: AsyncJobManager | None = None
        self._launch_jobs = SessionLaunchJobs()
        self._choreography = choreography_jobs.ChoreographyWorker(
            get_name=lambda: self.name,
            get_job_manager=lambda: self._try_acquire_async_job_manager(),
            submit_start_record_check=lambda: plugin_startup._submit_start_record_check(self),
        )

    @property
    def bridge_port(self) -> int | None:
        """Bridge HTTP server port, or ``None`` before ``start_interface``.

        Cross-plugin discovery surface: ``macos_self_deployment_plugin``'s
        heartbeat reads this attribute
        via ``orchestrator_ref.plugin_manager.plugins`` to learn the
        child's actual bound port, replacing the file-mediated detour
        through ``<name>-<color>.bridge.port`` that pre-dated the
        spawn-path-guarantee invariant I2. Returns ``None`` until
        ``start_interface`` allocates and binds; callers must tolerate
        that initial-window absence rather than fail-loud.
        """
        return self._servers.bridge_port

    @property
    def streamable_bound_port(self) -> int | None:
        """Streamable HTTP listener's own port, or ``None`` before bind.

        BLG-04: cross-plugin discovery surface mirroring :attr:`bridge_port`
        exactly, same tolerance for the initial-window absence. Read by
        ``macos_self_deployment_plugin``'s heartbeat
        (``_lookup_streamable_port``) so it can report this color's
        EPHEMERAL streamable port to the router via ``register_color``,
        which is what lets the router proxy its own stable external port to
        it. ``None`` when this color runs with ``streamable_enabled=False``,
        same as any other "capability not running" case.
        """
        return self._servers.streamable.streamable_bound_port

    # ------------------------------------------------------------------
    # Platform-injected setters
    # ------------------------------------------------------------------

    def _try_acquire_async_job_manager(self) -> AsyncJobManager | None:
        """Lazily pull ``AsyncJobManager`` from ``orchestrator_ref`` the first
        time it's needed — the same pattern
        ``comfyui_image_generation_plugin._try_acquire_job_manager`` uses,
        verified at source (2026-08-09): there is no generic per-plugin
        push-injection for this service, only the attribute sitting on the
        orchestrator once platform boot wires it."""
        if self._async_job_manager is not None:
            return self._async_job_manager
        if not self.orchestrator_ref:
            return None
        job_manager = getattr(self.orchestrator_ref, "async_job_manager", None)
        if job_manager:
            self._async_job_manager = job_manager
        return self._async_job_manager

    def set_vault_service(self, vault_service: object) -> None:
        """Receive caller-bound VaultServiceProxy from lifecycle injection.

        W-VAULT-INTERFACE-EXTEND Phase D-2 (P0 Tier 1, 2026-06-07): the
        proxy was constructed by ``_inject_vault_service`` in
        ``startup_sequence.py`` with this plugin's name baked into its
        bound ``CallContext``. Do NOT acquire vault via
        ``orchestrator.get_service`` — the proxy is the only allowed
        handle.
        """
        logger.info("%s set_vault_service called", self.name)
        self._vault_service = vault_service

    # ------------------------------------------------------------------
    # VaultKeysProvider — W-PLUGIN-LAUNCH-KEYS (P0 Tier 2 sub-1, 2026-06-07)
    # ------------------------------------------------------------------

    def get_required_vault_keys(self) -> list[str]:
        """Scoped vault keys whose existence is required at readiness.

        The bearer_token_hmac_key is LAZY-CREATED on first streamable-
        MCP boot by ``_load_or_create_bearer_hmac_key``; not required
        at readiness — the plugin must load with no row present so the
        first boot can create it. Returns empty list per W-CLASSIFY
        §A.2.4 path (b) plus brief §3.5.
        """
        return []

    def get_declared_vault_keys(self) -> list[str]:
        """All scoped vault keys this plugin reads or writes.

        Per W-ADDRESS-BOOK-RENAME §A.2.4 the bearer_token_hmac_key now
        writes/reads under the scoped form built in
        ``_bearer_hmac_key_vault_name()``.
        """
        return [_BEARER_HMAC_KEY_VAULT_NAME, _AA_API_KEY_VAULT_NAME]

    # ------------------------------------------------------------------
    # ServicePlugin lifecycle (no background workers; lazy build)
    # ------------------------------------------------------------------

    async def start_services(self) -> ActionResult:
        return await plugin_startup._run_f5_blocking(functools.partial(plugin_startup._f5_start_services, self))

    async def stop_services(self) -> ActionResult:
        return await plugin_startup._run_f5_blocking(functools.partial(plugin_startup._f5_stop_services, self))

    def set_active(self, active: bool) -> None:
        """L3 blue-green Slice D color-active gate (peer dispatch + inbox poll).

        The plugin runs FastAPI servers + per-request handlers, not a continuous
        tick loop. The active color is the one the router routes to; the
        inactive color should not normally receive peer_send / peer_inbox calls.
        This setter flips ``self._active`` so request handlers can refuse if
        they want to; ``peer_inbox`` short-circuits to an empty result and
        ``peer_send`` raises so a misrouted request fails fast and loud.
        """
        self._active = active

    def initialize(self, config: dict[str, object]) -> None:
        """Bind the config provider so plugin.yaml defaults take effect.

        Called by the platform during plugin discovery with the
        per-plugin config dict.  Without this override
        ``self.config_provider`` stays None and ``_build_config``
        falls back to hardcoded defaults instead of the yaml/JSON
        config.
        """
        from ananta.core.config.config_provider import ConfigProvider

        self.config_provider = ConfigProvider(self.name, config)

    def prepare_for_readiness(self) -> None:
        """Validate dependencies available at readiness time.

        Flow / action-factory / compilation-context-builder arrive
        after readiness, so we only check the dependencies that must
        be present right now.  Service constructs lazily on first use.
        """
        orchestrator = getattr(self, "orchestrator_ref", None)
        if orchestrator is None:
            raise RuntimeError(
                f"{self.name}: orchestrator_ref not injected",
            )
        if orchestrator.get_service("state_service") is None:
            raise RuntimeError(
                f"{self.name}: state_service unavailable at readiness",
            )
        if getattr(orchestrator, "plugin_manager", None) is None:
            raise RuntimeError(
                f"{self.name}: plugin_manager unavailable at readiness",
            )
        # §6.1: fail loud at readiness on a malformed system-slot declaration — the
        # platform's slot-constant registry must be well-formed before any claim or
        # gate reads it (a declaration bug is a startup-blocking error, not a
        # silently-tolerated state).
        validate_system_slot_declarations()
        # §9 CUTOVER migration — a PRE-SERVE HARD GATE. This readiness hook BLOCKS
        # until it returns; a parity failure RAISES (CutoverParityError) so green
        # refuses to serve while blue keeps serving — never a half-migrated live
        # table. One-shot marker-gated; the migrate→parity→[re-run]→flip loop IS the
        # §9 explicit-claim quiesce-equivalent. state_service confirmed available above.
        run_cutover_migration_at_readiness(
            orchestrator.get_service("state_service"),
            self._best_effort_memory_service(),
        )
        logger.info(
            "%s ready (service constructs lazily on first invocation)",
            self.name,
        )

    def _best_effort_memory_service(self) -> object | None:
        """The bound ``memory_service`` for the migration's best-effort role-entity
        ingest (§7), or ``None`` — the ingest is optional and NEVER gates readiness."""
        orchestrator = getattr(self, "orchestrator_ref", None)
        if orchestrator is None:
            return None
        get_service = getattr(orchestrator, "get_service", None)
        if not callable(get_service):
            return None
        try:
            return get_service("memory_service")
        except Exception:  # best-effort ingest must never gate readiness
            return None

    # ------------------------------------------------------------------
    # IOInterfacePlugin contract
    # ------------------------------------------------------------------

    def get_supported_capabilities(self) -> set[IOCapability]:
        return {IOCapability.TEXT}

    def get_edge_process_definitions(self) -> dict[str, EdgeProcessDefinition]:
        """Declare the EDGE processes this plugin owns.

        EDGE_SINK processes (``deliver_result``, ``deliver_error``,
        ``post_message``, ``start_interface``, ``stop_interface``) are
        NOT declared here — the platform's process registry builder
        filters this dict by ``ProcessorPolicyCategory.EDGE`` and will
        reject EDGE_SINK entries with "no @platform_process method
        with that name exists".  EDGE_SINK methods register themselves
        through their ``@platform_process`` decorators alone (see
        ``claude_code_channel_plugin`` for the same pattern).
        """
        return {
            "peer_send": EdgeProcessDefinition(
                name="peer_send",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "peer_send_by_name": EdgeProcessDefinition(
                name="peer_send_by_name",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "deliver_job_completion": EdgeProcessDefinition(
                name="deliver_job_completion",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    # Matches its role-send sibling: a failed delivery leaves
                    # the unreached stamp in place and the drain owns recovery,
                    # so an automatic retry would duplicate a push whose
                    # persist half may already have landed.
                    retryable=False,
                ),
            ),
            "peer_claim_role": EdgeProcessDefinition(
                name="peer_claim_role",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "peer_release_role": EdgeProcessDefinition(
                name="peer_release_role",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "peer_holds_role": EdgeProcessDefinition(
                name="peer_holds_role",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "spawn_session": EdgeProcessDefinition(
                name="spawn_session",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "ensure_session": EdgeProcessDefinition(
                name="ensure_session",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    # The caller re-presents the same identity; the stored
                    # decision answers it. The platform adds no retry of its own.
                    retryable=False,
                ),
            ),
            "submit_session_output": EdgeProcessDefinition(
                name="submit_session_output",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    # The worker re-submits the same output; the stored fact
                    # answers it. The platform adds no retry of its own.
                    retryable=False,
                ),
            ),
            "read_session_supply": EdgeProcessDefinition(
                name="read_session_supply",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    # The consumer re-reads the same identity on its own schedule.
                    retryable=False,
                ),
            ),
            "read_accepted_user_turn": EdgeProcessDefinition(
                name="read_accepted_user_turn",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    # The caller re-reads the same key on its own schedule.
                    retryable=False,
                ),
            ),
            "retire_role": EdgeProcessDefinition(
                name="retire_role",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "list_retired_roles": EdgeProcessDefinition(
                name="list_retired_roles",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "list_sessions": EdgeProcessDefinition(
                name="list_sessions",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            # Read-only existing-data projection: a retry after a transient
            # state-read fault cannot create, wake, or reclassify anything.
            "fleet_status": EdgeProcessDefinition(
                name="fleet_status",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "drain_session_claude_mapping_spool": EdgeProcessDefinition(
                name="drain_session_claude_mapping_spool",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    # Idempotent by construction (upsert on the spool
                    # filename's own conflict triple) -- an automatic retry
                    # after an uncertain result is always safe.
                    retryable=True,
                ),
            ),
            # usage-capture-attribution D2 follow-on (2026-08-06, workbench
            # 2026-08-06_usage_capture_attribution_findings_usage-capture-impl.md):
            # a read-only listing verb over session_claude_mapping, so a
            # diagnosis can read the mapping table directly instead of
            # inferring its contents (as this lane's own D1/D2 had to).
            "list_session_claude_mappings": EdgeProcessDefinition(
                name="list_session_claude_mappings",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    # Read-only (issues no writes) -- always safe to retry.
                    retryable=True,
                ),
            ),
            "session_status": EdgeProcessDefinition(
                name="session_status",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "clear_session": EdgeProcessDefinition(
                name="clear_session",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "compact_session": EdgeProcessDefinition(
                name="compact_session",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "drive_session": EdgeProcessDefinition(
                name="drive_session",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "terminate_session": EdgeProcessDefinition(
                name="terminate_session",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "session_job_done": EdgeProcessDefinition(
                name="session_job_done",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(retryable=False),
            ),
            "session_host_closed": EdgeProcessDefinition(
                name="session_host_closed",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "session_ended": EdgeProcessDefinition(
                name="session_ended",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "session_needs_input": EdgeProcessDefinition(
                name="session_needs_input",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "retire_session": EdgeProcessDefinition(
                name="retire_session",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "report_alive": EdgeProcessDefinition(
                name="report_alive",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            # maintenance-verbs M1 (workbench
            # 2026-08-09_maintenance_verbs_m0_design_mverbs-impl.md §2.3).
            # Retryable: an overwrite upsert of the caller's OWN latest
            # snapshot is idempotent-on-repeat by construction (same row,
            # same conflict key) — a retry after a transient fault can never
            # double-record or corrupt an earlier value.
            "report_context_status": EdgeProcessDefinition(
                name="report_context_status",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # Read-only (issues no writes) -- always safe to retry.
            "session_context_status": EdgeProcessDefinition(
                name="session_context_status",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # GAU-15 (2026-08-19): the SERIES behind that single row. Read-only
            # like its sibling -- a bounded ordered page plus one lifecycle row.
            "session_context_status_history": EdgeProcessDefinition(
                name="session_context_status_history",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # prb_8989586c: what happened to a send, by message id. Read-only
            # (it joins two existing records and writes nothing) -- always safe to retry.
            "peer_send_outcome": EdgeProcessDefinition(
                name="peer_send_outcome",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # iss_48ea8171 (2026-09-20): the model capability catalog.
            # seed WRITES a run row plus cells -- idempotent by design (a
            # re-seed rewrites pending cells with the same values and never
            # touches an accepted one), so a retry is safe. read and select
            # are read-only and retry safely.
            "seed_model_capability_catalog": EdgeProcessDefinition(
                name="seed_model_capability_catalog",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "read_model_capability_catalog": EdgeProcessDefinition(
                name="read_model_capability_catalog",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "set_model_cells_enabled": EdgeProcessDefinition(
                name="set_model_cells_enabled",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(retryable=False),
            ),
            "read_model_cell_policy": EdgeProcessDefinition(
                name="read_model_cell_policy",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(retryable=True),
            ),
            "set_session_limit": EdgeProcessDefinition(
                name="set_session_limit",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(retryable=False),
            ),
            "list_session_limits": EdgeProcessDefinition(
                name="list_session_limits",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(retryable=True),
            ),
            "read_supply": EdgeProcessDefinition(
                name="read_supply",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(retryable=True),
            ),
            "select_dispatch_tier": EdgeProcessDefinition(
                name="select_dispatch_tier",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "select_model_cell_for_kind": EdgeProcessDefinition(
                name="select_model_cell_for_kind",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(retryable=True),
            ),
            # iss_d136ae29: the real crosscheck refresh. Not retryable -- it
            # opens and closes its own refresh_run row and reconciles cells
            # from a live external fetch; a retry after a transient fault
            # whose write already landed would open a second run for the
            # same intent rather than resuming the first.
            "refresh_model_capability_catalog": EdgeProcessDefinition(
                name="refresh_model_capability_catalog",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            # record_model_capability_cell WRITES a refresh_run row, one
            # observation per metric and the accepted cell (operator ruling
            # rul_9e7a67ba); a retry after a transient fault whose write
            # already landed would record the same reading twice as two runs.
            "record_model_capability_cell": EdgeProcessDefinition(
                name="record_model_capability_cell",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            # withdraw and reinstate each WRITE a manual refresh_run row, one
            # acceptance_change observation per cell and the cell update; a
            # retry after a transient fault whose write already landed would
            # open a second run for the same intent (the premise guard would
            # then refuse the repeat with stale_cell_state, but the extra run
            # row would remain). The history read is retry-safe.
            "withdraw_model_capability_cell": EdgeProcessDefinition(
                name="withdraw_model_capability_cell",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "reinstate_model_capability_cell": EdgeProcessDefinition(
                name="reinstate_model_capability_cell",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "read_model_capability_history": EdgeProcessDefinition(
                name="read_model_capability_history",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # iss_c6fbf9ae allowance-pool readings. Record upserts one row per
            # pool and retract deletes it, so neither is retried after a
            # transient fault; the read is retry-safe.
            "record_allowance_pool_reading": EdgeProcessDefinition(
                name="record_allowance_pool_reading",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            "read_allowance_pool_readings": EdgeProcessDefinition(
                name="read_allowance_pool_readings",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "retract_allowance_pool_reading": EdgeProcessDefinition(
                name="retract_allowance_pool_reading",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
            # Read-only joins over managed-session metadata, the S1 usage
            # ledger projection, and S2's pure pricing helpers.
            "read_label_usage": EdgeProcessDefinition(
                name="read_label_usage",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "read_session_usage_window": EdgeProcessDefinition(
                name="read_session_usage_window",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # Read-only (issues no writes) -- always safe to retry. It is a
            # generic AsyncJobManager job-row reader for any job of the
            # plugin (verified at source).
            "check_choreography_job_status": EdgeProcessDefinition(
                name="check_choreography_job_status",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # Pull-surface boundary (design §2). Retryable: the write is
            # monotonic (an attestation at or below the stored mark is a
            # no-op), so a retry after a transient fault re-attests the same
            # value harmlessly rather than double-advancing anything.
            "peer_mark_role_covered": EdgeProcessDefinition(
                name="peer_mark_role_covered",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # Pull receive verb. Retryable: it is a pure
            # read whose only write is the liveness touch, so a repeat is
            # harmless and a transient state-read fault is worth re-running.
            "peer_inbox": EdgeProcessDefinition(
                name="peer_inbox",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # Acknowledges a page only after the caller has rendered it. The
            # service persists immutable item receipts and a monotonic
            # watermark, so retrying the same token after a transient result
            # delivery fault is safe.
            "peer_ack_role_read_page": EdgeProcessDefinition(
                name="peer_ack_role_read_page",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # Exact receipt lookup is read-only and bounded; retrying it cannot
            # create, acknowledge, or otherwise advance delivery state.
            "peer_role_read_receipts": EdgeProcessDefinition(
                name="peer_role_read_receipts",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # Peer-enumeration asymmetry close (WS-1a pattern, operator-
            # prompted 2026-08-02): a no-MCP session could read its own mail
            # via peer_inbox but had no way to see who else was live.
            # Retryable: a pure, unfiltered registry snapshot with no write
            # at all, so a repeat after a transient state-read fault is
            # always harmless.
            "peer_list": EdgeProcessDefinition(
                name="peer_list",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # Fleet-qualification pair (landing 35). peer_identity is a pure
            # read of the call's own server-supplied attribution context —
            # no write at all, so a repeat after a transient state-read
            # fault is always harmless.
            "peer_identity": EdgeProcessDefinition(
                name="peer_identity",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            "resolve_caller_provenance": EdgeProcessDefinition(
                name="resolve_caller_provenance",
                result_processor_template_customizations=MergeResultProcessorCustomizations(
                    result_type="caller_provenance",
                ),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=True,
                ),
            ),
            # qualify_fleet spawns, drives, and retires a real bounded
            # worker; a retry after an ambiguous failure would mint a
            # second spawn, so the caller decides, never the error
            # processor.
            "qualify_fleet": EdgeProcessDefinition(
                name="qualify_fleet",
                result_processor_template_customizations=MergeResultProcessorCustomizations(),
                error_processor_template_customizations=MergeErrorProcessorCustomizations(
                    retryable=False,
                ),
            ),
        }

    # ------------------------------------------------------------------
    # AgentMessagingServiceInterface — delegation
    # ------------------------------------------------------------------

    def list_threads(
        self,
        request: ListAgentThreadsRequest,
    ) -> AgentThreadsPage:
        return self._require_service().list_threads(request)

    def get_schedule_target_status(self, targets: list[ScheduleTarget]) -> list[ScheduleTargetObservation]:
        """Typed owner accessor; intentionally not a bound service or mutating verb."""
        from .schedule_target_status import observe_targets

        return observe_targets(self._get_state_service(), self._peer_registry, targets)

    def read_thread_messages(
        self,
        request: ReadThreadMessagesRequest,
    ) -> AgentThreadMessagesPage:
        return self._require_service().read_thread_messages(request)

    def peer_send(self, request: PeerSendRequest) -> PeerSendResult:
        if not self._active:
            raise RuntimeError(
                f"{self.name}: peer_send refused — this color is inactive (see LifecycleManaged.set_active). The router should route peer dispatch to the active color; a request landing here indicates a routing race or misconfiguration.",
            )
        return self._require_service().peer_send(request)

    def peer_inbox(self, request: PeerInboxRequest) -> PeerInbox:
        if not self._active:
            return PeerInbox(
                recipient_agent_id=request.recipient_agent_id,
                entries=(),
                next_after_created_at=None,
                instance_exhausted=True,
            )
        return self._require_service().peer_inbox(request)

    def get_schema_definitions(self) -> list[SchemaDefinition]:
        from .model_catalog_policy import get_model_catalog_policy_schema_definition

        return [
            get_agent_messaging_schema(),
            get_agent_role_message_schema(),
            get_agent_direct_wake_schema(),
            get_role_covered_mark_schema(),
            get_role_read_schema(),
            get_peer_binding_schema_definition(),
            get_agent_role_binding_schema_definition(),
            get_role_model_schema_definition(),
            get_session_lifecycle_schema_definition(),
            get_accepted_authorization_schema_definition(),
            get_model_catalog_policy_schema_definition(),
            get_session_launch_schema_definition(),
            get_session_supply_schema_definition(),
            get_session_output_schema_definition(),
            get_session_limit_schema_definition(),
            get_delivery_pickup_schema(),
        ]

    # ------------------------------------------------------------------
    # Peer messaging — peer_send (scheduler-callable)
    # ------------------------------------------------------------------

    @platform_process(
        is_async=True,
        name="peer_send",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "peer_id": ParameterMetadata(
                description="Agent ID of the recipient peer (e.g. 'claude_code')",
                required=True,
                type=ParameterType.STRING,
            ),
            "peer_agent_instance_id": ParameterMetadata(
                description=("Specific instance ID of the recipient peer. Required when multiple instances of peer_id are registered."),
                required=False,
                type=ParameterType.STRING,
            ),
            "peer_agent_session_id": ParameterMetadata(
                description=("Stable recipient session ID, taken from a reply hint or message metadata (peer_list does not expose it). Used only if peer_agent_instance_id cannot resolve a live binding, which reaches a no-claim watcher registration without inventing a role."),
                required=False,
                type=ParameterType.STRING,
            ),
            "content": ParameterMetadata(
                description="Message text to deliver to the peer.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description="Delivery outcome with thread and message identifiers",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="Peer message delivery result",
            properties={
                "thread_id": ParameterMetadata(type=ParameterType.STRING),
                "message_id": ParameterMetadata(type=ParameterType.STRING),
                "delivery": ParameterMetadata(type=ParameterType.STRING),
                "drive_on_delivery": ParameterMetadata(type=ParameterType.STRING),
                "send_status": ParameterMetadata(type=ParameterType.STRING),
                "sender_notice": ParameterMetadata(type=ParameterType.STRING),
                "outcome_read": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Present when send_status is stored_not_delivered_yet: the process and parameters of the follow-up read that states what happened to this message.",
                ),
                "delivered_to_agent_id": ParameterMetadata(type=ParameterType.STRING),
                "delivered_to_agent_instance_id": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def peer_send_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Instance-addressed peer send, stamped with the CALLER's identity.

        Named ``peer_send_action``, not ``peer_send``: this plugin already
        carries the typed ``AgentMessagingServiceInterface.peer_send``
        delegation (the MCP tool's entry), so this is the same split-verb
        shape as ``peer_inbox_action``; the process key stays
        ``plugin::agent_messaging_plugin::peer_send``.

        §34.6: this verb used to hardcode the ``system`` / ``system:scheduler``
        / ``System (Scheduler)`` sentinel, so a message sent through it arrived
        unattributable no matter which transport the caller used — including a
        registered MCP session, whose identity was already sitting unread in
        ``state``. It now resolves the sender through the same ladder
        ``peer_send_by_name`` uses (:func:`_resolve_role_send_sender`), which
        reads only SERVER-STAMPED state keys; the sentinel remains the honest
        answer for a genuinely scheduler-originated send.

        ``sender_bridge_id`` deliberately stays :data:`SYSTEM_SCHEDULER_ID`:
        peer threads are keyed on ``(sender_bridge_id, peer_instance)``, so
        substituting the caller's live (or one-shot) bridge id would fork a new
        thread per send. Only the identity triple changes — never the key.
        """
        if self._peer_registry is None or self._bridge_manager is None:
            return _failure_result(
                code="bridge.not_running",
                message="Bridge not started — call start_interface first",
            )
        raw = params.get("parameters", params)
        peer_id = str(raw.get("peer_id", ""))
        peer_agent_instance_id = raw.get("peer_agent_instance_id") or None
        peer_agent_session_id = raw.get("peer_agent_session_id") or None
        content_text = str(raw.get("content", ""))
        content: list[TextPart] = [TextPart(type="text", text=content_text)]
        # Unchanged from before this lane: state_service may be None (not yet
        # bound at bootstrap) and _resolve_role_send_sender already degrades
        # gracefully on that — never hard-fail this verb over it. The new
        # dispatch_peer_send param accepts None for exactly this case
        # (drive_on_delivery is best-effort and no-ops without one).
        state_service = self._get_state_service()
        sender = _resolve_role_send_sender(state, state_service)
        try:
            outcome = dispatch_peer_send(
                bridge_manager=self._bridge_manager,
                peer_registry=self._peer_registry,
                agent_messaging_service=self._require_service(),
                state_service=state_service,
                sender_bridge_id=SYSTEM_SCHEDULER_ID,
                sender_agent_id=sender.agent_id,
                sender_agent_instance_id=sender.agent_instance_id,
                sender_session_label=sender.session_label,
                sender_parent_pid=None,
                peer_id=peer_id,
                peer_agent_instance_id=peer_agent_instance_id,
                peer_agent_session_id=peer_agent_session_id,
                content=content,
                # WS-2c V4: resolved from the SENDER's registered instance, not
                # from ``sender.reply_to_role`` — the ladder's role rung takes
                # ``sorted(roles)[0]``, which is fine as a flow tag but would
                # misroute a multi-role sender's replies (DEF-3).
                reply_to_role=sole_role_for_reply_address(
                    self._get_state_service(),
                    sender.agent_instance_id,
                ),
            )
        except (
            PeerAmbiguousError,
            PeerUnreachableError,
            BridgeNotFoundError,
            BridgeQueueFullError,
            NativeWakeError,
        ) as exc:
            return _failure_result(code="peer_send_failed", message=str(exc))
        return _success_result(data=outcome.to_payload())

    # ------------------------------------------------------------------
    # Peer addressing by role name: peer_send_by_name, peer_claim_role and
    # peer_release_role. The ``agent_role_binding`` state table
    # (StateManagementInterface) is the sole resolution and compare-and-set
    # authority; see ``role_binding_store``.
    # ------------------------------------------------------------------

    @platform_process(
        name="peer_send_by_name",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "name": ParameterMetadata(
                description=("Role name registered in agent_role_binding (e.g. 'Coordinator', 'Architect', 'Git-Controller')."),
                required=True,
                type=ParameterType.STRING,
            ),
            "content": ParameterMetadata(
                description=(
                    "Message text. Delivery is a transport property, not a "
                    "sender-declared one (A4, 2026-08-04): every send is "
                    "delivery-attempted against the resolved recipient's "
                    "live binding, waking it if a native adapter is "
                    "registered. A leading 'IMPORTANT:' is stripped as "
                    "input hygiene only; it no longer changes delivery."
                ),
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("Delivery outcome plus the resolved (agent_id, agent_instance_id, session_label) the name pointed at when the call was made."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="peer_send_by_name delivery + resolution result",
            properties={
                "thread_id": ParameterMetadata(type=ParameterType.STRING),
                "message_id": ParameterMetadata(type=ParameterType.STRING),
                "delivery": ParameterMetadata(type=ParameterType.STRING),
                "drive_on_delivery": ParameterMetadata(type=ParameterType.STRING),
                "send_status": ParameterMetadata(type=ParameterType.STRING),
                "sender_notice": ParameterMetadata(type=ParameterType.STRING),
                "outcome_read": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Present when send_status is stored_not_delivered_yet: the process and parameters of the follow-up read that states what happened to this message.",
                ),
                "resolved_agent_id": ParameterMetadata(type=ParameterType.STRING),
                "resolved_agent_instance_id": ParameterMetadata(
                    type=ParameterType.STRING,
                ),
                "resolved_session_label": ParameterMetadata(
                    type=ParameterType.STRING,
                ),
            },
        ),
    )
    def peer_send_by_name(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Resolve ``name`` via the ``agent_role_binding`` table, then peer_send."""
        if self._peer_registry is None or self._bridge_manager is None:
            return _failure_result(
                code="bridge.not_running",
                message="Bridge not started — call start_interface first",
            )
        raw = params.get("parameters", params)
        name = str(raw.get("name", "")).strip()
        content_text = str(raw.get("content", ""))
        if not name:
            return _failure_result(
                code="missing_name",
                message="peer_send_by_name requires a non-empty role 'name'.",
            )
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        # iss_d9c955a2: a retired name is refused before resolve and persist.
        retired = _retired_role_refusal(state_service, name)
        if retired is not None:
            return retired
        # v10 Control #2.C cutover: resolution authority is now the
        # agent_role_binding table (state-interface), not the address book. A
        # backfilled (UNCLAIMED) binding still resolves — the send then queues
        # for replay rather than rejecting.
        try:
            role = resolve_role_binding(state_service, name)
        except RoleBindingVacantError as exc:
            return _failure_result(code="peer_role_vacant", message=str(exc))
        if not role.agent_instance_id:
            return _failure_result(
                code="peer_role_malformed",
                message=(f"agent_role_binding row for {name!r} is missing 'agent_instance_id'; re-claim via peer_claim_role."),
            )
        content: list[TextPart] = [TextPart(type="text", text=content_text)]
        # v10 Control #4: persist-first role dispatch. The role row was just
        # existence-gated above (Scope-decision C: an unknown name is rejected
        # before any persist). dispatch_role_send writes the authoritative
        # envelope, then best-effort delivers to the current holder — an
        # offline/zombie holder yields ``queued_for_replay`` (success; the row
        # is durable and the repair loop re-delivers), never a hard failure.
        # ``message_id`` is minted ONCE per logical send (stable across any
        # transport retry, so the deterministic external_id stays idempotent).
        message_id = f"arm-{secrets.token_hex(16)}"
        # REL-01 Fork 4 (Control #3.2 realised): stamp the sender from the
        # caller's DURABLE role — lifted into ``state`` from the flow trigger_data
        # by ``ActionCallContext.lift_inference_vertex_identity`` — so a role reply
        # routes back to whoever holds the caller's role (reconnect-surviving),
        # closing the KB-08 §4 sender-stamping wart. Uses the originating
        # instance when present, then the system scheduler sentinel for scheduler sends.
        sender = _resolve_role_send_sender(state, state_service)
        outcome = dispatch_role_send(
            bridge_manager=self._bridge_manager,
            peer_registry=self._peer_registry,
            agent_messaging_service=self._require_service(),
            state_service=state_service,
            role_name=name,
            role=role,
            sender_bridge_id=sender.bridge_id,
            sender_agent_id=sender.agent_id,
            sender_agent_instance_id=sender.agent_instance_id,
            sender_session_label=sender.session_label,
            sender_principal_kind=_sender_principal_kind_from_state(state),
            sender_parent_pid=None,
            reply_to_role=sender.reply_to_role,
            content=content,
            message_id=message_id,
        )
        return _success_result(data=outcome.to_payload())

    @platform_process(
        name="deliver_job_completion",
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "name": ParameterMetadata(
                description=("Role name to deliver the completion to, taken from the originating flow's completion_route_role stamp. Never caller-supplied in normal operation."),
                required=True,
                type=ParameterType.STRING,
            ),
            "job_id": ParameterMetadata(
                description="The completed job's id, as the dispatch returned it.",
                required=True,
                type=ParameterType.STRING,
            ),
            "provider_name": ParameterMetadata(
                description="Originating 'plugin.verb' that produced the job.",
                required=False,
                type=ParameterType.STRING,
            ),
            "status": ParameterMetadata(
                description="Terminal job status: completed or error.",
                required=True,
                type=ParameterType.STRING,
            ),
            "payload": ParameterMetadata(
                description=("The job's attached result or error payload, embedded in the delivered message so the recipient needs no second lookup."),
                required=False,
                type=ParameterType.OBJECT,
            ),
        },
        output_type="object",
        output_description=("Delivery outcome plus whether the job's completion_reach was upgraded to role_inbox_delivered."),
        return_value_schema=JOB_RETURN_SCHEMA,
    )
    def deliver_job_completion(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Deliver a finished job's outcome into a durable role-addressed inbox.

        The push half of the background-job completion contract, whose durable
        + retrievable half ``job_service`` already ships. Submitted by
        ``AsyncJobManager`` in place of the inference continuation when the
        originating flow carries a ``completion_route_role``.

        Distinct from :meth:`peer_send_by_name` for ONE load-bearing reason:
        the sender. That verb runs the REL-01 resolution ladder over the flow's
        own trigger_data, whose caller-attribution rung would resolve to the
        job's originator — i.e. the recipient — and stamp the completion as
        having been sent by the very session it is being delivered to. A job
        completion has no human sender, so the sentinel is hardcoded here and
        never taken from the flow or the caller.

        Stamping is downstream of a MEASURED hand-off: the reach value is
        upgraded only after ``dispatch_role_send`` returns, because the
        submission of an action cannot observe the delivery it requests.
        ``queued_for_replay`` counts as success — the persist-first contract
        means the envelope is durable and the repair drain owns re-delivery —
        and that is exactly the property the stamp is asserting.
        """
        if self._peer_registry is None or self._bridge_manager is None:
            return _failure_result(
                code="bridge.not_running",
                message="Bridge not started — call start_interface first",
            )
        raw = params.get("parameters", params)
        name = str(raw.get("name", "")).strip()
        job_id = str(raw.get("job_id", "")).strip()
        if not name or not job_id:
            return _failure_result(
                code="missing_arguments",
                message=("deliver_job_completion requires a non-empty 'name' and 'job_id'."),
            )
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        retired = _retired_role_refusal(state_service, name)
        if retired is not None:
            return retired
        try:
            role = resolve_role_binding(state_service, name)
        except RoleBindingVacantError as exc:
            return _failure_result(code="peer_role_vacant", message=str(exc))
        if not role.agent_instance_id:
            return _failure_result(
                code="peer_role_malformed",
                message=(f"agent_role_binding row for {name!r} is missing 'agent_instance_id'; re-claim via peer_claim_role."),
            )
        status = str(raw.get("status", "")).strip()
        payload = raw.get("payload")
        content: list[TextPart] = [
            TextPart(
                type="text",
                text=_format_job_completion_message(
                    job_id=job_id,
                    provider_name=str(raw.get("provider_name", "")).strip(),
                    status=status,
                    payload=payload if isinstance(payload, dict) else None,
                ),
            )
        ]
        outcome = dispatch_role_send(
            bridge_manager=self._bridge_manager,
            peer_registry=self._peer_registry,
            agent_messaging_service=self._require_service(),
            state_service=state_service,
            role_name=name,
            role=role,
            sender_bridge_id=SYSTEM_JOB_COMPLETION_ID,
            sender_agent_id=SYSTEM_AGENT_ID,
            sender_agent_instance_id=SYSTEM_JOB_COMPLETION_ID,
            sender_session_label=SYSTEM_JOB_COMPLETION_LABEL,
            sender_principal_kind=SENDER_PRINCIPAL_KIND_SYSTEM,
            sender_parent_pid=None,
            # A completion has no conversational counterpart to reply to; the
            # job row and its payloads remain the authoritative record.
            reply_to_role="",
            content=content,
            message_id=f"arm-{secrets.token_hex(16)}",
        )
        stamped = _stamp_role_inbox_delivered(state_service, job_id)
        payload_out = dict(outcome.to_payload())
        payload_out["reach_stamped"] = stamped
        return _success_result(data=payload_out)

    @platform_process(
        name="peer_claim_role",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "name": ParameterMetadata(
                description="Role name to claim (e.g. 'Coordinator').",
                required=True,
                type=ParameterType.STRING,
            ),
            "agent_id": ParameterMetadata(
                description="Claiming session's agent_id (e.g. 'claude_code').",
                required=True,
                type=ParameterType.STRING,
            ),
            "agent_instance_id": ParameterMetadata(
                description="Claiming session's agent_instance_id (agi-...).",
                required=True,
                type=ParameterType.STRING,
            ),
            "agent_session_id": ParameterMetadata(
                description=("Stable logical session id for reconnect-safe role binding. When omitted, the plugin sources it from the claimant's live peer_binding row."),
                required=False,
                type=ParameterType.STRING,
            ),
            "session_label": ParameterMetadata(
                description=("Display label as of the claim. May or may not match ``name``; both are stored separately."),
                required=False,
                type=ParameterType.STRING,
            ),
            "takeover": ParameterMetadata(
                description=(
                    "Explicitly take the role from a LIVE holder, displacing it. "
                    "Default false, in which case a live holder is refused with "
                    "``role_held_live`` and the claim does nothing. This is the "
                    "escape hatch that refusal's message names: it exists so a "
                    "deliberate, operator-confirmed handover is possible while an "
                    "accidental one still fails. It authorizes THIS claim only and "
                    "is never persisted. With no live holder it is a silent no-op — "
                    "an ordinary claim — so callers never have to pre-check "
                    "liveness and race their own answer."
                ),
                required=False,
                type=ParameterType.BOOLEAN,
            ),
        },
        output_type="object",
        output_description=("agent_role_binding claim outcome (v10): action='claimed', the role name, and the bound agent_instance_id."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="peer_claim_role outcome (v10 agent_role_binding claim)",
            properties={
                "action": ParameterMetadata(type=ParameterType.STRING),
                "name": ParameterMetadata(type=ParameterType.STRING),
                "agent_instance_id": ParameterMetadata(type=ParameterType.STRING),
                "agent_session_id": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def peer_claim_role(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Claim-or-replace the ``agent_role_binding`` row for ``name`` (v10 #2.C).

        The MODEL_INITIATED transport for a claim: reached through
        ``/process/call``, so a genuine model turn (the ``/rename`` skill) stamps
        ``last_model_activity_at`` as it should. The forwarder's housekeeping
        claim deliberately does NOT come here — it uses the INFRA
        ``peer/claim_role`` bridge route, which shares this body via
        :func:`role_claim.claim_role_for_session` but is classified so it never
        stamps. Splitting the transports is what separates "the model claimed a
        role" from "the bridge re-asserted its binding"; see the module docstring
        of :mod:`role_claim`.

        Caller-supplied identity (the ``/rename`` skill threads ``agent_id`` /
        ``agent_instance_id`` from the ``peer_register`` response, and
        ``agent_session_id`` from the same response when a carrier set it). A
        full-row upsert replaces any prior binding for the name in place —
        including a backfilled UNCLAIMED ``agent_session_id``.
        """
        raw = params.get("parameters", params)
        result = claim_role_for_session(
            origin=RoleClaimOrigin.MODEL_TURN,
            name=str(raw.get("name", "")),
            agent_id=str(raw.get("agent_id", "")),
            agent_instance_id=str(raw.get("agent_instance_id", "")),
            agent_session_id=str(raw.get("agent_session_id", "")),
            session_label=str(raw.get("session_label", "")),
            # Explicit escape hatch for a LIVE holder (§4.3.3a). bool() rather
            # than a truthiness test on the raw value: the transport hands JSON,
            # so a caller sending the STRING "false" would otherwise take the
            # role — the opposite of what they asked for, on the one parameter
            # whose whole purpose is that it must be deliberate.
            takeover=_coerce_takeover(raw.get("takeover")),
            state_service=self._get_state_service(),
            bridge_manager=self._bridge_manager,
            peer_registry=self._peer_registry,
            # NOT ``self._service`` — that attribute is lazily populated, and
            # ``_require_service`` is what BUILDS it on first use. Reading the
            # raw attribute would hand the claim body ``None`` whenever nothing
            # had happened to construct the service yet, and the handover notices
            # would then be skipped with a "bridge not started" log while the
            # claim reported success: a displaced holder never told it lost the
            # role. The service accessor checks the bridge collaborators first: with
            # no bridge collaborators there is nothing to notify anyway, so
            # building the service would be pointless work that can raise.
            agent_messaging_service=self._peer_delivery()._handover_service(),
            # SERVER-BUILT context, lifted into ``state`` by the action processor
            # — never read from caller ``params``, so slot ownership cannot be
            # forged.
            call_context=state.get("call_context"),
        )
        if isinstance(result, RoleClaimFailure):
            return _failure_result(code=result.code, message=result.message)
        return _success_result(data=dict(result.to_public()))

    @platform_process(
        name="peer_release_role",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "name": ParameterMetadata(
                description="Role name to release (delete its agent_role_binding row).",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("agent_role_binding release outcome (v10): the released flag and the role name."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="peer_release_role outcome (v10 agent_role_binding release)",
            properties={
                "released": ParameterMetadata(type=ParameterType.BOOLEAN),
                "name": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def peer_release_role(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Delete the ``agent_role_binding`` row for ``name`` (v10 #2.C)."""
        raw = params.get("parameters", params)
        name = str(raw.get("name", "")).strip()
        if not name:
            return _failure_result(
                code="missing_name",
                message="peer_release_role requires a non-empty role 'name'.",
            )
        # §6.1 no-vacant-release: a system slot (reserved 'sys:' keyspace) is only
        # ever RE-BOUND (a claim that atomically replaces the holder), never
        # released to vacant — a vacant system slot strands its capability.
        if is_system_role(name):
            return _failure_result(
                code="system_slot_release_denied",
                message=(f"system slot {name!r} cannot be released to vacant (reserved keyspace); a system slot is only ever re-bound, never released."),
            )
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        # Fleet session-management Phase B, D1 (§2 rule 3, Architect ratification
        # #2): capture the PRE-release holder's agent_session_id so the
        # session_role_claim row can be pruned AFTER the binding release —
        # binding-release strictly precedes the session-key-row delete (never
        # the reverse: row-first + a crash between lets a fresh INSERT for a
        # new role slip past the still-standing old binding, a double-claim).
        prior_session_id = ""
        with contextlib.suppress(RoleBindingVacantError, RoleBindingMalformedError):
            prior_session_id = resolve_role_binding_v4(state_service, name).agent_session_id
        # §9 CUTOVER: hard-delete the v4 role_binding row (no-tombstone §5.1).
        outcome = release_role_binding_v4(state_service, name)
        if prior_session_id and not is_system_role(name):
            delete_session_role_claim_if_still_holds(
                state_service,
                agent_session_id=prior_session_id,
                expected_held_role=name,
            )
        return _success_result(data=outcome)

    @platform_process(
        name="spawn_session",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_runtime": ParameterMetadata(
                description="Worker runtime using the exact peer-registry agent_id vocabulary: any registered runtime (built in: claude_code, codex). Orthogonal to host.",
                required=True,
                type=ParameterType.STRING,
            ),
            "model": ParameterMetadata(
                description="Worker model. A model cell turned off by a policy rule is refused (model_off).",
                required=True,
                type=ParameterType.STRING,
            ),
            "effort": ParameterMetadata(
                description="Worker effort.",
                required=True,
                type=ParameterType.STRING,
            ),
            "workspace": ParameterMetadata(
                description="The absolute path of an existing directory, used verbatim as the session's working directory; nothing is created in it.",
                required=True,
                type=ParameterType.STRING,
            ),
            "first_message": ParameterMetadata(
                description="Non-blank text delivered byte for byte as the session's first turn.",
                required=True,
                type=ParameterType.STRING,
            ),
            "label": ParameterMetadata(
                description="Opaque text stored on the session and reported by list_sessions and session_status; never parsed. May be empty. The session's local name defaults to it.",
                required=False,
                type=ParameterType.STRING,
            ),
            "asker": ParameterMetadata(
                description="Plain text naming who is asking for the session. Recorded with the session, never parsed, and it grants nothing. May be empty.",
                required=False,
                type=ParameterType.STRING,
            ),
            "kind": ParameterMetadata(
                description="Plain text naming the kind of work the session is for. Recorded with the session, never parsed, and it grants nothing. May be empty.",
                required=False,
                type=ParameterType.STRING,
            ),
            "permission_mode": ParameterMetadata(
                description=(
                    "Explicit --permission-mode override for the headless host "
                    "driver (§6 permission-mode design, 2026-08-03). Omitted -> "
                    "resolved from plugin.yaml's headless_permission_mode. No "
                    "value is rejected (operator ruling, 2026-08-03: 'we don't "
                    "have any restrictions now'); the driver still refuses if "
                    "this and the config both resolve to nothing at all."
                ),
                required=False,
                type=ParameterType.STRING,
            ),
            "allowed_tools": ParameterMetadata(
                description=("Explicit tool-name allowlist override for the headless PreToolUse gate (§6 permission-mode ruling, 2026-08-03). Omitted -> plugin.yaml's default_allowed_tools; shipped empty (the spawn is still gated, just with nothing extra allowed)."),
                required=False,
                type=ParameterType.LIST,
            ),
            "allow_askuserquestion": ParameterMetadata(
                description=(
                    "Per-spawn escape hatch for the AskUserQuestion default-deny "
                    "(operator ruling, 2026-08-14: the structured-choice picker "
                    "stalls an unattended/peer-driven session, so it is denied by "
                    "default). Only the tmux host driver honors this -- it "
                    "launches a real interactive claude CLI, the one Claude-"
                    "runtime host where the picker can render. The headless "
                    "driver never enumerates the tool at all (measured: its "
                    "stream-json mode omits it from the tool list by "
                    "construction), so this flag is inert there, and the codex "
                    "runtime has no equivalent tool. No plugin.yaml default -- "
                    "the ruling fixes the global default (deny); this is purely "
                    "a per-call override, named after the seed launcher's own "
                    "SOLET_ALLOW_ASKUSERQUESTION=1."
                ),
                required=False,
                type=ParameterType.BOOLEAN,
            ),
            "host": ParameterMetadata(
                description=("Per-spawn host override (tmux | headless | operator). Empty falls to FLEET_SESSION_HOST env, then the platform default."),
                required=False,
                type=ParameterType.STRING,
            ),
            "visibility": ParameterMetadata(
                description="visible | headless (spawn-time operator/primary parameter).",
                required=False,
                type=ParameterType.STRING,
            ),
            "local_name": ParameterMetadata(
                description=("Exact name the worker answers to and registers locally. Omitted -> the label when one is given, else the instance id."),
                required=False,
                type=ParameterType.STRING,
            ),
            "report_by_seconds": ParameterMetadata(
                description="Initial report-or-die deadline, in seconds from spawn.",
                required=False,
                type=ParameterType.INTEGER,
            ),
            "transport": ParameterMetadata(
                description="The worker's declared fleet transport (mcp | watch). Omitted -> plugin.yaml's default_fleet_transport.",
                required=False,
                type=ParameterType.STRING,
            ),
            "provider_env": ParameterMetadata(
                description=(
                    "Optional per-spawn Claude provider overlay: an object of environment names to string values. "
                    "Accepted only for claude_code workers on headless and tmux. Applied to the Claude child environment only on headless and to the pane environment on tmux. Carried on the "
                    "bounded spawn request and never persisted. Refused for non-claude_code runtimes "
                    "(provider_unsupported_for_runtime), for unsupported hosts such as operator "
                    "(provider_selection_not_applied_by_host), and for keys that name managed worker variables. "
                    "Values are visible to local ps in the tmux argv for the instant of the new-session call. "
                    "Refusals surface as a failed launch job, not at admission, because the overlay is taken out before preflight."
                ),
                required=False,
                type=ParameterType.OBJECT,
            ),
            "degraded_hooks_acknowledged": ParameterMetadata(
                description="Explicit acknowledgement that required worker hooks are degraded.",
                required=False,
                type=ParameterType.BOOLEAN,
            ),
            "ends_when_done": ParameterMetadata(
                description=(
                    "Default false. A managed Claude session without a live channel may end after it reads mail and finishes a turn "
                    "with no running or scheduled work or pending mail. Waiting for another session's reply or a solet job without a running command of its own counts as done. "
                    "Detached commands are invisible to the Stop hook. Codex starts as usual and reports why the option has no effect."
                ),
                required=False,
                type=ParameterType.BOOLEAN,
            ),
            "spawned_by_instance_id": ParameterMetadata(
                description=("Lineage only: the spawning session's own agent_instance_id. The call's own session identity wins; this value is recorded only when the call carries none, and lineage is empty when neither is present."),
                required=False,
                type=ParameterType.STRING,
            ),
        },
        is_async=True,
        output_type="object",
        output_description="Accepted launch job receipt; read the job for the final operation result.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="Submission only; no session is asserted by this receipt.",
            properties={
                "job_id": ParameterMetadata(type=ParameterType.STRING),
                "status": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def spawn_session_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        return submit_launch(
            self,
            "spawn_session",
            params,
            state,
            functools.partial(
                session_spawn_params.spawn_session,
                get_state_service=self._get_state_service,
                resolve_config_provider=self._resolve_config_provider,
            ),
        )

    @platform_process(
        name="ensure_session",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "asker": ParameterMetadata(
                description="Nonblank text naming who asks; stripped. With label it is the key of exactly one decision.",
                required=True,
                type=ParameterType.STRING,
            ),
            "label": ParameterMetadata(
                description="Nonblank action label, stored verbatim. With asker it is the key of exactly one decision; a new decision needs a new label.",
                required=True,
                type=ParameterType.STRING,
            ),
            "invocation_digest": ParameterMetadata(
                description="The caller's token for this exact invocation: 1 to 128 printable ASCII characters with no spaces, compared byte for byte.",
                required=True,
                type=ParameterType.STRING,
            ),
            "agent_runtime": ParameterMetadata(description="Worker runtime: any registered runtime (built in: claude_code, codex).", required=True, type=ParameterType.STRING),
            "model": ParameterMetadata(description="Worker model.", required=True, type=ParameterType.STRING),
            "effort": ParameterMetadata(description="Worker effort.", required=True, type=ParameterType.STRING),
            "workspace": ParameterMetadata(description="Absolute path of an existing directory, used verbatim.", required=True, type=ParameterType.STRING),
            "first_message": ParameterMetadata(description="Non-blank first turn, delivered byte for byte; stored only as its sha256.", required=True, type=ParameterType.STRING),
            "kind": ParameterMetadata(description="Plain text naming the kind of work; recorded, never parsed.", required=False, type=ParameterType.STRING),
            "permission_mode": ParameterMetadata(description="As spawn_session; omitted falls back to plugin.yaml.", required=False, type=ParameterType.STRING),
            "allowed_tools": ParameterMetadata(description="As spawn_session; order-insensitive in the request digest.", required=False, type=ParameterType.LIST),
            "allow_askuserquestion": ParameterMetadata(description="As spawn_session.", required=False, type=ParameterType.BOOLEAN),
            "host": ParameterMetadata(description="As spawn_session: tmux | headless | operator.", required=False, type=ParameterType.STRING),
            "visibility": ParameterMetadata(description="As spawn_session: visible | headless.", required=False, type=ParameterType.STRING),
            "local_name": ParameterMetadata(description="As spawn_session; omitted defaults to the label.", required=False, type=ParameterType.STRING),
            "report_by_seconds": ParameterMetadata(description="As spawn_session.", required=False, type=ParameterType.INTEGER),
            "transport": ParameterMetadata(description="As spawn_session; omitted falls back to plugin.yaml.", required=False, type=ParameterType.STRING),
            "provider_env": ParameterMetadata(
                description="As spawn_session. Only its key names enter the request digest; its values are never stored.",
                required=False,
                type=ParameterType.OBJECT,
            ),
            "degraded_hooks_acknowledged": ParameterMetadata(description="As spawn_session.", required=False, type=ParameterType.BOOLEAN),
        },
        output_type="object",
        output_description="contract solet.session_supply.v1: acknowledged, refused, conflicting or pending, echoing the requested identity.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="The stored decision for (asker, label), or a pending answer that wrote nothing.",
            properties={
                "contract": ParameterMetadata(type=ParameterType.STRING, description="solet.session_supply.v1."),
                "kind": ParameterMetadata(type=ParameterType.STRING, description="acknowledged | refused | conflicting | pending."),
                "supplier": ParameterMetadata(type=ParameterType.OBJECT, description="{solet, release}; release is null for a checkout."),
                "observed_at": ParameterMetadata(type=ParameterType.STRING),
                "requested": ParameterMetadata(type=ParameterType.OBJECT, description="{asker, label, invocation_digest, request_digest} of this call."),
                "committed": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Claim-backed replies: {asker, label, invocation_digest, request_digest, decision, session_ref, start_receipt}.",
                ),
                "already_started": ParameterMetadata(type=ParameterType.BOOLEAN, description="acknowledged: false only for the call that admitted it."),
                "fact": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="refused: {kind, fact_id, fact_version, payload_canonical, digest, session_ref}.",
                ),
                "never_started": ParameterMetadata(type=ParameterType.OBJECT, description="refused: {claim_id, session_allocated: false}."),
                "field": ParameterMetadata(type=ParameterType.STRING, description="conflicting: invocation_digest or request_digest."),
                "committed_value": ParameterMetadata(type=ParameterType.STRING, description="conflicting: the stored value."),
                "observed_value": ParameterMetadata(type=ParameterType.STRING, description="conflicting: this call's value."),
                "reason": ParameterMetadata(type=ParameterType.STRING, description="pending: launch_busy, retry_exhausted or launch_owner_unproven."),
                "detail": ParameterMetadata(type=ParameterType.OBJECT, description="pending: what was observed."),
            },
        ),
    )
    def ensure_session(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Admit one exact managed-session start per asker and label (solet.session_supply.v1).

        Synchronous: answers the stored decision, deciding it first when none is
        stored; the host launch then runs on the launch worker.
        """
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        manager = self._try_acquire_async_job_manager()
        if state_service is None or manager is None:
            return _failure_result(
                code="state_service_unavailable",
                message="ensure_session requires the state service and the async job manager.",
            )
        policy = _build_session_lifecycle_policy_config(self._resolve_config_provider())
        # The registered supplier sets this Path in the process context after apply.
        # Serialized action arguments and context cannot supply a Path object.
        supplier_workspace = state.get("supplier_workspace")
        port = SupplyPort(
            state=state_service,
            manager=manager,
            jobs=self._launch_jobs,
            supplier={"solet": _resolve_solet_name() or None, "release": running_release_id()},
            spawn_request=lambda fields: replace(
                session_spawn_params._spawn_session_request_from_params(fields, state, policy),
                supplier_workspace=supplier_workspace if isinstance(supplier_workspace, Path) else None,
            ),
        )
        try:
            return _success_result(data=supply_ensure_session(port, raw, state))
        except SupplyFailure as exc:
            return _failure_result(code=exc.code, message=exc.message, data=exc.data)

    @platform_process(
        name="submit_session_output",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "output": ParameterMetadata(
                description="The calling session's own result: a JSON object of at most 262144 canonical bytes, stored once and never changed.",
                required=True,
                type=ParameterType.OBJECT,
            ),
        },
        output_type="object",
        output_description="contract solet.session_supply.v1: the receipt of the stored output fact. A receipt is not a terminal fact.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="The stored output fact of the calling session, read back after the insert.",
            properties={
                "contract": ParameterMetadata(type=ParameterType.STRING, description="solet.session_supply.v1."),
                "kind": ParameterMetadata(type=ParameterType.STRING, description="output_recorded."),
                "supplier": ParameterMetadata(type=ParameterType.OBJECT, description="{solet, release}; release is null for a checkout."),
                "observed_at": ParameterMetadata(type=ParameterType.STRING),
                "session_ref": ParameterMetadata(type=ParameterType.STRING, description="The calling session, server-derived."),
                "fact_id": ParameterMetadata(type=ParameterType.STRING, description="The stored fact (prefix sof_)."),
                "fact_version": ParameterMetadata(type=ParameterType.INTEGER, description="Always 1."),
                "digest": ParameterMetadata(type=ParameterType.STRING, description="sha256 over the stored payload_canonical."),
                "replayed": ParameterMetadata(type=ParameterType.BOOLEAN, description="True when an equal output was already stored."),
            },
        ),
    )
    def submit_session_output(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Store the calling session's own output once (solet.session_supply.v1).

        The caller is the call's server-derived identity, never a parameter.
        """
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(code="state_service_unavailable", message="submit_session_output requires the state service.")
        supplier = {"solet": _resolve_solet_name() or None, "release": running_release_id()}
        call = CallIdentity(caller_instance_id(state), format_directed_by(state.get("call_context")))
        try:
            return _success_result(data=supply_submit_session_output(state_service, supplier, raw.get("output"), call))
        except SupplyFailure as exc:
            return _failure_result(code=exc.code, message=exc.message, data=exc.data)

    @platform_process(
        name="read_session_supply",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "asker": ParameterMetadata(description="The asker the session was ensured for; stripped.", required=True, type=ParameterType.STRING),
            "label": ParameterMetadata(description="The action label the session was ensured for, verbatim.", required=True, type=ParameterType.STRING),
            "invocation_digest": ParameterMetadata(
                description="The invocation token the session was ensured with, compared byte for byte with the stored one.",
                required=True,
                type=ParameterType.STRING,
            ),
            "agent_instance_id": ParameterMetadata(
                description="The acknowledged session_ref, compared with the instance the stored claim admitted.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description="contract solet.session_supply.v1: not_claimed, conflicting, refused, not_terminal or terminal, echoing the requested identity.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="The exact snapshot of one ensured session. Only refused and terminal carry a fact.",
            properties={
                "contract": ParameterMetadata(type=ParameterType.STRING, description="solet.session_supply.v1."),
                "kind": ParameterMetadata(type=ParameterType.STRING, description="not_claimed | conflicting | refused | not_terminal | terminal."),
                "supplier": ParameterMetadata(type=ParameterType.OBJECT, description="{solet, release}; release is null for a checkout."),
                "observed_at": ParameterMetadata(type=ParameterType.STRING),
                "requested": ParameterMetadata(type=ParameterType.OBJECT, description="{asker, label, invocation_digest, session_ref} of this call."),
                "committed": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Every reply but not_claimed: {asker, label, invocation_digest, request_digest, decision, session_ref, start_receipt}.",
                ),
                "fact": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="refused: {kind, fact_id, fact_version, payload_canonical, digest, session_ref}. terminal: the stored row {kind output|no_output, fact_id, fact_version, payload_canonical, digest, session_ref, evidence, recorded_by, directed_by}.",
                ),
                "never_started": ParameterMetadata(type=ParameterType.OBJECT, description="refused: {claim_id, session_allocated: false}."),
                "field": ParameterMetadata(type=ParameterType.STRING, description="conflicting: invocation_digest, session_ref or session_row_missing."),
                "committed_value": ParameterMetadata(type=ParameterType.STRING, description="conflicting: the stored value."),
                "observed_value": ParameterMetadata(type=ParameterType.STRING, description="conflicting: this call's value; null for session_row_missing."),
                "lifecycle_state": ParameterMetadata(type=ParameterType.STRING, description="not_terminal: the ledger state."),
                "host_ref": ParameterMetadata(type=ParameterType.STRING, description="not_terminal: the recorded host reference, or null."),
                "launch_started_at": ParameterMetadata(type=ParameterType.STRING, description="not_terminal: when host launch began, or null."),
            },
        ),
    )
    def read_session_supply(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Read the exact snapshot of one ensured session (solet.session_supply.v1).

        Allocates no session. After the ledger ended the session it pins and returns
        the one stored output or no_output fact.
        """
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        manager = self._try_acquire_async_job_manager()
        if state_service is None or manager is None:
            return _failure_result(
                code="state_service_unavailable",
                message="read_session_supply requires the state service and the async job manager.",
            )
        port = ReadPort(state=state_service, manager=manager, supplier={"solet": _resolve_solet_name() or None, "release": running_release_id()})
        call = CallIdentity(caller_instance_id(state), format_directed_by(state.get("call_context")))
        try:
            return _success_result(data=supply_read_session_supply(port, raw, call))
        except SupplyFailure as exc:
            return _failure_result(code=exc.code, message=exc.message, data=exc.data)

    @platform_process(
        name="read_accepted_user_turn",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "asker": ParameterMetadata(description="The asker the session was ensured for; stripped.", required=True, type=ParameterType.STRING),
            "label": ParameterMetadata(description="The action label the session was ensured for, verbatim.", required=True, type=ParameterType.STRING),
            "invocation_digest": ParameterMetadata(description="The invocation token the session was ensured with, compared byte for byte.", required=True, type=ParameterType.STRING),
            "agent_instance_id": ParameterMetadata(description="The acknowledged session_ref, compared byte for byte with the admitted instance.", required=True, type=ParameterType.STRING),
        },
        output_type="object",
        output_description="Exactly one of {state: pending}, {state: unavailable} (also for a turn of another instance, a turn_id that is no short token and a record without an instance) or {state: accepted, turn_id, sequence, byte_count, sha256, and accepted_start_turns when known}; never the turn's text.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="The evidence of the user-role turn the session's host accepted for one supply key.",
            properties={
                "state": ParameterMetadata(type=ParameterType.STRING, description="pending | unavailable | accepted."),
                "turn_id": ParameterMetadata(type=ParameterType.STRING, description="accepted: the host's id for the turn."),
                "sequence": ParameterMetadata(type=ParameterType.INTEGER, description="accepted: the host's sequence number for the turn."),
                "byte_count": ParameterMetadata(type=ParameterType.INTEGER, description="accepted: the turn's exact UTF-8 byte count."),
                "sha256": ParameterMetadata(type=ParameterType.STRING, description="accepted: 64 lowercase hex characters, the SHA-256 of those bytes."),
                "accepted_start_turns": ParameterMetadata(type=ParameterType.INTEGER, description="accepted: how many accepted user-role turns hold exactly those bytes, the first among them; left out when not known."),
            },
        ),
    )
    def read_accepted_user_turn(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Read the evidence of the accepted user-role turn for one supply key; never its text."""
        del state
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(code="state_service_unavailable", message="read_accepted_user_turn requires the state service.")
        try:
            return _success_result(data=supply_read_accepted_user_turn(state_service, params.get("parameters", params)))
        except SupplyFailure as exc:
            return _failure_result(code=exc.code, message=exc.message, data=exc.data)

    @platform_process(
        is_async=True,
        name="retire_role",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "name": ParameterMetadata(
                description="The role name to retire (e.g. 'Register-Lead').",
                required=True,
                type=ParameterType.STRING,
            ),
            "reason": ParameterMetadata(
                description=("Why the role is retired. Quoted verbatim in every refused send or claim, so write it for the sender who hits it."),
                required=True,
                type=ParameterType.STRING,
            ),
            "authority": ParameterMetadata(
                description=("The ruling, issue or brief the caller cites for this retirement. Required, and recorded as written in retired_by after the calling session's instance id; it is not checked as a permission."),
                required=True,
                type=ParameterType.STRING,
            ),
            "successor": ParameterMetadata(
                description=("Optional role that now does the retired role's work; named in every refusal. Must not itself be retired."),
                required=False,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("The appended registry row: role, retired_at, retired_by, reason, successor and the registry_version it was added at."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="retire_role outcome (iss_d9c955a2)",
            properties={
                "role": ParameterMetadata(type=ParameterType.STRING),
                "retired_at": ParameterMetadata(type=ParameterType.STRING),
                "retired_by": ParameterMetadata(type=ParameterType.STRING),
                "reason": ParameterMetadata(type=ParameterType.STRING),
                "successor": ParameterMetadata(type=ParameterType.STRING),
                "registry_version": ParameterMetadata(type=ParameterType.INTEGER),
            },
        ),
    )
    def retire_role(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Retire a role in the authoritative registry (iss_d9c955a2).

        Any registered caller may retire a role; the appended row records the
        caller's instance id and the authority. A call carrying no caller identity
        is refused (``retire_role_caller_unattributed``) because the row would have
        no actor, and a role a LIVE session holds is refused (``role_held_live``)
        until that holder releases it.
        """
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        bridge_manager = self._bridge_manager
        peer_registry = self._peer_registry
        if state_service is None or bridge_manager is None or peer_registry is None:
            return _failure_result(
                code="bridge.not_running",
                message="retire_role needs the started bridge and a bound state_service.",
            )
        try:
            retired = retire_role_for_caller(
                state_service,
                _retire_role_call(raw, state),
                functools.partial(
                    _live_holder_label,
                    state_service,
                    bridge_manager,
                    peer_registry,
                ),
            )
        except RetiredRoleRegistryError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=retired.to_public())

    @platform_process(
        name="list_retired_roles",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={},
        output_type="object",
        output_description=("The whole retired-role registry: registry_version and every retired role. A failed read is an error, never an empty list."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="list_retired_roles outcome (iss_d9c955a2)",
            properties={
                "registry_version": ParameterMetadata(type=ParameterType.INTEGER),
                "roles": ParameterMetadata(type=ParameterType.LIST),
            },
        ),
    )
    def list_retired_roles(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Read the authoritative retired-role registry at its current version."""
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="retired_role_registry_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            registry = read_retired_role_registry(state_service)
        except RetiredRoleRegistryError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=registry.to_public())

    @platform_process(
        name="drain_session_claude_mapping_spool",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={},
        output_type="object",
        output_description=("T1 usage-capture lane — drains the SessionStart hook's file-per-firing spool into session_claude_mapping."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="drain_session_claude_mapping_spool outcome",
            properties={
                "files_seen": ParameterMetadata(type=ParameterType.INTEGER),
                "upserted": ParameterMetadata(type=ParameterType.INTEGER),
                "skipped_malformed": ParameterMetadata(type=ParameterType.INTEGER),
            },
        ),
    )
    def drain_session_claude_mapping_spool(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """T1 usage-capture lane (ruling 2026-08-05) — testable/on-demand
        entry point for :func:`session_claude_mapping_ingest.
        drain_session_claude_mapping_spool`; the SAME function is also
        called directly from ``_run_session_lifecycle_sweep`` (the sweep-tick
        wiring the ruling requires — a verb nobody calls is bound-in-name-only)."""
        del params, state
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        result = lifecycle_drain_session_claude_mapping_spool(state_service)
        return _success_result(data=result)

    @platform_process(
        name="list_sessions",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "label": ParameterMetadata(
                description="Filter to the sessions started with this label.",
                required=False,
                type=ParameterType.STRING,
            ),
            "asker": ParameterMetadata(
                description="Filter to sessions asked for by this asker (exact text).",
                required=False,
                type=ParameterType.STRING,
            ),
            "kind": ParameterMetadata(
                description="Filter to sessions of this kind (exact text).",
                required=False,
                type=ParameterType.STRING,
            ),
            "host": ParameterMetadata(
                description="Filter to one host.",
                required=False,
                type=ParameterType.STRING,
            ),
            "lifecycle_state": ParameterMetadata(
                description="Filter to one lifecycle_state.",
                required=False,
                type=ParameterType.STRING,
            ),
            "live_only": ParameterMetadata(
                description="When true, include only non-terminal lifecycle states.",
                required=False,
                type=ParameterType.BOOLEAN,
            ),
            "limit": ParameterMetadata(
                description=(f"Page size; defaults to {LIST_SESSIONS_DEFAULT_LIMIT} and may not exceed {LIST_SESSIONS_MAX_LIMIT}. A full page returns next_cursor; never infer that a full page is the complete roster."),
                required=False,
                type=ParameterType.INTEGER,
            ),
            "after_created_at": ParameterMetadata(
                description=("First cursor component: echo next_cursor.created_at from the prior page with after_id. Omit both on the first page."),
                required=False,
                type=ParameterType.STRING,
            ),
            "after_id": ParameterMetadata(
                description=("Second cursor component: echo next_cursor.id from the prior page with after_created_at. Omit both on the first page."),
                required=False,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description="§4 list_sessions — the ONE fleet list.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="list_sessions outcome",
            properties={
                "sessions": ParameterMetadata(type=ParameterType.LIST),
                "returned": ParameterMetadata(type=ParameterType.INTEGER),
                "truncated": ParameterMetadata(type=ParameterType.BOOLEAN),
                "next_cursor": ParameterMetadata(type=ParameterType.OBJECT),
            },
        ),
    )
    def list_sessions(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """§4 ``list_sessions`` — the ONE fleet list.

        Operator registrations appear as inventory rows through the normal
        registration path, but carry no invented report-by or TTL contract.
        """
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        filters = {key: str(raw[key]) for key in ("asker", "kind", "label", "host", "lifecycle_state") if raw.get(key)}
        raw_limit = raw.get("limit", LIST_SESSIONS_DEFAULT_LIMIT)
        try:
            result = lifecycle_list_sessions(
                state_service,
                filters or None,
                live_only=raw.get("live_only") is True,
                limit=raw_limit,
                after_created_at=raw.get("after_created_at"),
                after_id=raw.get("after_id"),
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="fleet_status",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "scope": ParameterMetadata(
                description="Fleet population: 'lanes' (default) or 'all'.",
                required=False,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("Bounded read-only fleet classification over managed sessions, armed dependencies, context gauges, and role-message owed records."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="fleet_status outcome",
            properties={
                "sessions": ParameterMetadata(type=ParameterType.LIST),
                "class_counts": ParameterMetadata(type=ParameterType.OBJECT),
                "unregistered": ParameterMetadata(type=ParameterType.OBJECT),
                "owed_messages": ParameterMetadata(type=ParameterType.LIST),
                "legacy_direct_delivery_unknown": ParameterMetadata(type=ParameterType.BOOLEAN),
            },
        ),
    )
    def fleet_status(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """U1 fleet status: a read-only, bounded existing-data projection."""
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        raw = params.get("parameters", params)
        try:
            result = lifecycle_fleet_status(state_service, scope=raw.get("scope", "lanes"))
        except FleetStatusError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="list_session_claude_mappings",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The managed_session whose mapping rows to list.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("usage-capture-attribution D2 follow-on -- every live session_claude_mapping row observed for one agent_instance_id."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="list_session_claude_mappings outcome",
            properties={
                "mappings": ParameterMetadata(
                    type=ParameterType.LIST,
                    description=(
                        "Every live session_claude_mapping row for the given "
                        "agent_instance_id, oldest-observation-order NOT "
                        "guaranteed (callers needing order sort by "
                        "captured_at themselves). Each row: agent_instance_id "
                        "(str), claude_session_id (str, the Claude Code "
                        "session_id this firing captured), captured_at "
                        "(ISO-8601 str, the hook payload's own timestamp), "
                        "capture_source (str: hook:startup | hook:clear | "
                        "hook:resume | init_event), plus the standard "
                        "state-layer row fields (id, namespace, created_at, "
                        "updated_at, created_by, updated_by, name, "
                        "is_deleted, external_id) every state-managed table "
                        "carries. An empty list means no mapping has EVER "
                        "been observed for this worker (SessionStart hook "
                        "never fired, or the worker predates the capture "
                        "landing) -- not an error."
                    ),
                ),
            },
        ),
    )
    def list_session_claude_mappings(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """usage-capture-attribution D2 follow-on (workbench
        2026-08-06_usage_capture_attribution_findings_usage-capture-impl.md)
        -- a read-only listing verb over session_claude_mapping, named
        during that lane's D1 diagnosis as the missing piece that forced
        inference instead of measurement. Read-only, issues no writes."""
        raw = params.get("parameters", params)
        agent_instance_id = str(raw.get("agent_instance_id") or "")
        if not agent_instance_id:
            return _failure_result(
                code="missing_agent_instance_id",
                message="list_session_claude_mappings requires a non-empty agent_instance_id.",
            )
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        mappings = lifecycle_list_session_claude_mappings(state_service, agent_instance_id)
        return _success_result(data={"mappings": mappings})

    @platform_process(
        name="session_status",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The managed_session to look up.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description="§4 session_status — ledger row plus read-only prompt observation.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="The live managed_session row.",
            properties={
                "agent_instance_id": ParameterMetadata(type=ParameterType.STRING),
                "agent_session_id": ParameterMetadata(type=ParameterType.STRING),
                "agent_id": ParameterMetadata(type=ParameterType.STRING),
                "spawned_by_instance_id": ParameterMetadata(type=ParameterType.STRING),
                "spawned_by_role": ParameterMetadata(type=ParameterType.STRING),
                "model": ParameterMetadata(type=ParameterType.STRING),
                "effort": ParameterMetadata(type=ParameterType.STRING),
                "label": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Opaque caller text stored at spawn; empty when none was stored.",
                ),
                "workspace": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="A generic spawn's working directory; empty for every other session.",
                ),
                "visibility": ParameterMetadata(type=ParameterType.STRING),
                "host": ParameterMetadata(type=ParameterType.STRING),
                "host_ref": ParameterMetadata(type=ParameterType.STRING),
                "ends_when_done": ParameterMetadata(type=ParameterType.BOOLEAN),
                "prior_host_outcome": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Latest persisted termination attempt for terminal rows; null means unknown.",
                ),
                "prior_host_reason": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Raw append-only termination rationale for terminal rows.",
                ),
                "prior_host_advisory": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Explicit missing, malformed or unreadable prior evidence advisory.",
                ),
                "delivery_pickup": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Bounded recent pickup evidence; scan/history continuation is explicit.",
                ),
                "capability_report": ParameterMetadata(type=ParameterType.OBJECT),
                "permission_prompt_state": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Derived Claude tmux observation: blocked, not_detected, unknown, or not_applicable; never a lifecycle transition.",
                ),
                "report_by": ParameterMetadata(type=ParameterType.STRING),
                "lifecycle_state": ParameterMetadata(type=ParameterType.STRING),
                "last_transition_at": ParameterMetadata(type=ParameterType.STRING),
                "directed_by": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def session_status(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Read the ledger plus a derived permission prompt observation.

        Claude tmux panes report blocked, not_detected, or unknown when unreadable;
        other runtimes/hosts report not_applicable. No lifecycle state is written.
        """
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            row = lifecycle_session_status(state_service, str(raw.get("agent_instance_id", "")))
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        try:
            row["delivery_pickup"] = CodexPickupStore(state_service).readback(
                str(row["agent_instance_id"]),
                str(row.get("agent_session_id") or ""),
            )
        except Exception:  # optional evidence cannot block ledger readback
            logger.exception("Codex pickup readback unavailable; managed session read succeeded")
            row["delivery_pickup"] = {
                "unavailable": True,
                "reason": "pickup evidence unavailable; mail retained",
            }
        row["permission_prompt_state"] = permission_prompt_state(row)
        return _success_result(data=row)

    @platform_process(
        is_async=True,
        name="clear_session",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The managed_session to clear.",
                required=True,
                type=ParameterType.STRING,
            ),
            "park": ParameterMetadata(
                description=("When true, also drives live/idle/overdue -> parked (L3 rule 2, steward direction) after the clear is sent."),
                required=False,
                type=ParameterType.BOOLEAN,
            ),
        },
        output_type="object",
        output_description=("§4 clear_session (AMEND 5b) — context hygiene via the driver channel, with effect verification where the driver can read its target back (GAU-09)."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="clear_session outcome",
            properties={
                "lifecycle_state": ParameterMetadata(type=ParameterType.STRING),
                "parked": ParameterMetadata(type=ParameterType.BOOLEAN),
                "dispatched": ParameterMetadata(
                    description="The '/clear' reached the driver channel.",
                    type=ParameterType.BOOLEAN,
                ),
                "cleared": ParameterMetadata(
                    description=("True only on a POSITIVE observation that the target is now clear; null when this driver has no read-back surface. Never false -- a driver that looked and saw nothing raises clear_unverified instead."),
                    type=ParameterType.BOOLEAN,
                ),
                "clear_verification": ParameterMetadata(
                    description="'confirmed' or 'unsupported_on_driver'.",
                    type=ParameterType.STRING,
                ),
            },
        ),
    )
    def clear_session(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """§4 ``clear_session`` (AMEND 5b) — sends ``/clear`` over the
        resolved host driver's channel and, where that driver can read its
        target back, VERIFIES the effect before answering (GAU-09: this verb
        used to report the send in a return value shaped like a verdict).
        ``park=True`` additionally drives the row to ``parked`` (the only
        writer of that edge), and is skipped when a verification failed."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = lifecycle_clear_session(
                state_service,
                agent_instance_id=str(raw.get("agent_instance_id", "")),
                park=bool(raw.get("park", False)),
                directed_by=format_directed_by(state.get("call_context")),
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        is_async=True,
        name="compact_session",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The managed_session to compact.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("§4 compact_session (AMEND 5b) — context hygiene via the driver channel."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="compact_session outcome",
            properties={
                "lifecycle_state": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def compact_session(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """§4 ``compact_session`` (AMEND 5b) — fire-and-forget ``/compact``
        over the driver channel; no park mode, no lifecycle transition."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = lifecycle_compact_session(
                state_service,
                agent_instance_id=str(raw.get("agent_instance_id", "")),
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        is_async=True,
        name="drive_session",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The managed_session to dispatch the work turn into.",
                required=True,
                type=ParameterType.STRING,
            ),
            "text": ParameterMetadata(
                description=("The work turn to send over the driver channel — a self-contained dispatch (brief text or a workbench brief pointer plus instructions). Must be non-empty."),
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("drive_session (D2-window rider) — work dispatch via the driver channel."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="drive_session outcome",
            properties={
                "lifecycle_state": ParameterMetadata(type=ParameterType.STRING),
                "unparked": ParameterMetadata(type=ParameterType.BOOLEAN),
                "dispatched": ParameterMetadata(type=ParameterType.BOOLEAN),
                "submitted": ParameterMetadata(type=ParameterType.BOOLEAN),
                "drive_verification": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def drive_session(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """``drive_session`` (D2-window rider, 2026-08-04; effect-verified
        public issue #9, 2026-08-19) — work dispatch over the resolved host
        driver's channel, WITH EFFECT VERIFICATION where the driver can
        provide it. ``submitted=True`` only on a positive observation that
        the driven text left the composer without ever being seen stranded
        there; ``None`` on drivers with no read-back surface. A driver that
        looked and found it stranded raises ``drive_unverified`` rather than
        returning a success-shaped lie. Owns the §3.2 ``parked -> live`` edge
        and re-arms ``report_by`` on every dispatch."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = lifecycle_drive_session(
                state_service,
                agent_instance_id=str(raw.get("agent_instance_id", "")),
                text=str(raw.get("text", "")),
                directed_by=format_directed_by(state.get("call_context")),
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="terminate_session",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="Id mode: the managed_session to stop. Give it without label or kind.",
                required=False,
                type=ParameterType.STRING,
            ),
            "asker": ParameterMetadata(
                description=("Who asks for the stop, a plain name that is not checked. Equal to the session's own asker, the end is stopped_by_asker, else stopped_by_solet. Selector mode needs it."),
                required=False,
                type=ParameterType.STRING,
            ),
            "label": ParameterMetadata(
                description="Selector mode, with asker and no id: stop the asker's sessions with this label.",
                required=False,
                type=ParameterType.STRING,
            ),
            "kind": ParameterMetadata(
                description="Selector mode, with asker and no id: stop the asker's sessions of this kind.",
                required=False,
                type=ParameterType.STRING,
            ),
            "grace_seconds": ParameterMetadata(
                description=("Seconds to wait for a graceful host-level stop before SIGKILL. Default 30."),
                required=False,
                type=ParameterType.INTEGER,
            ),
        },
        output_type="object",
        output_description=("§4 terminate_session — graceful stop -> kill after grace -> ledger -> terminated."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="terminate_session outcome",
            properties={
                "already_terminal": ParameterMetadata(type=ParameterType.BOOLEAN),
                "lifecycle_state": ParameterMetadata(type=ParameterType.STRING),
                "end_reason": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Id mode: why the record ended (stopped_by_asker or stopped_by_solet when this call ended it).",
                ),
                "matched": ParameterMetadata(type=ParameterType.INTEGER, description="Selector mode: records selected, ended ones included."),
                "stopped": ParameterMetadata(type=ParameterType.LIST, description="Selector mode: ids this call stopped."),
                "already_stopped": ParameterMetadata(type=ParameterType.LIST, description="Selector mode: ids that had already ended (at most 50)."),
                "already_stopped_total": ParameterMetadata(type=ParameterType.INTEGER),
                "failed": ParameterMetadata(type=ParameterType.LIST, description="Selector mode: {agent_instance_id, code, message} per record that could not be stopped."),
                "results": ParameterMetadata(type=ParameterType.OBJECT, description="Selector mode: the id-mode result per stopped id."),
                "host": ParameterMetadata(type=ParameterType.STRING),
                "host_ref": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Exact native host reference observed by this call.",
                ),
                "host_action": ParameterMetadata(
                    type=ParameterType.STRING,
                    description=("Current invocation: terminated means driver return, none_available means no supported action, not_attempted means no invocation. Observe host_liveness separately."),
                ),
                "host_remedy": ParameterMetadata(type=ParameterType.STRING),
                "prior_host_outcome": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Latest versioned termination attempt with exact identity and transition provenance; null means unknown.",
                ),
                "prior_host_reason": ParameterMetadata(type=ParameterType.STRING, description="Raw immutable transition rationale."),
                "prior_host_advisory": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Named missing, malformed or unreadable history advisory.",
                ),
                "host_liveness": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Fresh native alive/dead/unknown observation, independent of driver invocation.",
                ),
                "host_liveness_detail": ParameterMetadata(type=ParameterType.STRING),
                "host_liveness_observed_at": ParameterMetadata(type=ParameterType.STRING),
                "registry_checked": ParameterMetadata(type=ParameterType.BOOLEAN),
                "peer_registration": ParameterMetadata(type=ParameterType.OBJECT),
                "teardown_complete": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description="True only for exact host observed dead and peer registry checked absent.",
                ),
                "not_done": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Unresolved host and registration facts; completed describes the ledger operation.",
                ),
            },
        ),
    )
    def terminate_session(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """§4 ``terminate_session`` — resolves the row's host driver and
        calls its existing ``terminate()`` BEFORE the ledger write. Driver
        return and ledger completion do not prove host death. ``host='operator'``
        rows (degenerate driver, never spawned by us) still land the ledger
        transition — see ``session_lifecycle_verbs.terminate_session``'s
        docstring for why that's not a silent degradation. Idempotent on an
        already-terminal row.

        Id mode takes ``agent_instance_id`` and no label or kind; selector mode
        takes ``asker`` with a ``label`` and/or ``kind`` and no id. Any other
        combination is refused ``parameter_invalid``, so no call stops everything."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            data = session_spawn_params._stop_by_mode(state_service, raw, format_directed_by(state.get("call_context")), lambda: getattr(self, "_peer_registry", None))
        except (VerbError, StopRequestError) as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=data)

    @platform_process(
        name="session_job_done",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={},
        output_type="object",
        output_description="End the calling managed Claude session if it opted in and its turn finished with no work or mail pending.",
    )
    def session_job_done(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        instance = caller_instance_id(state)
        state_service = self._get_state_service()
        registry, manager = self._peer_registry, self._bridge_manager
        if not instance or state_service is None or registry is None or manager is None:
            logger.warning("job-done %s: caller or delivery state unavailable", instance or "unknown")
            return _success_result(data={"ended": False})

        def channel_is_clear() -> bool:
            binding = registry.resolve_by_agent_instance_id(instance)
            if binding is None:
                raise ValueError("the caller's channel binding is unavailable")
            adapter = registry.wake_adapter_for(binding.agent_id)
            if channel_carries_message(binding, native_wake_adapter=adapter is not None):
                bridge = manager.get(binding.bridge_id)
                if bridge is not None and not bridge.closed:
                    datetime.fromisoformat(bridge.last_seen_at)
                if binding_is_live(bridge_manager=manager, binding=binding, window_seconds=manager.binding_liveness_window_s):
                    logger.info("job-done %s: live delivery channel", instance)
                    return False
            return True

        result = finish_quiet_session(state_service, instance, directed_by=format_directed_by(state.get("call_context")), channel_is_clear=channel_is_clear)
        return _success_result(data=result)

    @platform_process(
        name="session_host_closed",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "host": ParameterMetadata(
                description="The kind of host that reported the close: tmux or headless.",
                required=True,
                type=ParameterType.STRING,
            ),
            "host_ref": ParameterMetadata(
                description="The exact reference of the host session that closed (for tmux, the exact session name).",
                required=True,
                type=ParameterType.STRING,
            ),
            "exit_status": ParameterMetadata(
                description="A headless child's exit status, when known. It types why the records ended (0 finished, above 0 failed, otherwise unknown); the exact host check still decides whether they end. Ignored for tmux.",
                required=False,
                type=ParameterType.INTEGER,
            ),
        },
        output_type="object",
        output_description="A host's notice that its session closed. Each live record naming that host session is ended only if the exact host check agrees it is gone; present records are left, and records whose host cannot be checked are left unchanged and listed with the reason.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="session_host_closed outcome",
            properties={
                "host": ParameterMetadata(type=ParameterType.STRING),
                "host_ref": ParameterMetadata(type=ParameterType.STRING),
                "checked": ParameterMetadata(
                    type=ParameterType.INTEGER,
                    description="Live records that named this host session.",
                ),
                "ended": ParameterMetadata(type=ParameterType.LIST, description="agent_instance_ids ended by this call."),
                "present": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="agent_instance_ids left live because the host session exists.",
                ),
                "unknown": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Records left unchanged because the host could not be checked: agent_instance_id and detail.",
                ),
                "changed_meanwhile": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="agent_instance_ids that changed between the read and the write; nothing was written for them.",
                ),
            },
        ),
    )
    def session_host_closed(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """A host notice is a trigger, never proof: the record ends only after
        the exact host check says gone. Any caller may send it."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = on_host_session_closed(
                state_service,
                host=raw.get("host"),
                host_ref=raw.get("host_ref"),
                directed_by=format_directed_by(state.get("call_context")) or "session_host_closed",
                exit_status=raw.get("exit_status"),
            )
        except SessionEndError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="session_ended",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The managed session that is reporting its own end.",
                required=True,
                type=ParameterType.STRING,
            ),
            "reason": ParameterMetadata(
                description="Why the session ended, as the session states it (for example prompt_input_exit). Optional.",
                required=False,
                type=ParameterType.STRING,
            ),
            "outcome": ParameterMetadata(
                description="The session's own typed result: finished or failed. Optional; none given records the end with the reason unknown, and any other value is refused.",
                required=False,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description="A session's own report that it ended. A live record is ended with the stated reason and no host check; an already-ended record is left and reported as such. The result carries the record's typed end_reason.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="session_ended outcome",
            properties={
                "agent_instance_id": ParameterMetadata(type=ParameterType.STRING),
                "ended": ParameterMetadata(type=ParameterType.BOOLEAN, description="True when this call ended the record."),
                "already_ended": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description="True when the record was not live and was left as it is.",
                ),
                "lifecycle_state": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The record's lifecycle state after the call.",
                ),
                "end_reason": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Why the record ended, as stored: finished, failed, stopped_by_asker, stopped_by_solet, refused_by_provider or unknown. Null while the record has not ended.",
                ),
            },
        ),
    )
    def session_ended(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """The session is the authority on its own end: no host check, and the
        report never acts on the host. Any caller may send it."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = end_reported_session(
                state_service,
                agent_instance_id=raw.get("agent_instance_id"),
                reason=raw.get("reason"),
                directed_by=format_directed_by(state.get("call_context")) or "session_ended",
                outcome=raw.get("outcome"),
            )
        except SessionEndError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="session_needs_input",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The managed session that is, or is no longer, waiting on its own question.",
                required=True,
                type=ParameterType.STRING,
            ),
            "needs_input": ParameterMetadata(
                description="True when the session is waiting on a question it asked; false when the question is answered.",
                required=True,
                type=ParameterType.BOOLEAN,
            ),
        },
        output_type="object",
        output_description="A report that a session is or is no longer waiting on its own question. True keeps the time of the first report; false clears it; an ended record is left as it is and reported as such. The result carries needs_input as read after the call.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="session_needs_input outcome",
            properties={
                "agent_instance_id": ParameterMetadata(type=ParameterType.STRING),
                "needs_input": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description="True while the record has not ended and a report that it is waiting stands.",
                ),
                "changed": ParameterMetadata(type=ParameterType.BOOLEAN, description="True when this call wrote the record."),
                "already_ended": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description="True when the record had ended and was left as it is.",
                ),
                "lifecycle_state": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The record's lifecycle state after the call; this report never changes it.",
                ),
            },
        ),
    )
    def session_needs_input(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """A session, or any asker, says whether the session is waiting on its own
        question. Any caller may send it; the report never acts on the host."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = set_needs_input(
                state_service,
                agent_instance_id=raw.get("agent_instance_id"),
                needs_input=raw.get("needs_input"),
                directed_by=format_directed_by(state.get("call_context")) or "session_needs_input",
            )
        except InputStateError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        is_async=True,
        name="retire_session",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The managed_session to retire (the lane-landing verb).",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("§4 retire_session — terminate + release + retired."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="retire_session outcome",
            properties={
                "already_retired": ParameterMetadata(type=ParameterType.BOOLEAN),
                "host": ParameterMetadata(type=ParameterType.STRING),
                "host_ref": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Exact native host reference observed by this call.",
                ),
                "host_action": ParameterMetadata(
                    type=ParameterType.STRING,
                    description=("Current invocation only: terminated is driver return, none_available is no supported action, not_attempted is no new invocation."),
                ),
                "host_remedy": ParameterMetadata(type=ParameterType.STRING),
                "host_identity": ParameterMetadata(
                    type=ParameterType.STRING,
                    description=("Only for a tmux row that had already ended with its host still alive: the proved native identity that was stopped (tmux session id, pane pid, process group holding the registered parent_pid), or why no proof was possible and nothing was stopped."),
                ),
                "prior_host_outcome": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Latest persisted attempt, distinct from the current action; null means unknown.",
                ),
                "prior_host_reason": ParameterMetadata(type=ParameterType.STRING),
                "prior_host_advisory": ParameterMetadata(type=ParameterType.STRING),
                "host_liveness": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Fresh exact native alive/dead/unknown observation.",
                ),
                "host_liveness_detail": ParameterMetadata(type=ParameterType.STRING),
                "host_liveness_observed_at": ParameterMetadata(type=ParameterType.STRING),
                "registry_checked": ParameterMetadata(type=ParameterType.BOOLEAN),
                "teardown_complete": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description="True only for observed dead plus independently checked absent registration.",
                ),
                "peer_registration": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description=("{bridge_id, parent_pid} of the live peer binding still held by this instance after the retire, else null."),
                ),
                "not_done": ParameterMetadata(
                    type=ParameterType.LIST,
                    description=("Unresolved host and registration facts, including prior none_available and unknown history. completed alone describes the ledger operation."),
                ),
            },
        ),
    )
    def retire_session(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """§4 ``retire_session`` — the lane-landing verb; four idempotent
        steps, re-drivable by construction (session_lifecycle_verbs module
        docstring)."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        agent_instance_id = str(raw.get("agent_instance_id", ""))
        registry = getattr(self, "_peer_registry", None)
        # Read before the retire: the lane's registered parent pid is the identity
        # proof for stopping the tmux host of a session that already ended itself.
        before = registry.resolve_by_agent_instance_id(agent_instance_id) if registry is not None else None
        try:
            result = lifecycle_retire_session(
                state_service,
                agent_instance_id=agent_instance_id,
                directed_by=format_directed_by(state.get("call_context")),
                registered_parent_pid=before.parent_pid if before is not None else None,
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        # The ledger says "retired"; the registry says whether the lane is still
        # listed. Read it AFTER the retire so the answer is the post-state.
        registration = registry.resolve_by_agent_instance_id(agent_instance_id) if registry is not None else None
        report_teardown(result, registration, registry_checked=registry is not None)
        return _success_result(data=result)

    @platform_process(
        name="report_alive",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The reporting managed_session.",
                required=True,
                type=ParameterType.STRING,
            ),
            "status": ParameterMetadata(
                description="working | idle | heartbeat.",
                required=True,
                type=ParameterType.STRING,
            ),
            "status_note": ParameterMetadata(
                description="Optional free-text note, recorded on the audit trail.",
                required=False,
                type=ParameterType.STRING,
            ),
            "heartbeat_failures_since_last": ParameterMetadata(
                description="Failures carried forward by this successful heartbeat.",
                required=False,
                type=ParameterType.INTEGER,
            ),
            "heartbeat_failure_first_at": ParameterMetadata(
                description="First timestamp of the carried-forward failure episode.",
                required=False,
                type=ParameterType.STRING,
            ),
            "heartbeat_failure_last_reason": ParameterMetadata(
                description="Most recent carried-forward failure reason.",
                required=False,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description="§4 report_alive — re-arms report_by; status drives live<->idle.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="report_alive outcome",
            properties={
                "lifecycle_state": ParameterMetadata(type=ParameterType.STRING),
                "recovered": ParameterMetadata(type=ParameterType.BOOLEAN),
            },
        ),
    )
    def report_alive(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """§4 explicit ``report_alive`` re-arms ``report_by``; passive
        heartbeats record liveness only. A late explicit report from
        ``overdue`` recovers and sets ``recovered=True``."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        status = str(raw.get("status", ""))
        try:
            result = lifecycle_report_alive(
                state_service,
                agent_instance_id=str(raw.get("agent_instance_id", "")),
                status=status,
                status_note=str(raw.get("status_note", "") or ""),
                heartbeat_failures_since_last=int(raw.get("heartbeat_failures_since_last", 0) or 0),
                heartbeat_failure_first_at=session_spawn_params._heartbeat_failure_first_at(
                    status=status,
                    raw=raw.get("heartbeat_failure_first_at"),
                ),
                heartbeat_failure_last_reason=str(raw.get("heartbeat_failure_last_reason", "") or ""),
                directed_by=format_directed_by(state.get("call_context")),
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        except Exception as exc:  # a heartbeat write must fail loud
            logger.exception("report_alive heartbeat write failed")
            return _failure_result(
                code="heartbeat_write_failed",
                message=f"{type(exc).__name__}: {exc}",
            )
        return _success_result(data=result)

    @platform_process(
        name="check_choreography_job_status",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "job_id": ParameterMetadata(
                description="The job_id of a job of this plugin.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("The caller-side polling answer for a job of this plugin (the check_generation_status precedent)."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="Choreography job status",
            properties={
                "job_id": ParameterMetadata(type=ParameterType.STRING),
                "status": ParameterMetadata(type=ParameterType.STRING),
                "progress_percent": ParameterMetadata(type=ParameterType.INTEGER),
                "result": ParameterMetadata(type=ParameterType.OBJECT),
                "error": ParameterMetadata(type=ParameterType.OBJECT),
            },
        ),
    )
    def check_choreography_job_status(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Read-only poll of a job's ledger row + terminal payload, if
        any — a generic ``AsyncJobManager`` job-row reader, not scoped to
        any one action name."""
        raw = params.get("parameters", params)
        job_manager = self._try_acquire_async_job_manager()
        if job_manager is None:
            return _failure_result(
                code="async_job_manager_unavailable",
                message="AsyncJobManager is not available on this solet.",
            )
        try:
            result = lifecycle_check_choreography_job_status(
                job_manager,
                str(raw.get("job_id", "")),
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="report_context_status",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The reporting session's own id (ledger id for a worker; its own AGENT_INSTANCE_ID for the seat).",
                required=True,
                type=ParameterType.STRING,
            ),
            "runtime_session_id": ParameterMetadata(
                description="The reporting runtime's native stable session/thread identity.",
                required=True,
                type=ParameterType.STRING,
            ),
            "provider": ParameterMetadata(
                description="The model provider at measurement time (for example openai).",
                required=True,
                type=ParameterType.STRING,
            ),
            "runtime": ParameterMetadata(
                description="The reporting agent runtime (for example codex or claude_code).",
                required=True,
                type=ParameterType.STRING,
            ),
            "model": ParameterMetadata(
                description="Transcript message.model at measurement time.",
                required=True,
                type=ParameterType.STRING,
            ),
            "effort": ParameterMetadata(
                description="The runtime's selected reasoning-effort value.",
                required=True,
                type=ParameterType.STRING,
            ),
            "current_tokens": ParameterMetadata(
                description=("Model-visible input tokens for the most recent assistant call, using the reporting runtime's native counter. Cache counters are reported separately and must not be added twice."),
                required=True,
                type=ParameterType.INTEGER,
            ),
            "ceiling": ParameterMetadata(
                description=("Positive effective context capacity reported by the active runtime. This is distinct from a provider API maximum."),
                required=True,
                type=ParameterType.INTEGER,
            ),
            "measured_at": ParameterMetadata(
                description="When the reporting hook computed this snapshot (ISO timestamp).",
                required=True,
                type=ParameterType.STRING,
            ),
            # ★ GAU-14 (D3): OPTIONAL, AND THAT IS NOT LAZINESS. This verb is
            # called by the INSTALLED plugin-cache copy of the reporting hook,
            # which updates only on a reinstall -- so a REQUIRED parameter here
            # would fail every un-upgraded copy's call outright, turning a
            # provenance improvement into an outage on exactly the copies that
            # are hardest to see. `required=False` is also what the column's
            # tri-state wants: omission records NOT REPORTED, which is a
            # positive finding about that reporter, never a synonym for
            # "same as measured_at".
            "reading_at": ParameterMetadata(
                description=("When the READING was produced — the source transcript line's own timestamp, NOT the reporter's clock. measured_at MINUS reading_at is the observation lag. Omit if the transcript line carried no timestamp; omission records NOT REPORTED, never a fabricated zero lag."),
                required=False,
                type=ParameterType.STRING,
            ),
            "cache_read_tokens": ParameterMetadata(
                description=("cache_read_input_tokens on THE MOST RECENT ASSISTANT CALL — the same call current_tokens is summed from. 0 means that call read nothing from cache and paid full price. Omit if not measured; omission records NOT REPORTED, never 'warm'."),
                required=False,
                type=ParameterType.INTEGER,
            ),
            "cache_write_tokens": ParameterMetadata(
                description=("Cache-write tokens on the same measured call. Omit when the runtime does not expose the counter; never derive it from total input."),
                required=False,
                type=ParameterType.INTEGER,
            ),
            "cache_cold": ParameterMetadata(
                description=("True when the reporter classified the prompt cache as expired. The classification EXCLUDES the first call after a /clear — that call is cold by construction because the clear rewrites the prefix. Omit if not measured."),
                required=False,
                type=ParameterType.BOOLEAN,
            ),
            "cache_overage_signature": ParameterMetadata(
                description=("True when REPEATED cold calls across sub-TTL gaps show the cache is not surviving its nominal window. A single cold call after a long idle gap is ordinary expiry and must NOT set this. Omit if not measured."),
                required=False,
                type=ParameterType.BOOLEAN,
            ),
            "reporter_surface": ParameterMetadata(
                description=(
                    "Which registered COPY of the reporting hook is sending "
                    "this, as a path class: 'checkout' (under the repo's own "
                    ".claude/hooks, subdirectories included), 'plugin_cache' "
                    "(an installed plugin-cache copy), 'vendored' (the in-repo "
                    "source an install copies FROM), 'release' (that source "
                    "inside a deployed release tree), or 'unknown' when the "
                    "hook cannot classify its own location. Any other value is "
                    "rejected before any write. Omit only if the reporter "
                    "predates attribution."
                ),
                required=False,
                type=ParameterType.STRING,
            ),
            "reporter_generation": ParameterMetadata(
                description=("The reporting hook's own content-generation constant, bumped in lockstep with its reporting content. NOT a git sha — a hook cannot know the commit it was copied from. Lets a reader tell a current copy from an older one that is still being served. Omit if not carried."),
                required=False,
                type=ParameterType.INTEGER,
            ),
            "agent_session_id": ParameterMetadata(
                description=(
                    "The reporting session's STABLE $AGENT_SESSION_ID — the "
                    "ROUTING JOIN. This row keys on the reporter's LEDGER "
                    "instance id, but a watcher-held worker's live bridge "
                    "binding keys on its WATCH id, so without this a consumer "
                    "holding the row cannot reach the session that wrote it. "
                    "Pass the value VERBATIM; never rebuild it from "
                    "agent_instance_id, whose current 'ases-' + ledger-id "
                    "relationship is one launcher's convention and not a join. "
                    "Omit if the reporter has no session id — omission records "
                    "NOT REPORTED, never 'this session has no bridge'."
                ),
                required=False,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("maintenance-verbs M1 — overwrite the caller's own latest context-status snapshot (shape (a) cache write), including the optional cache-state fields the economic rotation policy's cold branch reads and the reporter-attribution fields that say which hook copy produced the row."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="report_context_status outcome",
            properties={
                "status": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def report_context_status(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """maintenance-verbs M1 — plain state upsert of a measurement the
        CALLER already took client-side; this handler does no file/subprocess
        I/O of its own (born-async-clean, no D0.3 dependency — sanctioned
        ms-scale state work)."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = lifecycle_report_context_status(
                state_service,
                agent_instance_id=str(raw.get("agent_instance_id", "")),
                runtime_session_id=str(raw.get("runtime_session_id", "")),
                provider=str(raw.get("provider", "")),
                runtime=str(raw.get("runtime", "")),
                model=str(raw.get("model", "")),
                effort=str(raw.get("effort", "")),
                current_tokens=int(raw.get("current_tokens", 0) or 0),
                ceiling=int(raw.get("ceiling", 0) or 0),
                cache_read_tokens=_opt_int(raw.get("cache_read_tokens")),
                cache_write_tokens=_opt_int(raw.get("cache_write_tokens")),
                cache_cold=_opt_bool(raw.get("cache_cold")),
                cache_overage_signature=_opt_bool(raw.get("cache_overage_signature")),
                reporter_surface=_opt_str(raw.get("reporter_surface")),
                reporter_generation=_opt_int(raw.get("reporter_generation")),
                agent_session_id=_opt_str(raw.get("agent_session_id")),
                measured_at=str(raw.get("measured_at", "")),
                reading_at=_opt_str(raw.get("reading_at")),
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="session_context_status",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description="The session to read the cached context-status snapshot for.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("maintenance-verbs M1 — the cached context-window occupancy for one session; resolved=False (never a raised error) when no report has landed for it yet."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="session_context_status outcome",
            properties={
                "resolved": ParameterMetadata(type=ParameterType.BOOLEAN),
                "resolution_error": ParameterMetadata(type=ParameterType.STRING),
                "agent_instance_id": ParameterMetadata(
                    description=("The LEDGER id the returned row is actually keyed on -- not necessarily the id that was queried (GAU-07)."),
                    type=ParameterType.STRING,
                ),
                # Watch-id join (GAU-07, 2026-08-18): a watcher-held session is
                # published by peer_list under its WATCH id while its gauge row
                # lives under the LEDGER id. The verb now accepts either.
                "queried_agent_instance_id": ParameterMetadata(
                    description="The id the caller passed, whichever of the two it was.",
                    type=ParameterType.STRING,
                ),
                "id_resolution": ParameterMetadata(
                    description=("'direct' (the queried id keyed the row), 'resolved_via_binding' (reached through the peer binding's stable agent_session_id), or 'unresolved'."),
                    type=ParameterType.STRING,
                ),
                "runtime_session_id": ParameterMetadata(type=ParameterType.STRING),
                "provider": ParameterMetadata(type=ParameterType.STRING),
                "runtime": ParameterMetadata(type=ParameterType.STRING),
                "model": ParameterMetadata(type=ParameterType.STRING),
                "effort": ParameterMetadata(type=ParameterType.STRING),
                "current_tokens": ParameterMetadata(type=ParameterType.INTEGER),
                "ceiling": ParameterMetadata(type=ParameterType.INTEGER),
                "fraction": ParameterMetadata(type=ParameterType.FLOAT),
                "per_prompt_carriage_estimate_tokens": ParameterMetadata(
                    type=ParameterType.INTEGER,
                ),
                "measured_at": ParameterMetadata(type=ParameterType.STRING),
                # Cache state + derived band (2026-08-16). Declared here so the
                # schema describes what the verb ACTUALLY returns; the fields
                # shipped in the return dict ahead of this declaration.
                "cache_read_tokens": ParameterMetadata(type=ParameterType.INTEGER),
                "cache_write_tokens": ParameterMetadata(type=ParameterType.INTEGER),
                "cache_cold": ParameterMetadata(type=ParameterType.BOOLEAN),
                "cache_overage_signature": ParameterMetadata(type=ParameterType.BOOLEAN),
                # Reporter attribution (2026-08-16): which hook copy wrote the row.
                "reporter_surface": ParameterMetadata(type=ParameterType.STRING),
                "reporter_generation": ParameterMetadata(type=ParameterType.INTEGER),
                # The routing join (2026-08-18): null means the reporter
                # predates the column, NOT that the session has no bridge.
                "agent_session_id": ParameterMetadata(type=ParameterType.STRING),
                "calculated_verdict": ParameterMetadata(type=ParameterType.OBJECT),
            },
        ),
    )
    def session_context_status(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """maintenance-verbs M1 — trivial state read of the cached snapshot
        `report_context_status` writes; this handler never reads a
        transcript or resolves a path itself."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = lifecycle_session_context_status(
                state_service,
                agent_instance_id=str(raw.get("agent_instance_id", "")),
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="session_context_status_history",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_instance_id": ParameterMetadata(
                description=("The session whose gauge SERIES to read. Accepts either id the session is known by (ledger or watch), same GAU-07 join as session_context_status."),
                required=True,
                type=ParameterType.STRING,
            ),
            "limit": ParameterMetadata(
                description=("How many history rows to return, newest first. Capped at the store's retention (64); the reply says whether the page was truncated rather than leaving it implied."),
                required=False,
                type=ParameterType.INTEGER,
            ),
        },
        output_type="object",
        output_description=("GAU-15 — one session's bounded gauge series, newest first, with the series classified as healthy / stopped / idle / never_started / undetermined against the lifecycle's own last report_alive. resolved=False (never a raised error) when no series is on file."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="session_context_status_history outcome",
            properties={
                "resolved": ParameterMetadata(type=ParameterType.BOOLEAN),
                "resolution_error": ParameterMetadata(type=ParameterType.STRING),
                "agent_instance_id": ParameterMetadata(
                    description="The LEDGER id the returned series is keyed on.",
                    type=ParameterType.STRING,
                ),
                "queried_agent_instance_id": ParameterMetadata(
                    description="The id the caller passed, whichever of the two it was.",
                    type=ParameterType.STRING,
                ),
                "id_resolution": ParameterMetadata(
                    description="'direct' | 'resolved_via_binding' | 'unresolved'.",
                    type=ParameterType.STRING,
                ),
                "series_state": ParameterMetadata(
                    description=("healthy | stopped | idle | never_started | undetermined. 'stopped' is the GAU-01 class (the session works and its gauge is dark); 'idle' is a normal fleet state and NOT an incident."),
                    type=ParameterType.STRING,
                ),
                "series_state_reason": ParameterMetadata(
                    description="The evidence the classification used, in numbers.",
                    type=ParameterType.STRING,
                ),
                "last_report_alive": ParameterMetadata(
                    description=("When report_alive last landed for this session, derived from report_by minus report_by_seconds. Null when the row carries no window -- absence of the WINDOW is not evidence of absence of a TICK."),
                    type=ParameterType.STRING,
                ),
                "entries": ParameterMetadata(
                    description=("The history rows, newest first: recorded_at, measured_at, reading_at, current_tokens, ceiling, model, claude_session_id, agent_session_id, the three cache fields, reporter_surface, reporter_generation."),
                    type=ParameterType.LIST,
                ),
                "returned": ParameterMetadata(type=ParameterType.INTEGER),
                "truncated": ParameterMetadata(
                    description="Whether more rows exist beyond this page.",
                    type=ParameterType.BOOLEAN,
                ),
                "retention": ParameterMetadata(
                    description="Rows the store keeps per session (the hard bound).",
                    type=ParameterType.INTEGER,
                ),
                "rotation_boundaries": ParameterMetadata(
                    description=("How many /clear boundaries this page spans, counted as changes of claude_session_id under one instance id."),
                    type=ParameterType.INTEGER,
                ),
            },
        ),
    )
    def session_context_status_history(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """GAU-15 — read the bounded gauge series behind the cached snapshot.

        The cache answers "what is it now"; this answers "did it stop, and if
        so when" — the question a single upsert-only row structurally cannot,
        and the reason the original 85-minute freeze could never be analysed.
        """
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        limit = raw.get("limit")
        try:
            result = gauge_session_context_status_history(
                state_service,
                agent_instance_id=str(raw.get("agent_instance_id", "")),
                limit=int(limit) if isinstance(limit, (int, str)) and str(limit).strip() else GAUGE_HISTORY_RETENTION,
                peer_registry=self._peer_registry,
            )
        except VerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="peer_send_outcome",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "message_id": ParameterMetadata(
                description="The message_id the send returned (the peer_send or peer_send_by_name result).",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=(
            "What happened to one sent message: delivery_state (read_by_recipient, wake_typed, wake_attempt_running, not_delivered, no_driver_wake or not_confirmed), "
            "the wake attempt's outcome and detail, which record said so, the durable pickup row, and a fixed explanation. A missing record is the not_confirmed state, never an error."
        ),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="peer_send_outcome result",
            properties={
                "message_id": ParameterMetadata(type=ParameterType.STRING),
                "delivery_state": ParameterMetadata(type=ParameterType.STRING),
                "wake_attempt_outcome": ParameterMetadata(type=ParameterType.STRING),
                "wake_attempt_detail": ParameterMetadata(type=ParameterType.STRING),
                "evidence_source": ParameterMetadata(type=ParameterType.STRING),
                "pickup": ParameterMetadata(type=ParameterType.OBJECT),
                "pickup_unavailable": ParameterMetadata(type=ParameterType.BOOLEAN),
                "explanation": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def peer_send_outcome(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """prb_8989586c — one read by message id of what happened to a send.

        Joins the finished wake attempt (in this process) and the durable
        pickup row; writes nothing and never waits for a drive. Only an empty
        message_id fails."""
        raw = params.get("parameters", params)
        message_id = str(raw.get("message_id") or "")
        if not message_id:
            return _failure_result(
                code="missing_message_id",
                message="message_id is required: the message_id the send returned.",
            )
        return _success_result(data=read_peer_send_outcome(self._get_state_service(), message_id))

    @platform_process(
        is_async=True,
        name="seed_model_capability_catalog",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "staleness_window_hours": ParameterMetadata(
                description=("Explicit positive integer window; absent reads active catalog policy then observed windows, else null with advisory. Age never excludes accepted cells."),
                required=False,
                type=ParameterType.INTEGER,
            ),
        },
        output_type="object",
        output_description=("iss_48ea8171 -- write the declarative model_capability_seed.v1.json into the catalog as pending_crosscheck cells. A seed never accepts a cell and never touches one a real refresh run already accepted, so it is safe to run at every start-up."),
        return_value_schema=JOB_RETURN_SCHEMA,
    )
    def seed_model_capability_catalog(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Persist a job; job_service.get_job returns the complete original outcome."""
        request = dict(params.get("parameters", params))
        return self._operation_jobs.submit(
            self,
            "seed_model_capability_catalog",
            request,
            state,
            lambda values: fleet_qualification.seed_model_capability_catalog_sync(values, state, get_state_service=self._get_state_service),
        )

    @platform_process(
        name="read_model_capability_catalog",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "runtime": ParameterMetadata(
                description="Filter: claude_code | codex.",
                required=False,
                type=ParameterType.STRING,
            ),
            "model": ParameterMetadata(description="Filter: canonical model id.", required=False, type=ParameterType.STRING),
            "include_unaccepted": ParameterMetadata(
                description="Also return pending_crosscheck / crosscheck_conflict / withdrawn cells. Default false.",
                required=False,
                type=ParameterType.BOOLEAN,
            ),
        },
        output_type="object",
        output_description=("iss_48ea8171 -- the model x effort capability score and real USD cost-per-task table as stored, each cell annotated is_fresh and servable. What the hand-typed ticket-header JSON becomes: a read."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="read_model_capability_catalog outcome",
            properties={
                "warnings": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Optional policy/freshness and truncation advisories; surface their text.",
                ),
                "freshness_window": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Resolved hours (null when unknown), exact integer cell_hours or null, request/policy/observed_catalog/unknown source, policy_revision_id and advisories; read on each call.",
                ),
                "cells": ParameterMetadata(type=ParameterType.LIST, description="Catalog rows plus is_fresh and servable."),
                "total_cells": ParameterMetadata(
                    type=ParameterType.INTEGER,
                    description="Rows matching the filters before the acceptance filter.",
                ),
                "servable_cells": ParameterMetadata(type=ParameterType.INTEGER, description="Rows dispatch may use right now."),
                "as_of": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The freshness reference instant, ISO-8601.",
                ),
            },
        ),
    )
    def read_model_capability_catalog(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """iss_48ea8171 -- read the capability catalog with servability marks."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        runtime = raw.get("runtime")
        model = raw.get("model")
        try:
            result = catalog_read(
                state_service,
                runtime=str(runtime) if runtime else None,
                model=str(model) if model else None,
                include_unaccepted=bool(raw.get("include_unaccepted", False)),
                now=datetime.now(UTC),
            )
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        is_async=True,
        name="set_model_cells_enabled",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "action": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="set (default), correct, retire or clear; clear without rule_id restores all-on.",
            ),
            "selector": ParameterMetadata(
                type=ParameterType.OBJECT,
                required=False,
                description="AND of provider, runtime, model_family_prefix, model and effort; absent dimensions are wildcards.",
            ),
            "enabled": ParameterMetadata(
                type=ParameterType.BOOLEAN,
                required=False,
                description="Whether matching cells are on. set/correct need enabled, weight or both; null or omitted means the rule has no opinion on enablement. Independent of catalog acceptance.",
            ),
            "weight": ParameterMetadata(
                type=ParameterType.FLOAT,
                required=False,
                description="Preference weight for matching cells: a positive finite number that scales their cost when select_dispatch_tier chooses, under every billing objective (below 1 favors them, above 1 disfavors them, absent means 1.0). It orders the choice only: it never enables a disabled cell and never changes a reported cost. Last matching weight rule wins. correct replaces the rule with exactly what is supplied, so omitting weight (or null) clears it; retire removes the rule.",
            ),
            "kind": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="Optional exact work kind; absent applies to every kind.",
            ),
            "words": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="Nonblank user words; defaults to reason.",
            ),
            "ends_at": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="Optional offset-bearing ISO end time; lapsed rules have no opinion.",
            ),
            "only": ParameterMetadata(
                type=ParameterType.BOOLEAN,
                required=False,
                description="With set/enabled=true, atomically replace policy (weight rules included) with default-off and matching-on.",
            ),
            "rule_id": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="Existing identifier for correction, retire or clear.",
            ),
            "expected_updated_at": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="Policy readback premise; explicitly null only for uninitialized create.",
            ),
            "reason": ParameterMetadata(
                type=ParameterType.STRING,
                required=True,
                description="Nonblank reason retained with the server-derived calling session in the immutable history.",
            ),
        },
        output_type="object",
        output_description="Current policy, cells, history and allocated rule/run ids. The calling session is derived by the server and recorded with the reason as advisory history, not as an authority check.",
    )
    def set_model_cells_enabled(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            actor = self._peer_delivery()._dispatch_actor_from_state(state)
            raw = params.get("parameters", params)
            if "actor" in raw or "agent_session_id" in raw or "agent_instance_id" in raw:
                return _failure_result(
                    code="operator_identity_spoofed",
                    message="Operator identity is server-derived; do not supply actor identity.",
                )
            result = set_model_cells_enabled(state_service, raw, actor=actor.agent_session_id)
        except (CatalogError, VerbError) as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="read_model_cell_policy",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "history_limit": ParameterMetadata(
                type=ParameterType.INTEGER,
                required=False,
                description="Latest immutable policy_change runs, 1..100; default 20.",
            )
        },
        output_type="object",
        output_description="Current ordered rules include kind, words, ends_at and lapsed. Cells show effective enabled and its provenance at read time, stored_enabled separately, and preference weights. Includes updated_at premise and bounded history.",
    )
    def read_model_cell_policy(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            raw = params.get("parameters", params)
            result = read_model_cell_policy(state_service, history_limit=raw.get("history_limit", 20))
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="set_session_limit",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "action": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="set (default), correct or retire.",
            ),
            "selector": ParameterMetadata(
                type=ParameterType.OBJECT,
                required=False,
                description="Which sessions the limit counts: AND of provider, runtime, model_family_prefix, model and effort, the same selector a model cell rule uses; {} means every session. Required for set and correct.",
            ),
            "sessions": ParameterMetadata(
                type=ParameterType.INTEGER,
                required=False,
                description="How many matching sessions the solet started may run at once, a whole number of 0 or more; 0 starts nothing new while running work finishes. Required for set and correct.",
            ),
            "words": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="The user's words for the limit, kept as given. Required for set and correct.",
            ),
            "ends_at": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="ISO-8601 time with a UTC offset from which the limit no longer applies; omit for no end time. correct replaces the whole limit, so omitting it clears the end time.",
            ),
            "limit_id": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="The limit to correct or retire, as returned by set or listed.",
            ),
            "expected_revision": ParameterMetadata(
                type=ParameterType.INTEGER,
                required=False,
                description="The revision of the limit you read; correct and retire write nothing and fail with stale_limit when it is no longer the active one.",
            ),
            "reason": ParameterMetadata(
                type=ParameterType.STRING,
                required=True,
                description="Nonblank reason retained with the revision.",
            ),
        },
        output_type="object",
        output_description="limit (the revision written, with lapsed and set_at), limits (every active limit, oldest first) and warnings (for example an ends_at already past). Who called is recorded as set_by from the call context, empty when the call has none; no identity is checked.",
    )
    def set_session_limit(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        raw = params.get("parameters", params)
        try:
            result = set_limit(state_service, raw, actor=format_directed_by(state.get("call_context")))
        except LimitError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="list_session_limits",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "history_limit": ParameterMetadata(
                type=ParameterType.INTEGER,
                required=False,
                description="Newest revisions of every state to return, 1..100; default 20.",
            )
        },
        output_type="object",
        output_description="limits (every active limit, oldest first, each with lapsed), history (the newest revisions of every state, newest first) and now (the time lapsed was read against).",
    )
    def list_session_limits(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        raw = params.get("parameters", params)
        try:
            result = list_limits(state_service, history_limit=raw.get("history_limit", 20))
        except LimitError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="read_supply",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "kind": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="Nonblank text naming a kind of work. Omit it to consider only the rules that apply to every kind.",
            )
        },
        output_type="object",
        output_description="The requested kind and UTC read time, a bounded shortlist of model cells with on cells first, total and omitted cell counts, deciding off rules, limits with use counts, rules and limits lapsed in the last day, current allowance readings with age and an expired count, omitted row counts, a link to the full table via read_model_cell_policy, and advisories for unreadable sections.",
    )
    def read_supply(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        from collections.abc import Mapping as ParameterMapping

        raw = params.get("parameters", params)
        if not isinstance(raw, ParameterMapping):
            return _failure_result(code="parameter_invalid", message="parameters must be an object.")
        try:
            kind = validate_supply_kind(raw.get("kind"))
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)

        try:
            state_service = self._get_state_service()
        except Exception as exc:
            return _success_result(data=empty_supply_answer(kind, f"state_service: {type(exc).__name__}: {exc}"))
        if state_service is None:
            return _success_result(data=empty_supply_answer(kind, "state_service is not bound on this solet."))
        try:
            result = read_supply_answer(state_service, kind=kind)
        except Exception as exc:
            if isinstance(exc, CatalogError) and exc.code == "parameter_invalid":
                return _failure_result(code=exc.code, message=exc.message)
            result = empty_supply_answer(kind, f"supply: {type(exc).__name__}: {exc}")
        return _success_result(data=result)

    @platform_process(
        name="select_dispatch_tier",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "required_score": ParameterMetadata(
                description="Minimum capability score the work needs, on the Artificial Analysis Intelligence Index scale. Accepted range is above 0 and below 100; the score comes from the rubric reading recorded in the work register.",
                required=True,
                type=ParameterType.FLOAT,
            ),
            "score_margin": ParameterMetadata(description="Headroom added to required_score. Default 0.", required=False, type=ParameterType.FLOAT),
            "cost_tolerance": ParameterMetadata(description="Near-tie band within which the lower effort wins. Default 0.05.", required=False, type=ParameterType.FLOAT),
            "max_staleness_hours": ParameterMetadata(description="Explicit positive freshness window takes precedence over active catalog policy and observed cell windows; absent may remain null with advisory. Never excludes a cell.", required=False, type=ParameterType.INTEGER),
            "pin": ParameterMetadata(description="Optional exact {runtime, model, effort} accepted scored cell; overrides threshold and constraints with advisories; operator-disabled cells are unavailable. Null clears; requires pin_basis.", required=False, type=ParameterType.OBJECT),
            "pin_basis": ParameterMetadata(description="Nonempty caller provenance required with pin; clear both to null for cheapest selection.", required=False, type=ParameterType.STRING),
            "effort_ceiling": ParameterMetadata(description="Inclusive maximum effort in EFFORT_ORDER; null clears the ceiling. Filtered before feasibility.", required=False, type=ParameterType.STRING),
            "exclude_model_prefixes": ParameterMetadata(description="List of non-empty model prefixes excluded before feasibility; empty clears.", required=False, type=ParameterType.LIST),
            "exclude_runtimes": ParameterMetadata(description="List of non-empty runtime names excluded before feasibility; empty clears.", required=False, type=ParameterType.LIST),
            "runtime": ParameterMetadata(
                description="Optional runtime (claude_code or codex). Pass it when the coordinator has chosen the runtime, so a cheaper cell of the other runtime cannot dominate it out; cheapest-clearing is then chosen within that runtime only. Absent: all runtimes compete.",
                required=False,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=(
            "iss_48ea8171 -- the cheapest accepted, policy-allowed (model, "
            "effort) cell clearing the required score, cheapest by cost scaled by the "
            "operator's preference weight for each cell (reported costs stay unweighted), with the evidence: the "
            "selected model's effort ladder (marginal points per cost unit), the "
            "Pareto frontier, and every dominated pair. If nothing clears, returns the "
            "strongest eligible enabled cell with structured shortfall and loud warnings; "
            "equal strongest scores resolve lexically by runtime, model and effort. "
            "Refuses when no enabled eligible cell remains. A reading past its staleness window is used "
            "and reported in stale_readings and warnings (rul_becb4bed), and queues a "
            "catalog refresh. An exact accepted scored pin takes precedence and reports its provenance, cost delta and overrides."
        ),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="select_dispatch_tier outcome",
            properties={
                "freshness_window": ParameterMetadata(type=ParameterType.OBJECT, description="Resolved hours (null when unknown), exact integer cell_hours or null, request/policy/observed_catalog/unknown source, policy_revision_id and advisories; read on each call."),
                "selected": ParameterMetadata(type=ParameterType.OBJECT, description="runtime, model, effort, capability_score, cost_per_task_usd, relative_cost_multiplier, measured_at, acceptance; plus plan_weight when the objective is allowance_weighted."),
                "selection_mode": ParameterMetadata(type=ParameterType.STRING, description="cheapest, strongest_available or pinned."),
                "shortfall": ParameterMetadata(type=ParameterType.OBJECT, description="Present only for strongest_available: required_score, effective_required_score, capability_score and positive gap (effective threshold minus selected measured score). Surface warnings; preserve the original difficulty score."),
                "pin_basis": ParameterMetadata(type=ParameterType.STRING, description="Caller provenance; null without pin."),
                "pin_cost_delta": ParameterMetadata(
                    type=ParameterType.FLOAT,
                    description="Pinned objective cost minus cheapest feasible cost; null without pin, price or feasible alternative.",
                ),
                "pin_overrides_constraints": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description="The pin bypassed an effort/runtime/model-prefix constraint.",
                ),
                "pin_below_threshold": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description="Accepted pin is below required_score + score_margin.",
                ),
                "billing_objective": ParameterMetadata(type=ParameterType.STRING),
                "required_score": ParameterMetadata(type=ParameterType.FLOAT),
                "effective_required_score": ParameterMetadata(type=ParameterType.FLOAT, description="required_score + score_margin."),
                "frontier": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Feasible cells no other beats on both axes, cheapest first.",
                ),
                "dominated": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="{weaker, stronger} pairs where another model's cell wins on both axes.",
                ),
                "ladder": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="The selected model's effort steps with score_gain, cost_delta, points_per_cost_unit.",
                ),
                "excluded": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Counts: operator_disabled, not_accepted, unpriced, below_threshold. Active constraints add constraint_runtime, constraint_model_prefix, constraint_effort_ceiling counts (runtime first, prefix second, ceiling last). Age never excludes; quota telemetry is independent.",
                ),
                "advisories": ParameterMetadata(type=ParameterType.OBJECT, description="stale_reading_used counts used readings past their window; strongest_score_tie, when present, counts equal strongest eligible cells, resolved lexically by runtime/model/effort."),
                "stale_readings": ParameterMetadata(type=ParameterType.LIST, description="Feasible cells and any selected pin read past the staleness window, oldest first: runtime, model, effort, measured_at, age_hours, window_hours, selected."),
                "catalog_run_id": ParameterMetadata(type=ParameterType.STRING, description="Newest refresh run among the accepted cells; null when none."),
                "unscored_cells": ParameterMetadata(type=ParameterType.INTEGER, description="Stored rows with no capability score, dropped before selection."),
                "cost_basis": ParameterMetadata(type=ParameterType.OBJECT, description="Present only for allowance_weighted: the plan, its dispatch_weights table (basis, ruling_id or evidence_ref, default and per-prefix weights) and selected_weight."),
                "preference": ParameterMetadata(type=ParameterType.OBJECT, description="Present only when a policy weight rule applied to the selected cell: {weight, rule_id}. Advisory: the weight scaled the cost that ordered the choice and is never part of any reported cost."),
                "warnings": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Present only when non-empty: operator notices to surface, including CAPABILITY SHORTFALL with threshold, selected score and gap, and STRONGEST SCORE TIE. Also plan weight, stale/refresh, census and unreadable policy notices.",
                ),
            },
        ),
    )
    def select_dispatch_tier(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """iss_48ea8171 -- cost-aware (model, effort) selection over the catalog."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = catalog_select_tier(state_service, dict(raw))
        except (CatalogError, TierSelectionError) as exc:
            return _failure_result(code=exc.code, message=exc.message)
        # A selection made from stale readings carries its own refresh request (rul_becb4bed);
        # the verb is a pure read, so the request rides out as a returned action (Pattern 6a).
        refresh_request = result.pop("refresh_request", None)
        return _success_result(data=result, actions=None if refresh_request is None else [refresh_request])

    @platform_process(
        name="select_model_cell_for_kind",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "kind": ParameterMetadata(type=ParameterType.STRING, description="Optional exact work-kind word. Omit it to apply global rules only."),
            "required_score": ParameterMetadata(type=ParameterType.FLOAT, required=True, description="The caller's measured capability requirement on the Intelligence Index scale. Accepted range is above 0 and below 100."),
            "runtime": ParameterMetadata(type=ParameterType.STRING, description="Limit the selection to claude_code or codex."),
            "pin": ParameterMetadata(type=ParameterType.OBJECT, description="Exact runtime, model and effort of an enabled, accepted scored cell. Supply pin_basis with it."),
            "pin_basis": ParameterMetadata(type=ParameterType.STRING, description="Caller provenance for the requested pin."),
            "effort_ceiling": ParameterMetadata(type=ParameterType.STRING, description="Inclusive maximum effort for unpinned selection."),
            "exclude_model_prefixes": ParameterMetadata(type=ParameterType.LIST, description="Model prefixes to exclude from unpinned selection."),
            "exclude_runtimes": ParameterMetadata(type=ParameterType.LIST, description="Runtimes to exclude from unpinned selection."),
        },
        output_type="object",
        output_description="Capability selection and its kind-specific grant. If an enablement rule removes the last eligible cell, no_rule_serves carries its id and words. A later generic spawn checks global enablement.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="Capability selector evidence plus the enablement grant.",
            properties={
                "selected": ParameterMetadata(type=ParameterType.OBJECT, description="Selected runtime, model, effort and catalog measurements."),
                "required_score": ParameterMetadata(type=ParameterType.FLOAT, description="The original requested capability score."),
                "shortfall": ParameterMetadata(type=ParameterType.OBJECT, description="Gap to the requested threshold when only a lower-scoring cell is eligible."),
                "grant": ParameterMetadata(type=ParameterType.OBJECT, description="kind, rule_id and words for the selected cell. Default enablement has null rule_id and words."),
            },
        ),
    )
    def select_model_cell_for_kind(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Apply the rules for the supplied kind and return a selection through the shared kernel."""
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(code="state_service_unavailable", message="state_service is not bound on this solet.")
        try:
            result = select_kind_cell(state_service, params.get("parameters", params))
        except NoRuleServesError as exc:
            return _failure_result(code=exc.code, message=exc.message, data=exc.evidence)
        except (CatalogError, TierSelectionError) as exc:
            return _failure_result(code=exc.code, message=exc.message)
        refresh_request = result.pop("refresh_request", None)
        return _success_result(data=result, actions=None if refresh_request is None else [refresh_request])

    @platform_process(
        is_async=True,
        name="refresh_model_capability_catalog",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "trigger": ParameterMetadata(
                description="manual | cron | policy_change | selector_stale -- how this run was started (selector_stale: requested by a selection made from stale readings).",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=(
            "iss_d136ae29, iss_0e805222 -- the discovery refresh: learns which models exist from "
            "the harness lists (the launching Codex binary's own listing and Claude Code's own "
            "cache), takes score and cost from the Artificial Analysis leaderboard row and its "
            "detail page, reconciles them against an explicit tolerance, and writes the result. "
            "Before the reconcile it runs the harness pass: a cell whose model a current, readable "
            "harness list stops listing starts a clock and is withdrawn after one staleness "
            "window, reversibly and with history; a model listed again clears the clock and "
            "reinstates the cell; a withdrawal made by a person is never reversed. A refresh "
            "never changes the acceptance of a withdrawn cell. This is the only verb that can "
            "move a cell to accepted -- seed_model_capability_catalog never does. A source that "
            "fails to fetch is named in sources_failed, never silently dropped."
        ),
        return_value_schema=JOB_RETURN_SCHEMA,
    )
    def refresh_model_capability_catalog(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Persist a job; job_service.get_job returns the complete original outcome."""
        request = dict(params.get("parameters", params))
        return self._operation_jobs.submit(
            self,
            "refresh_model_capability_catalog",
            request,
            state,
            lambda values: self.refresh_model_capability_catalog_sync(values, state),
        )

    def refresh_model_capability_catalog_sync(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        return fleet_qualification.refresh_model_capability_catalog_sync(params, state, get_state_service=self._get_state_service, vault_service=self._vault_service)

    @platform_process(
        name="record_model_capability_cell",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "runtime": ParameterMetadata(description="claude_code | codex.", required=True, type=ParameterType.STRING),
            "model": ParameterMetadata(
                description="Canonical model id as the runtime names it, e.g. gpt-6-sol or claude-opus-5-5.",
                required=True,
                type=ParameterType.STRING,
            ),
            "effort": ParameterMetadata(
                description="non_reasoning | none | low | medium | high | xhigh | max.",
                required=True,
                type=ParameterType.STRING,
            ),
            "capability_score": ParameterMetadata(
                description="Artificial Analysis Intelligence Index for this model at this effort, 0-100.",
                required=True,
                type=ParameterType.FLOAT,
            ),
            "cost_per_task_usd": ParameterMetadata(
                description="Artificial Analysis cost-per-task in USD at this effort. Omit when unknown; the cell is then unpriced.",
                required=False,
                type=ParameterType.FLOAT,
            ),
            "source_ref": ParameterMetadata(
                description="Where the reading came from: a URL, or a register event or document id. Required.",
                required=True,
                type=ParameterType.STRING,
            ),
            "note": ParameterMetadata(
                description="Optional free text kept with the evidence.",
                required=False,
                type=ParameterType.STRING,
            ),
            "staleness_window_hours": ParameterMetadata(
                description="Explicit positive integer freshness window; absent reads active catalog policy then observed windows, else null with advisory. Age never excludes accepted cells.",
                required=False,
                type=ParameterType.INTEGER,
            ),
        },
        output_type="object",
        output_description=("Operator ruling rul_9e7a67ba -- anyone with better information records one (runtime, model, effort) catalog cell directly as accepted, with its source kept as observation evidence, so a model released today is dispatchable today."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="record_model_capability_cell outcome",
            properties={
                "freshness_window": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="Resolved hours (null when unknown), exact integer cell_hours or null, request/policy/observed_catalog/unknown source, policy_revision_id and advisories; read on each call.",
                ),
                "run_id": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The model_capability_refresh_run row (trigger=manual) this call wrote.",
                ),
                "runtime": ParameterMetadata(type=ParameterType.STRING),
                "model": ParameterMetadata(type=ParameterType.STRING),
                "effort": ParameterMetadata(type=ParameterType.STRING),
                "capability_score": ParameterMetadata(type=ParameterType.FLOAT),
                "cost_per_task_usd": ParameterMetadata(type=ParameterType.FLOAT, description="Null when the caller gave no cost."),
                "acceptance": ParameterMetadata(type=ParameterType.STRING, description="Always accepted."),
                "observation_ids": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="The observation rows holding this reading's evidence.",
                ),
                "previous": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="The cell's prior capability_score, cost_per_task_usd, acceptance and measured_at; null when the cell is new.",
                ),
            },
        ),
    )
    def record_model_capability_cell(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """rul_9e7a67ba -- record one catalog cell directly, as accepted, with its source."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = catalog_record_cell(state_service, dict(raw))
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="withdraw_model_capability_cell",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "runtime": ParameterMetadata(description="claude_code | codex.", required=True, type=ParameterType.STRING),
            "model": ParameterMetadata(
                description="Canonical model id as the catalog holds it.",
                required=True,
                type=ParameterType.STRING,
            ),
            "effort": ParameterMetadata(
                description="The one effort to withdraw. Omit to withdraw every effort of the model on that runtime.",
                required=False,
                type=ParameterType.STRING,
            ),
            "reason": ParameterMetadata(
                description="Why the cell is leaving dispatch, at most 512 characters. Required.",
                required=True,
                type=ParameterType.STRING,
            ),
            "expected_acceptance": ParameterMetadata(
                description="The acceptance you read on the cell (accepted | pending_crosscheck | crosscheck_conflict). The call is refused with stale_cell_state when any target cell no longer holds it.",
                required=True,
                type=ParameterType.STRING,
            ),
            "actor": ParameterMetadata(
                description="The session or role making the change, kept as evidence. Required.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("Operator ruling rul_2bff72b8 -- retire one catalog cell, or every effort of one model, from dispatch. The score, cost and measured_at are kept and select_dispatch_tier excludes the cell as not_accepted; reinstate_model_capability_cell reverses it."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="withdraw_model_capability_cell outcome",
            properties={
                "run_id": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The model_capability_refresh_run row (trigger=manual) this call wrote.",
                ),
                "runtime": ParameterMetadata(type=ParameterType.STRING),
                "model": ParameterMetadata(type=ParameterType.STRING),
                "acceptance": ParameterMetadata(type=ParameterType.STRING, description="Always withdrawn."),
                "cells": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Per cell: effort, from_acceptance, to_acceptance, the retained capability_score, cost_per_task_usd and measured_at, and the acceptance_change observation_id.",
                ),
                "reason": ParameterMetadata(type=ParameterType.STRING),
                "actor": ParameterMetadata(type=ParameterType.STRING),
                "reversal": ParameterMetadata(type=ParameterType.STRING, description="The verb that reopens these cells."),
            },
        ),
    )
    def withdraw_model_capability_cell(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """rul_2bff72b8 -- withdraw a catalog cell from dispatch, keeping its score."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = catalog_withdraw_cell(state_service, dict(raw))
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="reinstate_model_capability_cell",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "runtime": ParameterMetadata(description="claude_code | codex.", required=True, type=ParameterType.STRING),
            "model": ParameterMetadata(
                description="Canonical model id as the catalog holds it.",
                required=True,
                type=ParameterType.STRING,
            ),
            "effort": ParameterMetadata(
                description="The one effort to reinstate. Omit to reinstate every effort of the model on that runtime.",
                required=False,
                type=ParameterType.STRING,
            ),
            "reason": ParameterMetadata(
                description="Why the cell is returning to dispatch, at most 512 characters. Required.",
                required=True,
                type=ParameterType.STRING,
            ),
            "expected_acceptance": ParameterMetadata(
                description="Must be withdrawn: the acceptance you read on the cell. The call is refused with stale_cell_state when any target cell is no longer withdrawn.",
                required=True,
                type=ParameterType.STRING,
            ),
            "actor": ParameterMetadata(
                description="The session or role making the change, kept as evidence. Required.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("Operator ruling rul_2bff72b8 -- reopen a withdrawn catalog cell (or every withdrawn effort of a model) as accepted with the score, cost and measured_at it kept. Refused when a cell kept no score; each cell reports whether the next refresh would withdraw it again."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="reinstate_model_capability_cell outcome",
            properties={
                "run_id": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The model_capability_refresh_run row (trigger=manual) this call wrote.",
                ),
                "runtime": ParameterMetadata(type=ParameterType.STRING),
                "model": ParameterMetadata(type=ParameterType.STRING),
                "acceptance": ParameterMetadata(type=ParameterType.STRING, description="Always accepted."),
                "cells": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Per cell: effort, from_acceptance, to_acceptance, the retained values, the acceptance_change observation_id and refresh_outlook (undone_by_next_refresh true, false or null when unknown, plus a detail sentence).",
                ),
                "reason": ParameterMetadata(type=ParameterType.STRING),
                "actor": ParameterMetadata(type=ParameterType.STRING),
                "reversal": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The verb that withdraws these cells again.",
                ),
            },
        ),
    )
    def reinstate_model_capability_cell(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """rul_2bff72b8 -- reopen a withdrawn catalog cell with its retained values."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = catalog_reinstate_cell(state_service, dict(raw))
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="read_model_capability_history",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "runtime": ParameterMetadata(description="claude_code | codex.", required=True, type=ParameterType.STRING),
            "model": ParameterMetadata(
                description="Canonical model id as the catalog holds it.",
                required=True,
                type=ParameterType.STRING,
            ),
            "effort": ParameterMetadata(
                description="The effort whose history to read.",
                required=True,
                type=ParameterType.STRING,
            ),
            "limit": ParameterMetadata(
                description="Observations per page, 1 to 100. Default 100.",
                required=False,
                type=ParameterType.INTEGER,
            ),
            "after": ParameterMetadata(
                description="The next_after list of the previous page, to read the page that follows it.",
                required=False,
                type=ParameterType.LIST,
            ),
        },
        output_type="object",
        output_description=("Operator ruling rul_2bff72b8 -- the append-only observation history of one catalog cell, oldest first by fetched_at, a page at a time, together with the cell as it stands now."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="read_model_capability_history outcome",
            properties={
                "runtime": ParameterMetadata(type=ParameterType.STRING),
                "model": ParameterMetadata(type=ParameterType.STRING),
                "effort": ParameterMetadata(type=ParameterType.STRING),
                "current": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description="The cell now: acceptance, capability_score, cost_per_task_usd, measured_at, accepted_at, disagreement_note, staleness_window_hours, last_refresh_run_id, updated_at. Null when no cell exists.",
                ),
                "observations": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="One page of observation rows ordered by fetched_at, then id.",
                ),
                "next_after": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Pass as after to read the next page; null when the page was short and the history is exhausted.",
                ),
            },
        ),
    )
    def read_model_capability_history(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """rul_2bff72b8 -- read one catalog cell's observation history, paged."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = catalog_history(state_service, dict(raw))
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="record_allowance_pool_reading",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "profile_id": ParameterMetadata(
                description="The flat-rate quota profile_id, e.g. anthropic-max-20x-2026-08-22.",
                required=True,
                type=ParameterType.STRING,
            ),
            "pool_id": ParameterMetadata(
                description="The allowance pool within that profile, e.g. rolling-five-hour, weekly-all-model or weekly-model-family.",
                required=True,
                type=ParameterType.STRING,
            ),
            "consumed": ParameterMetadata(
                description="Percent of the pool's window already used, 0-100, as the provider's usage page reports it. Give consumed or remaining.",
                required=False,
                type=ParameterType.FLOAT,
            ),
            "remaining": ParameterMetadata(
                description="Percent of the pool's window still available, 0-100. Give consumed or remaining; both must sum to 100.",
                required=False,
                type=ParameterType.FLOAT,
            ),
            "as_of": ParameterMetadata(
                description="ISO-8601 instant with timezone at which the reading was taken; not in the future.",
                required=True,
                type=ParameterType.STRING,
            ),
            "next_reset_at": ParameterMetadata(
                description="ISO-8601 instant the window resets. Give this or expires_at; the reading stops counting at the earlier one.",
                required=False,
                type=ParameterType.STRING,
            ),
            "expires_at": ParameterMetadata(
                description="ISO-8601 instant after which the reading is no longer trusted. Give this or next_reset_at.",
                required=False,
                type=ParameterType.STRING,
            ),
            "source": ParameterMetadata(
                description="Where the reading came from: an operator reading or a ruling id such as rul_1edbcfc7-c2a4-4176-96ae-c51c90df3a21. Required.",
                required=True,
                type=ParameterType.STRING,
            ),
            "recorded_by": ParameterMetadata(
                description="The actor recording it, e.g. a role name or session label. Required.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("iss_c6fbf9ae -- records one explicit current reading of a flat-rate allowance pool, replacing any earlier reading of that pool. A recorded, unexpired reading that shows the pool exhausted excludes its cells; an absent or expired one excludes nothing, and nothing infers one."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="record_allowance_pool_reading outcome",
            properties=_ALLOWANCE_READING_PROPERTIES,
        ),
    )
    def record_allowance_pool_reading(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """iss_c6fbf9ae -- record one explicit allowance-pool reading."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = pool_reading_record(state_service, dict(raw))
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="read_allowance_pool_readings",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "history": ParameterMetadata(
                type=ParameterType.BOOLEAN,
                required=False,
                description="Read immutable snapshots oldest first; default false.",
            ),
            "after_id": ParameterMetadata(
                type=ParameterType.STRING,
                required=False,
                description="Previous history next_cursor.",
            ),
            "limit": ParameterMetadata(
                type=ParameterType.INTEGER,
                required=False,
                description="History page size 1..200, default 50.",
            ),
            "profile_id": ParameterMetadata(
                description="Only readings of this flat-rate profile. Default: all.",
                required=False,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("iss_c6fbf9ae -- the recorded allowance-pool readings, each marked current or expired against now, so a coordinator can see which readings the selector will still apply."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="read_allowance_pool_readings outcome",
            properties={
                "history": ParameterMetadata(type=ParameterType.LIST, description="Immutable record/retract snapshots."),
                "next_cursor": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Last history id when more rows exist, otherwise null.",
                ),
                "readings": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Recorded readings, each with state current or expired.",
                ),
                "current_readings": ParameterMetadata(type=ParameterType.INTEGER, description="How many are current right now."),
                "as_of": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="The instant states were judged, ISO-8601.",
                ),
            },
        ),
    )
    def read_allowance_pool_readings(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """iss_c6fbf9ae -- read recorded allowance-pool readings."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = pool_reading_read(state_service, dict(raw))
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="retract_allowance_pool_reading",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "profile_id": ParameterMetadata(
                description="The flat-rate quota profile_id of the reading to remove.",
                required=True,
                type=ParameterType.STRING,
            ),
            "pool_id": ParameterMetadata(
                description="The allowance pool whose reading to remove.",
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("iss_c6fbf9ae -- deletes the recorded reading of one allowance pool so that pool reads unknown again, which excludes nothing."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="retract_allowance_pool_reading outcome",
            properties={
                "history_appended": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description="Whether the immutable retraction snapshot was appended.",
                ),
                "profile_id": ParameterMetadata(type=ParameterType.STRING),
                "pool_id": ParameterMetadata(type=ParameterType.STRING),
                "retracted": ParameterMetadata(
                    type=ParameterType.INTEGER,
                    description="Rows deleted; a missing reading is the reading_not_found error.",
                ),
            },
        ),
    )
    def retract_allowance_pool_reading(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """iss_c6fbf9ae -- delete one recorded allowance-pool reading."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            result = pool_reading_retract(state_service, dict(raw))
        except CatalogError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="read_label_usage",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "asker": ParameterMetadata(
                description="Asker recorded at spawn, matched exactly. Combine with label and kind (ANDed); not with agent_instance_id.",
                type=ParameterType.STRING,
            ),
            "label": ParameterMetadata(
                description="Session label, matched exactly as stored at spawn. Combine with asker and kind (ANDed); not with agent_instance_id.",
                type=ParameterType.STRING,
            ),
            "kind": ParameterMetadata(
                description="Session kind recorded at spawn, matched exactly. Combine with asker and label (ANDed); not with agent_instance_id.",
                type=ParameterType.STRING,
            ),
            "agent_instance_id": ParameterMetadata(
                description="Managed worker instance id. Supply it alone, or instead supply at least one of asker, label, kind.",
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=(
            "Read-only managed-session usage join. Returns coverage none/partial/full, the summed total, "
            "each matching worker's runtime ids and observed provider/runtime/model/effort "
            "tuples with priced USD and allowance-pool readings, the dispatch-to-observed "
            "mismatch flag, selector estimate, difficulty score, as_of/lag, and coverage notes."
        ),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="read_label_usage outcome",
            properties={
                "coverage": ParameterMetadata(type=ParameterType.STRING, description="none, partial, or full."),
                "sessions": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Workers with agent_instance_id, runtime_session_ids, provider, runtime, dispatch_model, dispatch_effort, observed tuples, and executor_mismatch.",
                ),
                "total": ParameterMetadata(
                    type=ParameterType.DICT,
                    description="sessions count, usage summed per field over every session's observed tuples, priced_usd sum (null when none priced), and unpriced_tuples count.",
                ),
                "estimate": ParameterMetadata(
                    type=ParameterType.DICT,
                    description="usd, basis (catalog_lookup or none), and the observed cell it priced.",
                ),
                "as_of": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="Oldest available last-poll/event observation time.",
                ),
                "lag_seconds": ParameterMetadata(type=ParameterType.FLOAT, description="Seconds between as_of and this read."),
                "notes": ParameterMetadata(
                    type=ParameterType.DICT,
                    description="Join counts, per-id completeness counts, and advisories.",
                ),
            },
            error_conditions={"parameter_invalid": "Supply agent_instance_id alone, or at least one of asker, label, kind."},
        ),
    )
    def read_label_usage(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Read managed-session usage without refusing missing runtime data."""
        raw = params.get("parameters", params)
        state_service = self._get_state_service()
        try:
            ledger_service = self._maybe_get_session_ledger_service()
        except Exception:  # an unavailable advisory service is not a refusal
            ledger_service = None
        totals_reader = getattr(ledger_service, "session_usage_totals", None)
        try:
            result = lifecycle_read_label_usage(
                state_service,
                dict(raw),
                totals_reader=totals_reader if callable(totals_reader) else None,
                now=datetime.now(UTC),
            )
        except UsageVerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=result)

    @platform_process(
        name="read_session_usage_window",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "since": ParameterMetadata(
                description="Inclusive ISO-8601 window start passed unchanged to S1.",
                type=ParameterType.STRING,
            ),
            "until": ParameterMetadata(
                description="Inclusive ISO-8601 window end passed unchanged to S1.",
                type=ParameterType.STRING,
            ),
            "vendor": ParameterMetadata(
                description="S1 harness vendor; required with since and until when no session ids are supplied.",
                type=ParameterType.STRING,
            ),
            "priced": ParameterMetadata(
                description="When true, add S2 pricing_by_model and unpriced token/model totals; defaults to false.",
                type=ParameterType.BOOLEAN,
                default=False,
            ),
        },
        output_type="object",
        output_description=("Read-only S1 session usage window. Without priced=true, returns the exact S1 dictionary. With priced=true, preserves every S1 field and adds pricing_by_model, unpriced_token_count, and unpriced_models. No session-id argument is accepted."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="read_session_usage_window outcome; raw mode keeps S1 keys unchanged.",
            properties={
                "status": ParameterMetadata(
                    type=ParameterType.STRING,
                    description="S1 completeness: complete, partial, or unknown:bounded.",
                ),
                "sessions": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Windowed per-runtime-session S1 usage and event bounds.",
                ),
                "not_found": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="S1 runtime ids not resolved, when applicable.",
                ),
                "advisories": ParameterMetadata(type=ParameterType.LIST, description="S1 and pricing advisories."),
                "overflow": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description="S1 bounded-enumeration overflow marker, when present.",
                ),
                "sessions_at_least": ParameterMetadata(
                    type=ParameterType.INTEGER,
                    description="S1 lower bound for overflowed session enumeration, when present.",
                ),
                "pricing_by_model": ParameterMetadata(type=ParameterType.DICT, description="Priced mode only: model to {usd, basis}."),
                "unpriced_token_count": ParameterMetadata(
                    type=ParameterType.FLOAT,
                    description="Priced mode only: known unpriced token count, with lower-bound advisories when necessary.",
                ),
                "unpriced_models": ParameterMetadata(
                    type=ParameterType.LIST,
                    description="Priced mode only: sorted unique models with unpriced usage.",
                ),
            },
            error_conditions={"parameter_invalid": "S1 caller errors pass through; runtime_session_ids and agent_instance_id are not accepted."},
        ),
    )
    def read_session_usage_window(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Read one S1 usage window and optionally price its windowed totals."""
        raw = params.get("parameters", params)
        try:
            ledger_service = self._maybe_get_session_ledger_service()
        except Exception:  # an unavailable advisory service is not a refusal
            ledger_service = None
        totals_reader = getattr(ledger_service, "session_usage_totals", None)
        try:
            result = lifecycle_read_session_usage_window(
                dict(raw),
                totals_reader=totals_reader if callable(totals_reader) else None,
                catalog=None,
                now=datetime.now(UTC),
            )
        except UsageVerbError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        except ValueError as exc:
            message = str(exc)
            return _failure_result(code="parameter_invalid", message=message)
        return _success_result(data=result)

    @platform_process(
        name="peer_holds_role",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "name": ParameterMetadata(
                description="Role name to re-check ownership of (e.g. 'Git-Controller').",
                required=True,
                type=ParameterType.STRING,
            ),
            "agent_instance_id": ParameterMetadata(
                description=("The caller's own agent_instance_id (agi-...). Its STABLE session id is sourced server-side from the peer_binding — a caller-supplied session id is never trusted."),
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("Act-time role-ownership re-check (§5.0): whether the caller's session still holds the role, its resolved stable session id, and whether the role's CURRENT holder has a delivery route attached."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="peer_holds_role outcome (§5.0 act-time ownership re-check)",
            properties={
                "holds": ParameterMetadata(type=ParameterType.BOOLEAN),
                "name": ParameterMetadata(type=ParameterType.STRING),
                "agent_session_id": ParameterMetadata(type=ParameterType.STRING),
                "delivery_route_attached": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                ),
            },
        ),
    )
    def peer_holds_role(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """READ-ONLY act-time ownership re-check (§5.0) — does the caller's session
        STILL hold ``name``?

        The §9 cutover makes this the Git-Controller Step-9.5 re-check: ``holds_role``
        is PULL-TRUTH over the v4 ``role_binding`` table (the prior notice-drain was a
        best-effort push signal). Sources the caller's STABLE session id from its OWN
        ``peer_binding`` row (by ``agent_instance_id`` — the REL-07 pattern), never a
        caller-supplied session id, then compares it to the live holder's. It NEVER
        writes: the anti-pattern is a self-re-claim (a WRITE that would STEAL the role
        back from a legitimate new holder) — this is a pure read.

        The body is :func:`peer_direct_reads.read_holds_role`, shared with the direct
        ``GET .../peer/holds_role`` bridge route that answers while the action queue
        is held (iss_d97f6633); this verb returns exactly the four fields it always has.
        """
        raw = params.get("parameters", params)
        name = str(raw.get("name", "")).strip()
        agent_instance_id = str(raw.get("agent_instance_id", "")).strip()
        if not name or not agent_instance_id:
            return _failure_result(
                code="missing_argument",
                message="peer_holds_role requires non-empty 'name' and 'agent_instance_id'.",
            )
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        read = read_holds_role(
            state_service,
            self._peer_registry,
            self._bridge_manager,
            name=name,
            agent_instance_id=agent_instance_id,
        )
        return _success_result(data=read.verb_data())

    @platform_process(
        name="peer_mark_role_covered",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "name": ParameterMetadata(
                description="Role name to advance the covered mark for.",
                required=True,
                type=ParameterType.STRING,
            ),
            "message_id": ParameterMetadata(
                description=("The arm-... message_id of the NEWEST role message this session has processed for 'name'. The server looks this row up and attests ITS OWN (created_at, id) — a caller can only ever name a pair that corresponds to a row that exists (pull-surface boundary design §2)."),
                required=True,
                type=ParameterType.STRING,
            ),
        },
        output_type="object",
        output_description=("The stored role_covered_mark after this attestation — the PRE-EXISTING mark unchanged on a monotonic no-op."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="peer_mark_role_covered outcome (design §2).",
            properties={
                "recipient_key": ParameterMetadata(type=ParameterType.STRING),
                "covered_created_at": ParameterMetadata(type=ParameterType.STRING),
                "covered_id": ParameterMetadata(type=ParameterType.STRING),
                "covered_message_id": ParameterMetadata(type=ParameterType.STRING),
                "attested_at": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def peer_mark_role_covered(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Attest ``name`` covered through ``message_id`` (design §2, R1).

        **R1 — REGISTERED-ROUTE-ONLY, no exceptions.** This is a WRITE whose
        wrong advance is silent loss for the NEXT holder (the strong class,
        per Architect's ruling — the same shape as the measured
        ``peer_claim_role`` instance-id finding). Unlike ``peer_holds_role``
        (a READ, whose mistake-cost falls on the caller), this verb takes NO
        caller-supplied identity argument at all, ever — not even one
        resolved server-side. Identity is sourced EXCLUSIVELY from
        ``state["inference_vertex_session_id"]``: the calling BRIDGE's own
        ``agent_instance_id``, stamped by ``ActionCallContext
        .lift_inference_vertex_identity`` ONLY for a call dispatched through
        a registered bridge's ``process_call`` (``ProcessSubmission
        .build_process_call_trigger_data``). A caller arriving over an
        unregistered route — a one-shot ``solet-bridge call`` from the local
        CLI, which stamps the DIFFERENT ``caller_attribution_*`` family
        instead (§34.6) — is refused loud with ``unregistered_route``. That
        family is deliberately NEVER consulted here, even as a fallback.

        Role ownership is re-checked LIVE, at attestation time (not claim
        time) — a displaced prior holder attesting after being displaced
        could otherwise advance the mark past mail the NEW holder never saw,
        the identical silent-loss shape the watch-spool mark was ruled out
        for.
        """
        raw = params.get("parameters", params)
        name = str(raw.get("name", "")).strip()
        message_id = str(raw.get("message_id", "")).strip()
        if not name or not message_id:
            return _failure_result(
                code="missing_argument",
                message="peer_mark_role_covered requires non-empty 'name' and 'message_id'.",
            )
        caller_instance_id = str(state.get("inference_vertex_session_id") or "").strip()
        if not caller_instance_id:
            return _failure_result(
                code="unregistered_route",
                message=("peer_mark_role_covered requires a call dispatched through a registered bridge's process_call; a one-shot solet call carries no registered-route identity to attest with."),
            )
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        agent_session_id = self._peer_delivery()._claimant_session_id(caller_instance_id)
        if not agent_session_id:
            return _failure_result(
                code="identity_not_registered",
                message=f"no live peer_binding for instance {caller_instance_id!r}.",
            )
        if not holds_role(state_service, name, agent_session_id):
            return _failure_result(
                code="peer_role_not_held",
                message=(f"the calling session does not currently hold role {name!r} — re-check ownership before attesting."),
            )
        try:
            binding = resolve_role_binding(state_service, name)
            session_label = binding.session_label
        except Exception:  # audit field only, best-effort
            session_label = ""
        service = self._require_service()
        try:
            mark = service.role_reading.mark_role_covered(
                recipient_key=name,
                message_id=message_id,
                attested_by_agent_instance_id=caller_instance_id,
                attested_by_agent_session_id=agent_session_id,
                attested_by_session_label=session_label,
            )
        except AgentRequestInvalidError as exc:
            return _failure_result(code="role_message_not_found", message=str(exc))
        return _success_result(
            data={
                "recipient_key": mark.recipient_key,
                "covered_created_at": mark.covered_created_at,
                "covered_id": mark.covered_id,
                "covered_message_id": mark.covered_message_id,
                "attested_at": mark.attested_at,
            },
        )

    @platform_process(
        is_async=True,
        name="peer_inbox",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_session_id": ParameterMetadata(
                description=(
                    "The caller's OWN stable session id (ases-...), exported by "
                    "the fleet launcher as $AGENT_SESSION_ID and echoed by "
                    "peer_register / current_identity / the watcher's armed line. "
                    "The agent_id and agent_instance_id whose mail is read are "
                    "resolved server-side from this session's live peer_binding "
                    "row — a caller cannot name someone else's inbox."
                ),
                required=True,
                type=ParameterType.STRING,
            ),
            "after": ParameterMetadata(
                description=(
                    "Instance-section BACKWARD cursor ONLY: an ISO-8601 "
                    "timestamp. Returns the messages OLDER than it, "
                    "newest-first; echo back the previous page's "
                    "next_after_created_at to walk toward older history. It "
                    "is not 'since T': for messages newer than a time use "
                    "'since'. It does NOT page the role section — that is "
                    "'role_after'."
                ),
                required=False,
                type=ParameterType.STRING,
            ),
            "since": ParameterMetadata(
                description=(
                    "FORWARD first-page time horizon: an ISO-8601 "
                    "timestamp. The instance section returns the messages "
                    "strictly NEWER than it, oldest-first; echo the page's "
                    "next_since_cursor as 'since_cursor' to continue without "
                    "losing equal-timestamp rows. The role section returns only "
                    "rows strictly newer than it, still newest-first and paged "
                    "by 'role_after'; role_since_created_at in the response "
                    "echoes it (null means the role section did not apply it). "
                    "Use it to poll 'what is new since T'. Cannot be combined "
                    "with 'after' or 'since_cursor'."
                ),
                required=False,
                type=ParameterType.STRING,
            ),
            "since_cursor": ParameterMetadata(
                description=("Opaque tie-safe continuation returned as next_since_cursor by the previous forward page. Echo it verbatim; it preserves the original role/direct horizon and the last (created_at, id) key. Cannot be combined with 'after' or 'since'."),
                required=False,
                type=ParameterType.STRING,
            ),
            "role_after": ParameterMetadata(
                description=("Role-section cursor ONLY: the opaque token from the previous page's next_role_cursor, echoed back verbatim. Independent of 'after'; the two are never mixed. A malformed token fails the role section closed."),
                required=False,
                type=ParameterType.STRING,
            ),
            "observer": ParameterMetadata(
                description="Read operational pending state without issuing a display-receipt page.",
                required=False,
                type=ParameterType.BOOLEAN,
                default=False,
            ),
            "include_covered": ParameterMetadata(
                description=("Read the role section with no covered-mark floor, so rows a reader attested covered (including the mark's own row) are returned. For a fail-closed consumer that must see every row; requires observer=true. Repeat it on every page."),
                required=False,
                type=ParameterType.BOOLEAN,
                default=False,
            ),
            "limit": ParameterMetadata(
                description=("Maximum entries per section, clamped to 1..100. Default 5 — entries carry full message content (~4KB each measured 2026-08-01), so this is a page size, not a backlog size: page with the two cursors instead of raising it."),
                required=False,
                type=ParameterType.INTEGER,
                default=PEER_INBOX_DEFAULT_LIMIT,
            ),
        },
        output_type="object",
        output_description=(
            "One page of the caller's peer inbox: an instance section (entries "
            "+ next_after_created_at + instance_exhausted) and an independently-cursored role "
            "section (role_entries + next_role_cursor + its fault-domain "
            "status), plus role_limit and truncation metadata. A successful "
            "page is not a drain; continue until next_role_cursor is "
            "null. Pull-surface "
            "boundary (design §5): role_floor_applied is True when the "
            "default drain's mark-bounded floor removed already-covered "
            "rows this call; role_history_cursor, populated only on a "
            "genuine floor-stop, is a deliberate-deep-read token."
        ),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description=("peer_inbox page — the exact shape emitted by peer_inbox_view.serialize_peer_inbox_page (the same payload the localhost /peer/inbox route and the MCP peer_inbox tool return)"),
            properties={
                "recipient_agent_id": ParameterMetadata(type=ParameterType.STRING),
                "recipient_agent_instance_id": ParameterMetadata(
                    type=ParameterType.STRING,
                ),
                "entries": ParameterMetadata(type=ParameterType.LIST),
                "next_after_created_at": ParameterMetadata(
                    type=ParameterType.STRING,
                ),
                "next_since_created_at": ParameterMetadata(
                    type=ParameterType.STRING,
                    description=("The last returned forward-row timestamp, retained for compatibility and diagnostics; not a lossless page boundary when timestamps tie."),
                ),
                "next_since_cursor": ParameterMetadata(
                    type=ParameterType.STRING,
                    description=("The opaque tie-safe forward cursor to echo as 'since_cursor'; null unless the request is a forward read with no returned or prior continuation row."),
                ),
                "instance_exhausted": ParameterMetadata(
                    type=ParameterType.BOOLEAN,
                    description=("Whether the instance section is exhausted under the cursor the request used: no older row remains for 'after' (newest-first), no newer row for 'since' (oldest-first)."),
                ),
                "role_entries": ParameterMetadata(type=ParameterType.LIST),
                "next_role_cursor": ParameterMetadata(type=ParameterType.STRING),
                "role_section_status": ParameterMetadata(type=ParameterType.STRING),
                "role_section_error": ParameterMetadata(type=ParameterType.STRING),
                "role_limit": ParameterMetadata(type=ParameterType.INTEGER),
                "role_page_truncated": ParameterMetadata(type=ParameterType.BOOLEAN),
                "role_truncation_reason": ParameterMetadata(
                    type=ParameterType.STRING,
                ),
                "role_byte_ceiling": ParameterMetadata(type=ParameterType.INTEGER),
                "role_floor_applied": ParameterMetadata(type=ParameterType.BOOLEAN),
                "role_history_cursor": ParameterMetadata(type=ParameterType.STRING),
                "role_read_page_token": ParameterMetadata(type=ParameterType.STRING),
                "role_read_page_status": ParameterMetadata(type=ParameterType.STRING),
                "role_since_created_at": ParameterMetadata(
                    type=ParameterType.STRING,
                    description=("The 'since' horizon the role section applied; null when none was requested or the role section failed."),
                ),
                "role_read_coverage": ParameterMetadata(
                    type=ParameterType.LIST,
                    description=(
                        "One {role, covered_mark_present, floor_hidden, "
                        "receipt_hidden} entry per role the role section "
                        "read. floor_hidden / receipt_hidden count rows the "
                        "covered-mark floor / a read receipt hid inside the "
                        "window this call scanned (counts only, a lower "
                        "bound on the role's whole hidden history). An entry "
                        "also carries scan_truncated: true when the receipt "
                        "refill spent its page budget; its rows are every "
                        "unserved row found and next_role_cursor continues "
                        "the scan. Empty when no role is held or the role "
                        "section failed."
                    ),
                ),
                "read_coverage": ParameterMetadata(
                    type=ParameterType.OBJECT,
                    description=("JSON-native direct and role section objects: returned-row endpoints/count, requested and effective boundaries, cursor safety and scope; nested role_read_coverage is a list. Outside-query rows, human reading and unread totals are unknown."),
                ),
            },
        ),
    )
    def peer_inbox_action(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """PULL receive path — read this session's own peer mail on demand.

        Named ``peer_inbox_action``, not ``peer_inbox``: this plugin already
        carries the typed ``AgentMessagingServiceInterface.peer_inbox``
        delegation, so this is the platform's documented split-verb shape —
        ``PluginCalls.execute_plugin_method`` prefers the ``<verb>_action``
        wrapper when it carries the decorator's ``_platform_process_metadata``
        marker. The process key stays
        ``plugin::agent_messaging_plugin::peer_inbox``.

        Before this verb the ONLY read of the durable inbox was
        the ``GET .../peer/inbox`` bridge route, whose identity comes from the
        CALLING bridge's peer registration. ``solet-bridge call`` opens a fresh,
        unregistered bridge, so a no-MCP session had no pull path at all —
        streaming ``solet-bridge watch`` was the only receive, and a session
        without a live watcher simply could not read its backlog.

        Identity is therefore an explicit argument, but a caller may only name
        its OWN session: ``agent_session_id`` is looked up in ``peer_binding``
        and the recipient triple is taken from that row (the same three fields
        the route reads off its own binding). An unknown or duplicated session
        id is a loud error — never a silent read of an empty inbox.

        Deliberately NOT done here: this read does not retire the re-emit /
        escalation insurance on the rows it returns (the watcher long-poll ack
        and the MCP ``/peer/drain`` reconcile remain the two consumption
        authorities). Retiring insurance on a read that might not reach a model
        turn risks destroying content, which is the worse failure; a session
        that drains here may still see the same IMPORTANT rows re-emitted.
        """
        if not self._active or self._peer_registry is None:
            return _failure_result(
                code="bridge.not_running",
                message=("The agent messaging bridge is not active on this solet, so no inbox can be read. This is NOT an empty inbox — start the interface and retry."),
            )
        raw = params.get("parameters", params)
        try:
            data = read_peer_inbox_for_session(
                raw,
                peer_registry=self._peer_registry,
                service=self._require_service(),
            )
        except PeerInboxReadRefusedError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=data)

    @platform_process(
        name="peer_ack_role_read_page",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_session_id": ParameterMetadata(
                required=True,
                type=ParameterType.STRING,
                description="The acknowledging caller's own stable session id.",
            ),
            "page_token": ParameterMetadata(
                required=True,
                type=ParameterType.STRING,
                description="Opaque token returned by peer_inbox after role rows were output.",
            ),
        },
        output_type="object",
        output_description="Acknowledge a successfully rendered role inbox page.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description=("peer_ack_role_read_page ActionResult: successful data contains the receipt status and count; rejected calls return the standard failure envelope."),
            properties={
                "status": ParameterMetadata(type=ParameterType.STRING),
                "receipt_count": ParameterMetadata(type=ParameterType.INTEGER),
            },
            examples=[
                {
                    "action_status": "completed",
                    "data": {"status": "acknowledged", "receipt_count": 2},
                    "actions": [],
                    "error": None,
                    "timestamp": "<ISO-8601>",
                },
                {
                    "action_status": "failed",
                    "data": {},
                    "actions": [],
                    "error": {
                        "type": "agent_messaging_error",
                        "code": "role_read_page_rejected",
                        "message": "receipt page rejected",
                        "details": {},
                        "severity": "error",
                        "timestamp": "<ISO-8601>",
                    },
                    "timestamp": "<ISO-8601>",
                },
            ],
            error_conditions={
                "missing_argument": "agent_session_id or page_token is empty",
                "bridge.not_running": "The peer registry is unavailable",
                "peer_session_ambiguous": "The session id resolves to multiple live bindings",
                "identity_not_registered": "No live binding exists for the session id",
                "role_read_page_rejected": "The service rejected the page receipt",
            },
        ),
    )
    def peer_ack_role_read_page(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        raw = params.get("parameters", params)
        session_id = str(raw.get("agent_session_id", "")).strip()
        token = str(raw.get("page_token", "")).strip()
        if not session_id or not token:
            return _failure_result(
                code="missing_argument",
                message="peer_ack_role_read_page requires agent_session_id and page_token.",
            )
        if self._peer_registry is None:
            return _failure_result(code="bridge.not_running", message="agent messaging bridge is not active.")
        try:
            binding = self._peer_registry.resolve_by_agent_session_id(session_id)
        except PeerSessionAmbiguousError as exc:
            return _failure_result(code="peer_session_ambiguous", message=str(exc))
        if binding is None:
            return _failure_result(code="identity_not_registered", message="no live peer binding for agent_session_id.")
        try:
            result = self._require_service().page_acks.acknowledge_role_read_page(
                agent_session_id=session_id,
                agent_instance_id=binding.agent_instance_id,
                token=token,
            )
        except AgentMessagingError as exc:
            return _failure_result(code="role_read_page_rejected", message=str(exc))
        return _success_result(data={"status": result.status, "receipt_count": result.receipt_count})

    @platform_process(
        name="peer_role_read_receipts",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            "agent_session_id": ParameterMetadata(
                required=True,
                type=ParameterType.STRING,
                description="The querying caller's own stable session id.",
            ),
            "candidates": ParameterMetadata(
                required=True,
                type=ParameterType.LIST,
                description="Exact recipient_key/role_row_id pairs from a wake spool record.",
            ),
        },
        output_type="object",
        output_description="Read exact acknowledged role display receipts for the caller's held roles.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description=("peer_role_read_receipts ActionResult: successful data contains the caller instance and exact receipt results; rejected calls return the standard failure envelope."),
            properties={
                "agent_instance_id": ParameterMetadata(type=ParameterType.STRING),
                "results": ParameterMetadata(type=ParameterType.LIST),
            },
            examples=[
                {
                    "action_status": "completed",
                    "data": {
                        "agent_instance_id": "agi-example",
                        "results": [
                            {
                                "recipient_key": "Coordinator-Main",
                                "role_row_id": "arr-example",
                                "served": True,
                            }
                        ],
                    },
                    "actions": [],
                    "error": None,
                    "timestamp": "<ISO-8601>",
                },
                {
                    "action_status": "failed",
                    "data": {},
                    "actions": [],
                    "error": {
                        "type": "agent_messaging_error",
                        "code": "role_read_receipts_rejected",
                        "message": "receipt lookup rejected",
                        "details": {},
                        "severity": "error",
                        "timestamp": "<ISO-8601>",
                    },
                    "timestamp": "<ISO-8601>",
                },
            ],
            error_conditions={
                "missing_argument": "agent_session_id is empty or candidates is missing or is not a list",
                "invalid_candidates": "Candidates are not exact recipient_key/role_row_id pairs",
                "bridge.not_running": "The peer registry is unavailable",
                "peer_session_ambiguous": "The session id resolves to multiple live bindings",
                "identity_not_registered": "No live binding exists for the session id",
                "role_read_receipts_rejected": "The service rejected the receipt lookup",
            },
        ),
    )
    def peer_role_read_receipts(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        raw = params.get("parameters", params)
        session_id = str(raw.get("agent_session_id", "")).strip()
        raw_candidates = raw.get("candidates")
        if not session_id or not isinstance(raw_candidates, list):
            return _failure_result(
                code="missing_argument",
                message="peer_role_read_receipts requires agent_session_id and candidates.",
            )
        try:
            candidates = _coerce_role_receipt_candidates(raw_candidates)
        except ValueError as exc:
            return _failure_result(code="invalid_candidates", message=str(exc))
        if self._peer_registry is None:
            return _failure_result(code="bridge.not_running", message="agent messaging bridge is not active.")
        try:
            binding = self._peer_registry.resolve_by_agent_session_id(session_id)
        except PeerSessionAmbiguousError as exc:
            return _failure_result(code="peer_session_ambiguous", message=str(exc))
        if binding is None:
            return _failure_result(code="identity_not_registered", message="no live peer binding for agent_session_id.")
        try:
            results = self._require_service().page_acks.role_read_receipts(
                agent_instance_id=binding.agent_instance_id,
                candidates=candidates,
            )
        except AgentMessagingError as exc:
            return _failure_result(code="role_read_receipts_rejected", message=str(exc))
        return _success_result(
            data={
                "agent_instance_id": binding.agent_instance_id,
                "results": [
                    {
                        "recipient_key": item.recipient_key,
                        "role_row_id": item.role_row_id,
                        "served": item.served,
                    }
                    for item in results
                ],
            }
        )

    @platform_process(
        name="peer_list",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={},
        output_type="object",
        output_description=("A snapshot of every live peer registered on this solet: the sorted list of distinct agent_ids present, and per agent_id the list of its live instances (agent_instance_id, session_label, parent_pid, registered_at, created_at, updated_at)."),
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description=("peer_list snapshot — the exact shape emitted by peer_list_view.serialize_peer_list (the same payload the localhost /peer/list route and the MCP peer_list tool return)"),
            properties={
                "agent_ids": ParameterMetadata(type=ParameterType.LIST),
                "instances": ParameterMetadata(type=ParameterType.DICT),
            },
        ),
    )
    def peer_list(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """No-MCP peer enumeration — closes the peer-enumeration asymmetry.

        WS-1a's ``peer_inbox`` gave a no-MCP session (``solet-bridge call``, no
        registered bridge) a way to read its OWN mail. It left a companion
        gap open: that same session had no way to see who ELSE was live —
        ``peer_list`` existed only as an MCP-bridge HTTP route and its
        Streamable/stdio MCP mirrors, all of which resolve identity from the
        CALLING bridge's registration, something ``solet-bridge call`` never
        has. This verb needs no such resolution: it is a global, unfiltered
        registry snapshot, identical for every caller regardless of identity
        — there is nothing to scope BY, so unlike ``peer_inbox`` it takes no
        arguments and does no per-caller lookup.

        No fencing beyond "reached this solet at all": localhost is the
        existing trust boundary for enumerating peers on this MCP surface
        (the pre-existing route and tool have never required more), and this
        verb decides that explicitly rather than inheriting it silently —
        see ``peer_list_view``'s module docstring for the field-set decision
        that keeps the same boundary from silently widening (``bridge_id``
        and ``agent_session_id`` stay unexposed, exactly as on the two
        pre-existing surfaces).
        """
        if not self._active or self._peer_registry is None:
            return _failure_result(
                code="bridge.not_running",
                message=("The agent messaging bridge is not active on this solet, so no peer registry can be read. This is NOT an empty registry — start the interface and retry."),
            )
        snapshot = self._peer_registry.list_agent_ids()
        return _success_result(data=serialize_peer_list(snapshot))

    @platform_process(
        name="peer_identity",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={},
        output_type="object",
        output_description="Bounded caller identity qualification without exposing its stable key.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="Caller-scoped bridge identity qualification.",
            properties={
                "caller_identity_available": ParameterMetadata(type=ParameterType.BOOLEAN),
                "registered_bridge": ParameterMetadata(type=ParameterType.BOOLEAN),
                "bridge_identity": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def peer_identity(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Qualify only identity facts the bridge supplied for this call."""
        registered = bool(str(state.get("inference_vertex_session_id") or "").strip())
        attributed = bool(str(state.get("caller_attribution_instance_id") or "").strip())
        available = registered or attributed
        return _success_result(
            data={
                "caller_identity_available": available,
                "registered_bridge": registered,
                "bridge_identity": "registered_bridge" if registered else ("one_shot_attributed" if attributed else "unavailable"),
            }
        )

    @platform_process(
        name="resolve_caller_provenance",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={},
        output_type="object",
        output_description="Server-derived caller provenance for an application adapter.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="Managed-session provenance resolved without caller identity input.",
            properties={
                "managed_session_id": ParameterMetadata(type=ParameterType.STRING),
                "agent_session_id": ParameterMetadata(type=ParameterType.STRING),
                "directed_by": ParameterMetadata(type=ParameterType.STRING),
                "directed_by_encoding": ParameterMetadata(type=ParameterType.STRING),
                "session_role_claim_id": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def resolve_caller_provenance(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Resolve the calling bridge's managed-session provenance or refuse."""
        del params
        state_service = self._get_state_service()
        if state_service is None:
            return _failure_result(
                code="state_service_unavailable",
                message="state_service is not bound on this solet.",
            )
        try:
            provenance = lifecycle_resolve_caller_provenance(state_service, state)
        except CallerProvenanceError as exc:
            return _failure_result(code=exc.code, message=exc.message)
        return _success_result(data=provenance.as_dict())

    @platform_process(
        name="qualify_fleet",
        is_async=True,
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={},
        output_type="object",
        output_description="Accept a fleet qualification job; read its terminal outcome by job_id.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="Accepted job receipt.",
            properties={
                "job_id": ParameterMetadata(type=ParameterType.STRING),
                "status": ParameterMetadata(type=ParameterType.STRING),
            },
        ),
    )
    def qualify_fleet_action(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        return submit_launch(
            self,
            "qualify_fleet",
            params,
            state,
            functools.partial(
                fleet_qualification.qualify_fleet,
                get_state_service=self._get_state_service,
                get_peer_registry=lambda: self._peer_registry,
                get_bridge_manager=lambda: self._bridge_manager,
                get_handover_service=lambda: self._peer_delivery()._handover_service(),
                peer_send_by_name=self.peer_send_by_name,
                peer_release_role=self.peer_release_role,
            ),
        )

    # dead post-S3; removed with the full AB-role-WRITE retirement follow-up
    def _get_address_book_service(self) -> Any:
        """Return the bound address_book_service, or ``None`` if unavailable."""
        orchestrator = getattr(self, "orchestrator_ref", None)
        if orchestrator is None:
            return None
        get_service = getattr(orchestrator, "get_service", None)
        if get_service is None:
            return None
        try:
            return get_service("address_book_service")
        except Exception:
            return None

    def _get_state_service(self) -> Any:
        """Return the bound state_service, or ``None`` if unavailable.

        The v10 Control #2.C resolution + claim authority — the role verbs
        (``peer_send_by_name`` / ``peer_claim_role`` / ``peer_release_role``)
        go through the ``agent_role_binding`` state table via this handle.
        """
        orchestrator = getattr(self, "orchestrator_ref", None)
        if orchestrator is None:
            return None
        get_service = getattr(orchestrator, "get_service", None)
        if get_service is None:
            return None
        try:
            return get_service("state_service")
        except Exception:
            return None

    @property
    def session_inference(self) -> SessionInferenceDirectory:
        """The directory of live session inference providers."""
        return self._inference

    # ------------------------------------------------------------------
    # IO interface lifecycle — start_interface / stop_interface
    # ------------------------------------------------------------------

    @platform_process(
        is_async=True,
        name="start_interface",
        processor_policy_category=ProcessorPolicyCategory.EDGE_SINK,
        parameters={},
        output_type="object",
        output_description="Bridge API startup confirmation.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="Bridge API host, port, and endpoint prefix.",
            properties={
                "host": ParameterMetadata(
                    type=ParameterType.STRING,
                    required=True,
                ),
                "port": ParameterMetadata(
                    type=ParameterType.INTEGER,
                    required=True,
                ),
                "bridge_url": ParameterMetadata(
                    type=ParameterType.STRING,
                    required=True,
                ),
                "started_at": ParameterMetadata(
                    type=ParameterType.STRING,
                    required=True,
                ),
            },
        ),
    )
    def start_interface(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        if self._servers.is_running():
            return _failure_result(
                code="bridge.already_running",
                message="Bridge API server is already running",
            )
        bridge_config = _build_bridge_runtime_config(self._resolve_config_provider())
        self._servers.configure(bridge_config)
        self._bridge_manager = BridgeSessionManager(
            session_id_factory=lambda solet_name: self._peer_delivery()._mint_session_id(solet_name),
            idle_timeout_s=bridge_config.bridge_idle_timeout_seconds,
            max_pending_events=bridge_config.max_pending_events,
            long_poll_timeout_s=bridge_config.long_poll_timeout_seconds,
            binding_liveness_window_s=bridge_config.binding_liveness_window_seconds,
            # M5 §14.4: lazy resolver — vault + ledger may not be live at
            # bridge-construction time (startup ordering); the closure
            # looks them up at session-open time via orchestrator.
            policy_resolver=functools.partial(resolve_oauth_session_policy, self),
            diagnostics=BridgeDiagnostics(_resolve_solet_name()),
        )
        self._peer_registry = plugin_startup._build_peer_registry(self.name, getattr(self, "orchestrator_ref", None), self._peer_delivery)
        # REL-09 startup reconciliation: at boot ZERO live bridges exist, so
        # every persisted peer_binding row is a pre-restart zombie (SIGTERM
        # swaps never close bridges). Purge them; live sessions re-register
        # on reconnect within seconds.
        purge_preboot_bindings(self._peer_registry)
        # ONE-SHOT startup backfills (Control #2 agent_role_binding cutover seed
        # + GAP-2 agent_message important-column projection) BEFORE the FastAPI
        # surface comes up: every legacy role RESOLVES at cutover (a send queues
        # for replay instead of rejecting), and the silent peer-inbox stays
        # correct after the read-path cutover. Services are initialized by the
        # time start_interface runs, so they are resolvable here.
        plugin_startup._run_startup_backfills(self.name, getattr(self, "orchestrator_ref", None), self._resolve_config_provider)
        # D1 §3.4/§2 rule 4: the session-role-claim staleness pruner (Architect
        # ratification #3) rides the on_tick cadence — stateful (grace-window
        # tracking), so it is constructed once and held.
        pruner = SessionRoleClaimPruner(
            clock=lambda: datetime.now(UTC),
        )
        # REL-09: drive the idle sweep — every expired bridge gets the SAME
        # full cleanup the close route runs (sidecar + tombstone and registry
        # unregister), so swept and closed are indistinguishable. The same
        # cadence drives Codex pickup and the session lifecycle sweep.
        start_delivery_drives()
        sweeper = BridgeLifecycleSweeper(
            bridge_manager=self._bridge_manager,
            cleanup=lambda bridge_id: plugin_startup._full_bridge_cleanup(bridge_id, self._peer_registry, self._inference),
            interval_seconds=bridge_config.bridge_sweep_interval_seconds,
            on_tick=lambda: plugin_startup._on_sweep_tick(
                self._get_state_service,
                lambda: plugin_startup._run_session_lifecycle_sweep(
                    self._get_state_service,
                    lambda: (self._peer_registry, self._bridge_manager),
                    self._servers,
                    session_spawn_params._run_session_claude_mapping_riders,
                ),
            ),
        )
        self._servers.start_sweeps(pruner=pruner, sweeper=sweeper)
        self._platform_surface = plugin_startup._build_platform_surface(
            name=self.name,
            orchestrator=getattr(self, "orchestrator_ref", None),
            action_factory=getattr(self, "action_factory", None),
            flow_manager=self._flow_manager,
            compilation_context_builder=self._compilation_context_builder,
            peer_registry=self._peer_registry,
            resolve_config_provider=self._resolve_config_provider,
            bridge_manager=self._bridge_manager,
        )
        self._servers.build_app(
            bridge_manager=self._bridge_manager,
            peer_registry=self._peer_registry,
            platform_surface=self._platform_surface,
            bridge_config=bridge_config,
        )
        startup_failure = self._servers.start(bridge_config)
        if startup_failure is not None:
            self._shutdown_server()
            return startup_failure
        # D11 (workbench/2026-07-13_d11_bridge_port_discovery_routerless_ruling.md):
        # in router-less topology this plugin IS the bridge's front door, so
        # it is the sanctioned writer of its own discovery file — never in
        # router topology (R4), only after bind is confirmed above (R3),
        # rewritten on every start to self-heal port re-roll staleness (R3).
        if not plugin_startup._router_is_declared(self.name, getattr(self, "orchestrator_ref", None)):
            write_routerless_bridge_port_file(cast(int, self._servers.bridge_port))
        if bridge_config.streamable_enabled:
            streamable_failure = self._servers.start_streamable(bridge_config)
            if streamable_failure is not None:
                self._shutdown_server()
                return streamable_failure
        started_at = _now_iso()
        host, port = self._servers.host, self._servers.bridge_port
        streamable = self._servers.streamable
        bridge_url = f"http://{host}:{port}"
        result_data: dict[str, Any] = {
            "host": host,
            "port": port,
            "bridge_url": bridge_url,
            "started_at": started_at,
        }
        if bridge_config.streamable_enabled:
            result_data["streamable_url"] = f"http://{streamable.streamable_host}:{streamable.streamable_bound_port}/api/v1/mcp/streamable"
        logger.info(
            "%s: bridge API started on %s:%s%s",
            self.name,
            host,
            port,
            (f" + streamable HTTP MCP on {streamable.streamable_host}:{streamable.streamable_bound_port}" if bridge_config.streamable_enabled else ""),
        )
        return _success_result(data=result_data)

    @platform_process(
        name="stop_interface",
        processor_policy_category=ProcessorPolicyCategory.EDGE_SINK,
        parameters={},
        output_type="object",
        output_description="Bridge API shutdown confirmation.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.OBJECT,
            description="Shutdown confirmation.",
            properties={
                "status": ParameterMetadata(
                    type=ParameterType.STRING,
                    required=True,
                ),
            },
        ),
    )
    def stop_interface(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        self._shutdown_server()
        return _success_result(data={"status": "stopped"})

    # ------------------------------------------------------------------
    # IO interface — post_message
    # ------------------------------------------------------------------

    @platform_process(
        name="post_message",
        context_handling=ContextHandling.SESSION_AWARE,
        processor_policy_category=ProcessorPolicyCategory.EDGE_SINK,
        parameters={
            "message": ParameterMetadata(
                type=ParameterType.STRING,
                required=True,
                description="Message body to deliver to the bound MCP session.",
            ),
        },
        output_type="object",
        output_description="Message queueing confirmation.",
        return_value_schema=ReturnValueSchema(
            type=ParameterType.DICT,
            description="Contains message queueing confirmation.",
            properties={
                "status": ParameterMetadata(
                    type=ParameterType.STRING,
                    description=("'queued' when appended, or 'dropped_bridge_gone' when the originating bridge has already closed."),
                ),
            },
        ),
        error_processor_customizations=MergeErrorProcessorCustomizations(
            retryable=True,
        ),
        requires_result_processor=False,
    )
    def post_message(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        # Text-only channel — silently strip attachment hints.
        params.pop("attachments", None)
        params.pop("job_result_ref", None)
        session_id = state.get("session_id") or params.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return _failure_result(
                code=_ERR_SESSION_NOT_BOUND,
                message="session_id missing from state",
            )
        manager = self._bridge_manager
        if manager is None:
            return _failure_result(
                code=_ERR_SESSION_NOT_BOUND,
                message="bridge interface is not started",
            )
        bridge = _find_bridge_by_session(manager, session_id)
        if bridge is None:
            return _failure_result(
                code=_ERR_SESSION_NOT_BOUND,
                message=f"No active bridge for session {session_id}",
            )
        message = _extract_message(params)
        if len(message) > self._servers.max_message_chars:
            return _failure_result(
                code=_ERR_VALIDATION,
                message=f"Message exceeds {self._servers.max_message_chars} char limit",
            )
        try:
            manager.append_event(
                bridge.bridge_id,
                "post_message",
                message,
                meta={
                    "flow_id": state.get("flow_id"),
                    "session_id": session_id,
                },
            )
        except BridgeNotFoundError:
            return _failure_result(
                code=_ERR_SESSION_NOT_BOUND,
                message=f"Bridge {bridge.bridge_id} is closed or missing",
            )
        except BridgeQueueFullError:
            return _failure_result(
                code="APIError",
                message="Bridge event queue is full",
            )
        if self._memory_service is not None:
            self._memory_service.store_interaction(
                session_id=session_id,
                source_namespace=PLUGIN_NAME,
                event_type="assistant_response",
                content=message,
                metadata={"source_namespace": PLUGIN_NAME},
            )
        return _success_result(data={"status": "queued"})

    # ------------------------------------------------------------------
    # Bridge delivery — deliver_result / deliver_error EDGE_SINK pair
    # ------------------------------------------------------------------

    @platform_process(
        name="deliver_result",
        is_async=True,
        context_handling=ContextHandling.SESSION_AWARE,
        processor_policy_category=ProcessorPolicyCategory.EDGE_SINK,
        parameters={
            "result_payload": ParameterMetadata(
                type=ParameterType.DICT,
                required=True,
                description=("Raw structured result payload to deliver to the originating bridge channel."),
            ),
            "source_process_key": ParameterMetadata(
                type=ParameterType.STRING,
                required=True,
                description=("Process key of the action whose result is being delivered (informational; surfaced to the MCP caller)."),
            ),
            "bridge_id": ParameterMetadata(
                type=ParameterType.STRING,
                required=True,
                description="ID of the originating bridge session.",
            ),
        },
        output_type="object",
        output_description="Delivery confirmation.",
        return_value_schema=JOB_RETURN_SCHEMA,
        requires_result_processor=False,
    )
    def deliver_result(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        return self._peer_delivery()._deliver_payload(
            event_type="bridge_delivery_result",
            payload_key="result_payload",
            params=params,
            state=state,
        )

    @platform_process(
        name="deliver_error",
        is_async=True,
        context_handling=ContextHandling.SESSION_AWARE,
        processor_policy_category=ProcessorPolicyCategory.EDGE_SINK,
        parameters={
            "error_payload": ParameterMetadata(
                type=ParameterType.DICT,
                required=True,
                description=("Raw structured error payload to deliver to the originating bridge channel."),
            ),
            "source_process_key": ParameterMetadata(
                type=ParameterType.STRING,
                required=True,
                description=("Process key of the action whose failure is being delivered."),
            ),
            "bridge_id": ParameterMetadata(
                type=ParameterType.STRING,
                required=True,
                description="ID of the originating bridge session.",
            ),
        },
        output_type="object",
        output_description="Delivery confirmation.",
        return_value_schema=JOB_RETURN_SCHEMA,
        requires_result_processor=False,
    )
    def deliver_error(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        return self._peer_delivery()._deliver_payload(
            event_type="bridge_delivery_error",
            payload_key="error_payload",
            params=params,
            state=state,
        )

    # ------------------------------------------------------------------
    # Internals — service construction
    # ------------------------------------------------------------------

    def _require_service(self) -> AgentMessagingService:
        if self._service is None:
            self._service = plugin_startup._build_service(self.name, getattr(self, "orchestrator_ref", None), self._resolve_config_provider)
        return self._service

    def _peer_delivery(self, peer_registry: PeerRegistry | None = None) -> PeerDelivery:
        """Delivery over the collaborators as they are now; never stored here."""
        return PeerDelivery(
            bridge_manager=self._bridge_manager,
            peer_registry=peer_registry if peer_registry is not None else self._peer_registry,
            session_manager=self._session_manager,
            plugin_name=self.name,
            get_state_service=self._get_state_service,
            require_service=self._require_service,
        )

    def _maybe_get_session_ledger_service(self) -> Any | None:
        """Reach the live SessionLedgerService via the orchestrator.

        Returns None if either the orchestrator_ref isn't injected yet
        or the ledger service hasn't been initialized (M1 ledger
        wiring runs in startup_sequence; bridge starts AFTER startup
        per starting_actions ordering, so this should always resolve
        in production).
        """
        orchestrator = getattr(self, "orchestrator_ref", None)
        if orchestrator is None:
            return None
        get_service = getattr(orchestrator, "get_service", None)
        if get_service is None:
            return None
        return get_service("session_ledger_service")

    def _maybe_get_vault_oauth_registry(self) -> Any | None:
        """Pull the vault plugin's VaultOAuthRegistry via the injected proxy.

        W-VAULT-INTERFACE-EXTEND Phase D-2: vault is no longer fetched
        via ``orchestrator.get_service`` — the injected
        ``VaultServiceProxy`` exposes ``_oauth_registry`` as a
        transitional property (removal target W-OAUTH-EXTRACT). Returns
        None when no vault is bound (e.g., mock-vault test profiles).
        """
        vault = self._vault_service
        if vault is None:
            return None
        return getattr(vault, "_oauth_registry", None)

    def _shutdown_server(self) -> None:
        # Stop the REL-09 idle sweeper before its collaborators go away.
        self._servers.stop_sweeper()
        stop_delivery_drives()
        # Tear streamable down first so SSE streams unblock before the
        # underlying BridgeSessionManager goes away.
        self._servers.streamable.teardown()
        self._servers.teardown_bridge()
        self._servers.clear_app()
        self._bridge_manager = None
        self._peer_registry = None
        self._platform_surface = None

    # ------------------------------------------------------------------
    # Internals — config provider plumbing
    # ------------------------------------------------------------------

    def _resolve_config_provider(self) -> ConfigProvider | None:
        provider = _resolve_config_provider(
            getattr(self, "config_provider", None),
            getattr(self, "orchestrator_ref", None),
            self.name,
        )
        if provider is not None:
            self.config_provider = provider
        return provider


__all__ = ["AgentMessagingPlugin"]
