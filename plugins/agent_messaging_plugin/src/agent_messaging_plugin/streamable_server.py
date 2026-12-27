"""Streamable HTTP MCP transport: its server, OAuth policy and bearer key."""

from __future__ import annotations

import asyncio
import base64
import functools
import logging
import os
import secrets
import threading
from typing import TYPE_CHECKING, Any, Protocol

from ananta.core.runtime import find_available_port
from ananta.services.vault_service.retrieved_value import retrieved_value

from .bridge_runtime_config import (
    _BridgeRuntimeConfig,
    _build_bridge_runtime_config,
    _resolve_config_provider,
    _resolve_solet_name,
)
from .constants import PLUGIN_NAME
from .mcp_streamable import (
    BearerVerifier,
    StreamableSessionManager,
    build_streamable_router,
)
from .mcp_streamable.auth import HMAC_KEY_BYTE_LENGTH, PermissiveBearerVerifier
from .mcp_streamable.oauth import (
    OAuthEndpoints,
    build_dynamic_oauth_router,
    build_endpoints,
    build_oauth_router,
)
from .mcp_streamable.router import STREAMABLE_ALIAS_PATH, STREAMABLE_PATH
from .verb_results import _failure_result

if TYPE_CHECKING:  # pragma: no cover — type-only references
    from ananta.core.config.config_provider import ConfigProvider
    from ananta.llm.agent_messaging.service import AgentMessagingService
    from fastapi import FastAPI

    from .bridge_sessions import BridgeSessionManager
    from .peer_registry import PeerRegistry
    from .platform_surface import PlatformSurface

logger = logging.getLogger(__name__)

# How long we wait for the uvicorn server thread to acknowledge startup
# before assuming the bind silently failed.
_SERVER_START_TIMEOUT_S = 10.0
_SERVER_JOIN_TIMEOUT_S = 5.0


# Vault entry holding the HMAC secret that signs Streamable HTTP MCP bearer
# tokens (HS256). Generated on the first solet boot if absent; never rotated
# except by explicit operator action (replacing the vault entry and restarting
# the solet invalidates every outstanding token, the expected one-time
# disruption window).
#
# Scoped per master plan §3.3.1: <solet>.<plugin>.<credential>.
# Built at module-import time from SOLET_NAME; fast-fails if unset.
# Per W-ADDRESS-BOOK-RENAME §A.2.4 path b — write under the scoped name
# directly so W-VAULT-CALLER-ENFORCE Tier 2 doesn't need a compat-mode
# entry for this row. The lazy-create path in `_load_or_create_bearer_hmac_key`
# below now writes under the scoped name on first streamable-MCP boot.


def _bearer_hmac_key_vault_name() -> str:
    name = os.environ.get("SOLET_NAME", "").strip()
    if not name:
        raise RuntimeError(
            "agent_messaging_plugin: SOLET_NAME env var is required to resolve the scoped bearer_token_hmac_key vault entry name.",
        )
    return f"{name}.agent_messaging_plugin.bearer_token_hmac_key"


_BEARER_HMAC_KEY_VAULT_NAME = _bearer_hmac_key_vault_name()


def _load_or_create_bearer_hmac_key(vault: Any) -> bytes:
    """Return the solet's HMAC bearer-signing secret as raw bytes.

    Reads from the vault under :data:`_BEARER_HMAC_KEY_VAULT_NAME` via
    :func:`retrieved_value`; on first boot the entry is absent so
    we mint a fresh ``secrets.token_bytes(HMAC_KEY_BYTE_LENGTH)`` and
    persist its base64 encoding before returning. The value is
    base64-encoded in storage because the vault's ``store`` interface
    accepts a string.
    """
    stored_value = retrieved_value(vault, _BEARER_HMAC_KEY_VAULT_NAME)
    if stored_value is not None:
        return base64.b64decode(stored_value)
    fresh = secrets.token_bytes(HMAC_KEY_BYTE_LENGTH)
    vault.store(
        _BEARER_HMAC_KEY_VAULT_NAME,
        base64.b64encode(fresh).decode("ascii"),
        tags=["bearer_token", "hmac", "task53"],
        metadata={
            "description": ("HMAC secret for Streamable HTTP MCP bearer-token signing (HS256). Replacing this value invalidates every outstanding bearer token; connected clients must re-authenticate."),
            "byte_length": str(HMAC_KEY_BYTE_LENGTH),
            "algorithm": "HS256",
        },
    )
    return fresh


