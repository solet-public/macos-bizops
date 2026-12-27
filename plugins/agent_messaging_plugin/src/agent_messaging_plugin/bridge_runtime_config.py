"""Runtime and spawn-policy configuration for the bridge surface."""

from __future__ import annotations

import os
from dataclasses import dataclass

from ananta.core.config.config_provider import ConfigProvider
from ananta.llm.agent_messaging.service import AgentMessagingConfig

from .bridge_sessions import DEFAULT_BINDING_LIVENESS_WINDOW_S
from .mcp_streamable.oauth import DEFAULT_TOKEN_TTL_SECONDS
from .verb_results import _as_bool, _as_int, _as_optional_int, _as_str, _as_str_tuple, _provider_get

# Default per-message size guard used until config provider has run.
_DEFAULT_MAX_MESSAGE_CHARS = 120_000

# The plugin whose presence in the active manifest means "this solet
# has a blue-green router" (D11 ruling R1). Must match
# macos_self_deployment_plugin.constants.PLUGIN_NAME — duplicated as a
# plain string rather than cross-plugin-imported (no plugin in this
# codebase imports another plugin's package directly).
_ROUTER_PLUGIN_NAME = "macos_self_deployment_plugin"


def _aa_api_key_vault_name() -> str:
    name = os.environ.get("SOLET_NAME", "").strip()
    if not name:
        raise RuntimeError("agent_messaging_plugin: SOLET_NAME is required for the Artificial Analysis API key")
    return f"{name}.agent_messaging_plugin.artificial_analysis_api_key"


_AA_API_KEY_VAULT_NAME = _aa_api_key_vault_name()


