"""Fleet session-management Phase B, D1 (§5) — the ``headless`` HostDriver:
the universal-floor driver, hardening WS-6's ``drive_session.py``/
``driven_sessions.py`` prior art (``workbench/2026-07-31_ws6_equality_gate/``)
into production code. Spawns a real Claude Code process over stream-json
stdin/stdout (the same handle §5 calls the ``DriverChannel`` for
clear/compact — AMEND 5b, a separately-land-able later step; this module only
returns the raw ``Popen`` where a channel exists, it does not yet implement
send/turn semantics).

EPHEMERAL BY DESIGN, NOT PERSISTED (mirrors
``macos_coding_agent_session_plugin.bridge_tracker``'s proven "no persistence
across plugin restarts" posture): the ``host_ref -> Popen`` map lives in this
driver INSTANCE's memory only. A solet restart loses that map even
though the OS process may survive as an orphan (``start_new_session=True``
detaches it from the parent's process group on purpose — see ``shutdown()``).
So ``driver_channel()`` correctly returns ``None`` for any host_ref this
process's memory doesn't recognize; ``alive()`` still answers correctly
post-restart via a bare ``kill -0`` probe, since that needs no memory at all.

PERMISSION MODE IS A GOVERNANCE RULING, NOT THIS MODULE'S CALL:
``claude_launcher.template``'s invariant forbids
``--dangerously-skip-permissions`` for operator sessions ("your tool-approval
flow is the safety boundary between the agent and your machine"). An
unattended headless worker has no human to approve prompts, so *some*
permission posture is required to spawn at all — but which one is an
operator/governance decision this module does not make unilaterally. It reads
``FLEET_HEADLESS_PERMISSION_MODE``; unset -> :meth:`verify_config` returns a
remedy and :meth:`spawn` refuses (fail-closed, the same posture
``host_mechanism_missing`` already uses elsewhere in this package).

SWAP-MORTAL BY CONSTRUCTION (D2 live-acceptance evidence, 2026-08-04 13:07Z,
pid 96001): a headless worker is killed on every platform stop/restart,
including a blue-green deploy swap — ``shutdown()`` (below) is wired into
``plugin.py.stop_services`` and SIGTERM-then-SIGKILLs every tracked worker
unconditionally when the quiescing side stops. This is independent of the
``start_new_session=True`` process-group detachment noted above (that only
changes signal delivery for things like a closed terminal, not this plugin's
own explicit shutdown call) and independent of stdin/EOF behavior. Contrast:
a ``tmux``-hosted worker (``tmux_adapter.py``) is swap-durable BY
CONSTRUCTION — its PTY belongs to the independent tmux daemon, not to this
plugin process, so nothing on the platform's stop/swap path touches it.
Prefer the tmux driver for any lane-scoped worker that must survive a
deploy; a live headless worker at swap time needs an explicit quiesce-or-
accept decision recorded in the deploy reason.

IDENTITY WIRING (verified against the real registration flow, not assumed):
``mcp_bridge/__main__.py`` (the MCP bridge subprocess Claude Code's own
``--mcp-config`` attach spawns as its child) already honors an injected
``AGENT_INSTANCE_ID`` env var "so a managed spawner ... keeps a STABLE
agent_instance_id" (v10 Control #2.D) — exactly this driver's case. Passing
the ledger's ``agent_instance_id`` through env is what lets
``backfill_registration`` (``session_lifecycle_store.py``) find the right
``managed_session`` row on first registration; without it the child would
mint its own id and the registration hook would silently miss on every real
spawn. ``AGENT_SESSION_ID`` is minted exactly ONCE, here (never re-derived
elsewhere — two evaluations of an identity expression is two identities, per
standing platform lesson).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, cast

from .accepted_turn_record import launch_time, record_launch
from .claude_hook_commands import optional_hook_command
from .claude_runtime import CLAUDE_RUNTIME_CAPABILITIES, ClaudeRuntimeMixin
from .coordination_receipt import (
    DEVELOPMENT_CHECKOUT_HINT,
    INSTALLED_SOLET_HINT,
    declared_receipt_path,
    receipt_finding,
)
from .host_end_notice import notify_on_exit
from .local_cli.job_done import job_done_hook
from .schema import CAPTURE_SOURCE_INIT_EVENT
from .session_workspace import resolve_workspace
from .solet_cli import (
    WakeCliResolver,
    managed_worker_path,
    watch_sidecar_argv,
)
from .tmux_launch_fault import fault_text
from .worker_hook_plugin import WorkerHookPlugin, loaded_worker_hook_plugin, worker_hook_paths, worker_settings

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

logger = logging.getLogger(__name__)

_ENV_PERMISSION_MODE = "FLEET_HEADLESS_PERMISSION_MODE"
DEFAULT_TERMINATE_GRACE_SECONDS = 10.0


def _resolve_default_cwd() -> Path:
    """The git-checkout root a spawned headless worker operates in.

    Prefers ``APP_HOME``'s parent (the shared ``<clone>/profile`` every
    colour is launched with -- ``cli.py`` bakes ``--app-home`` into the env
    var) over a bare ``Path.cwd()``: the running solet process's own OS
    working directory has no guaranteed relationship to the checkout at all
    (observed live: a deployed colour's cwd was ``~/.ananta/runtime``, a pure
    state/spool directory with no ``.mcp.json`` or source in it). Mirrors
    ``seed_factory_plugin.assemble.resolve_default_repo_root`` /
    ``macos_self_deployment_plugin``'s ``_resolve_project_root_for_autostart``
    -- same validated pattern, duplicated rather than cross-imported (adapted
    binding, shared contract, not a plugin-to-plugin dependency, same
    rationale as ``_pid_alive`` above). Falls back to ``Path.cwd()`` when
    ``APP_HOME`` is unset or its parent is not a git checkout (the unit-test /
    standalone-driver context, which passes an explicit ``cwd`` anyway)."""
    app_home = os.environ.get("APP_HOME", "").strip()
    if app_home:
        candidate = Path(app_home).resolve().parent
        if (candidate / ".git").exists() and (candidate / "ananta").is_dir():
            return candidate
    return Path.cwd()


def _resolve_spawn_transport(spec: Mapping[str, object], floor: str) -> str:
    """Prefer the policy-resolved spawn value, then the driver floor."""
    return str(spec.get("transport") or "") or floor or "watch"


# R4 Package C (2026-08-10): a born clone ships NO ".claude/hooks/" at all
# (that directory is this dev checkout's own, never in seed_manifest.yaml's
# copy: allowlist) -- but both spawn adapters previously built every worker
# hook path as a bare ``self._cwd / ".claude" / "hooks" / <file>`` with no
# existence check. On a born clone this generated a ``--settings`` blob
# whose PreToolUse hook referenced a nonexistent file; Claude Code's own
# hook contract makes a `python3 <missing file>` PreToolUse failure a
# BLOCKING error (exit 2, non-hook-related), so every spawned worker's
# every tool call was blocked from its first turn. This ladder closes that
# gap: rung 2 is the shipped fallback every clone DOES carry.
_WORKER_INJECTED_HOOK_FILENAMES: tuple[str, ...] = (
    "headless_tool_allowlist_gate.py",
    "capture_session_mapping.py",
    "rotation_due_watch.py",
    "wake_waiter.py",
    "session_start_context.py",
    "step_zero_reminder.py",
)
_PLUGIN_HOOKS_DIR_RELATIVE = Path(
    "plugins/github_midwife_plugin/claude_plugin/coordination-hooks/hooks",
)

# W4A item 2 (#8 §43.1) — the managed-policy preflight.
#
# An org-managed Claude Code policy carrying ``hooks`` inside
# ``strictPluginOnlyCustomization`` strips hooks from every NON-PLUGIN source,
# which includes the ``--settings`` blob this driver (and the tmux driver)
# uses to inject worker hooks. The adopter's own isolation test established
# that; we did not infer it from the flag's name.
#
# EVIDENCE GRADES, kept explicit because they differ and the difference
# matters if this ever mis-fires:
#  * The REMOTE path is MEASURED on an affected machine: a managed policy can be
#    pulled remotely to ~/.claude/remote-settings.json, and on such a machine the
#    system path DOES NOT EXIST at all. Searching only the system locations
#    therefore reports "no managed policy in force" on exactly the deployments
#    where one IS in force — a silent fail-open. Listed FIRST because it is the
#    only location a policy has actually been observed at in the field.
#  * The macOS system path is the originally-reported location.
#  * The Linux and Windows paths are Claude Code's documented siblings for the
#    same file. They are NOT adopter-evidenced, and there is no such file on
#    this machine to check any of them against — which is exactly why the
#    reader below is driven by a FIXTURE in the smokes rather than by a live
#    probe. An absent-file probe verifies nothing about the populated case.
_MANAGED_SETTINGS_PATHS: tuple[Path, ...] = (
    Path.home() / ".claude" / "remote-settings.json",
    Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
    Path("/etc/claude-code/managed-settings.json"),
    Path("C:/ProgramData/ClaudeCode/managed-settings.json"),
)
_STRICT_PLUGIN_ONLY_KEY = "strictPluginOnlyCustomization"
_STRICT_PLUGIN_ONLY_HOOKS = "hooks"
# §45.1 (#17, 2026-08-17) — THE SECOND KEY IN THE SAME PARSED OBJECT.
#
# ``allowManagedPermissionRulesOnly: true`` makes Claude Code honour only the
# permission rules written inside the managed settings file itself: user- and
# project-level allow/ask/deny rules do not apply AT ALL, in every permission
# mode. Every ``permissions.deny`` this repository ships is therefore dropped
# before permission evaluation on such a host, with no local signal — the
# denies simply never participate. The adopter established this against Claude
# Code's own permissions documentation rather than inferring it, and ruled out
# the stale-session hypothesis (permission settings reload live in-session, so
# it reproduces identically in a brand-new session).
#
# This key was ALREADY in the dict the reader below parses for §43.1. The
# detector we built in response to that report was one sibling key short of
# detecting this one; adding it here, rather than in a new reader, is the
# point.
_ALLOW_MANAGED_PERMISSION_RULES_ONLY_KEY = "allowManagedPermissionRulesOnly"
# Single source of truth for the deny list this driver's ``--settings`` blob
# emits, so the inert-permissions warning below can never name a different set
# of tools than the one actually denied.
_HEADLESS_DENIED_TOOLS: tuple[str, ...] = ("Agent", "Task")


def _iter_managed_policies(
    paths: tuple[Path, ...],
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Every readable managed policy in ``paths``, parsed, in search order.

    FAILS OPEN on an unreadable or malformed file, loudly. Refusing every
    spawn because a policy file could not be parsed would be a worse failure
    than the ones this guards, and it would be a refusal we cannot actually
    justify — an unparseable file is not evidence that anything was stripped.
    The registration watchdog (``session_sweep``) is the backstop that catches
    the hooks consequence whatever the cause, so these narrow provers do not
    need to guess.

    Shared by both provers below so the two can never disagree about which
    files are in force, in what order, or how a bad one is handled.
    """
    for path in paths:
        try:
            if not path.is_file():
                continue
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning(
                "managed-settings preflight: %s exists but could not be read or parsed (%s) — proceeding WITHOUT these checks (an unparseable policy file is not evidence that anything is stripped)",
                path.name,
                fault_text(exc),
            )
            continue
        if not isinstance(raw, dict):
            continue
        yield path, raw


