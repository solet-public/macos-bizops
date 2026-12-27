"""Fleet session-management Phase B, D1+D2 (§5) — the ``HostDriver`` Protocol
+ the ``operator`` driver + the ``headless`` driver (``headless_adapter.py``,
the universal floor, hardening WS-6 prior art) + the ``tmux`` driver
(``tmux_adapter.py``, D2, hardening the R1 spike). All three ship REGISTERED
in this build. Host drivers bind through a declared, registered Protocol
(per §1.1 point 2), never duck-typed discovery.

NAMING (A3 ruling, `workbench/2026-08-03_phase_c_brief_and_d4_sitting_agenda_
coordinator_dawn.md`): the L2 mechanism is called "host driver" in prose from
this point on — "adapter" is retired terminology. The rename is vocabulary
only (this module's Protocol/classes/functions, docstrings, error text); the
§5 contract (spawn/alive/terminate/driver_channel/capability_report/
verify_config) and every module/file NAME are unchanged (``session_hosts.py``,
``headless_adapter.py``, ``tmux_adapter.py`` keep their existing paths — only
the identifiers and prose inside them moved).

REGISTRATION (chg_cc341da9): the registry holds this plugin's built-in drivers and,
once the plugins are loaded, every loaded plugin's :class:`HostDriverProvider`
drivers, keyed by ``(agent_runtime, host)``. A worker runtime is whatever a
registered key names; a runtime nothing registers is refused by name, and a
session row with no runtime is an error (:func:`row_agent_runtime`), never Claude.

Selection is DECLARED, never probed (C3): ``FLEET_SESSION_HOST`` env var (or
a per-spawn override), default ``tmux``. Every registered driver
is still config-gated fail-closed — an unconfigured environment (missing
binary, no ``SOLET_NAME``, no permission mode, no ``.mcp.json``, or for
``tmux`` an unsupported tmux version) gets ``host_cannot_spawn`` with the
exact remedies from that driver's ``verify_config``, never
``host_mechanism_missing`` (that token now means ONLY "no driver registered
at all in this build" — there is no such name left among ``operator``/
``headless``/``tmux``; a caller must request one of those or wait for the
next driver to land).
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from ananta.error_handling import FrameworkError

from .model_capability_harness import BUILT_IN_RUNTIME_ADAPTERS, RuntimeAdapter, RuntimeAdapterProvider, install_runtime_adapters
from .runtime_capabilities import (
    GENERATION_WITNESS_CAPABILITY,
    PICKUP_FIRST_DOORBELL,
    PICKUP_MODEL_CAPABILITY,
    PICKUP_SCHEDULED,
    PROVIDER_ENV_CAPABILITY,
    WITNESS_CHANNEL_ACKNOWLEDGED,
    WITNESS_SESSION_MAPPING,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from contextlib import AbstractContextManager
    from datetime import datetime

    from ananta.interfaces.state_management_interface import StateManagementInterface

    from .composer_preservation import DrainReceipt
    from .operator_codex_registration import OperatorRegistration
    from .provider_refusal import IgnoredRefusal, RefusedProvider

logger = logging.getLogger(__name__)

_ENV_FLEET_SESSION_HOST = "FLEET_SESSION_HOST"
DEFAULT_HOST = "tmux"

OPERATOR_HOST = "operator"
SYNTHETIC_HOST = "synthetic"
# The fleet qualifier's host is also its runtime: its worker is a bounded watch that
# registers as ``--agent-id qualification``, so its one registry row is
# ``(qualification, qualification)`` (chg_cc341da9 G3, option (c)).
QUALIFICATION_HOST = "qualification"
"""GAU-15 item 4 / GAU-24 — the gauge tamper canary's declared host. A
canary has no process, so this driver is registered but DEGENERATE exactly
like :class:`OperatorHostDriver`: ``spawn``/``terminate`` both refuse with
``HostCannotSpawnError`` rather than touching anything. Registering it
(rather than leaving the name unresolved) is deliberate and narrow —
``resolve_host_driver`` still raises :class:`HostMechanismMissingError` for
every host name that is genuinely unregistered (a typo, a future host not
yet built), so a real orphaned session on an unresolvable host is never
conflated with this literal, explicitly-declared name. The distinction that
matters is FAILED-TO-RESOLVE vs DECLARED-AND-NO-OP — collapsing those two
would let a real orphaned session be marked retired without anything being
torn down, which is exactly the ambiguous case GAU-24 named as unsafe."""
AGENT_RUNTIME_CLAUDE_CODE = "claude_code"
AGENT_RUNTIME_CODEX = "codex"
BUILT_IN_PROVIDER: Final = "agent_messaging_plugin"
"""The provider name a conflict names for this plugin's own built-in drivers and adapters."""