@dataclass(frozen=True, slots=True)
class _BridgeRuntimeConfig:
    """Bridge / IO surface runtime config.

    Kept separate from :class:`AgentMessagingConfig` (which is frozen and
    scoped to the agent-messaging service) so the bridge surface can read
    its own settings without forcing the service config to grow new
    fields it doesn't use.
    """

    host: str = "127.0.0.1"
    # Preferred bridge HTTP port. ``None`` (default) -> ``find_available_port``
    # returns an OS-assigned port via ``bind(0)``. Setting this to a
    # fixed value (via the ANANTA_PLUGIN_AGENT_MESSAGING_PLUGIN_PORT env
    # var or plugin yaml) pins the port — used by dry-run solet
    # deployments that need a stable host port mapping (8001:8000) for
    # first-boot orchestration. The port is in-process only: Slice 3 of
    # the bridge-port-routing design eliminated the per-color port file
    # in favor of cross-plugin lookup of ``self.bridge_port`` and direct
    # ``register_color`` calls against the router.
    port: int | None = None
    long_poll_timeout_seconds: int = 25
    bridge_idle_timeout_seconds: int = 3_600
    max_pending_events: int = 200
    max_message_chars: int = _DEFAULT_MAX_MESSAGE_CHARS
    # REL-09: cadence of the bridge-lifecycle idle sweeper (the driver for
    # BridgeSessionManager.sweep_idle + the full per-bridge cleanup). The
    # idle THRESHOLD stays bridge_idle_timeout_seconds; this knob only
    # bounds detection latency past it.
    bridge_sweep_interval_seconds: int = 300
    # WS-2a W3 / WS-2e §4.3.2 — ONE knob, TWO consumers. A binding counts as
    # LIVE iff it resolves to a bridge whose ``last_seen_at`` is within this
    # window. Both transports long-poll continuously (the events poll holds
    # ~25s server-side and the client re-polls immediately), so a live
    # session's bridge never lags more than ~30s: 90 is >3x the worst-case
    # healthy gap and far under the 3_600s idle sweep, which makes staleness a
    # clean discriminator rather than a heuristic.
    #
    # Consumer 1 (here): dispatch refuses to report ``queued_watcher`` against
    # a bridge nobody is polling — a SIGKILLed watcher leaves its server-side
    # session alive, so ``append_event`` succeeds and the label lies for up to
    # the full idle sweep (~65 min).
    # Consumer 2 (pending operator sign-off): the duplicate-role claim gate.
    binding_liveness_window_seconds: int = DEFAULT_BINDING_LIVENESS_WINDOW_S
    # REL-05 (Q1): direct/role IMPORTANT re-emit window + cap. Window = the
    # minimum gap between emissions of one owed message (most sessions turn
    # within it); cap = total emissions (original + re-emits) before escalation.
    re_emit_window_seconds: int = 300
    re_emit_cap: int = 3
    # Streamable HTTP MCP transport — opt-in.  Off by default so the
    # laptop dev mode is unchanged; container deployments flip it on
    # via plugin yaml override and bind to 0.0.0.0:9000 for phone
    # connectivity (host port 9001 fronted by Caddy / mkcert TLS).
    streamable_enabled: bool = False
    streamable_host: str = "0.0.0.0"  # container bind, gated by streamable_enabled
    streamable_port: int = 9000
    streamable_allowed_origins: tuple[str, ...] = ()
    streamable_bearer_max_age_seconds: int = 300
    # OAuth 2.1 client_credentials surface for the streamable transport.
    # Required for claude.ai's custom-connector validator: when blank,
    # /.well-known/oauth-authorization-server returns 404 and claude.ai
    # gives up before issuing /oauth/token.  When set, the issuer URL
    # is echoed into the well-known docs verbatim — pin it to the
    # public hostname the connector is configured against.
    oauth_enabled: bool = False
    oauth_issuer_url: str = ""
    oauth_resource_aliases: tuple[str, ...] = ()
    # OAuth clients that act as the operator's management console.
    # These get a narrow read/search + role-dispatch process allowlist,
    # not blanket operator-equivalent authority.
    oauth_management_client_ids: tuple[str, ...] = ()
    # Access-token TTL for browser/hosted MCP clients; refresh-token
    # rotation covers longer-term reuse after the initial account link.
    oauth_token_ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS
    # Authorization-code grant: TTL on the in-process auth-code cache.
    # Single-use, short-lived; matches RFC 6749 §4.1.2's "SHOULD <= 10
    # minutes" recommendation by default.
    oauth_auth_code_ttl_seconds: int = 600
    # Refresh-token TTL.  30 days = canonical OAuth 2.1 value; once
    # this elapses the client falls back to a full authorize round.
    oauth_refresh_token_ttl_seconds: int = 30 * 24 * 60 * 60
    # When enabled, the streamable router validates the bearer's ``aud``
    # claim against the canonical MCP URI derived from the issuer.
    # Disabling is for laptop dev mode where no canonical URL is pinned.
    oauth_require_audience: bool = True
    # When enabled, /oauth/token's authorization_code response includes
    # a refresh_token + the refresh_token grant is honoured.  Disable
    # to fall back to client_credentials + auth_code only.
    oauth_refresh_tokens_enabled: bool = True
    # CORS Origin allow-list for the streamable + OAuth endpoints.
    # ``https://claude.ai`` is required for the browser-driven custom
    # connector validator's preflight; add any other browser-driven
    # client domains here.
    streamable_cors_origins: tuple[str, ...] = ()
    # Operator-opt-in bypass: when True, replaces the bearer-token
    # verifier with a permissive variant that returns a synthetic
    # claim for every request. Use ONLY when an outer security
    # boundary (OpenAI tunnel-client + runtime API key, mTLS, or
    # explicit network isolation) is the auth gate. Default off —
    # opt-in opens an otherwise-closed surface, and the tunnel is then the
    # security boundary. Eventual cleanup target:
    # remove this flag once ``bridge_hmac_key`` lazy creation lands
    # via the Tier 5 vault path (state-service consolidation campaign).
    streamable_no_auth: bool = False

    def get(self, key: str, default: object = None) -> object:
        """Provide a ``.get`` shim so :mod:`http_routes` can look up keys."""
        value = getattr(self, key, default)
        return value if value is not None else default