def _managed_policy_strips_hooks(paths: tuple[Path, ...]) -> Path | None:
    """The first policy file that declares hooks plugin-only, or ``None``."""
    for path, raw in _iter_managed_policies(paths):
        strict = raw.get(_STRICT_PLUGIN_ONLY_KEY)
        if isinstance(strict, list) and _STRICT_PLUGIN_ONLY_HOOKS in strict:
            return path
    return None


def _managed_policy_voids_permission_rules(paths: tuple[Path, ...]) -> Path | None:
    """The first policy file that switches off non-managed permission rules.

    Matches ``True`` and nothing else. The flag is documented as a boolean, so
    a truthy non-boolean (``"false"``, ``1``, ``[]``) is not evidence that the
    organisation set it — and guessing at a shape upstream does not define is
    exactly the silent fallback this repository forbids. Note ``1 == True`` in
    Python, so this comparison must stay an identity check.
    """
    for path, raw in _iter_managed_policies(paths):
        if raw.get(_ALLOW_MANAGED_PERMISSION_RULES_ONLY_KEY) is True:
            return path
    return None


def _permission_state_report(
    denied_tools: tuple[str, ...],
    *,
    denies_key: str,
) -> dict[str, object]:
    """The §45.1 permission-state keys both drivers' capability reports carry.

    Module-level and shared: the two reports must answer the same question the
    same way, and both driver classes sit within a handful of lines of the
    god-class LOC ceiling, so this cannot live in either class body.

    Live-probed rather than cached. A managed policy can be pulled remotely at
    any time, so a value resolved once at construction would go stale in
    exactly the direction that reports a lost guardrail as still present.
    """
    inert_policy = _managed_policy_voids_permission_rules(_MANAGED_SETTINGS_PATHS)
    return {
        denies_key: list(denied_tools),
        "permission_denies_operative": inert_policy is None,
        "permission_policy_path": str(inert_policy) if inert_policy else None,
    }


def _headless_capability_report() -> dict[str, object]:
    """Pure function over module constants, no ``self`` needed — module-level
    for the same god-class-ceiling reason ``_tmux_hook_settings_json`` is."""
    return {
        "host": "headless",
        "topology": "subprocess",
        "inspectable_via": ["transcript"],
        "attach_hint": "driver process holds the stdin/stdout stream-json channel",
        **_permission_state_report(_HEADLESS_DENIED_TOOLS, denies_key="permission_denies"),
    }


