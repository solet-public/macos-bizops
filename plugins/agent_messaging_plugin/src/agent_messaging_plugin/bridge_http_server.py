"""The stdio bridge HTTP server and the runtime handles it shares with the plugin."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import TYPE_CHECKING, Any, Protocol

from ananta.core.runtime import find_available_port

from .bridge_runtime_config import _DEFAULT_MAX_MESSAGE_CHARS
from .constants import PLUGIN_NAME
from .http_routes import register_routes
from .route_activity import make_model_activity_middleware
from .session_history_route import register_session_history_route
from .streamable_server import (
    _SERVER_JOIN_TIMEOUT_S,
    _SERVER_START_TIMEOUT_S,
    StreamableOwner,
    StreamableServer,
)
from .verb_results import _failure_result

if TYPE_CHECKING:  # pragma: no cover — type-only references
    from fastapi import FastAPI

    from .bridge_lifecycle import BridgeLifecycleSweeper
    from .bridge_runtime_config import _BridgeRuntimeConfig
    from .bridge_sessions import BridgeSessionManager
    from .inference_directory import SessionInferenceDirectory
    from .peer_registry import PeerRegistry
    from .platform_surface import PlatformSurface
    from .session_sweep import SessionRoleClaimPruner

logger = logging.getLogger(__name__)


class BridgeOwner(StreamableOwner, Protocol):
    """The plugin members the bridge server code calls."""

    @property
    def session_inference(self) -> SessionInferenceDirectory: ...


class BridgeServers:
    """Owns the bridge uvicorn server and the :class:`StreamableServer`."""

    def __init__(self, *, owner: BridgeOwner) -> None:
        self._owner = owner
        self._streamable = StreamableServer(owner=owner)
        self._session_role_claim_pruner: SessionRoleClaimPruner | None = None
        # REL-09: the idle-sweep driver (sweep_idle had NO caller before) —
        # routes every expired bridge through unregister's full cleanup.
        self._bridge_sweeper: BridgeLifecycleSweeper | None = None
        self._port: int | None = None
        self._host: str | None = None
        self._app: FastAPI | None = None
        self._server_thread: threading.Thread | None = None
        self._server_loop: asyncio.AbstractEventLoop | None = None
        self._server_started_event: threading.Event = threading.Event()
        self._max_message_chars: int = _DEFAULT_MAX_MESSAGE_CHARS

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
        return self._port

    @property
    def host(self) -> str | None:
        return self._host

    @property
    def max_message_chars(self) -> int:
        return self._max_message_chars

    @property
    def streamable(self) -> StreamableServer:
        return self._streamable

    @property
    def session_role_claim_pruner(self) -> SessionRoleClaimPruner | None:
        return self._session_role_claim_pruner

    def is_running(self) -> bool:
        return self._server_thread is not None and self._server_thread.is_alive()

    def configure(self, bridge_config: _BridgeRuntimeConfig) -> None:
        self._host = bridge_config.host
        self._max_message_chars = bridge_config.max_message_chars

    def start_sweeps(self, *, pruner: SessionRoleClaimPruner, sweeper: BridgeLifecycleSweeper) -> None:
        self._session_role_claim_pruner = pruner
        self._bridge_sweeper = sweeper
        sweeper.start()

    def stop_sweeper(self) -> None:
        if self._bridge_sweeper is not None:
            self._bridge_sweeper.stop()
            self._bridge_sweeper = None

    def build_app(
        self,
        *,
        bridge_manager: BridgeSessionManager,
        peer_registry: PeerRegistry,
        platform_surface: PlatformSurface,
        bridge_config: _BridgeRuntimeConfig,
    ) -> None:
        self._app = self._build_fastapi_app(
            bridge_manager=bridge_manager,
            peer_registry=peer_registry,
            platform_surface=platform_surface,
            bridge_config=bridge_config,
        )
        if bridge_config.streamable_enabled:
            self._streamable.mount(
                app=self._app,
                bridge_manager=bridge_manager,
                peer_registry=peer_registry,
                platform_surface=platform_surface,
                bridge_config=bridge_config,
            )

    def start(self, bridge_config: _BridgeRuntimeConfig) -> dict[str, Any] | None:
        """Bind the port and start the server thread; return failure dict on error."""
        # Bridge port is in-process only — no file write per Slice 3 of
        # the bridge-port-routing design. The macos_self_deployment_plugin
        # heartbeat reads the bound port from ``self.bridge_port`` via
        # cross-plugin lookup and passes it to ``router.register_color``.
        self._port = find_available_port(preferred=bridge_config.port)
        self._server_started_event.clear()
        self._server_thread = threading.Thread(
            target=self._run_server,
            name=f"{PLUGIN_NAME}-server",
            daemon=True,
        )
        self._server_thread.start()
        if not self._server_started_event.wait(timeout=_SERVER_START_TIMEOUT_S):
            return _failure_result(
                code="bridge.startup_failed",
                message=(f"Bridge API server did not signal startup within {_SERVER_START_TIMEOUT_S}s"),
            )
        return None

    def start_streamable(self, bridge_config: _BridgeRuntimeConfig) -> dict[str, Any] | None:
        return self._streamable.start(self._app, bridge_config)

    def teardown_bridge(self) -> None:
        self._teardown_bridge_server()

    def clear_app(self) -> None:
        self._app = None

    def _is_full_surface_ready(self) -> bool:
        """Are both uvicorn listeners bound and ready to serve?

        Used by ``/api/v1/bridge/health`` to gate the 200-vs-503 answer
        when streamable transport is enabled. The bridge uvicorn signals
        readiness via ``_server_started_event``; the streamable uvicorn
        signals via ``_streamable_server_started_event``. Cloud ALB
        target-group health checks probe ``/api/v1/bridge/health`` on
        the streamable port (9000); honest readiness means the smoke /
        connector that uses health=200 as the OAuth-ready gate doesn't
        race against an in-flight ``_start_streamable_server`` (a slow boot exposed this race).

        Only wired in when ``streamable_enabled=True``; local dev mode
        keeps the unconditional-200 contract because no streamable
        listener exists to race against.
        """
        return self._server_started_event.is_set() and self._streamable.is_ready

    def _build_fastapi_app(
        self,
        *,
        bridge_manager: BridgeSessionManager,
        peer_registry: PeerRegistry,
        platform_surface: PlatformSurface,
        bridge_config: _BridgeRuntimeConfig,
    ) -> FastAPI:
        from fastapi import FastAPI

        app = FastAPI(
            title="Solet Bridge API",
            version="1.0.0",
        )
        # REL-05: stamp last_model_activity_at on every MODEL-INITIATED bridge
        # route (never forwarder/infra — F1 keeps peer/register out) so the
        # consumption reconciler can tell a session that entered a turn from a
        # deaf one whose forwarder merely keeps polling.
        app.middleware("http")(
            make_model_activity_middleware(bridge_manager, peer_registry),
        )
        inference = self._owner.session_inference
        register_routes(
            app,
            bridge_manager=bridge_manager,
            peer_registry=peer_registry,
            platform_surface=platform_surface,
            agent_messaging_service=self._owner._require_service(),
            config=bridge_config,
            state_service=self._owner._get_state_service(),
            readiness_probe=(self._is_full_surface_ready if bridge_config.streamable_enabled else None),
            post_registration_status=lambda: getattr(
                self._owner.orchestrator_ref,
                "post_registration_work_status",
                None,
            ),
            # D-IF7 / D-IF8 sidecar wiring (v4 §4-5). Streamable transport
            # paths (mcp_streamable/{session,dispatch}.py) DO NOT receive
            # these callbacks per D-IF11 scope-out — streamable peers
            # fall back to default_inference_plugin via the wrapper's
            # None-handling path.
            inference_provider_register=inference._register_inference_provider,
            inference_provider_clear=inference._clear_inference_providers_for_bridge,
            # INF-01 sub-slice-2 (seam §b): Trigger-1 vacancy-fill/crash-heal
            # + Trigger-2 grace-delayed succession hook bodies. Streamable
            # paths stay scoped out with the sidecar (D-IF11).
        )
        register_session_history_route(app, self._owner._maybe_get_session_ledger_service)
        # M5 §13.6 ONE-TIME EXCEPTION to the no-edits-to-god-file-plugins
        # Boy Scout rule: mount the session-ledger pairing routes umbrella
        # exported by session_shipper_bootstrap_plugin. ImportError fallback
        # is the explicit profile contract per §13.6 — profiles that don't
        # load the bootstrap plugin (e.g., minimal cloud test harnesses) skip
        # the mount entirely.
        try:
            from session_shipper_bootstrap_plugin.pairing_routes import (
                make_pairing_ledger_facade,
                register_session_ledger_pairing_routes,
            )
        except ImportError:
            logger.info(
                "session_shipper_bootstrap_plugin not installed; skipping session-ledger pairing route mount (spec §13.6 profile contract)",
            )
            return app
        ledger_service = self._owner._maybe_get_session_ledger_service()
        vault_registry = self._owner._maybe_get_vault_oauth_registry()
        if ledger_service is None or vault_registry is None:
            logger.info(
                "session_ledger_service or vault_oauth_registry unavailable; skipping pairing route mount (will reattach next startup if both land)",
            )
            return app
        facade = make_pairing_ledger_facade(
            session_ledger_service=ledger_service,
            vault_oauth_registry=vault_registry,
        )
        register_session_ledger_pairing_routes(app, ledger=facade)
        # M5 §13.3: wire the service's operator-equivalent check to the
        # vault's is_operator_equivalent. This unlocks the §13.3 second
        # ownership-binding branch (operator_equivalent clients can
        # approve any pending deployment in addition to the initiator).
        ledger_service.set_operator_equivalent_check(
            vault_registry.is_operator_equivalent,
        )
        # M4 chatgpt-export + M9 claude_ai-export HTTP upload routes were
        # retired 2026-06-15 per the unified URL-walker design v3 §3.
        # The replacement is the per-plugin ``ingest_export`` EDGE verb
        # on chatgpt_export_session_source_plugin + claude_ai_export_session_source_plugin
        # invoked via ``process_call``. The session_shipper pairing routes
        # (different module, same function name) stay mounted above.
        return app

    def _run_server(self) -> None:
        import uvicorn

        app = self._app
        if app is None:
            logger.error("%s: FastAPI app not constructed", self._owner.name)
            return
        self._server_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._server_loop)
        cfg = uvicorn.Config(
            app,
            host=self._host or "127.0.0.1",
            port=self._port or 0,
            log_level="warning",
            loop="asyncio",
        )
        server = uvicorn.Server(cfg)
        self._server_started_event.set()
        try:
            self._server_loop.run_until_complete(server.serve())
        except Exception:
            logger.exception("%s: bridge API server crashed", self._owner.name)
        finally:
            self._server_loop.close()

    def _teardown_bridge_server(self) -> None:
        loop = self._server_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        thread = self._server_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=_SERVER_JOIN_TIMEOUT_S)
        self._server_thread = None
        self._server_loop = None
        self._port = None