@dataclass(frozen=True, slots=True)
class _SessionLifecyclePolicyConfig:
    """Fleet session-management Phase B, §6 L3 rule 1 policy config.

    Kept separate from :class:`AgentMessagingConfig` for the same reason as
    :class:`_BridgeRuntimeConfig`: a distinct concern (spawn-time defaults for
    the L1 verb surface) reads its own settings without forcing the
    core agent-messaging service config to grow fields it doesn't use.

    ``default_allowed_tools`` is the §6 permission-mode design's (2026-08-03)
    spawn-time tool allowlist, consumed by ``headless_adapter.py``'s PreToolUse
    gate (``.claude/hooks/headless_tool_allowlist_gate.py``) and used only when a
    spawn names no ``allowed_tools`` of its own. Operator ruling, same day,
    effective now ("we don't have any restrictions now"): shipped empty means the
    gate is UNARMED by default (``headless_adapter.py``'s ``_spawn_env`` only sets
    the hook's env var when an allowlist is actually non-empty) — the mechanism
    stays landed as shelf capability, not exercised by default.

    ``headless_permission_mode`` is declared config (not a process env var —
    a config value is as declared as an env var, no LaunchAgent edit needed
    to change it). Shipped default ``"bypassPermissions"`` (flipped from
    ``"default"`` — D2 finding: Claude Code's own ``"default"`` interactive-
    approval mode leaves an unattended spawn with EMPTY effective grants,
    since ``--setting-sources project`` excludes every allowlist and no
    human exists to approve a prompt). Per the same operator ruling, no
    value (including ``"bypassPermissions"``) is rejected here — the knob is
    fail-closed only when it resolves to NOTHING at all
    (``headless_adapter.py.verify_config()``'s separate, unconditional
    floor), which is operational sanity, not a restriction.

    ``default_fleet_transport`` is the fleet-watch-transport-migration
    lane's single declared default-transport knob (phase 2 slice 2), the
    ONE configuration point the operator's verbatim "easy to change later"
    instruction names. Shipped default ``"watch"`` — the operator's own
    instruction that non-MCP must be the fleet's PRIMARY transport now,
    MCP retained as backup/chat-class only.
    """

    default_allowed_tools: tuple[str, ...] = ()
    headless_permission_mode: str = ""
    default_fleet_transport: str = ""
    historical_cancel_role: str = ""


def _populate_config_provider_from_orchestrator(orchestrator: object, plugin_name: str) -> ConfigProvider | None:
    """Return the live orchestrator's config provider for this plugin, if any.

    Plugin discovery may rebuild the plugins dict, leaving the
    active instance distinct from the one that received
    ``initialize(config)``.
    """
    if orchestrator is None:
        return None
    config_manager = getattr(orchestrator, "config", None)
    if config_manager is None or not hasattr(
        config_manager,
        "get_plugin_config_provider",
    ):
        return None
    provider = config_manager.get_plugin_config_provider(plugin_name)
    return provider if isinstance(provider, ConfigProvider) else None


def _resolve_config_provider(
    config_provider: ConfigProvider | None,
    orchestrator: object,
    plugin_name: str,
) -> ConfigProvider | None:
    if config_provider is None:
        return _populate_config_provider_from_orchestrator(orchestrator, plugin_name)
    return config_provider


def _build_config(provider: object) -> AgentMessagingConfig:
    return AgentMessagingConfig(
        enabled=_as_bool(_provider_get(provider, "enabled"), True),
        allowed_backends=_as_str_tuple(
            _provider_get(provider, "allowed_backends"),
            default=("codex", "claude_code"),
        ),
        allowed_working_directory_roots=_as_str_tuple(
            _provider_get(provider, "allowed_working_directory_roots"),
            default=(),
        ),
        max_message_bytes=_as_int(
            _provider_get(provider, "max_message_bytes"),
            65_536,
        ),
        max_thread_messages=_as_int(
            _provider_get(provider, "max_thread_messages"),
            1_000,
        ),
        default_timeout_seconds=_as_int(
            _provider_get(provider, "default_timeout_seconds"),
            600,
        ),
        max_timeout_seconds=_as_int(
            _provider_get(provider, "max_timeout_seconds"),
            1_800,
        ),
    )


