# pyright: reportUnusedFunction=false
"""Shared configuration and identity helpers for managed Codex drivers."""

from __future__ import annotations

import json
import os
import re
import shutil
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .accepted_turn_record import AcceptedTurnRecordMixin
from .runtime_capabilities import (
    GENERATION_WITNESS_CAPABILITY,
    PICKUP_MODEL_CAPABILITY,
    PICKUP_SCHEDULED,
    WITNESS_CHANNEL_ACKNOWLEDGED,
)
from .solet_cli import managed_worker_path
from .tmux_launch_fault import fault_text

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateManagementInterface

    from .session_hosts import AcceptedUserTurn

_CODEX_AGENT_ID = "codex"
CODEX_AUTO_COMPACT_TOKEN_LIMIT = 150_000
_COORDINATION_PLUGIN_PREFIX = "coordination-hooks@"
_DEFAULT_RPC_TIMEOUT_SECONDS = 30.0
_DEFAULT_TMUX_VERIFY_TIMEOUT_SECONDS = 10.0
_DEFAULT_TMUX_POLL_INTERVAL_SECONDS = 0.25
_DEFAULT_TMUX_STABLE_SAMPLES = 3
_MIN_TMUX_VERSION = (3, 3)
_MCP_ROLE_AUTOBIND_ENV = "AGENT_ROLE_AUTOBIND"
_CODEX_PARENT_SESSION_ENV = "CODEX_THREAD_ID"
_CLAUDE_ONLY_ENV_PREFIXES = (
    "ANTHROPIC_",
    "AWS_",
    "CLAUDE_CODE_",
    "CLOUD_ML_",
    "GOOGLE_",
    "VERTEX_",
)
_CLAUDE_ONLY_ENV_NAMES = {
    "CLAUDECODE",
    "FLEET_HEADLESS_PERMISSION_MODE",
    "FLEET_HEADLESS_TOOL_ALLOWLIST",
}
_CLAUDE_PROVIDER_ENV_NAMES = {
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_VERTEX",
}
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_TOML_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
_CODEX_BUSY_STATUS_RE = re.compile(
    r"^[ \t]*\u2022[ \t]+[^\n]*\([^()\n]*\d[^()\n]*esc to interrupt[^()\n]*\)[^\n]*",
    re.MULTILINE,
)
"""The Codex TUI's live busy status line, matched by SHAPE rather than by any
bare word it happens to contain -- live-measured 2026-09-09 against a running
``fleet-lane-cdx-fix-lm-studio-provisioning-2026-09-08-f0f3ca54`` pane
(Codex 0.153.4), which rendered exactly::

    \u2022 Working (12m 07s \u00b7 esc to interrupt) \u00b7 Checking peer inbox before ending turn

The previous check was a tuple of bare substrings, one of which was the word
``Working``. That word is matched anywhere in the visible pane, transcript
prose included, so an IDLE pane whose visible text merely CONTAINED the word
was judged busy forever: measured against this lane's own dispatch brief, the
line ``**Working dir:** ~/Workspace/example`` was enough to make a healthy
idle pane permanently undriveable, silently, while it stayed registered,
heartbeat, and read ``live``. A pane displaying this very module's source was
self-wedging for the same reason. This pattern instead requires the leading
status bullet AND a parenthetical carrying both an elapsed-time digit and the
interrupt hint -- a shape the TUI renders and ordinary prose does not.

Narrowing a busy check is normally the risky direction, so note which way this
one fails. A false BUSY is unrecoverable: the pane can never be driven again.
A false READY is caught one step later and undone -- ``_wait_until_stable``
requires N identical consecutive captures, and a genuinely busy pane's own
ticking elapsed-time counter changes the screen every second, so the insert
raises and ``_rollback_failed_insert`` clears the composer. The asymmetry is
what justifies matching precisely here rather than broadly."""
_CODEX_STARTUP_STATUS_RE = re.compile(
    r"^[ \t]*[\u2022\u00b7]?[ \t]*Starting MCP servers\b[^\n]*",
    re.MULTILINE,
)
"""Codex's pre-prompt startup phase, anchored to its own status line for the
same reason as :data:`_CODEX_BUSY_STATUS_RE`."""
_CODEX_COMPOSER_PROMPT = "› "
_CODEX_IDLE_COMPOSER_PLACEHOLDER = "› Ask Codex to do anything"
"""The empty-composer placeholder line the Codex TUI renders only while idle
and waiting for input -- live-measured 2026-08-23 against a running
``fleet-lane-c-inspect-target-3ab14add`` pane (Codex v0.149.0), captured both
at its first idle turn (banner still visible) and after several turns once
the ``OpenAI Codex (v...)`` startup-banner box had scrolled out of the
visible pane. That banner was the PREVIOUS readiness marker; unlike it, this
placeholder reappears every time the composer goes idle regardless of scroll
position, and was not observed anywhere else in over 900 lines of that pane's
scrollback (no false-positive risk from quoted/transcript text).

Necessary but NOT sufficient on its own -- see
:meth:`_CodexTmuxDriverChannel._wait_until_ready`. Re-measured 2026-09-09
against Codex 0.153.4: this placeholder is rendered whenever the composer is
EMPTY, mid-turn included, so it cannot decide readiness by itself; the
absence of a busy status line is the other half."""