class StreamableOwner(Protocol):
    """The plugin members the streamable transport code calls."""

    name: str
    config_provider: ConfigProvider

    @property
    def orchestrator_ref(self) -> Any: ...
    @property
    def _vault_service(self) -> object | None: ...
    def _require_service(self) -> AgentMessagingService: ...
    def _get_state_service(self) -> Any: ...
    def _maybe_get_session_ledger_service(self) -> Any | None: ...
    def _maybe_get_vault_oauth_registry(self) -> Any | None: ...


def _oauth_client_is_operator_equivalent(owner: StreamableOwner, client_id: str) -> bool:
    vault_registry = owner._maybe_get_vault_oauth_registry()
    if vault_registry is None:
        return False
    try:
        return bool(vault_registry.is_operator_equivalent(client_id))
    except Exception:
        logger.exception(
            "policy resolver: is_operator_equivalent threw for client_id=%s",
            client_id,
        )
        return False


def _oauth_client_is_management_client(owner: StreamableOwner, client_id: str) -> bool:
    provider = _resolve_config_provider(
        getattr(owner, "config_provider", None),
        getattr(owner, "orchestrator_ref", None),
        owner.name,
    )
    if provider is not None:
        owner.config_provider = provider
    management_client_ids = set(
        _build_bridge_runtime_config(provider).oauth_management_client_ids,
    )
    return client_id in management_client_ids


def _oauth_client_is_paired_shipper(owner: StreamableOwner, client_id: str) -> bool:
    ledger = owner._maybe_get_session_ledger_service()
    if ledger is None:
        return False
    try:
        repo = getattr(ledger, "_repository", None)
        if repo is None:
            return False
        return repo.get_deployment_by_oauth_client_id(client_id) is not None
    except Exception:
        logger.exception(
            "policy resolver: shipper deployment lookup threw for client_id=%s",
            client_id,
        )
        return False


def resolve_oauth_session_policy(  # bound by plugin.py
    owner: StreamableOwner,
    claim: Any,
) -> tuple[str, ...]:
    """M5 §14.4 policy resolver. Bound to the plugin for BridgeSessionManager.

    Returns one of:
    * ``_UNRESTRICTED`` — caller is operator_equivalent in the vault.
    * ``MANAGEMENT_ALLOWLIST`` — caller is a configured operator
      management client (for example ChatGPT over the secure MCP tunnel).
    * ``SHIPPER_ALLOWLIST`` — caller is a paired shipper (deployment
      row with matching oauth_client_id in pairing_status='paired').
    * ``EMPTY_ALLOWLIST`` — neither (fail-closed).

    Late binding: vault + session_ledger_service may not be live at
    BridgeSessionManager construction time (bridge starts via
    ``start_interface`` action, after the orchestrator wires the
    services). The closure looks them up at open-bridge time.
    """
    from .bridge_sessions import (
        _UNRESTRICTED,
        EMPTY_ALLOWLIST,
        MANAGEMENT_ALLOWLIST,
        SHIPPER_ALLOWLIST,
    )

    client_id = getattr(claim, "client_id", "") or ""
    if not client_id:
        # Stdio bridges land here with empty client_id; the surface
        # short-circuits the policy check anyway (M5.B hot-fix), but
        # fail-closed at the resolver level is correct.
        return EMPTY_ALLOWLIST
    if _oauth_client_is_operator_equivalent(owner, client_id):
        return _UNRESTRICTED
    if _oauth_client_is_management_client(owner, client_id):
        return MANAGEMENT_ALLOWLIST
    if _oauth_client_is_paired_shipper(owner, client_id):
        return SHIPPER_ALLOWLIST
    return EMPTY_ALLOWLIST


def _oauth_client_exists(owner: StreamableOwner, client_id: str) -> bool:
    """M5 §14.3 BearerVerifier cross-check. True iff client is in the vault."""
    vault_registry = owner._maybe_get_vault_oauth_registry()
    if vault_registry is None:
        # No registry means we can't validate; fail-closed by saying
        # the client doesn't exist. (Production: vault is always
        # bound before the bridge starts, so this path is dead.)
        return False
    try:
        return vault_registry.lookup_client(client_id) is not None
    except Exception:
        logger.exception(
            "client_exists_check: lookup_client threw for client_id=%s",
            client_id,
        )
        return False