class DriverChannel(Protocol):
    """A live stdin/stream-json handle for clear/compact/drive (§5).
    ``clear_session``/``compact_session`` (AMEND 5b) send a slash-command and
    return — fire-and-forget, they do not read/await the resulting turn (the
    running session processes it on its own next event-loop pass; consuming
    the turn is a separate, later concern). ``send()`` is the whole contract
    for this slice; only the ``headless`` and ``tmux`` host drivers provide a
    real one (the ``operator`` driver's ``driver_channel()`` still returns
    ``None`` — ``unsupported_on_host``, never a silent degradation)."""

    def insert(self, text: str) -> None: ...

    def submit(self) -> None: ...

    def send(self, text: str) -> None: ...


@runtime_checkable
class ParkInterruptingDriverChannel(Protocol):
    """A channel that can interrupt a parked interactive pane safely.

    This intentionally stays separate from :class:`DriverChannel`: only a
    host with an interrupt key and a positive idle-prompt read-back may claim
    it.  The durable lifecycle ``parked`` row, not pane prose, selects it.
    """

    def interrupt_park(self) -> str: ...


@runtime_checkable
class ClearVerifyingDriverChannel(Protocol):
    """A ``DriverChannel`` that can positively READ BACK whether a
    ``/clear`` actually took effect (GAU-09, 2026-08-18).

    THE DEFECT THIS EXISTS TO CLOSE. ``clear_session`` used to report the
    SEND in a return value shaped like a verdict — measured returning
    ``success TRUE`` for a ``/clear`` that provably never happened, because
    ``send()`` alone can only ever mean "bytes left". ``ARMED != FIRED``. A
    channel implementing this protocol converts that guess into a
    measurement; a channel that does NOT implement it makes
    ``clear_session`` say so explicitly rather than quietly imply success.

    DELIBERATELY A SEPARATE PROTOCOL, NOT A WIDENED ``DriverChannel``. The
    capability is genuinely partial and always will be: a tmux pane can be
    read with ``capture-pane``, a headless stream-json stdin pipe has no
    pane to read at all, and the ``operator`` driver has no channel
    whatsoever. Folding an optional method into ``DriverChannel`` would
    force every implementation to grow a stub, and the only honest stub is
    one that returns "I do not know" — which is exactly the ambiguity the
    caller must be able to SEE. Keeping it a distinct, ``runtime_checkable``
    protocol makes the capability probe a real discrimination
    (``isinstance``) instead of a flag someone can set wrongly.

    ``verify_cleared`` returns ``True`` only on a POSITIVE observation of a
    cleared state, and ``False`` on a deadline passing without one. It must
    FAIL CLOSED, and it must NEVER re-send anything: each ``/clear`` fire
    deposits real text into a live input buffer, so a verification step that
    retried the send would be worse than the defect it closes.
    """

    def verify_cleared(self) -> bool: ...


@runtime_checkable
class SubmitVerifyingDriverChannel(Protocol):
    """A channel that can positively verify that submitted text became input."""

    def verify_submitted(self, text: str) -> bool | None: ...