def codex_busy_reason(visible: str) -> str | None:
    """The Codex status line proving the pane is mid-turn, or ``None`` if idle.

    Returns the matched text so callers can say WHY a pane was not driveable
    instead of reporting the same opaque failure for a busy pane and a broken
    one -- the ambiguity that made a healthy, working lane read as a delivery
    failure.
    """
    for pattern in (_CODEX_BUSY_STATUS_RE, _CODEX_STARTUP_STATUS_RE):
        match = pattern.search(visible)
        if match is not None:
            return match.group(0).strip()
    return None


def _toml_string(value: str) -> str:
    """JSON string syntax is valid TOML basic-string syntax for this input."""
    return json.dumps(value)


def _codex_home(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    configured = os.environ.get("CODEX_HOME", "").strip()
    return Path(configured) if configured else Path.home() / ".codex"


def _read_codex_config(config_path: Path) -> dict[str, Any]:
    try:
        with config_path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return data


def _coordination_plugin_enabled(config: Mapping[str, object]) -> bool:
    plugins = config.get("plugins")
    if not isinstance(plugins, Mapping):
        return False
    return any(str(name).startswith(_COORDINATION_PLUGIN_PREFIX) and isinstance(settings, Mapping) and settings.get("enabled") is True for name, settings in plugins.items())


def _mcp_server_config(
    config: Mapping[str, object],
    solet_name: str,
) -> Mapping[str, object] | None:
    servers = config.get("mcp_servers")
    if not isinstance(servers, Mapping):
        return None
    server = servers.get(solet_name)
    return server if isinstance(server, Mapping) else None


def _managed_codex_path(solet_bin: str, codex_bin: str) -> str:
    from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

    # The installed SessionStart hook invokes bare node. Select it from the
    # platform's executable directories before checking what the hook sees.
    node_search = os.pathsep.join(("/usr/bin", "/bin", "/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")))
    approved_node = shutil.which("node", path=node_search)
    if approved_node is None:
        raise HostCannotSpawnError("node_unavailable: install Node in a supported executable directory for Codex SessionStart.")
    try:
        path = managed_worker_path(solet_bin, codex_bin, platform_tools=(approved_node,))
    except ValueError as exc:
        raise HostCannotSpawnError(str(exc)) from exc
    hook_node = shutil.which("node", path=path)
    if hook_node is None:
        raise HostCannotSpawnError("node_unavailable: Codex SessionStart cannot find node on the managed worker PATH.")
    try:
        same_node = os.path.samefile(approved_node, hook_node)
    except OSError as exc:
        raise HostCannotSpawnError(f"node_identity_unverified: cannot compare the approved Node with the one on the managed worker PATH: {fault_text(exc)}") from exc
    if not same_node:
        raise HostCannotSpawnError("node_shadowed_by_earlier_sibling: the managed worker PATH resolves another Node than the approved one.")
    return path


def _identity_env(
    *,
    agent_instance_id: str,
    agent_session_id: str,
    label: str,
    solet_name: str,
    solet_bin: str,
    worker_cli_path: str,
    transport: str,
) -> dict[str, str]:
    env = dict(os.environ)
    # A managed worker is a new logical Codex session, never a continuation of
    # the operator process that happened to launch it.  Claude-only provider
    # and host policy variables are equally outside the Codex runtime contract.
    for key in tuple(env):
        if key == _CODEX_PARENT_SESSION_ENV or key in _CLAUDE_ONLY_ENV_NAMES or key.startswith(_CLAUDE_ONLY_ENV_PREFIXES):
            env.pop(key)
    env.update(
        {
            "SOLET_NAME": solet_name,
            "AGENT_IDENTITY": _CODEX_AGENT_ID,
            "AGENT_INSTANCE_ID": agent_instance_id,
            "AGENT_SESSION_ID": agent_session_id,
            "AGENT_SESSION_LABEL": label,
            "FLEET_TRANSPORT": transport,
            "AGENT_WAKE_CLI": solet_bin,
            "PATH": worker_cli_path,
        },
    )
    # role_name is intentionally absent.  spawn_session.role_name authorizes
    # a later claim; it does not itself bind a role or grant AGENT_ROLE.
    env.pop("AGENT_ROLE", None)
    return env


def _parent_runtime_env_names_to_unset() -> list[str]:
    """Names that a pre-existing tmux server must not leak into Codex."""
    inherited = {key for key in os.environ if key in _CLAUDE_ONLY_ENV_NAMES or key.startswith(_CLAUDE_ONLY_ENV_PREFIXES)}
    inherited.update(_CLAUDE_PROVIDER_ENV_NAMES)
    inherited.update({_CODEX_PARENT_SESSION_ENV, "AGENT_ROLE"})
    return sorted(inherited)