def _build_oauth_surface(
    bridge_config: _BridgeRuntimeConfig,
) -> tuple[OAuthEndpoints | None, str, tuple[str, ...]]:
    """Derive OAuth endpoints + resource-metadata URL + audiences.

    Returns ``(None, "", ())`` when OAuth is disabled or the
    issuer URL is unset; the bearer verifier and the streamable
    router both treat those as "OAuth not mounted".
    """
    if not (bridge_config.oauth_enabled and bridge_config.oauth_issuer_url):
        return None, "", ()
    oauth_endpoints = build_endpoints(
        issuer=bridge_config.oauth_issuer_url,
        streamable_path=STREAMABLE_PATH,
    )
    resource_metadata_url = oauth_endpoints.issuer + "/.well-known/oauth-protected-resource"
    accepted_audiences: tuple[str, ...] = ()
    if bridge_config.oauth_require_audience:
        # The streamable router answers at both the primary path
        # and the alias; tokens whose ``aud`` claim matches either
        # canonical URI are accepted. /authorize + /token stamp
        # the primary URI; the alias exists for phone tokens
        # minted with --audience pointing at the alias path.
        accepted_audiences = (
            oauth_endpoints.resource,
            oauth_endpoints.issuer + STREAMABLE_ALIAS_PATH,
        )
    return oauth_endpoints, resource_metadata_url, accepted_audiences


def _mount_oauth_routers(
    owner: StreamableOwner,
    *,
    app: FastAPI,
    bridge_config: _BridgeRuntimeConfig,
    vault: Any,
    hmac_key: bytes,
    oauth_endpoints: OAuthEndpoints | None,
    accepted_audiences: tuple[str, ...],
) -> None:
    """Mount the OAuth 2.1 login surface — always exactly one variant.

    Static surface when a stable issuer is pinned
    (``oauth_endpoints`` present — cloud ALB); origin-following
    dynamic surface otherwise (local tunnel, ephemeral origin).

    This selection is INDEPENDENT of ``streamable_no_auth``: bearer
    *enforcement* (which verifier the streamable router uses) and the
    OAuth *login* surface (how a client obtains a bearer) are
    orthogonal concerns. A local tunnel deployment with enforcement
    ON still needs /authorize + /oauth/token so external clients
    (ChatGPT / claude.ai) can complete OAuth and mint a token the
    real verifier accepts. Gating the login surface on
    ``streamable_no_auth`` is what stranded the connector at a 404 on
    the enforcement cutover.
    """
    refresh_token_store = vault if bridge_config.oauth_refresh_tokens_enabled else None
    if oauth_endpoints is not None:
        oauth_router = build_oauth_router(
            endpoints=oauth_endpoints,
            client_store=vault,
            refresh_token_store=refresh_token_store,
            hmac_key=hmac_key,
            token_ttl_seconds=bridge_config.oauth_token_ttl_seconds,
            auth_code_ttl_seconds=bridge_config.oauth_auth_code_ttl_seconds,
            refresh_token_ttl_seconds=(bridge_config.oauth_refresh_token_ttl_seconds),
        )
        app.include_router(oauth_router)
        logger.info(
            "%s: OAuth 2.1 surface mounted (issuer=%s, token_ttl=%ds, auth_code_ttl=%ds, accepted_audiences=%s)",
            owner.name,
            oauth_endpoints.issuer,
            bridge_config.oauth_token_ttl_seconds,
            bridge_config.oauth_auth_code_ttl_seconds,
            list(accepted_audiences) or "any",
        )
        return
    oauth_router = build_dynamic_oauth_router(
        streamable_path=STREAMABLE_PATH,
        client_store=vault,
        refresh_token_store=refresh_token_store,
        hmac_key=hmac_key,
        resource_aliases=bridge_config.oauth_resource_aliases,
        token_ttl_seconds=bridge_config.oauth_token_ttl_seconds,
        auth_code_ttl_seconds=bridge_config.oauth_auth_code_ttl_seconds,
        refresh_token_ttl_seconds=(bridge_config.oauth_refresh_token_ttl_seconds),
    )
    app.include_router(oauth_router)
    logger.info(
        "%s: dynamic (origin-following) OAuth 2.1 login surface mounted (bearer_enforcement=%s)",
        owner.name,
        "off" if bridge_config.streamable_no_auth else "on",
    )