@runtime_checkable
class DriveVerifyingDriverChannel(Protocol):
    """A ``DriverChannel`` that can positively READ BACK what happened to a
    ``drive_session`` dispatch (public issue #9, 2026-08-19) -- the
    ``drive_session`` sibling of :class:`ClearVerifyingDriverChannel`.

    THE DEFECT THIS EXISTS TO CLOSE. ``drive_session`` used to report the
    SEND in a return value shaped like a verdict -- measured returning
    ``success TRUE`` for a drive whose text sat unsubmitted in the target's
    input buffer, because ``send()`` alone can only ever mean "bytes left".
    ``ARMED != FIRED``, same class as GAU-09, one layer up.

    ``verify_driven`` differs from ``verify_cleared`` in what "positive"
    means: a cleared composer is unambiguous evidence of ITS effect, but an
    idle composer is evidence of BOTH a genuine submit and a drive that
    never landed at all -- so this method's own success path is not
    "composer went idle", it is "the driven text was never observed
    STRANDED, and the composer then went idle". The load-bearing check is
    the positive stranded-input detector (bright-white SGR 97 on the
    composer row, per the measured GAU-09/#9 pane read), not idle-by-
    absence. Returns ``True`` on a confirmed submit, ``False`` on a
    POSITIVE stranded-input observation, and ``None`` when a deadline
    passes with neither observed (could-not-determine, distinct from
    looked-and-failed). Like ``verify_cleared``, it must NEVER re-send
    anything: a drive fires real text into a live input buffer, so a
    verification step that retried would deposit a second copy.
    """

    def verify_driven(self, text: str) -> bool | None: ...


@runtime_checkable
class DrainNoticeChannel(Protocol):
    """A channel that delivers a doorbell without interrupting, preserving the composer."""

    def send_drain_notice(self, text: str) -> DrainReceipt: ...


@runtime_checkable
class IdleOnlyDrainChannel(Protocol):
    """A drain channel that can restrict one delivery to a positively empty composer."""

    def idle_only_delivery(self) -> AbstractContextManager[None]: ...


@runtime_checkable
class PermissionPromptHost(Protocol):
    """A host that can observe a session blocked on a permission prompt."""

    def permission_prompt_state(self, host_ref: str) -> str:
        """``blocked``, ``not_detected`` or ``unknown`` for the session at ``host_ref``."""
        ...


@runtime_checkable
class EndRefusalHost(Protocol):
    """A runtime that can read, from its own record, why a provider ended a session."""

    def read_end_refusal(self, state: StateManagementInterface, row: Mapping[str, object], now: datetime) -> RefusedProvider | IgnoredRefusal | None: ...


@runtime_checkable
class EndedWindowHost(Protocol):
    """A runtime that records its own usage window once a session has ended."""

    def record_ended_window(self, state: StateManagementInterface, row: Mapping[str, object], now: datetime) -> str | None:
        """Record it; an advisory string names why nothing could be recorded."""
        ...


@runtime_checkable
class OperatorRegistrationHost(Protocol):
    """An operator driver that can qualify a hand-launched pane of its runtime."""

    def registration_type(self) -> type[OperatorRegistration] | None: ...


class DriverChannelSendError(Exception):
    """A host channel could not confirm that it accepted a dispatch.

    Claude's established channels remain best-effort and do not raise this
    error.  Runtime drivers that have an acknowledgement surface (Codex's
    app-server JSON-RPC response, or tmux pane-state verification) use it so
    ``first_turn_delivered=True`` and lifecycle-verb success never mean only
    "bytes were written somewhere".
    """


class HostDriver(Protocol):
    """Per-§5: each host implements this; the core layer never knows
    terminal specifics."""

    def spawn(self, spec: Mapping[str, object]) -> str:
        """Returns ``host_ref`` (tmux session name / driver pid / ...)."""
        ...

    def alive(self, host_ref: str) -> bool: ...

    def terminate(self, host_ref: str, grace_seconds: int) -> None: ...

    def driver_channel(self, host_ref: str) -> DriverChannel | None: ...

    def capability_report(self) -> dict[str, object]: ...

    def verify_config(self) -> list[str]:
        """Config-time, fail-closed remedies; empty = ready to spawn."""
        ...


@dataclass(frozen=True, slots=True)
class AcceptedUserTurn:
    """One user-role turn as the host accepted it, read from the host's own durable record.

    ``content`` is the exact UTF-8 bytes after the host decoded its input and before any
    model processing: not trimmed, reordered or newline-converted. ``turn_id`` and
    ``sequence`` are the host's own identity for the turn. ``turn_id`` is a short token:
    letters, digits and ``. _ : -``, 1 to 128 characters. ``agent_instance_id`` is the
    instance the host's own record names for the turn, never the argument of a read.
    """

    turn_id: str
    sequence: int
    content: bytes
    agent_instance_id: str