def _warn_permission_denies_inert(
    paths: tuple[Path, ...],
    *,
    agent_instance_id: str,
    host: str,
    denied_tools: tuple[str, ...],
) -> Path | None:
    """Loud notice that this host drops the driver's ``permissions.deny``.

    WARN, NOT REFUSE — deliberately the OPPOSITE posture from
    :func:`_managed_policy_remedy`, and the discriminator is whether the
    spawn's own contract survives.

    A hooks-stripped worker never registers, never heartbeats and is
    unaddressable by role: the spawn produces nothing usable and leaves a
    ledger row that looks live. Refusing costs the operator a worker they were
    never going to get.

    A permissions-inert worker registers, heartbeats, answers by role and does
    its work. What it loses is a hygiene guardrail — and a deny that a local
    policy can switch off was never a boundary, so this earns no security
    credit and must not be described as one. The finding is the SILENCE.
    Refusing here would trade the entire fleet capability for a guardrail that
    was never load-bearing, on a machine whose managed policy the operator has
    no authority to change; a refusal with no reachable remedy is a wall, not a
    gate. Enforcement of this repository's Agent/Task prohibition also degrades
    from two layers to one, not to zero: the instruction layer (``CLAUDE.md``,
    and ``CLAUDE.md.template`` for adopters) still carries it.

    There is deliberately NO acknowledgement flag matching
    ``degraded_hooks_acknowledged``. That flag works because accepting
    hooks-degraded operation is a real choice an operator can make once and
    mean. Here there is no fix available to the operator at all, so an opt-in
    every spawn on the affected machine must always pass is ceremony that
    stops carrying information within a day.

    ``denied_tools`` is the calling host's OWN list because the two differ: the
    tmux driver denies ``AskUserQuestion`` as well, and the headless driver
    does not (its stream-json mode never enumerates that tool, so the deny
    would be inert there for an unrelated reason).
    """
    policy_path = _managed_policy_voids_permission_rules(paths)
    if policy_path is None:
        return None
    denied = ", ".join(denied_tools)
    logger.warning(
        "PERMISSION DENIES INERT: the managed Claude Code policy at %s sets "
        "%s=true, under which user- and project-level allow/ask/deny rules do "
        "not apply at all — only rules inside the managed file itself are "
        "honoured. The %s driver's --settings deny of [%s] is therefore dropped "
        "before permission evaluation for %s, and Claude Code emits no signal "
        "of its own when this happens. The spawn PROCEEDS: this worker still "
        "registers, heartbeats and is addressable, and permissions.deny is a "
        "hygiene guardrail rather than a security control. What is lost is "
        "config-layer enforcement of this repository's Agent/Task prohibition; "
        "the instruction layer still carries it. The only place a deny is "
        "honoured on this host is the managed file's own permissions.deny — "
        "adding [%s] there is the fix, and it belongs to whoever administers "
        "that file.",
        policy_path.name,
        _ALLOW_MANAGED_PERMISSION_RULES_ONLY_KEY,
        host,
        denied,
        agent_instance_id,
        denied,
    )
    return policy_path


def _claude_bin_remedy(claude_bin: str) -> str | None:
    if claude_bin and os.access(claude_bin, os.X_OK):
        return None
    return "no executable 'claude' binary found (checked PATH via shutil.which, then the configured claude_bin) — install Claude Code or pass claude_bin explicitly."


def _solet_name_remedy(solet_name: str) -> str | None:
    if solet_name:
        return None
    return "SOLET_NAME is not set — the spawned process cannot discover its bridge port without it."


def _permission_mode_remedy(resolved_permission_mode: str) -> str | None:
    if resolved_permission_mode:
        return None
    return f"no permission mode configured (neither a per-spawn override nor {_ENV_PERMISSION_MODE} is set) — an unattended headless worker needs an explicit operator-ruled posture; this driver never defaults to bypass."


def _mcp_config_remedy(resolved_transport: str, mcp_config_path: Path) -> str | None:
    if resolved_transport != "mcp" or mcp_config_path.exists():
        return None
    return (
        "no MCP config found at the configured mcp_config_path — required because "
        "the resolved transport is 'mcp' (a real MCP bridge config must "
        "exist and is passed verbatim to --mcp-config); 'watch' transport "
        "spawns with an inline empty MCP config and never reads this file, "
        "so switching FLEET_SESSION_HOST/transport to 'watch' (the shipped "
        "default) also satisfies this remedy without creating the file."
    )


def _managed_policy_remedy(
    managed_settings_paths: tuple[Path, ...] | None,
    *,
    degraded_hooks_acknowledged: bool,
    claude_bin: str,
    solet_name: str,
) -> str | None:
    """W4A item 2: an attributable refusal, matching this module's own
    :class:`WorkerHookResolutionError` precedent — a spawn we can PROVE will
    come up deaf is refused by name at config time rather than discovered
    later from a row that never leaves ``spawning``."""
    if degraded_hooks_acknowledged:
        return None
    policy_path = _managed_policy_strips_hooks(
        managed_settings_paths if managed_settings_paths is not None else _MANAGED_SETTINGS_PATHS,
    )
    if policy_path is None or loaded_worker_hook_plugin(claude_bin, solet_name) is not None:
        return None
    return _hooks_stripped_refusal(policy_path, solet_name)


def _hooks_stripped_refusal(policy_path: Path, solet_name: str) -> str:
    """The one refusal of a start whose hooks the policy strips and no plugin carries."""
    return (
        f"the managed Claude Code policy file {policy_path.name} lists "
        f"{_STRICT_PLUGIN_ONLY_HOOKS!r} in {_STRICT_PLUGIN_ONLY_KEY}, which "
        "strips hooks from every non-plugin source — including the "
        "--settings blob this driver injects the worker's hooks through. "
        "A worker spawned here would answer turns while running NONE of "
        "its hooks: it would never register, never heartbeat, and never "
        "capture its session mapping. The coordination-hooks plugin carries "
        "the same hooks and runs under this policy, but Claude does not load "
        "it here: install and enable "
        f"coordination-hooks@{solet_name.replace('_', '-')}, or a copy from a "
        "marketplace your company allows, and look at `claude plugin list`. To "
        "spawn anyway, set degraded_hooks_acknowledged on the spawn — it "
        "is recorded on the ledger row, so running degraded stays a "
        "stated choice rather than a later discovery."
    )


def worker_hook_plugin_under_policy(claude_bin: str, solet_name: str, *, degraded_hooks_acknowledged: bool) -> WorkerHookPlugin | None:
    """The plugin copy that carries the worker's hooks where a policy strips the injected ones.

    This look, not the check before the start, decides: with no copy and no
    acknowledgement it refuses the start.
    """
    from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

    policy_path = _managed_policy_strips_hooks(_MANAGED_SETTINGS_PATHS)
    if policy_path is None:
        return None
    plugin = loaded_worker_hook_plugin(claude_bin, solet_name)
    if plugin is not None:
        logger.warning("a managed policy allows only plugin hooks: this worker runs its hooks from %s; ends_when_done has no plugin hook, so end such a worker yourself", plugin.selector)
    elif not degraded_hooks_acknowledged:
        raise HostCannotSpawnError(_hooks_stripped_refusal(policy_path, solet_name))
    return plugin


def _resolve_local_label(spec: Mapping[str, object], *, agent_instance_id: str) -> str:
    """W6 (#13 §44.3): the name the worker answers to on its own machine.

    ``spawn_session`` resolves ``local_name`` (the caller's name, else its
    label) and passes it down; a caller that sends no ``local_name`` is named
    by the spec's ``label``, else by the instance id.
    Shared by BOTH host drivers so the two can never disagree about what a
    worker is called — the tmux driver imports it from here.
    """
    return str(spec.get("local_name") or "") or str(spec.get("label") or "") or agent_instance_id


def _announce_managed_policy(
    degraded_ok: bool,
    hook_plugin: WorkerHookPlugin | None,
    *,
    agent_instance_id: str,
    host: str,
    denied_tools: tuple[str, ...],
) -> WorkerHookPlugin | None:
    """Both spawn-time managed-policy announcements, in one call; hands ``hook_plugin`` back.

    Shared by both host drivers so neither can grow one announcement and not
    the other, and module-level because both driver classes are within a few
    lines of the god-class ceiling.
    """
    _log_degraded_spawn(degraded_ok and hook_plugin is None, agent_instance_id=agent_instance_id)
    _warn_permission_denies_inert(
        _MANAGED_SETTINGS_PATHS,
        agent_instance_id=agent_instance_id,
        host=host,
        denied_tools=denied_tools,
    )
    return hook_plugin


def _log_degraded_spawn(degraded_ok: bool, *, agent_instance_id: str) -> None:
    """W4A item 3: proceeding is allowed, silence is not. The ledger records
    the acknowledgement; this is the same fact in the log, so the choice is
    legible from either surface."""
    if not degraded_ok or _managed_policy_strips_hooks(_MANAGED_SETTINGS_PATHS) is None:
        return
    logger.warning(
        "DEGRADED SPAWN: %s is being spawned with degraded_hooks_acknowledged set, onto a host whose managed policy strips non-plugin hooks. This worker will run NONE of its injected hooks — it will not register, heartbeat, or capture its session mapping. This was an explicit choice.",
        agent_instance_id,
    )