def _resolve_vault_plugin(
    owner: StreamableOwner,
    *,
    require_refresh_token_methods: bool = False,
) -> Any:
    """Return the plugin bound to ``vault_service`` via the injected proxy.

    Reads ``owner._vault_service`` (set by ``set_vault_service`` during
    lifecycle injection) so the profile's ``service_bindings`` decides
    which concrete plugin backs the interface (e.g.
    ``macos_vault_plugin`` for local, ``secrets_manager_vault_plugin``
    for cloud).  Hardcoding to ``macos_vault_plugin`` violated the
    Interface->Plugin rule and bypassed the cloud vault entirely
    (Task #31 §3.4).

    The streamable bearer-token verifier reads its HMAC secret
    from the vault via ``retrieve`` / ``store`` (Task #53 HS256
    migration); OAuth client lookup uses
    ``lookup_oauth_client`` / ``verify_oauth_client_credentials``.
    None of these are exposed on the LLM-visible registry; they
    are reachable only through this in-process handoff. Raises
    ``RuntimeError`` with a specific missing-method list if the
    bound plugin does not satisfy the required surface so
    misconfiguration fails fast at start-up rather than at the
    first phone request.

    When ``require_refresh_token_methods`` is True (the OAuth
    refresh-token rotation flag is enabled in bridge_config), the
    bound vault must additionally expose
    ``issue_oauth_refresh_token`` and
    ``consume_oauth_refresh_token``. Both default plugins do; the
    gate exists so a future vault implementation cannot be wired
    as the refresh-token store without satisfying that contract.
    """
    vault = owner._vault_service
    if vault is None:
        raise RuntimeError(
            f"{owner.name}: no plugin is bound to vault_service in the active profile's service_bindings; Streamable HTTP MCP transport requires a vault for bearer-token decryption + OAuth client lookup",
        )
    required_methods: list[str] = [
        "retrieve",
        "store",
        "lookup_oauth_client",
        "verify_oauth_client_credentials",
    ]
    if require_refresh_token_methods:
        required_methods.extend(
            [
                "issue_oauth_refresh_token",
                "consume_oauth_refresh_token",
            ]
        )
    missing = [m for m in required_methods if not hasattr(vault, m)]
    if missing:
        plugin_name = getattr(vault, "name", type(vault).__name__)
        raise RuntimeError(
            f"{owner.name}: vault_service binding {plugin_name!r} is "
            f"missing required structural methods: {missing}. "
            "Streamable HTTP MCP transport requires HMAC key "
            "storage (retrieve/store) + OAuth client lookup" + (" + refresh-token rotation" if require_refresh_token_methods else "") + ". Bind a different plugin via service_bindings or "
            "extend the current one with the missing methods.",
        )
    return vault