class AcceptedTurnUnavailableError(Exception):
    """The host cannot expose the original accepted turn and its identity for an instance."""


@runtime_checkable
class AcceptedTurnRecordingHost(Protocol):
    """A host that keeps a durable per-instance record of what it launched and accepted.

    The record outlives a solet restart, the session's exit and workspace cleanup, so
    every read returns the same turn_id, sequence, byte_count and sha256; accepted_start_turns
    can change. A host that does not implement this protocol
    cannot expose an accepted turn; its readers answer evidence unavailable. They answer
    the same for a turn that names another instance, for a ``turn_id`` that is no short
    token and for a record from before records named their instance.
    """

    def accepted_user_turn(self, agent_instance_id: str) -> AcceptedUserTurn | None:
        """The instance's first accepted user-role turn; None when none is accepted yet.

        Raises :class:`AcceptedTurnUnavailableError` when the host cannot expose it.
        """
        ...

    def accepted_start_turns(self, agent_instance_id: str) -> int | None:
        """How many accepted user-role turns of the instance hold exactly the first one's bytes, the first among them; None when the host cannot count now."""
        ...

    def recorded_host_ref(self, agent_instance_id: str) -> str | None:
        """The host reference recorded for the instance's launch; None when none was launched."""
        ...


class HostNotDeclaredError(Exception):
    """No host resolved at all: no per-spawn override, no
    ``FLEET_SESSION_HOST`` env, and no built-in default — cannot happen with
    :data:`DEFAULT_HOST` set, but the token exists for an explicit blank
    override (a caller passing ``host=""`` on purpose)."""

    def __init__(self) -> None:
        super().__init__(
            f"host_not_declared: no host resolved (no per-spawn override, no {_ENV_FLEET_SESSION_HOST} env, no default).",
        )


class HostMechanismMissingError(Exception):
    """The resolved host name has no host driver registered in THIS build —
    a known-missing mechanism (a future D-step driver, or a typo'd host
    name), never a silent substitute."""

    def __init__(self, host: str, remedy: str) -> None:
        self.host = host
        self.remedy = remedy
        super().__init__(f"host_mechanism_missing: {host!r} — {remedy}")


class AgentRuntimeNotSupportedError(Exception):
    """No registered host driver serves the requested runtime."""

    def __init__(self, agent_runtime: str, registered: Iterable[str]) -> None:
        self.agent_runtime = agent_runtime
        self.registered = tuple(sorted(registered))
        super().__init__(
            f"agent_runtime_unsupported: {agent_runtime!r} is not one of the registered runtimes {list(self.registered)}; agent_runtime uses the exact peer-registry agent_id vocabulary.",
        )


class AgentRuntimeMissingError(Exception):
    """A session row holds no ``agent_runtime``.

    Every writer states the runtime, so a row without one is a fault to report,
    never a row to read as one of the registered runtimes.
    """

    def __init__(self, agent_instance_id: str) -> None:
        self.agent_instance_id = agent_instance_id
        super().__init__(
            f"agent_runtime_missing: session {agent_instance_id!r} has no agent_runtime; a missing runtime is never read as a registered one.",
        )


def row_agent_runtime(row: Mapping[str, object]) -> str:
    """The session row's ``agent_runtime``; :class:`AgentRuntimeMissingError` when it has none."""
    runtime = str(row.get("agent_runtime") or "").strip()
    if not runtime:
        raise AgentRuntimeMissingError(str(row.get("agent_instance_id") or ""))
    return runtime


class HarnessProviderConflictError(Exception):
    """Two providers supply the same registry key; collection installs nothing."""

    def __init__(self, what: str, key: object, first: str, second: str) -> None:
        self.key = key
        self.providers = (first, second)
        super().__init__(
            f"harness_provider_conflict: {what} {key!r} is provided by both {first!r} and {second!r}; each key has exactly one provider.",
        )


