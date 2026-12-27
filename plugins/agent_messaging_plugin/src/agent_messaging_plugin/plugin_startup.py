"""Plugin startup, F5 executor and bridge maintenance."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from ananta.core.domain.types import ActionResult
from ananta.core.plugins.profile_manifest import load_manifest_plugin_set
from ananta.llm.agent_messaging.repository import AgentMessagingRepository
from ananta.llm.agent_messaging.service import (
    AgentMessagingService,
)

from .bridge_http_server import BridgeServers
from .bridge_lifecycle import (
    run_full_bridge_cleanup,
)
from .bridge_runtime_config import (
    _ROUTER_PLUGIN_NAME,
    _build_bridge_runtime_config,
    _build_config,
)
from .bridge_sessions import (
    BridgeSessionManager,
)
from .delivery_drive import (
    PickupTrackingMessagingService,
    sweep_codex_pickups,
)
from .inference_directory import SessionInferenceDirectory
from .peer_delivery import (
    PeerDelivery,
)
from .peer_registry import (
    PeerRegistry,
)
from .platform_surface import PlatformSurface
from .process_exposure import ProcessExportPolicy
from .retired_role_registry import (
    seed_retired_role_registry,
)
from .role_message_capped_backfill import backfill_role_message_capped
from .session_end import (
    check_session_records,
)
from .session_hosts import (
    collect_harness_providers,
)
from .session_origin_backfill import backfill_session_origins
from .verb_results import (
    _as_bool,
    _as_int,
    _as_str_tuple,
    _failure_result,
    _now_iso,
    _provider_get,
    _success_result,
)

if TYPE_CHECKING:
    from ananta.core.config.config_provider import ConfigProvider
    from ananta.core.state.async_job_manager import AsyncJobManager

    from .plugin import AgentMessagingPlugin

__all__ = [
    "_build_peer_registry",
    "_build_platform_surface",
    "_build_service",
    "_f5_start_services",
    "_f5_stop_services",
    "_full_bridge_cleanup",
    "_on_sweep_tick",
    "_router_is_declared",
    "_run_f5_blocking",
    "_run_session_lifecycle_sweep",
    "_run_startup_backfills",
    "_submit_start_record_check",
]


@dataclass
class StartState:
    start_record_check_pending: bool = False


logger = logging.getLogger(__name__)


# A single running operation and FIFO async turn reservations preserve ordering.
# Waiting callers never occupy an executor worker or its submission queue.
# The process owns this pool across plugin stop/restart; Python retires it at exit.
_F5_WORKERS = 1
_F5_PENDING_BOUND = 1
_F5_EXECUTOR = ThreadPoolExecutor(max_workers=_F5_WORKERS, thread_name_prefix="agent_messaging-f5")
_F5_SUBMISSION_LOCK = threading.RLock()
_f5_in_flight: Future[object] | None = None
_f5_turn: Future[None] | None = None
_f5_waiters: deque[Future[None]] = deque()
logging.getLogger(__name__).info("F5 executor agent_messaging-f5: workers=%s pending=%s", _F5_WORKERS, _F5_PENDING_BOUND)


def _release_f5_turn(turn: Future[None]) -> None:
    global _f5_turn
    with _F5_SUBMISSION_LOCK:
        if _f5_turn is not turn:
            return
        if _f5_waiters:
            next_turn = _f5_waiters.popleft()
            _f5_turn = next_turn
            next_turn.set_result(None)
        else:
            _f5_turn = None


def _cancel_f5_waiter(turn: Future[None]) -> None:
    with _F5_SUBMISSION_LOCK:
        if _f5_turn is turn:
            _release_f5_turn(turn)
        elif turn in _f5_waiters:
            _f5_waiters.remove(turn)
            turn.cancel()


def _complete_f5_operation(turn: Future[None], done: Future[object]) -> None:
    global _f5_in_flight
    with _F5_SUBMISSION_LOCK:
        if _f5_in_flight is done:
            _f5_in_flight = None
        _release_f5_turn(turn)


def _report_f5_late_failure(done: Future[object]) -> None:
    error = done.exception()
    if error is not None:
        logging.getLogger(__name__).error("F5 operation failed after its waiter cancelled: %s", error)


async def _run_f5_blocking[T](operation: Callable[[], T]) -> T:
    """Reserve FIFO order before waiting; cancellation retains active ownership."""
    global _f5_in_flight, _f5_turn
    turn = Future[None]()
    with _F5_SUBMISSION_LOCK:
        if _f5_turn is None:
            _f5_turn = turn
            turn.set_result(None)
        else:
            _f5_waiters.append(turn)
    try:
        await asyncio.shield(asyncio.gather(asyncio.wrap_future(turn), return_exceptions=True))
    except asyncio.CancelledError:
        _cancel_f5_waiter(turn)
        raise
    try:
        with _F5_SUBMISSION_LOCK:
            future = _F5_EXECUTOR.submit(copy_context().run, operation)
            _f5_in_flight = cast(Future[object], future)
    except BaseException:
        _release_f5_turn(turn)
        raise
    future.add_done_callback(lambda done: _complete_f5_operation(turn, cast(Future[object], done)))
    try:
        await asyncio.shield(asyncio.gather(asyncio.wrap_future(future), return_exceptions=True))
    except asyncio.CancelledError:
        future.add_done_callback(lambda done: _report_f5_late_failure(cast(Future[object], done)))
        raise
    return future.result()


def _f5_start_services(plugin: AgentMessagingPlugin) -> ActionResult:
    # Every plugin is loaded and initialised by now: register the host drivers and
    # runtime adapters they provide beside the built-ins (chg_cc341da9). A key two
    # providers claim fails the start, naming both.
    plugin_manager = getattr(plugin.orchestrator_ref, "plugin_manager", None)
    if plugin_manager is None:
        raise RuntimeError(f"{plugin.name}: plugin_manager unavailable at service start; harness providers cannot be collected")
    collect_harness_providers(plugin_manager)
    plugin._launch_jobs.start()
    plugin._services_started = True
    plugin._service_started_at = _now_iso()
    plugin._start_state.start_record_check_pending = True
    plugin._choreography._start_choreography_worker()
    return ActionResult(
        action_status="completed",
        data={
            "message": f"{plugin.name} services started",
            "started_at": plugin._service_started_at,
        },
        actions=[],
        error=None,
        timestamp=_now_iso(),
    )


def _run_start_record_check(
    get_state_service: Callable[[], Any],
    get_job_manager: Callable[[], AsyncJobManager | None],
) -> dict[str, Any]:
    state_service = get_state_service()
    if state_service is None:
        return _failure_result(
            code="state_service_unavailable",
            message="State service unavailable for start-time session record check",
        )
    return _success_result(
        data=check_session_records(
            state_service,
            directed_by="solet_start_check",
            sweep_session_files=True,
            manager=get_job_manager(),
        )
    )


def _submit_start_record_check(plugin: AgentMessagingPlugin) -> None:
    """Queue the start check once per ``start_services``, from the first worker
    tick that finds the job manager (it is wired after ``start_service_plugins``)."""
    if not plugin._start_state.start_record_check_pending:
        return
    plugin._start_state.start_record_check_pending = False
    try:
        receipt = plugin._operation_jobs.submit(
            plugin,
            "check_session_records_at_start",
            {},
            {"session_id": "solet-start", "flow_id": f"solet-start-{plugin._service_started_at}"},
            lambda _values: _run_start_record_check(plugin._get_state_service, plugin._try_acquire_async_job_manager),
        )
        if receipt.get("error") or receipt.get("action_status") != "completed":
            logger.error("Start-time session record check could not be queued: %r", receipt)
            return
        logger.info(
            "Start-time session record check queued as %s",
            receipt.get("data", {}).get("job_id"),
        )
    except Exception:
        logger.exception("Start-time session record check could not be queued")


def _f5_stop_services(plugin: AgentMessagingPlugin) -> ActionResult:
    # D1 §5: terminate every tracked headless worker so a graceful
    # shutdown/restart never leaves an orphaned Claude Code process
    # burning tokens with nothing tracking it (start_new_session=True
    # detaches it from this process's own group on purpose).
    from .session_hosts import shutdown_all_drivers

    plugin._launch_jobs.stop()
    shutdown_all_drivers()
    plugin._choreography._stop_choreography_worker()
    plugin._services_started = False
    plugin._service = None
    plugin._service_started_at = None
    return ActionResult(
        action_status="completed",
        data={"message": f"{plugin.name} services stopped"},
        actions=[],
        error=None,
        timestamp=_now_iso(),
    )


def _run_startup_backfills(name: str, orchestrator: Any, resolve_config_provider: Callable[[], ConfigProvider | None]) -> None:
    """Run the ONE-SHOT, durable-marker-gated startup backfills that remain (the
    capped role-message marks and the session origins) off the load-bearing ``state_service``.

    (The Control #2 ``agent_role_binding`` legacy-role seed that used to run
    here was RETIRED at the §9 cutover — see the inline note below. It wrote the
    legacy table AFTER readiness set the v4-migration marker, which would strand
    rows out of v4 and break the parity-proof — Codex BLOCKER-2.)

    ``state_service`` is resolved DIRECTLY (not via the catch-all-None
    ``_get_*`` helpers) so a genuine lookup fault PROPAGATES instead of
    masquerading as "unbound" (Codex MAJOR-1); a partial/failed backfill leaves
    its marker unset so the next boot re-runs.
    """
    if orchestrator is None:
        raise RuntimeError(
            f"{name}: orchestrator_ref not injected — cannot run the startup backfills",
        )
    state_service = orchestrator.get_service("state_service")
    if state_service is None:
        raise RuntimeError(
            f"{name}: state_service unbound — it is the load-bearing authority for the startup backfills; refusing to proceed",
        )
    # Control #2 B5: seed agent_role_binding from legacy address-book
    # RETIRED at the §9 cutover (slice-D): the legacy address-book →
    # agent_role_binding seed is GONE. It wrote the LEGACY table, but readiness
    # now runs the v4 migration (agent_role_binding → role_binding) + sets its
    # one-shot marker AHEAD of this startup step — a legacy write here would
    # strand rows out of v4 while the marker reads 'done' (parity never
    # re-converges), breaking the parity-proof the §9 quiesce-equivalent relies
    # on (Codex BLOCKER-2). v10 deliberately left the address book behind for
    # role resolution; a zombie legacy writer post-flip re-warms that retired
    # path, so it dies here. Roles are now claimed at runtime via peer_claim_role
    # into the v4 table; the migration copies any pre-existing agent_role_binding
    # rows forward.
    # prb_0bdd490f: mark the role messages counted to the cap before the
    # confirm wrote the mark, so they leave the owed set. Unlike the calls
    # above, a failure logs and boot continues: the poll already skips these
    # rows, and the unset marker makes the next boot run it again.
    try:
        capped = backfill_role_message_capped(
            state_service,
            cap=_build_bridge_runtime_config(resolve_config_provider()).re_emit_cap,
        )
    except Exception:
        logger.exception(
            "%s: agent_role_message capped backfill failed; boot continues and the next boot runs it again",
            name,
        )
    else:
        logger.info(
            "%s: agent_role_message capped backfill status=%s (%s row(s) marked)",
            name,
            capped.get("status"),
            capped.get("rows"),
        )
    # iss_d9c955a2: the retired-role registry's migration seed (Register-Lead).
    # Idempotent; a failure propagates so the bridge never serves sends with
    # an unseeded registry.
    logger.info(
        "%s: retired-role registry seed status=%s",
        name,
        seed_retired_role_registry(state_service),
    )
    origins = backfill_session_origins(state_service)
    if origins["status"] == "live_unknown":
        logger.warning("%s: session origin backfill incomplete at live managed_session %s (%s rows updated)", name, origins["row_id"], origins["updated"])
    else:
        logger.info("%s: session origin backfill %s (%s rows updated)", name, origins["status"], origins["updated"])


def _full_bridge_cleanup(bridge_id: str, peer_registry: PeerRegistry | None, inference: SessionInferenceDirectory) -> int:
    """REL-09: the sweeper's per-bridge cleanup — identical to the close route.

    Clear the sidecar and record its tombstone, then unregister the bridge.
    Return the number of registry rows removed.
    """
    if peer_registry is None:
        return 0
    return run_full_bridge_cleanup(
        bridge_id,
        inference_provider_clear=inference._clear_inference_providers_for_bridge,
        unregister=peer_registry.unregister,
    )


def _on_sweep_tick(
    get_state_service: Callable[[], Any],
    run_session_lifecycle_sweep: Callable[[], None],
) -> None:
    """Run Codex pickup and session lifecycle sweeps with independent fault handling."""
    try:
        sweep_codex_pickups(get_state_service())
    except Exception:  # one delivery rider must not skip sibling sweeps
        logger.exception("Codex eventual-pickup sweep FAULTED; mail remains durable")
    try:
        run_session_lifecycle_sweep()
    except Exception:  # one rider's fault must not skip the others
        logger.exception("D1 session-lifecycle sweep FAULTED; sweeper continues")


def _run_session_lifecycle_sweep(
    get_state_service: Callable[[], Any],
    get_bridge_dependencies: Callable[[], tuple[PeerRegistry | None, BridgeSessionManager | None]],
    servers: BridgeServers,
    run_mapping_riders: Callable[[Any], None],
) -> None:
    """D1 platform sweep rider (§3.4/§6 rule 3, Architect ratification #3):
    runs the mapping riders and prunes stale session_role_claim rows.
    Nothing here marks a session overdue or tells a steward about its silence."""
    state_service = get_state_service()
    run_mapping_riders(state_service)
    peer_registry, bridge_manager = get_bridge_dependencies()
    if peer_registry is not None and bridge_manager is not None:
        pruner = servers.session_role_claim_pruner
        if pruner is not None:
            pruned = pruner.sweep(
                state_service,
                peer_registry=peer_registry,
            )
            if pruned:
                logger.info("D1 sweep: pruned %d stale session_role_claim row(s)", pruned)


def _router_is_declared(name: str, orchestrator: object | None) -> bool:
    """True if this solet's active manifest declares the router.

    D11 ruling R1: the "router present" predicate is MANIFEST-DECLARED,
    never runtime-probed (live plugin registry start-order is a race;
    port/pid probing is defensive and stale-file-prone). Both colors of
    a router topology see the identical declared set during a swap, so
    this predicate agrees for both — the load-bearing property that
    keeps router topology's "neither child ever writes" invariant intact.

    Fails loud (never guesses) when the declared set cannot be
    determined — an absent ``orchestrator_ref``/``APP_HOME`` or an
    absent manifest.yaml (``load_manifest_plugin_set`` returns
    ``None``, its "no gating" sentinel) means we cannot tell whether
    the router is in this solet's topology, and D11's routerless
    write path must never guess.
    """
    if orchestrator is None:
        raise RuntimeError(
            f"{name}: orchestrator_ref not injected at start_interface — cannot resolve the D11 router-presence predicate",
        )
    app_home = getattr(orchestrator, "APP_HOME", None)
    if app_home is None:
        raise RuntimeError(
            f"{name}: orchestrator.APP_HOME unavailable at start_interface — cannot resolve the D11 router-presence predicate",
        )
    declared_plugins = load_manifest_plugin_set(app_home)
    if declared_plugins is None:
        raise RuntimeError(
            f"{name}: {app_home}/config/manifest.yaml is absent — the D11 router-presence predicate cannot be determined (never guessed). A solet without a manifest must still declare its topology before the bridge can decide whether it owns its own port-discovery file.",
        )
    return _ROUTER_PLUGIN_NAME in declared_plugins


def _build_peer_registry(name: str, orchestrator: Any, peer_delivery: Callable[[PeerRegistry], PeerDelivery]) -> PeerRegistry:
    """Wire a :class:`PeerRegistry` over the platform persistent backend.

    PeerRegistry's persistent backend depends on a vault plugin having
    imported its ``postgres_backend`` module before this point (see
    peer_registry.py + 2026-06-01 reconnect-UX design §4). vault's
    ``prepare_for_readiness`` runs earlier, so the ``"postgres"``
    backend factory is registered by the time ``start_interface``
    fires. Raises ``RuntimeError`` if the orchestrator or
    ``state_service`` is missing — neither is recoverable mid-startup.
    """
    if orchestrator is None:
        raise RuntimeError(
            f"{name}: orchestrator_ref not injected at start_interface",
        )
    state_service = orchestrator.get_service("state_service")
    if state_service is None:
        raise RuntimeError(
            f"{name}: state_service unavailable at start_interface — PeerRegistry persistence cannot initialize",
        )
    peer_registry = PeerRegistry(state_service=state_service)
    peer_registry.register_native_wake_adapter("claude_code", peer_delivery(peer_registry))
    return peer_registry


def _build_service(name: str, orchestrator: Any, resolve_config_provider: Callable[[], ConfigProvider | None]) -> AgentMessagingService:
    if orchestrator is None:
        raise RuntimeError(
            f"{name}: orchestrator_ref not injected",
        )
    state_service = orchestrator.get_service("state_service")
    if state_service is None:
        raise RuntimeError(
            f"{name}: state_service unavailable",
        )
    config = _build_config(resolve_config_provider())
    repository = AgentMessagingRepository(state_service)
    logger.info(
        "%s service constructed (allowed_backends=%s, max_message_bytes=%d)",
        name,
        list(config.allowed_backends),
        config.max_message_bytes,
    )
    return PickupTrackingMessagingService(
        repository=repository,
        state_service=state_service,
        config=config,
    )


def _build_platform_surface(
    *,
    name: str,
    orchestrator: Any,
    action_factory: Any,
    flow_manager: Any,
    compilation_context_builder: Any,
    bridge_manager: BridgeSessionManager,
    peer_registry: PeerRegistry | None,
    resolve_config_provider: Callable[[], ConfigProvider | None],
) -> PlatformSurface:
    if orchestrator is None:
        raise RuntimeError(
            f"{name}: orchestrator_ref not injected",
        )
    action_factory = action_factory or getattr(
        orchestrator,
        "action_factory",
        None,
    )
    flow_manager = flow_manager or orchestrator.get_service(
        "flow_service",
    )
    compilation_context_builder = compilation_context_builder or getattr(orchestrator, "compilation_context_builder", None)
    export_policy = _build_export_policy(resolve_config_provider())
    return PlatformSurface(
        action_factory=action_factory,
        flow_manager=flow_manager,
        compilation_context_builder=compilation_context_builder,
        bridge_manager=bridge_manager,
        # §34.6: the surface resolves an unregistered caller's attribution
        # key against the SAME registry peer_send_by_name routes over.
        # Built at _build_peer_registry, before this call site.
        peer_registry=peer_registry,
        discovery_service=orchestrator.get_service("discovery_service"),
        state_service=orchestrator.get_service("state_service"),
        blob_storage_service=orchestrator.get_service(
            "blob_storage_service",
        ),
        export_policy=export_policy,
        async_job_manager=orchestrator.async_job_manager,
    )


def _build_export_policy(provider: ConfigProvider | None) -> ProcessExportPolicy:
    enabled = _as_bool(
        _provider_get(provider, "process_export_enabled"),
        True,
    )
    allow = _as_str_tuple(
        _provider_get(provider, "process_export_allow_patterns"),
        default=(),
    )
    deny = _as_str_tuple(
        _provider_get(provider, "process_export_deny_patterns"),
        default=(),
    )
    promote = _as_str_tuple(
        _provider_get(provider, "process_export_promote_patterns"),
        default=(),
    )
    max_promoted = _as_int(
        _provider_get(provider, "process_export_max_promoted_tools"),
        40,
    )
    return ProcessExportPolicy(
        enabled=enabled,
        allow_patterns=allow,
        deny_patterns=deny,
        promote_patterns=promote,
        max_promoted_tools=max_promoted,
    )