class WorkerHookResolutionError(RuntimeError):
    """Raised when a worker-injected hook file resolves at neither rung of
    :func:`_resolve_worker_hook_paths` -- fail loud at spawn time rather
    than emit generated ``--settings`` pointing at a nonexistent path."""


def _resolve_worker_hook_path(repo_root: Path, filename: str) -> Path:
    """Prefer checkout then shipped plugin; missing optional hooks warn.

    Keep an intended checkout path for the inline missing-target boundary.
    Security guards retain the existing required-file refusal.
    """
    rung1 = repo_root / ".claude" / "hooks" / filename
    if rung1.is_file():
        return rung1
    rung2 = repo_root / _PLUGIN_HOOKS_DIR_RELATIVE / filename
    if rung2.is_file():
        return rung2
    if filename not in {"headless_tool_allowlist_gate.py", "lane_write_boundary.py", "remote_control_guard.py"}:
        logger.warning("Optional worker hook %r missing at both rungs; inline hook will advise and skip", filename)
        return rung1
    raise WorkerHookResolutionError(
        f"required worker hook {filename!r} resolves at neither rung probed: the origin checkout nor the shipped plugin fallback. Refusing to emit spawn settings pointing at a nonexistent path.",
    )


def _resolve_worker_hook_paths(repo_root: Path) -> dict[str, Path]:
    """Keep every mapping key; only an unresolved security guard refuses."""
    return {name: _resolve_worker_hook_path(repo_root, name) for name in _WORKER_INJECTED_HOOK_FILENAMES}


def _resolve_worker_hook_paths_for_spawn(repo_root: Path) -> dict[str, Path]:
    """Resolve the complete hook set or preserve spawn's public error type."""
    from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

    try:
        return _resolve_worker_hook_paths(repo_root)
    except WorkerHookResolutionError as exc:
        raise HostCannotSpawnError(str(exc)) from exc


def _resolve_session_mapping_spool_dir() -> Path | None:
    """The T1 usage-capture SessionStart hook's spool dir (ruling
    2026-08-05, Q1(a)) -- computed platform-side from ``APP_HOME`` directly
    (never derived in the hook, which stays dumb and host-agnostic), under
    ``APP_HOME``'s data dir like every other platform spool (``profile/data/
    {blobs,logs,plugin_data}``). Read from ``APP_HOME`` rather than
    ``self._cwd``: a caller overriding ``cwd`` (tests, standalone contexts)
    must not silently redirect the spool onto an unrelated path. ``None``
    when ``APP_HOME`` is unset -- the caller omits the env var entirely
    rather than exporting an empty/bogus path (mirrors the ``allowed_tools``
    conditional-export contract just above)."""
    app_home = os.environ.get("APP_HOME", "").strip()
    if not app_home:
        return None
    return Path(app_home) / "data" / "session_claude_mapping_spool"


def _resolve_coordination_receipt_path(solet_name: str, reporter: Path) -> Path | None:
    """The owner receipt, declared from APP_HOME (see ``coordination_receipt``).

    A receipt the hooks will refuse is still declared -- they then name the
    exact reason -- but never silently: the refusal reaches only a hook's
    stderr, so the spawn is where it is said out loud (2026-10-02,
    unt_c9c98375). ``reporter`` is the designated gauge hook the session runs."""
    finding = receipt_finding(solet_name, reporter)
    receipt = declared_receipt_path()
    if finding is not None and receipt is not None:
        # The finding holds paths and the guard's own text: log only our words.
        state = "missing" if not receipt.is_file() else "drifted" if "drifted" in finding else "not accepted"
        remedy = INSTALLED_SOLET_HINT if finding.endswith(INSTALLED_SOLET_HINT) else DEVELOPMENT_CHECKOUT_HINT
        logger.warning(
            "COORDINATION RECEIPT REFUSED: the receipt is %s, so managed sessions' wake and context-gauge hooks will refuse ownership and do nothing. %s",
            state,
            remedy,
        )
    return receipt


def _add_coordination_receipt_env(env: dict[str, str], solet_name: str, reporter: Path) -> None:
    receipt_path = _resolve_coordination_receipt_path(solet_name, reporter)
    if receipt_path is not None:
        env["AGENT_COORDINATION_RECEIPT_PATH"] = str(receipt_path)


# Worker wiring is reserved even when the corresponding feature is unarmed.
_MANAGED_WORKER_ENV = frozenset(
    {
        "SOLET_NAME",
        "AGENT_IDENTITY",
        "AGENT_INSTANCE_ID",
        "AGENT_SESSION_ID",
        "AGENT_SESSION_LABEL",
        "AGENT_CONTEXT_GAUGE_REPORTER_PATH",
        "AGENT_WAKE_CLI",
        "PATH",
        "PYTHONPATH",
        "FLEET_TRANSPORT",
        "FLEET_HEADLESS_TOOL_ALLOWLIST",
        "ANANTA_SESSION_MAPPING_SPOOL_DIR",
        "AGENT_COORDINATION_RECEIPT_PATH",
    }
)


def _validate_provider_entry(key: object, value: object) -> tuple[str, str]:
    from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

    if not isinstance(key, str) or not key or "=" in key or "\0" in key:
        raise HostCannotSpawnError("provider_env contains an invalid environment name.")
    if not isinstance(value, str) or "\0" in value:
        raise HostCannotSpawnError("provider_env contains an invalid environment value.")
    try:
        os.fsencode(key)
        os.fsencode(value)
    except UnicodeError:
        raise HostCannotSpawnError("provider_env contains an unencodable environment entry.") from None
    return key, value


def _worker_provider_env(spec: Mapping[str, object], baseline: dict[str, str]) -> dict[str, str]:
    from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

    overlay = spec.get("provider_env", {})
    if not isinstance(overlay, Mapping):
        raise HostCannotSpawnError("spawn spec 'provider_env' must be a mapping of environment variables.")
    if not overlay:
        return baseline
    entries = cast("Mapping[object, object]", overlay)
    selection = dict(_validate_provider_entry(key, value) for key, value in entries.items())
    collisions = sorted(_MANAGED_WORKER_ENV.intersection(selection))
    if collisions:
        raise HostCannotSpawnError(
            f"provider_env keys {collisions} name managed worker variables; the overlay may select a provider but may not override worker wiring.",
        )
    return baseline | selection


def _coerce_allowed_tools(spec: Mapping[str, object]) -> tuple[str, ...]:
    """The spawn spec's ``allowed_tools`` (§6 ruling), tolerant of a missing
    or wrong-shaped value — split out of :meth:`HeadlessHostDriver.spawn`
    to keep it under the radon cc threshold."""
    raw = spec.get("allowed_tools") or ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(t) for t in raw)
    return ()