class HostCannotSpawnError(Exception):
    """The resolved host driver is registered but DEGENERATE — it observes
    via registration only, never spawns (the ``operator`` driver, §5)."""

    def __init__(self, remedy: str) -> None:
        self.remedy = remedy
        super().__init__(f"host_cannot_spawn: {remedy}")


class OperatorHostDriver:
    """The degenerate v1 host driver (§5): explicit "no automation" state.
    Observes via registration (the normal ``peer_register`` flow already
    gives an operator-launched session a ``managed_session`` row, §3.2) —
    it is never dispatched THROUGH ``spawn_session``. A runtime whose
    hand-launched panes can be qualified supplies its registration type."""

    def __init__(self, registration: Callable[[], type[OperatorRegistration]] | None = None) -> None:
        # Supplied lazily: the registration module reads the session store, which reads this module.
        self._registration = registration

    def registration_type(self) -> type[OperatorRegistration] | None:
        return self._registration() if self._registration is not None else None

    def spawn(self, spec: Mapping[str, object]) -> str:
        del spec
        raise HostCannotSpawnError(
            "the operator host driver cannot spawn; launch manually: SOLET_NAME=<name> python -m ananta.cli --app-home <profile>",
        )

    def alive(self, host_ref: str) -> bool:
        del host_ref
        return True

    def terminate(self, host_ref: str, grace_seconds: int) -> None:
        del host_ref, grace_seconds
        raise HostCannotSpawnError(
            "the operator host driver cannot terminate a session it did not spawn; stop the process manually.",
        )

    def driver_channel(self, host_ref: str) -> DriverChannel | None:
        del host_ref
        return None

    def capability_report(self) -> dict[str, object]:
        return {"host": OPERATOR_HOST, "topology": "manual", "inspectable_via": []}

    def verify_config(self) -> list[str]:
        return []


class SyntheticHostDriver:
    """GAU-24 — the degenerate driver for a gauge tamper canary's lifecycle
    row (§5 pattern, alongside :class:`OperatorHostDriver`). A canary is
    never dispatched through ``spawn_session``; its row is minted directly
    by ``register_synthetic_session`` in ``spawning``, and no process ever
    exists behind it. ``terminate`` therefore has nothing to tear down and
    says so the same way the operator driver does — ``HostCannotSpawnError``
    is caught by ``terminate_session``'s own ``_terminate_host`` and treated
    as "no host action available", letting the ledger transition land
    without inventing a second no-op convention there."""

    def spawn(self, spec: Mapping[str, object]) -> str:
        del spec
        raise HostCannotSpawnError(
            "the synthetic host driver cannot spawn; a canary's lifecycle row is minted directly by register_synthetic_session, never through spawn_session.",
        )

    def alive(self, host_ref: str) -> bool:
        del host_ref
        return False

    def terminate(self, host_ref: str, grace_seconds: int) -> None:
        del host_ref, grace_seconds
        raise HostCannotSpawnError(
            "the synthetic host driver has no process to terminate; a canary's row has none behind it by construction.",
        )

    def driver_channel(self, host_ref: str) -> DriverChannel | None:
        del host_ref
        return None

    def capability_report(self) -> dict[str, object]:
        return {"host": SYNTHETIC_HOST, "topology": "synthetic", "inspectable_via": []}

    def verify_config(self) -> list[str]:
        return []