class StreamableServer:
    """The second uvicorn listener, serving the Streamable HTTP MCP transport.

    A separate server bound to a configurable host:port, so the container can
    expose 0.0.0.0:9000 to the phone while the bridge HTTP stays on
    127.0.0.1:<dyn> for local CLI subprocesses.
    """

    def __init__(self, *, owner: StreamableOwner) -> None:
        self._owner = owner
        self._streamable_session_manager: StreamableSessionManager | None = None
        self._streamable_server_thread: threading.Thread | None = None
        self._streamable_server_loop: asyncio.AbstractEventLoop | None = None
        self._streamable_server_started_event: threading.Event = threading.Event()
        self._streamable_host: str | None = None
        self._streamable_port: int | None = None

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
        return self._streamable_port

    @property
    def streamable_host(self) -> str | None:
        return self._streamable_host

    @property
    def is_ready(self) -> bool:
        return self._streamable_server_started_event.is_set()

    def mount(
        self,
        *,
        app: FastAPI,
        bridge_manager: BridgeSessionManager,
        peer_registry: PeerRegistry,
        platform_surface: PlatformSurface,
        bridge_config: _BridgeRuntimeConfig,
    ) -> None:
        self._mount_streamable_transport(
            app=app,
            bridge_manager=bridge_manager,
            peer_registry=peer_registry,
            platform_surface=platform_surface,
            bridge_config=bridge_config,
        )

    def start(self, app: FastAPI | None, bridge_config: _BridgeRuntimeConfig) -> dict[str, Any] | None:
        return self._start_streamable_server(app, bridge_config)

    def teardown(self) -> None:
        self._teardown_streamable_server()

    def _mount_streamable_transport(
        self,
        *,
        app: FastAPI,
        bridge_manager: BridgeSessionManager,
        peer_registry: PeerRegistry,
        platform_surface: PlatformSurface,
        bridge_config: _BridgeRuntimeConfig,
    ) -> None:
        """Register the Streamable HTTP router on ``app``.

        Builds the session manager and bearer verifier for the router.
        Mounting requires the vault plugin for the OAuth endpoints.
        """
        # An OAuth login surface is ALWAYS mounted now (static when an
        # issuer is pinned, dynamic origin-following otherwise — see
        # _mount_oauth_routers), and both variants offer refresh-token
        # rotation when it's enabled. So the vault must expose the
        # refresh-token methods whenever refresh tokens are enabled at
        # all, independent of streamable_no_auth.
        require_refresh = bridge_config.oauth_refresh_tokens_enabled
        vault = _resolve_vault_plugin(
            self._owner,
            require_refresh_token_methods=require_refresh,
        )
        oauth_endpoints, resource_metadata_url, accepted_audiences = _build_oauth_surface(bridge_config)
        bearer_verifier, hmac_key = self._build_streamable_bearer_verifier(
            bridge_config=bridge_config,
            vault=vault,
            accepted_audiences=accepted_audiences,
        )
        # B1 Finding-B: wire the operator-equivalent propagation on the shared
        # platform surface — a VERIFIED operator_equivalent OAuth client keeps
        # operator authority (for_operator_equivalent) once the no-auth flip
        # lands. Reads the SAME vault ``is_operator_equivalent`` the policy
        # resolver + session-ledger use. Absent registry (mock-vault profiles)
        # → unwired → non-operator default (safe).
        oauth_registry = self._owner._maybe_get_vault_oauth_registry()
        if oauth_registry is not None:
            platform_surface.set_operator_equivalent_check(
                oauth_registry.is_operator_equivalent,
            )
        session_manager = StreamableSessionManager(
            bridge_manager=bridge_manager,
            peer_registry=peer_registry,
        )
        self._streamable_session_manager = session_manager
        solet_name = _resolve_solet_name()
        router = build_streamable_router(
            bridge_manager=bridge_manager,
            peer_registry=peer_registry,
            platform_surface=platform_surface,
            agent_messaging_service=self._owner._require_service(),
            state_service=self._owner._get_state_service(),
            session_manager=session_manager,
            bearer_verifier=bearer_verifier,
            allowed_origins=bridge_config.streamable_allowed_origins,
            resource_metadata_url=resource_metadata_url,
            cors_origins=bridge_config.streamable_cors_origins,
            path_aliases=(STREAMABLE_ALIAS_PATH,),
            solet_name=solet_name,
        )
        app.include_router(router)
        _mount_oauth_routers(
            self._owner,
            app=app,
            bridge_config=bridge_config,
            vault=vault,
            hmac_key=hmac_key,
            oauth_endpoints=oauth_endpoints,
            accepted_audiences=accepted_audiences,
        )
        logger.info(
            "%s: Streamable HTTP MCP transport mounted at /api/v1/mcp/streamable (bearer max-age=%ds, dns-rebinding-origins=%s, cors-origins=%s, oauth=%s)",
            self._owner.name,
            bridge_config.streamable_bearer_max_age_seconds,
            list(bridge_config.streamable_allowed_origins) or "any",
            list(bridge_config.streamable_cors_origins) or "none",
            "on" if bridge_config.oauth_enabled else "off",
        )

    def _build_streamable_bearer_verifier(
        self,
        *,
        bridge_config: _BridgeRuntimeConfig,
        vault: Any,
        accepted_audiences: tuple[str, ...],
    ) -> tuple[BearerVerifier, bytes]:
        """Build the bearer verifier + HMAC key for the streamable router.

        ``streamable_no_auth`` swaps in the permissive verifier (the
        outer boundary owns auth) but still provisions the HMAC key so
        the dynamic OAuth surface can mint tokens.
        """
        hmac_key = _load_or_create_bearer_hmac_key(vault)
        if bridge_config.streamable_no_auth:
            logger.warning(
                "streamable_no_auth=true: MCP streamable endpoint relies on an outer security boundary (tunnel-client + runtime API key, mTLS, or network isolation) for auth; per-request bearer enforcement is DISABLED. Ensure your outer boundary is active.",
            )
            return PermissiveBearerVerifier(), hmac_key
        verifier = BearerVerifier(
            hmac_key=hmac_key,
            max_age_seconds=bridge_config.streamable_bearer_max_age_seconds,
            accepted_audiences=accepted_audiences,
            # M5 §14.3: revoked-client cross-check via vault registry.
            # Lazy lookup keeps the verifier decoupled from vault wiring
            # ordering; bridge plugin already requires vault to construct
            # the verifier (HMAC key load earlier in this function), so
            # the registry is always available at first call time.
            client_exists_check=functools.partial(_oauth_client_exists, self._owner),
        )
        return verifier, hmac_key

    def _start_streamable_server(
        self,
        app: FastAPI | None,
        bridge_config: _BridgeRuntimeConfig,
    ) -> dict[str, Any] | None:
        """Start the streamable HTTP listener; return failure dict on error.

        BLG-04: tries ``bridge_config.streamable_port`` (default 9000) FIRST
        via ``find_available_port(preferred=...)``, falling back to an
        OS-assigned ephemeral port only when that's already taken. This is
        deliberately NOT "always ephemeral":

        - Container deployments run one solet per container (isolated
          network namespace) with a HOST port mapped onto this exact
          container-internal port (see the ``streamable_port`` field's own
          comment: host 9001 -> container 9000 via Caddy/mkcert). There the
          preferred port is always free, so this is byte-identical to
          today — no behavior change for that topology.
        - Local macOS blue-green steady state (only one color running) is
          the same: preferred is free, binds exactly as before.
        - Local macOS blue-green DURING an overlap window is the ONE case
          that changes: green's preferred bind now loses the race
          (EADDRINUSE) exactly as it does today, but instead of that
          failing the color's boot, it falls back to an ephemeral port.
          External reachability at the stable, well-known port becomes the
          local blue-green router's job in that topology: it binds the
          fixed port once (never itself color-duplicated) and proxies to
          whichever color's ephemeral port it has on file, via
          `register_color`'s optional `streamable_port`
          (`macos_self_deployment_plugin.heartbeat_lifecycle`,
          `_lookup_streamable_port`/`streamable_bound_port` below) — the
          same pattern already proven for the main bridge port at line
          ~7141.
        """
        self._streamable_host = bridge_config.streamable_host
        self._streamable_port = find_available_port(
            preferred=bridge_config.streamable_port,
        )
        self._streamable_server_started_event.clear()
        self._streamable_server_thread = threading.Thread(
            target=self._run_streamable_server,
            args=(app,),
            name=f"{PLUGIN_NAME}-streamable-server",
            daemon=True,
        )
        self._streamable_server_thread.start()
        if not self._streamable_server_started_event.wait(
            timeout=_SERVER_START_TIMEOUT_S,
        ):
            return _failure_result(
                code="bridge.streamable_startup_failed",
                message=(f"Streamable HTTP server did not signal startup within {_SERVER_START_TIMEOUT_S}s"),
            )
        return None

    def _run_streamable_server(self, app: FastAPI | None) -> None:
        """Uvicorn entry point for the streamable HTTP listener thread."""
        import uvicorn

        if app is None:
            logger.error(
                "%s: streamable server thread started without FastAPI app",
                self._owner.name,
            )
            return
        streamable_port = self._streamable_port
        if streamable_port is None:
            logger.error(
                "%s: streamable server thread started before _start_streamable_server bound a port",
                self._owner.name,
            )
            return
        self._streamable_server_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._streamable_server_loop)
        # BLG-04: host stays configurable (loopback-only is a legitimate
        # local-dev choice), but the port is always the ephemeral value
        # `_start_streamable_server` already bound via `find_available_port`
        # — never a fixed fallback, since a fixed value is exactly what
        # caused the cross-color collision this fix removes.
        cfg = uvicorn.Config(
            app,
            host=self._streamable_host or "0.0.0.0",
            port=streamable_port,
            log_level="warning",
            loop="asyncio",
        )
        server = uvicorn.Server(cfg)
        self._streamable_server_started_event.set()
        try:
            self._streamable_server_loop.run_until_complete(server.serve())
        except Exception:
            logger.exception(
                "%s: streamable HTTP server crashed",
                self._owner.name,
            )
        finally:
            self._streamable_server_loop.close()

    def _teardown_streamable_server(self) -> None:
        if self._streamable_session_manager is not None:
            self._streamable_session_manager.close_all()
            self._streamable_session_manager = None
        streamable_loop = self._streamable_server_loop
        if streamable_loop is not None and streamable_loop.is_running():
            streamable_loop.call_soon_threadsafe(streamable_loop.stop)
        streamable_thread = self._streamable_server_thread
        if streamable_thread is not None and streamable_thread.is_alive():
            streamable_thread.join(timeout=_SERVER_JOIN_TIMEOUT_S)
        self._streamable_server_thread = None
        self._streamable_server_loop = None
        self._streamable_host = None
        self._streamable_port = None