def _without_parent_runtime_env(argv: list[str]) -> list[str]:
    command = ["env"]
    for key in _parent_runtime_env_names_to_unset():
        command += ["-u", key]
    return [*command, *argv]


def _codex_config_overrides(
    *,
    config: Mapping[str, object],
    solet_name: str,
    transport: str,
    agent_instance_id: str,
    agent_session_id: str,
    label: str,
    solet_bin: str,
    worker_cli_path: str,
) -> list[str]:
    """Return Codex-native ``-c`` overrides and disable account-level Apps."""
    overrides = [
        "features.apps=false",
        f"model_auto_compact_token_limit={CODEX_AUTO_COMPACT_TOKEN_LIMIT}",
        f"shell_environment_policy.set.PATH={_toml_string(worker_cli_path)}",
    ]
    server = _mcp_server_config(config, solet_name)
    if server is None:
        return overrides
    prefix = f"mcp_servers.{solet_name}"
    if transport == "watch":
        return [*overrides, f"{prefix}.enabled=false"]
    identity = {
        "SOLET_NAME": solet_name,
        "AGENT_IDENTITY": _CODEX_AGENT_ID,
        "AGENT_INSTANCE_ID": agent_instance_id,
        "AGENT_SESSION_ID": agent_session_id,
        "AGENT_SESSION_LABEL": label,
        "AGENT_WAKE_CLI": solet_bin,
        "FLEET_TRANSPORT": transport,
        # A managed-session lane label is cosmetic.  Role ownership remains a
        # model-initiated peer_claim_role action after the bootstrap turn.
        _MCP_ROLE_AUTOBIND_ENV: "0",
    }
    overrides.append(f"{prefix}.enabled=true")
    overrides.extend(f"{prefix}.env.{key}={_toml_string(value)}" for key, value in identity.items())
    return overrides


def _refuse_claude_provider_overlay(spec: Mapping[str, object]) -> None:
    from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

    if str(spec.get("provider") or "").strip() or spec.get("provider_env"):
        raise HostCannotSpawnError(
            "provider_unsupported_for_runtime: agent_runtime='codex' does not accept Claude provider selection or provider_env overlays; omit provider, or add a separately reviewed Codex-native provider contract.",
        )


def _command_succeeded(result: object) -> bool:
    return int(getattr(result, "returncode", 1)) == 0


def codex_sessions_root() -> Path:
    """The service user's read-only Codex rollout tree."""
    home = Path.home()
    if not home.is_absolute():
        raise RuntimeError("The service user's home directory is unavailable")
    return home / ".codex" / "sessions"


def codex_transcript(workspace: str, launched_at: datetime) -> Path | None:
    from .codex_window_ingest import find_rollout  # noqa: PLC0415 -- it imports the host registry

    result = find_rollout(codex_sessions_root(), workspace, launched_at, launched_at.astimezone().date())
    if result == "rollout_ambiguous":
        raise RuntimeError("ambiguous Codex rollouts")
    return result if isinstance(result, Path) else None


def _turn(row: dict[str, Any], sequence: int, instance: str) -> AcceptedUserTurn | None:
    from .session_hosts import AcceptedUserTurn  # noqa: PLC0415 -- session_hosts builds these drivers

    payload = row.get("payload", {})
    if not (row.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "user"):
        return None
    content = payload.get("content")
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "input_text" and isinstance(content[0].get("text"), str):
        return AcceptedUserTurn(payload["id"], sequence, content[0]["text"].encode("utf-8"), instance)
    return None


def codex_turns(rows: Iterable[dict[str, Any]], instance: str) -> Iterator[AcceptedUserTurn]:
    """The user turns after a turn context: earlier rows are Codex's own preamble."""
    context = False
    for sequence, row in enumerate(rows, start=1):
        if row.get("type") == "turn_context":
            context = True
        turn = _turn(row, sequence, instance) if context else None
        if turn is not None:
            yield turn


def codex_runtime_capabilities() -> dict[str, object]:
    """What the Codex runtime declares to shared code, whatever host runs it."""
    return {PICKUP_MODEL_CAPABILITY: PICKUP_SCHEDULED, GENERATION_WITNESS_CAPABILITY: WITNESS_CHANNEL_ACKNOWLEDGED}


class CodexRuntimeMixin(AcceptedTurnRecordMixin):
    """The behaviour both Codex drivers share."""

    transcript_locator = staticmethod(codex_transcript)
    turn_reader = staticmethod(codex_turns)

    def record_ended_window(self, state: StateManagementInterface, row: Mapping[str, object], now: datetime) -> str | None:
        from .codex_window_ingest import record_ended_codex_window  # noqa: PLC0415 -- it imports the host registry

        return record_ended_codex_window(state, row, codex_sessions_root(), now)