class QualificationHostDriver:
    """A bounded non-LLM worker which exercises the ordinary watch bridge path."""

    def __init__(self) -> None:
        self._processes: dict[str, subprocess.Popen[str]] = {}

    def spawn(self, spec: Mapping[str, object]) -> str:
        instance_id = str(spec.get("agent_instance_id") or "")
        role = str(spec.get("local_name") or "")
        if not instance_id or not role or str(spec.get("workspace") or ""):
            raise HostCannotSpawnError("qualification host requires an identity, role, and no workspace")
        if shutil.which("solet-bridge") is None:
            raise HostCannotSpawnError("solet-bridge is required for qualification host")
        env = dict(os.environ)
        env["AGENT_INSTANCE_ID"] = instance_id
        env["AGENT_SESSION_ID"] = f"ases-{instance_id}"
        process = subprocess.Popen(
            ["solet-bridge", "watch", "--role", role, "--agent-id", "qualification", "--no-spool"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self._processes[str(process.pid)] = process
        return str(process.pid)

    def alive(self, host_ref: str) -> bool:
        process = self._processes.get(host_ref)
        return process is not None and process.poll() is None

    def terminate(self, host_ref: str, grace_seconds: int) -> None:
        process = self._processes.get(host_ref)
        if process is None or process.poll() is not None:
            return
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=max(1, grace_seconds))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        finally:
            self._processes.pop(host_ref, None)

    def driver_channel(self, host_ref: str) -> DriverChannel | None:
        del host_ref
        return None

    def capability_report(self) -> dict[str, object]:
        return {"host": QUALIFICATION_HOST, "topology": "bounded-watch", "inspectable_via": ["pid"]}

    def verify_config(self) -> list[str]:
        return [] if shutil.which("solet-bridge") else ["solet-bridge is required for qualification host"]


RegistryKey = tuple[str, str]
"""``(agent_runtime, host)``."""


@runtime_checkable
class HostDriverProvider(Protocol):
    """A loaded plugin that supplies host drivers for the runtimes it implements.

    The messaging plugin collects every loaded plugin that satisfies this protocol
    once its plugins are initialised, beside its own built-in drivers, so a new
    worker harness registers from its own package with no edit to shared code.
    """

    def host_drivers(self) -> Mapping[RegistryKey, HostDriver]:
        """Each ``(agent_runtime, host)`` this plugin serves, with its driver."""
        ...


class LoadedPlugins(Protocol):
    """The plugin manager's read surface that provider collection uses."""

    def get_all_plugin_names(self) -> list[str]: ...

    def get_plugin(self, plugin_name: str) -> object: ...


def _claude_operator_registration() -> type[OperatorRegistration]:
    from .operator_codex_registration import OperatorClaudeRegistration  # noqa: PLC0415

    return OperatorClaudeRegistration


def _codex_operator_registration() -> type[OperatorRegistration]:
    from .operator_codex_registration import OperatorCodexRegistration  # noqa: PLC0415

    return OperatorCodexRegistration


def _build_registry() -> dict[RegistryKey, HostDriver]:
    # Deferred import: headless_adapter/tmux_adapter import HostCannotSpawnError
    # from THIS module, so a top-level import here would be circular.
    from .codex_adapter import CodexAppServerHostDriver, CodexTmuxHostDriver  # noqa: PLC0415
    from .headless_adapter import HeadlessHostDriver  # noqa: PLC0415
    from .tmux_adapter import TmuxHostDriver  # noqa: PLC0415

    return {
        (AGENT_RUNTIME_CLAUDE_CODE, OPERATOR_HOST): OperatorHostDriver(_claude_operator_registration),
        (AGENT_RUNTIME_CLAUDE_CODE, "headless"): HeadlessHostDriver(end_notice=True),
        (AGENT_RUNTIME_CLAUDE_CODE, "tmux"): TmuxHostDriver(),
        (AGENT_RUNTIME_CLAUDE_CODE, SYNTHETIC_HOST): SyntheticHostDriver(),
        (AGENT_RUNTIME_CODEX, OPERATOR_HOST): OperatorHostDriver(_codex_operator_registration),
        (AGENT_RUNTIME_CODEX, "headless"): CodexAppServerHostDriver(end_notice=True),
        (AGENT_RUNTIME_CODEX, "tmux"): CodexTmuxHostDriver(),
        (AGENT_RUNTIME_CODEX, SYNTHETIC_HOST): SyntheticHostDriver(),
        (QUALIFICATION_HOST, QUALIFICATION_HOST): QualificationHostDriver(),
    }


_BUILT_IN_DRIVERS: Final[Mapping[RegistryKey, HostDriver]] = _build_registry()
_REGISTRY: dict[RegistryKey, HostDriver] = dict(_BUILT_IN_DRIVERS)


def _provided_plugin(plugins: LoadedPlugins, name: str) -> object | None:
    """The loaded plugin, or None for a service provider the manager reaches only through its service interface."""
    try:
        return plugins.get_plugin(name)
    except FrameworkError:
        # A service provider plugin is guarded behind its service interface, so it
        # cannot be addressed directly and is not a harness provider. One that
        # declares host_drivers would otherwise lose them without a word; reading
        # the roster to see that calls nothing on the plugin.
        roster: Mapping[str, object] = getattr(plugins, "plugins", {})
        if hasattr(roster.get(name), "host_drivers"):
            logger.warning("Plugin %r declares host_drivers but is a service provider; its drivers are NOT collected", name)
        return None


def _claim[K, V](claimed: dict[K, tuple[str, V]], what: str, provider: str, entries: Iterable[tuple[K, V]]) -> None:
    for key, value in entries:
        held = claimed.get(key)
        if held is not None:
            raise HarnessProviderConflictError(what, key, held[0], provider)
        claimed[key] = (provider, value)


def collect_harness_providers(plugins: LoadedPlugins) -> None:
    """Install the built-in host drivers and runtime adapters plus every loaded plugin's.

    Called once the plugins are initialised (the messaging plugin's service start).
    A key two providers supply raises :class:`HarnessProviderConflictError` naming
    both, and then nothing is installed: the registry keeps what it held.
    """
    drivers: dict[RegistryKey, tuple[str, HostDriver]] = {}
    adapters: dict[str, tuple[str, RuntimeAdapter]] = {}
    _claim(drivers, "host driver", BUILT_IN_PROVIDER, _BUILT_IN_DRIVERS.items())
    _claim(adapters, "runtime adapter", BUILT_IN_PROVIDER, BUILT_IN_RUNTIME_ADAPTERS.items())
    for name in plugins.get_all_plugin_names():
        plugin = _provided_plugin(plugins, name)
        if isinstance(plugin, HostDriverProvider):
            _claim(drivers, "host driver", name, plugin.host_drivers().items())
        if isinstance(plugin, RuntimeAdapterProvider):
            provided: Sequence[RuntimeAdapter] = plugin.runtime_adapters()
            _claim(adapters, "runtime adapter", name, ((adapter.runtime, adapter) for adapter in provided))
    _install_claimed(drivers, adapters)


def _install_claimed(drivers: Mapping[RegistryKey, tuple[str, HostDriver]], adapters: Mapping[str, tuple[str, RuntimeAdapter]]) -> None:
    """Make the validated claims the live registry, in place so a held reference sees them."""
    _REGISTRY.update({key: driver for key, (_provider, driver) in drivers.items()})
    for stale in [key for key in _REGISTRY if key not in drivers]:
        del _REGISTRY[stale]
    install_runtime_adapters({runtime: adapter for runtime, (provider, adapter) in adapters.items() if provider != BUILT_IN_PROVIDER})


def supported_agent_runtimes() -> frozenset[str]:
    """Every runtime a registered host driver serves."""
    return frozenset(runtime for runtime, _host in _REGISTRY)


def _runtime_drivers(agent_runtime: str) -> list[HostDriver]:
    return [driver for (runtime, _host), driver in sorted(_REGISTRY.items()) if runtime == agent_runtime]


def runtime_capability(agent_runtime: str, key: str) -> object | None:
    """What any registered driver of ``agent_runtime`` declares under ``key``; None when none does.

    For the facts that belong to the runtime rather than to one of its hosts, so a
    row on a host that declares nothing (an operator pane) reads its runtime's value.
    """
    for driver in _runtime_drivers(agent_runtime):
        declared = driver.capability_report().get(key)
        if declared is not None:
            return declared
    return None


def runtime_host[T](agent_runtime: str, protocol: type[T]) -> T | None:
    """The first registered driver of ``agent_runtime`` that implements ``protocol``."""
    return next((driver for driver in _runtime_drivers(agent_runtime) if isinstance(driver, protocol)), None)


def operator_registration_type(agent_runtime: str) -> type[OperatorRegistration] | None:
    """How a hand-launched pane of this runtime qualifies, from its operator driver; None when it cannot."""
    driver = _REGISTRY.get((agent_runtime, OPERATOR_HOST))
    return driver.registration_type() if isinstance(driver, OperatorRegistrationHost) else None


def shutdown_all_drivers() -> None:
    """Terminate every tracked worker across every registered host driver
    that has a ``shutdown`` method (currently just ``headless``) — wired
    into ``plugin.py``'s ``stop_services`` so a graceful shutdown/restart
    never leaves an orphaned worker process burning tokens with nothing
    tracking it."""
    seen: set[int] = set()
    for driver in _REGISTRY.values():
        # The degenerate operator driver may be registered for more than one
        # runtime.  A shared future driver must still be shut down once.
        if id(driver) in seen:
            continue
        seen.add(id(driver))
        shutdown = getattr(driver, "shutdown", None)
        if callable(shutdown):
            shutdown()


def _resolve_host_name(requested_host: str | None) -> str:
    if requested_host is not None and not requested_host.strip():
        raise HostNotDeclaredError()
    return (requested_host or os.environ.get(_ENV_FLEET_SESSION_HOST) or DEFAULT_HOST).strip()


def resolve_host_driver(
    requested_host: str | None,
    agent_runtime: str,
) -> tuple[HostDriver, str]:
    """Resolve ``requested_host`` (per-spawn override) or the
    ``FLEET_SESSION_HOST`` env default to the driver registered for
    ``(agent_runtime, host)``.

    A runtime no registered driver serves raises
    :class:`AgentRuntimeNotSupportedError` naming the registered runtimes.
    An explicitly BLANK override (``""``/whitespace — distinct from
    ``None``, "no override supplied") raises :class:`HostNotDeclaredError`
    rather than silently falling through to the env/default chain: a caller
    that explicitly declared "no host" gets refused, never a substitute it
    never asked for (C3). ``None`` (the ordinary case — no per-spawn
    override) falls through to the env var, then :data:`DEFAULT_HOST`.
    Raises :class:`HostMechanismMissingError` when the resolved name has no
    driver registered for that runtime.
    """
    runtimes = supported_agent_runtimes()
    if agent_runtime not in runtimes:
        raise AgentRuntimeNotSupportedError(agent_runtime, runtimes)
    host = _resolve_host_name(requested_host)
    driver = _REGISTRY.get((agent_runtime, host))
    if driver is None:
        registered = sorted(key[1] for key in _REGISTRY if key[0] == agent_runtime)
        raise HostMechanismMissingError(
            host,
            f"no host driver registered for agent_runtime={agent_runtime!r}, host={host!r} in this build (registered: {registered}) — pass one of those or wait for a new host driver to land.",
        )
    return driver, host


__all__ = [
    "DEFAULT_HOST",
    "AcceptedTurnRecordingHost",
    "AcceptedTurnUnavailableError",
    "AcceptedUserTurn",
    "DrainNoticeChannel",
    "EndRefusalHost",
    "EndedWindowHost",
    "IdleOnlyDrainChannel",
    "OperatorRegistrationHost",
    "PermissionPromptHost",
    "GENERATION_WITNESS_CAPABILITY",
    "PICKUP_FIRST_DOORBELL",
    "PICKUP_MODEL_CAPABILITY",
    "PICKUP_SCHEDULED",
    "PROVIDER_ENV_CAPABILITY",
    "WITNESS_CHANNEL_ACKNOWLEDGED",
    "WITNESS_SESSION_MAPPING",
    "operator_registration_type",
    "runtime_capability",
    "runtime_host",
    "AGENT_RUNTIME_CLAUDE_CODE",
    "AGENT_RUNTIME_CODEX",
    "BUILT_IN_PROVIDER",
    "OPERATOR_HOST",
    "QUALIFICATION_HOST",
    "SYNTHETIC_HOST",
    "AgentRuntimeMissingError",
    "AgentRuntimeNotSupportedError",
    "ClearVerifyingDriverChannel",
    "SubmitVerifyingDriverChannel",
    "DriveVerifyingDriverChannel",
    "DriverChannel",
    "DriverChannelSendError",
    "HarnessProviderConflictError",
    "HostCannotSpawnError",
    "HostDriver",
    "HostDriverProvider",
    "HostMechanismMissingError",
    "HostNotDeclaredError",
    "LoadedPlugins",
    "OperatorHostDriver",
    "SyntheticHostDriver",
    "collect_harness_providers",
    "resolve_host_driver",
    "row_agent_runtime",
    "shutdown_all_drivers",
    "supported_agent_runtimes",
]