def _pid_alive(pid: int) -> bool:
    """``kill -0`` probe — mirrors
    ``macos_coding_agent_session_plugin.bridge_tracker``'s proven pattern.
    Duplicated rather than cross-imported: adapted binding, shared contract,
    not a plugin-to-plugin dependency (same idiom as ``ClaudeSession`` vs
    ``CodexSession`` in the WS-6 prior art)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _drain_pipe(pipe: Any) -> None:
    """Read+discard a pipe in a background thread so a chatty child's stdout
    or stderr never deadlocks the process on a full OS pipe buffer (PIPE
    without a reader is a classic subprocess hang) — diagnostics are not
    captured in v1, only the safety property."""
    if pipe is None:
        return

    def _drain() -> None:
        try:
            for _ in pipe:
                pass
        except (OSError, ValueError):
            return

    threading.Thread(target=_drain, daemon=True).start()


def _write_init_event_spool_file(*, agent_instance_id: str, claude_session_id: str) -> None:
    """T1 usage-capture lane, slice D (ruling addendum 2026-08-05) -- the
    driver's OWN independent observation of this spawn's Claude session_id,
    written to the SAME file-per-firing spool the SessionStart hook uses
    (same filename shape, so the ingestion verb's existing generic loop
    picks it up with no changes). ``CAPTURE_SOURCE_INIT_EVENT`` keeps this
    witness distinguishable from the hook's own rows -- the drain path
    pairs it ONLY against ``hook:startup`` rows, never merging the two.
    Non-fatal: a missing spool dir (APP_HOME unset) or a write failure is
    logged and swallowed, mirroring the hook's own warn-and-continue
    contract -- a capture failure must never affect the spawned process."""
    spool_dir = _resolve_session_mapping_spool_dir()
    if spool_dir is None:
        return
    captured_at = datetime.now(UTC).isoformat()
    record = {
        "agent_instance_id": agent_instance_id,
        "claude_session_id": claude_session_id,
        "captured_at": captured_at,
        "capture_source": CAPTURE_SOURCE_INIT_EVENT,
    }
    try:
        spool_dir.mkdir(parents=True, exist_ok=True)
        file_name = f"{captured_at}__{agent_instance_id}__{claude_session_id}.json"
        (spool_dir / file_name).write_text(json.dumps(record))
    except OSError as exc:
        logger.warning(
            "init-event spool write failed for agent_instance_id=%s: %s",
            agent_instance_id,
            fault_text(exc),
        )


def _maybe_capture_init_event(line: str, *, agent_instance_id: str) -> bool:
    """Returns True once a well-formed stream-json init event line has been
    seen (whether or not the spool write itself succeeded) -- a real init
    event fires exactly once per spawn (MEASURED shape, scratch probe
    2026-08-05: ``{"type":"system","subtype":"init",...,"session_id":...}``
    as line 1 of stdout), so the caller stops trying on later lines either
    way. A line that fails to parse or doesn't match the init shape
    returns False -- keep scanning (defensive; the protocol guarantees line
    1, but never assume silently)."""
    try:
        event = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return False
    if not (isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") == "init"):
        return False
    claude_session_id = str(event.get("session_id") or "")
    if claude_session_id:
        _write_init_event_spool_file(
            agent_instance_id=agent_instance_id,
            claude_session_id=claude_session_id,
        )
    return True


def _drain_stdout_with_init_capture(pipe: Any, *, agent_instance_id: str) -> None:
    """The stdout-never-read fix's continuous drain (the safety property),
    PLUS the slice-D init-event cross-check capture as a free side effect
    of a drain this fix already requires. Stops parsing once the init
    event has been seen (or the pipe's first lines prove uncapturable);
    draining itself never stops until EOF/close, same as :func:`_drain_pipe`.
    """
    if pipe is None:
        return

    def _drain() -> None:
        captured = False
        try:
            for line in pipe:
                if not captured:
                    captured = _maybe_capture_init_event(line, agent_instance_id=agent_instance_id)
        except (OSError, ValueError):
            return

    threading.Thread(target=_drain, daemon=True).start()


def _reap(proc: subprocess.Popen[str] | None) -> None:
    """``Popen.wait()`` so the OS reaps the zombie table entry."""
    if proc is None:
        return
    try:
        proc.wait(timeout=1.0)
    except (subprocess.TimeoutExpired, OSError):
        return


def _sigterm_then_kill(
    pid: int,
    proc: subprocess.Popen[str] | None,
    grace_seconds: float,
) -> None:
    """SIGTERM, wait up to ``grace_seconds``, then SIGKILL — mirrors
    ``bridge_tracker._sigterm_then_kill``."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        _reap(proc)
        return
    except PermissionError:
        logger.error("SIGTERM denied for headless worker pid=%d", pid)
        return
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        # poll() when we hold the Popen (the normal case: this process is
        # the child's real parent, so a self-exited child is a zombie that
        # _pid_alive's bare kill(pid, 0) cannot distinguish from running --
        # that would burn the FULL grace_seconds on every terminate() even
        # when SIGTERM was heeded immediately). Only fall back to the raw
        # probe when there is no Popen handle at all.
        exited = proc.poll() is not None if proc is not None else not _pid_alive(pid)
        if exited:
            _reap(proc)
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        logger.error("SIGKILL denied for headless worker pid=%d", pid)
    _reap(proc)


def _arm_watcher(
    popen_fn: Callable[..., subprocess.Popen[str]],
    solet_bin: str,
    cwd: Path,
    parent_pid: int,
    env: Mapping[str, str],
    transport: str,
) -> subprocess.Popen[str] | None:
    """Arm the registered-presence sidecar for a ``watch``-transport worker —
    what actually puts it in ``peer_list``.

    Mirrors ``codex_app_server.CodexAppServerHostDriver._start_watcher``, per
    the ruling to mirror rather than innovate, with the one ratified
    divergence: NO ``--no-spool``. Claude Code runs a real async Stop hook
    (``wake_waiter.py``) whose entire job is consuming that spool.

    Non-fatal on failure, unlike the Codex path's ``HostCannotSpawnError``:
    the worker process is already up by this point, and an unregistered worker
    — the status quo this fix improves on — still beats killing a live one.
    Logged at WARNING so it is never silent, which is precisely the failure
    mode this lane exists to eliminate.
    """
    if transport != "watch" or not solet_bin:
        return None
    argv = [
        *watch_sidecar_argv(solet_bin, agent_id="claude_code", spool=True),
        "--exit-with-parent",
        str(parent_pid),
    ]
    try:
        return popen_fn(
            argv,
            cwd=str(cwd),
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
    except OSError as exc:
        logger.warning(
            "presence watcher failed to arm for headless worker pid=%d (%s) — the worker will run UNREGISTERED: not in peer_list, unreachable by peer_send, contributing no liveness",
            parent_pid,
            fault_text(exc),
        )
        return None


def _stop_watcher(watcher: subprocess.Popen[str] | None, grace_seconds: float) -> None:
    """Tear the presence sidecar down explicitly.

    ``--exit-with-parent`` already covers the ordinary case, but that is a
    POLL: the watcher would linger for up to one poll interval still holding
    a registry row, which dispatch reads as a live binding and sends into.
    SIGTERM is also what ``local_cli.cli._install_sigterm_unwind`` is built
    for — it unwinds so ``/close`` runs and the row is evicted SYNCHRONOUSLY,
    rather than being left behind as false liveness.
    """
    if watcher is None or watcher.poll() is not None:
        return
    _sigterm_then_kill(watcher.pid, watcher, grace_seconds)


@dataclass(slots=True)
class _TrackedHeadlessProcess:
    agent_instance_id: str
    proc: subprocess.Popen[str]
    # Registration-loss fix (2026-08-14): the registered-presence sidecar for
    # a ``watch``-transport worker, mirroring codex_app_server's own
    # ``_TrackedCodexProcess.watcher``. ``None`` on the ``mcp`` transport
    # (the bridge registers there) or when no CLI resolved.
    watcher: subprocess.Popen[str] | None = None


@dataclass(slots=True)
class _StreamJsonDriverChannel:
    """The ``DriverChannel`` (§5) for a tracked headless process — wraps the
    stdin pipe in the same stream-json envelope WS-6's ``ClaudeSession.send``
    uses (MEASURED working, ``driven_sessions.py``). Fire-and-forget: does
    not read/await the resulting turn."""

    proc: subprocess.Popen[str]

    def insert(self, text: str) -> None:
        if self.proc.stdin is None:
            return
        message = {"role": "user", "content": [{"type": "text", "text": text}]}
        line = json.dumps({"type": "user", "message": message})
        try:
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError):
            # Fire-and-forget by contract (module docstring) — a worker that
            # died between driver_channel()'s liveness check and this write
            # (TOCTOU) gets a swallowed, logged send rather than an unmapped
            # exception escaping through the clear_session/compact_session
            # verb layer.
            logger.warning(
                "driver channel send() failed — pid=%d is no longer accepting stdin",
                self.proc.pid,
            )

    def submit(self) -> None:
        pass

    def send(self, text: str) -> None:
        self.insert(text)
        self.submit()


class HeadlessHostDriver(ClaudeRuntimeMixin):
    """The ``headless`` driver (§5): universal floor, no presentation
    layer. One real Claude Code subprocess per :meth:`spawn` call, driven
    over stream-json stdin/stdout."""

    def __init__(
        self,
        *,
        claude_bin: str | None = None,
        solet_name: str | None = None,
        solet_bin: str | None = None,
        permission_mode: str | None = None,
        transport: str | None = None,
        mcp_config_path: Path | None = None,
        cwd: Path | None = None,
        python_executable: str | None = None,
        popen_fn: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
        grace_seconds: float = DEFAULT_TERMINATE_GRACE_SECONDS,
        end_notice: bool = False,
    ) -> None:
        # ``is not None`` throughout (never ``or``): an explicit empty string
        # means "explicitly blank," distinct from "not provided, resolve
        # from env/default" (``None``) — the same C3 distinction
        # ``resolve_host_driver`` already makes for ``host``. A truthy-``or``
        # chain would silently let ambient env win over a caller's explicit
        # blank override.
        self._claude_bin = claude_bin if claude_bin is not None else shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
        self._solet_name = solet_name if solet_name is not None else os.environ.get("SOLET_NAME") or ""
        # Resolve against the current release on each launch.
        self._cli_resolver = WakeCliResolver(
            solet_bin,
            python_executable=python_executable,
        )
        self._permission_mode = permission_mode if permission_mode is not None else os.environ.get(_ENV_PERMISSION_MODE) or ""
        # fleet-watch-transport-migration phase 2 slice 1 (2026-08-06): the
        # spec-level value (spawn_session's policy resolution, normally
        # plugin.yaml's default_fleet_transport) always wins; this
        # constructor floor only matters for a caller that bypasses
        # spawn_session entirely. Unlike permission_mode, transport is
        # never a fail-closed gate -- there is no "refuse to spawn without
        # an explicit value" posture, so an unset floor resolves to the
        # shipped safe default ("watch") in _spawn_env/_spawn_command
        # rather than refusing.
        self._transport = transport if transport is not None else ""
        self._cwd = cwd if cwd is not None else _resolve_default_cwd()
        self._mcp_config_path = mcp_config_path if mcp_config_path is not None else (self._cwd / ".mcp.json")
        self._popen_fn = popen_fn
        self._grace_seconds = grace_seconds
        self._end_notice = end_notice
        self._lock = RLock()
        self._processes: dict[str, _TrackedHeadlessProcess] = {}

    @property
    def _solet_bin(self) -> str:
        """Wake CLI, resolved FRESH per read — never cache it (R11, 2026-08-17).
        Rationale, ranked cases, residual: :class:`~.solet_cli.WakeCliResolver`.
        """
        return self._cli_resolver.resolve()

    def verify_config(
        self,
        *,
        permission_mode: str | None = None,
        transport: str | None = None,
        degraded_hooks_acknowledged: bool = False,
        managed_settings_paths: tuple[Path, ...] | None = None,
    ) -> list[str]:
        """Config-time, fail-closed remedies (§5) — empty means ready to
        spawn. Checked explicitly at the top of :meth:`spawn` too, so a
        caller can never bypass this by skipping the call.

        ``permission_mode`` is the per-spawn override :meth:`spawn` resolves
        from ``spec`` (§6 ruling: normally ``plugin.yaml``'s
        ``headless_permission_mode``, threaded through the dispatch spec) —
        this method has no other way to see it, since a bare
        ``driver.verify_config()`` call (e.g. a diagnostic context with no
        spec) can only ever check the constructor/env-sourced floor
        (``self._permission_mode``). Passing it here is what lets a
        per-spawn config resolution actually reach this gate instead of
        silently refusing on the floor value alone.

        ``transport`` is the same kind of per-spawn override, for the same
        reason (Dax Part 36 §36.3): :meth:`_spawn_command` only ever reads
        ``self._mcp_config_path`` when the resolved transport is ``"mcp"`` —
        a ``"watch"`` spawn passes an inline literal empty MCP config
        (``'{"mcpServers":{}}'``) and never touches the file. Requiring the
        file unconditionally refused every watch-transport spawn on a born
        clone, which ships no ``.mcp.json`` at all, for a file that spawn
        was never going to read. Resolution mirrors :meth:`_resolve_transport`
        exactly (spec-level override, then this driver's constructor/env
        floor, then the shipped default ``"watch"``) so a bare call sees the
        same posture :meth:`spawn` would actually take."""
        candidates = (
            _claude_bin_remedy(self._claude_bin),
            _solet_name_remedy(self._solet_name),
            _permission_mode_remedy(permission_mode or self._permission_mode),
            _mcp_config_remedy(
                transport if transport is not None else (self._transport or "watch"),
                self._mcp_config_path,
            ),
            _managed_policy_remedy(managed_settings_paths, degraded_hooks_acknowledged=degraded_hooks_acknowledged, claude_bin=self._claude_bin, solet_name=self._solet_name),
        )
        return [remedy for remedy in candidates if remedy is not None]

    def capability_report(self) -> dict[str, object]:
        return {**_headless_capability_report(), **CLAUDE_RUNTIME_CAPABILITIES}

    def _spawn_env(
        self,
        *,
        agent_instance_id: str,
        agent_session_id: str,
        label: str,
        solet_bin: str,
        path: str,
        allowed_tools: tuple[str, ...],
        transport: str,
        context_gauge_reporter_path: Path,
        cwd: Path | None = None,
    ) -> dict[str, str]:
        env = dict(os.environ)
        env["SOLET_NAME"] = self._solet_name
        env["AGENT_IDENTITY"] = "claude_code"
        env["AGENT_INSTANCE_ID"] = agent_instance_id
        env["AGENT_SESSION_ID"] = agent_session_id
        env["AGENT_SESSION_LABEL"] = label
        env["AGENT_CONTEXT_GAUGE_REPORTER_PATH"] = str(context_gauge_reporter_path.resolve())
        env["AGENT_WAKE_CLI"] = solet_bin
        env["PATH"] = path
        # fleet-watch-transport-migration phase 2 slice 1 (2026-08-06):
        # caller-resolved (spec's policy-filled value, or this driver's
        # constructor/shipped-default floor -- see spawn()) -- never
        # hardcoded here. This is the SAME env var the rename skill, every
        # spawned worker's hook guards, and wake_waiter.js all read
        # independently (declared, never probed).
        env["FLEET_TRANSPORT"] = transport
        # Operator ruling, 2026-08-03 ("we don't have any restrictions
        # now"): the deny-hook is UNARMED by default -- only set when an
        # allowlist is actually configured (non-empty). This REVERSES the
        # earlier "always gate, even with an empty list" design from the
        # same night; the hook's opt-in contract (unset env var = gate
        # off) already supported this, this driver just needed to stop
        # forcing it on. The mechanism stays landed as shelf capability
        # (armed via plugin.yaml's default_allowed_tools whenever usage data
        # argues for it), just not exercised by default.
        if allowed_tools:
            env["FLEET_HEADLESS_TOOL_ALLOWLIST"] = ",".join(allowed_tools)
        # T1 usage-capture lane (ruling 2026-08-05, Q1(a)): declared here,
        # never derived in the hook. Omitted entirely when APP_HOME is
        # unset (standalone/test contexts) -- the hook's own non-fatal
        # contract already handles a missing env var, so there is nothing
        # to export.
        spool_dir = _resolve_session_mapping_spool_dir()
        if spool_dir is not None:
            env["ANANTA_SESSION_MAPPING_SPOOL_DIR"] = str(spool_dir)
        _add_coordination_receipt_env(env, self._solet_name, context_gauge_reporter_path)
        return env

    def _hook_settings_json(
        self,
        resolved_hooks: Mapping[str, Path] | None = None,
        *,
        ends_when_done: bool = False,
    ) -> str:
        """Pure per-worker settings: existing guards, capture and liveness;
        bounded live SessionStart context replaces static message/role text.
        Project settings merge independently; no session is created here.
        """
        # R4 Package C (2026-08-10): resolved via the two-rung ladder
        # (origin checkout, then this plugin's shipped fallback copy) --
        # see _resolve_worker_hook_paths's own docstring. Raises
        # WorkerHookResolutionError, converted to HostCannotSpawnError by
        # the caller (spawn()), if a security guard resolves at neither rung.
        # Optional missing paths remain defined and warn before execution.
        resolved_hooks = resolved_hooks or _resolve_worker_hook_paths(self._cwd)
        allowlist_hook_path = resolved_hooks["headless_tool_allowlist_gate.py"]
        capture_hook_path = resolved_hooks["capture_session_mapping.py"]
        rotation_due_hook_path = resolved_hooks["rotation_due_watch.py"]
        # Deaf-wake fix (2026-08-08): project-vendored Python ports of
        # coordination-hooks@<solet>'s hooks, wired here (this
        # adapter's own generated --settings blob) rather than the shared
        # project-scope .claude/settings.json, specifically so this does
        # not double-fire the wake for the seat -- the seat already gets
        # these via the user-scope plugin, which --setting-sources project
        # excludes for a spawned worker in the first place (that exclusion
        # is the root cause this fix addresses; see
        # workbench/2026-08-08_deaf_wake_diagnosis_findings_rotation-impl.md).
        # Mirrors tmux_adapter.py._spawn_command's identical wiring exactly.
        wake_hook_path = resolved_hooks["wake_waiter.py"]
        session_start_hook_path = resolved_hooks["session_start_context.py"]
        step_zero_hook_path = resolved_hooks["step_zero_reminder.py"]
        settings = {
            # Spawned lanes read project settings only, never ~/.claude/settings.json,
            # so the compaction window rides here: no session passes 500K (rul_1d0a322d).
            "autoCompactWindow": 500000,
            "permissions": {
                "deny": list(_HEADLESS_DENIED_TOOLS),
            },
            "hooks": {
                "PreToolUse": [
                    {"hooks": [{"type": "command", "command": shlex.join(["python3", str(allowlist_hook_path)])}]},
                ],
                "SessionStart": [
                    {"hooks": [{"type": "command", "command": optional_hook_command(capture_hook_path, "SessionStart")}]},
                    {
                        # The checkout hook also answers compact: after a
                        # compaction the host runs SessionStart again and only
                        # hooks matching it re-inject context. The shipped
                        # plugin hooks keep startup|resume|clear (they carry
                        # the solet's statement, not the register block).
                        # session_start_context.py fires only here, never on
                        # UserPromptSubmit.
                        "matcher": "startup|resume|clear|compact",
                        "hooks": [
                            {"type": "command", "command": optional_hook_command(session_start_hook_path, "SessionStart"), "timeout": 40},
                        ],
                    },
                ],
                "UserPromptSubmit": [
                    {"hooks": [{"type": "command", "command": optional_hook_command(step_zero_hook_path, "UserPromptSubmit")}]},
                ],
                "PostToolUse": [
                    {
                        "hooks": [
                            {"type": "command", "command": optional_hook_command(rotation_due_hook_path, "PostToolUse")},
                        ]
                    },
                ],
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": optional_hook_command(wake_hook_path, "Stop"),
                                # Matches wake_waiter.js's own required
                                # shape exactly -- without this the Stop
                                # hook applies Claude Code's short default
                                # timeout instead of blocking indefinitely
                                # for a peer-message wake.
                                "asyncRewake": True,
                                "timeout": 86400,
                            },
                        ],
                    },
                    *([job_done_hook()] if ends_when_done else []),
                ],
            },
        }
        return json.dumps(settings)

    def _spawn_command(
        self,
        spec: Mapping[str, object],
        *,
        label: str,
        transport: str,
        resolved_hooks: Mapping[str, Path] | None = None,
        hook_plugin: WorkerHookPlugin | None = None,
    ) -> list[str]:
        # spec-level permission_mode (§6 ruling, resolved from plugin.yaml's
        # headless_permission_mode at the platform_process shim) takes
        # priority; self._permission_mode (the constructor/env-sourced
        # value) is the floor a caller that bypasses the shim still gets --
        # defense in depth, same posture as verify_config()'s own check.
        permission_mode = str(spec.get("permission_mode") or "") or self._permission_mode
        cmd = [
            self._claude_bin,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-hook-events",
            "--permission-mode",
            permission_mode,
            # project-only: excludes BOTH user-scope (this operator's own
            # ~/.claude/settings.json carries permissions.defaultMode:
            # bypassPermissions) and local-scope (.claude/settings.local.json
            # carries a broad legacy Bash(...) allow list) -- verified
            # empirically, 2026-08-03: a spawned worker must never inherit
            # either. Confirmed live: --allowedTools alone does NOT restrict
            # anything (additive only); only --setting-sources scoping +
            # the injected PreToolUse hook actually enforce.
            "--setting-sources",
            "project",
            "--settings",
            worker_settings(self._hook_settings_json(resolved_hooks, ends_when_done=spec.get("ends_when_done") is True), hook_plugin),
            "--name",
            label,
        ]
        # fleet-watch-transport-migration phase 2 slice 1 (2026-08-06):
        # "mcp" gets the real MCP bridge config; "watch" gets an EXPLICIT
        # empty MCP config, matching the WS-6-verified precedent
        # (--strict-mcp-config '{"mcpServers":{}}') rather than omitting the
        # flags -- omitting them risks Claude Code's own ambient .mcp.json
        # discovery silently re-attaching MCP under --setting-sources
        # project. Never both, never neither -- exactly one MCP posture
        # ships in every spawn argv, declared by the resolved transport.
        if transport == "mcp":
            cmd += ["--mcp-config", str(self._mcp_config_path), "--strict-mcp-config"]
        else:
            cmd += ["--mcp-config", '{"mcpServers":{}}', "--strict-mcp-config"]
        # Dev-channel loading is orthogonal to MCP-vs-watch -- it is the
        # seat's/every worker's real-time push-notification surface
        # (distinct from MCP tool config; the phase-2 scope ruling names
        # this explicitly as a separate mechanism to verify at seat
        # migration, phase 4 -- not something slice 1 changes).
        #
        # DELIBERATELY UNCONDITIONAL HERE, unlike tmux_adapter._spawn_command
        # (§39.1/§40.1, decided 2026-08-10). The tmux driver must omit this
        # flag on a third-party provider because the flag ARMS a PTY confirm
        # loop whose no-prompt branch kills a fully-booted worker. This driver
        # has no such loop -- the confirmation prompt is PTY-only and a
        # piped-stdin spawn never sees it -- so the flag is merely inert here,
        # with no failure mode to fix. Mirroring the omission would buy
        # symmetry at the cost of (a) a second provider-detection site to keep
        # in lock-step with the tmux predicate when the per-spawn provider
        # overlay lands, and (b) an unmeasurable behaviour change on a working
        # boot path: we have no third-party endpoint in this checkout, so we
        # cannot observe what a headless spawn does with the flag on one.
        # Changing a green path on inference is the more expensive error, so
        # this stays as-is until a measurement or an adopter report says
        # otherwise. If that arrives, import the tmux predicate rather than
        # writing a second one.
        cmd += ["--dangerously-load-development-channels", f"server:{self._solet_name}"]
        model = str(spec.get("model") or "")
        if model:
            cmd += ["--model", model]
        effort = str(spec.get("effort") or "")
        if effort:
            cmd += ["--effort", effort]
        return cmd

    def spawn(self, spec: Mapping[str, object]) -> str:
        # Deferred: session_hosts imports THIS module to populate its
        # driver registry, so a module-level import here would be
        # circular (breaks whichever module the caller imports first).
        from .session_hosts import HostCannotSpawnError  # noqa: PLC0415

        # Resolved ONCE, here, and threaded into verify_config (the
        # .mcp.json existence gate, transport-scoped since Dax Part 36
        # §36.3), _spawn_env (the FLEET_TRANSPORT env var), and
        # _spawn_command (the MCP-config argv posture).
        transport = _resolve_spawn_transport(spec, self._transport)
        degraded_ok = bool(spec.get("degraded_hooks_acknowledged"))
        remedies = self.verify_config(
            permission_mode=str(spec.get("permission_mode") or ""),
            transport=transport,
            degraded_hooks_acknowledged=degraded_ok,
        )
        if remedies:
            raise HostCannotSpawnError("; ".join(remedies))
        agent_instance_id = str(spec.get("agent_instance_id") or "")
        if not agent_instance_id.strip():
            raise HostCannotSpawnError(
                "spawn spec is missing agent_instance_id — the headless driver cannot register the spawned process under the ledger's identity without it.",
            )
        solet_bin = self._solet_bin
        try:
            path = managed_worker_path(solet_bin, self._claude_bin)
        except ValueError as exc:
            raise HostCannotSpawnError(
                f"{exc} — restore the owned solet-bridge or install Claude Code and pass an absolute claude_bin.",
            ) from exc
        hook_plugin = _announce_managed_policy(
            degraded_ok,
            worker_hook_plugin_under_policy(self._claude_bin, self._solet_name, degraded_hooks_acknowledged=degraded_ok),
            agent_instance_id=agent_instance_id,
            host="headless",
            denied_tools=_HEADLESS_DENIED_TOOLS,
        )
        label = _resolve_local_label(spec, agent_instance_id=agent_instance_id)
        # Minted exactly ONCE, here — never re-derived elsewhere (two
        # evaluations of an identity expression is two identities).
        agent_session_id = f"ases-{agent_instance_id}"
        cwd = resolve_workspace(spec.get("workspace"), self._cwd)
        resolved_hooks = worker_hook_paths(_resolve_worker_hook_paths_for_spawn(self._cwd), hook_plugin)
        env = self._spawn_env(
            agent_instance_id=agent_instance_id,
            agent_session_id=agent_session_id,
            label=label,
            solet_bin=solet_bin,
            path=path,
            allowed_tools=_coerce_allowed_tools(spec),
            transport=transport,
            context_gauge_reporter_path=resolved_hooks["rotation_due_watch.py"],
            cwd=cwd,
        )
        cmd = self._spawn_command(
            spec,
            label=label,
            transport=transport,
            resolved_hooks=resolved_hooks,
            hook_plugin=hook_plugin,
        )

        worker_env = _worker_provider_env(spec, env)
        launched_at = launch_time()
        try:
            proc = self._popen_fn(
                cmd,
                cwd=str(cwd),
                env=worker_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except OSError as exc:
            raise HostCannotSpawnError(f"subprocess.Popen raised: {fault_text(exc)}") from exc

        host_ref = str(proc.pid)
        record_launch(agent_instance_id, host_ref, cwd, launched_at)
        watcher = _arm_watcher(
            self._popen_fn,
            solet_bin,
            cwd,
            proc.pid,
            env,
            transport,
        )
        with self._lock:
            self._processes[host_ref] = _TrackedHeadlessProcess(
                agent_instance_id=agent_instance_id,
                proc=proc,
                watcher=watcher,
            )
        _drain_stdout_with_init_capture(proc.stdout, agent_instance_id=agent_instance_id)
        _drain_pipe(proc.stderr)
        self._arm_end_notice(proc, host_ref, solet_bin)
        return host_ref

    def _arm_end_notice(self, proc: subprocess.Popen[str], host_ref: str, solet_bin: str) -> None:
        if self._end_notice:
            notify_on_exit(proc.wait, host="headless", host_ref=host_ref, solet_name=self._solet_name, solet_bin=solet_bin)

    def alive(self, host_ref: str) -> bool:
        try:
            pid = int(host_ref)
        except ValueError:
            return False
        with self._lock:
            tracked = self._processes.get(host_ref)
        if tracked is not None:
            # This driver is the child's real parent, so a self-exited
            # child sits as a zombie -- kill(pid, 0) still succeeds until
            # something waitpid()s it. poll() reaps it as a side effect and
            # is the only correct liveness check for a TRACKED process.
            return tracked.proc.poll() is None
        return _pid_alive(pid)

    def terminate(self, host_ref: str, grace_seconds: int) -> None:
        with self._lock:
            tracked = self._processes.pop(host_ref, None)
        try:
            pid = int(host_ref)
        except ValueError:
            return
        if tracked is not None and tracked.proc.stdin is not None:
            with contextlib.suppress(OSError):
                tracked.proc.stdin.close()
        grace = grace_seconds if grace_seconds > 0 else self._grace_seconds
        _sigterm_then_kill(pid, tracked.proc if tracked is not None else None, grace)
        if tracked is not None:
            _stop_watcher(tracked.watcher, grace)

    def driver_channel(self, host_ref: str) -> _StreamJsonDriverChannel | None:
        """Returns a live :class:`_StreamJsonDriverChannel` when this
        process's in-memory map still tracks ``host_ref`` AND the tracked
        pid is still alive (``None`` post-restart, for a host_ref this
        driver never spawned, or for a worker that has since died on its
        own — a stale-but-tracked pid would otherwise hand back a channel
        whose ``send()`` can only fail) — the exact case
        ``clear_session``/``compact_session`` (AMEND 5b) check ``is None``
        against to raise ``unsupported_on_host``."""
        with self._lock:
            tracked = self._processes.get(host_ref)
        if tracked is None or tracked.proc.poll() is not None:
            return None
        return _StreamJsonDriverChannel(proc=tracked.proc)

    def shutdown(self) -> None:
        """Terminate every tracked worker — wired into the plugin's stop
        path (``plugin.py.stop_services``) so a graceful shutdown/restart
        never leaves an orphaned worker burning tokens with nothing
        tracking it (mirrors ``BridgeTracker.shutdown``)."""
        with self._lock:
            items = list(self._processes.items())
            self._processes.clear()
        for host_ref, tracked in items:
            _stop_watcher(tracked.watcher, self._grace_seconds)
            try:
                pid = int(host_ref)
            except ValueError:
                continue
            _sigterm_then_kill(pid, tracked.proc, self._grace_seconds)


__all__ = [
    "DEFAULT_TERMINATE_GRACE_SECONDS",
    "HeadlessHostDriver",
]