def _build_bridge_runtime_config(provider: object) -> _BridgeRuntimeConfig:
    return _BridgeRuntimeConfig(
        host=_as_str(
            _provider_get(provider, "host"),
            "127.0.0.1",
        ),
        port=_as_optional_int(_provider_get(provider, "port")),
        long_poll_timeout_seconds=_as_int(
            _provider_get(provider, "long_poll_timeout_seconds"),
            25,
        ),
        bridge_idle_timeout_seconds=_as_int(
            _provider_get(provider, "bridge_idle_timeout_seconds"),
            3_600,
        ),
        max_pending_events=_as_int(
            _provider_get(provider, "max_pending_events"),
            200,
        ),
        max_message_chars=_as_int(
            _provider_get(provider, "max_message_chars"),
            _DEFAULT_MAX_MESSAGE_CHARS,
        ),
        bridge_sweep_interval_seconds=_as_int(
            _provider_get(provider, "bridge_sweep_interval_seconds"),
            300,
        ),
        re_emit_window_seconds=_as_int(
            _provider_get(provider, "re_emit_window_seconds"),
            300,
        ),
        re_emit_cap=_as_int(
            _provider_get(provider, "re_emit_cap"),
            3,
        ),
        streamable_enabled=_as_bool(
            _provider_get(provider, "streamable_enabled"),
            False,
        ),
        streamable_host=_as_str(
            _provider_get(provider, "streamable_host"),
            "0.0.0.0",
        ),
        streamable_port=_as_int(
            _provider_get(provider, "streamable_port"),
            9000,
        ),
        streamable_allowed_origins=_as_str_tuple(
            _provider_get(provider, "streamable_allowed_origins"),
            default=(),
        ),
        streamable_bearer_max_age_seconds=_as_int(
            _provider_get(provider, "streamable_bearer_max_age_seconds"),
            300,
        ),
        oauth_enabled=_as_bool(
            _provider_get(provider, "oauth_enabled"),
            False,
        ),
        oauth_issuer_url=_as_str(
            _provider_get(provider, "oauth_issuer_url"),
            "",
        ),
        oauth_resource_aliases=_as_str_tuple(
            _provider_get(provider, "oauth_resource_aliases"),
            default=(),
        ),
        oauth_management_client_ids=_as_str_tuple(
            _provider_get(provider, "oauth_management_client_ids"),
            default=(),
        ),
        oauth_token_ttl_seconds=_as_int(
            _provider_get(provider, "oauth_token_ttl_seconds"),
            DEFAULT_TOKEN_TTL_SECONDS,
        ),
        oauth_auth_code_ttl_seconds=_as_int(
            _provider_get(provider, "oauth_auth_code_ttl_seconds"),
            600,
        ),
        oauth_refresh_token_ttl_seconds=_as_int(
            _provider_get(provider, "oauth_refresh_token_ttl_seconds"),
            30 * 24 * 60 * 60,
        ),
        oauth_require_audience=_as_bool(
            _provider_get(provider, "oauth_require_audience"),
            True,
        ),
        oauth_refresh_tokens_enabled=_as_bool(
            _provider_get(provider, "oauth_refresh_tokens_enabled"),
            True,
        ),
        streamable_cors_origins=_as_str_tuple(
            _provider_get(provider, "streamable_cors_origins"),
            default=(),
        ),
        streamable_no_auth=_as_bool(
            _provider_get(provider, "streamable_no_auth"),
            False,
        ),
    )


def _build_session_lifecycle_policy_config(provider: object) -> _SessionLifecyclePolicyConfig:
    return _SessionLifecyclePolicyConfig(
        default_allowed_tools=_as_str_tuple(
            _provider_get(provider, "default_allowed_tools"),
            default=(),
        ),
        headless_permission_mode=_as_str(
            _provider_get(provider, "headless_permission_mode"),
            "bypassPermissions",
        ),
        default_fleet_transport=_as_str(
            _provider_get(provider, "default_fleet_transport"),
            "watch",
        ),
        historical_cancel_role=_as_str(_provider_get(provider, "historical_cancel_role"), ""),
    )


def _resolve_solet_name() -> str:
    """Return the solet identity from ``$SOLET_NAME``.

    Single source of truth across the platform: every plugin that
    surfaces a deployment label to external clients reads the same
    env var the bootstrap script sets.  Empty string when unset (laptop
    dev mode); downstream callers apply their own fallback.
    """
    import os  # kept local so the import is greppable here

    return os.environ.get("SOLET_NAME", "").strip()


# R4 seed-packaging audit, Package B (2026-08-10): root_manifest.yaml's own
# unwritten placeholder for `solet_name:` -- the midwife rewrites this
# field ONLY at genesis, so a raw/pre-genesis checkout keeps this exact
# literal, which rung 2 below must skip rather than treat as a real name.
_ROOT_MANIFEST_PLACEHOLDER = "solet"


def _resolve_solet_name_for_memory_tags() -> str:
    """Three-rung origin-resolution ladder for memory-tag scoping ONLY.

    SEPARATE from :func:`_resolve_solet_name` by deliberate ruling
    (coordinator seat, arm-8491e1ba, 2026-08-10): ``_resolve_solet_name`` has
    an unrelated third caller (the MCP streamable router's own identity
    label) whose consumers were never traced, so it stays byte-identical
    here -- containment over elegance on mint night. This function was
    written for two M2.2 memory-tag verbs that are since removed; unifying the two
    resolvers, after tracing the router-identity string's actual
    consumers, is a named post-mint backlog item, not this change.

    The SAME ladder as the hooks' own ``_journal.solet_name()``
    (``.claude/hooks/memory_passthrough/_journal.py`` and its vendored
    plugin copy), a parity test asserts the two agree on OUTPUT across a
    matrix of env/file/dirname combinations -- never on implementation
    approach, since this side runs inside the venv (real ``yaml.safe_load``)
    while the hooks' side runs outside it (a minimal regex line-scan,
    since PyYAML is a venv-only dependency there, measured 2026-08-10).

    1. ``SOLET_NAME`` env var, if set.
    2. ``root_manifest.yaml``'s own ``solet_name:`` field, placeholder-
       skipped.
    3. ``CLAUDE_PROJECT_DIR``-basename -- :func:`_resolve_solet_name`'s
       existing sole behavior, preserved here as the final fallback.

    Empty string only when every rung is exhausted (no env var AND no
    resolvable ``CLAUDE_PROJECT_DIR``) -- callers apply their own
    fail-loud contract on an empty result, same as the existing function.
    """
    import os  # kept local, mirrors _resolve_solet_name's own style

    import yaml

    env_name = os.environ.get("SOLET_NAME", "").strip()
    if env_name:
        return env_name
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR", "").strip()
    if not project_dir:
        return ""
    try:
        with open(os.path.join(project_dir, "root_manifest.yaml"), encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
        candidate = str((data or {}).get("solet_name", "")).strip()
        if candidate and candidate != _ROOT_MANIFEST_PLACEHOLDER:
            return candidate
    except (OSError, yaml.YAMLError):
        pass  # unreadable, absent, or malformed -- fall through, never raise
    return os.path.basename(os.path.normpath(os.path.abspath(project_dir)))


__all__ = [
    "_AA_API_KEY_VAULT_NAME",
    "_BridgeRuntimeConfig",
    "_DEFAULT_MAX_MESSAGE_CHARS",
    "_ROOT_MANIFEST_PLACEHOLDER",
    "_ROUTER_PLUGIN_NAME",
    "_SessionLifecyclePolicyConfig",
    "_aa_api_key_vault_name",
    "_build_bridge_runtime_config",
    "_build_config",
    "_build_session_lifecycle_policy_config",
    "_populate_config_provider_from_orchestrator",
    "_resolve_config_provider",
    "_resolve_solet_name",
    "_resolve_solet_name_for_memory_tags",
]
