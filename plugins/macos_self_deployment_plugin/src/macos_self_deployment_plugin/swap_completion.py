"""The end of a swap."""

from __future__ import annotations

import logging
import os
import signal
import time
from typing import Any, Final

from macos_self_deployment_plugin import drain_sentinel, process_identity, runtime_paths, stand_by
from macos_self_deployment_plugin.constants import (
    DEFAULT_PRIOR_TERM_GRACE_SECONDS,
    DEFAULT_PRIOR_TERM_POLL_INTERVAL_SECONDS,
    FINISHER_ESCALATION_NEEDS_INTERVENTION,
    STATUS_COMPLETED,
    STATUS_INCOMPLETE_PRIOR_MAY_BE_ALIVE,
)
from macos_self_deployment_plugin.pending_finisher import PendingFinisher, clear_pending_finisher, pending_finisher_path, read_pending_finisher
from macos_self_deployment_plugin.router_client import RouterClientError
from macos_self_deployment_plugin.self_runtime import SelfRuntime

# The one finisher step-status meaning "the prior may STILL be alive" — SIGTERM
# was denied (PermissionError), unlike the converged statuses (gone / killed /
# pid-reused). complete_swap must NOT clear the durable record on this status, so
# the heartbeat backstop can retry (symmetry with the backstop's TERMINATE_FAILED
# which likewise preserves the record).
_PRIOR_SIGTERM_DENIED: Final[str] = "prior_sigterm_denied"
# ``complete_swap`` step-status for a prior that ignored SIGTERM for the whole
# grace window on a record whose ``escalation`` forbids SIGKILL (the
# reconciliation / ``cutover_release`` channel — iss_8d1ec833, property
# ``no_sigkill_reachable_from_this_channel``). The prior is still alive and
# no further signal was sent; like ``_PRIOR_SIGTERM_DENIED`` the durable record
# is KEPT so the backstop can re-verify, and the operator must act.
_PRIOR_SIGTERM_TIMEOUT_NEEDS_INTERVENTION: Final[str] = "prior_sigterm_timeout_needs_intervention"
_PRIOR_SIGKILL_EXIT_UNCONFIRMED: Final[str] = "prior_sigkill_exit_unconfirmed"
_PRIOR_IDENTITY_UNAVAILABLE: Final[str] = "prior_identity_unavailable"
# The step-statuses on which ``complete_swap`` keeps the durable record: the
# prior is possibly alive and this finisher can do nothing more about it.
_PRIOR_RECORD_KEPT_STATUSES: Final[frozenset[str]] = frozenset(
    {
        _PRIOR_SIGTERM_DENIED,
        _PRIOR_SIGTERM_TIMEOUT_NEEDS_INTERVENTION,
        _PRIOR_SIGKILL_EXIT_UNCONFIRMED,
        _PRIOR_IDENTITY_UNAVAILABLE,
    },
)
_PRIOR_RECORD_KEPT_STEP: Final[dict[str, str]] = {
    _PRIOR_SIGTERM_DENIED: "pending_finisher_kept_sigterm_denied",
    _PRIOR_SIGKILL_EXIT_UNCONFIRMED: "pending_finisher_kept_sigkill_exit_unconfirmed",
    _PRIOR_IDENTITY_UNAVAILABLE: "pending_finisher_kept_identity_unavailable",
    _PRIOR_SIGTERM_TIMEOUT_NEEDS_INTERVENTION: ("pending_finisher_kept_sigterm_timeout_needs_intervention"),
}


def _wait_for_prior_exit(pid: int) -> bool:
    """Use the zombie-aware process check within one signal grace window."""
    deadline = time.monotonic() + DEFAULT_PRIOR_TERM_GRACE_SECONDS
    while time.monotonic() < deadline:
        if process_identity.process_exited(pid):
            return True
        time.sleep(DEFAULT_PRIOR_TERM_POLL_INTERVAL_SECONDS)
    return False


class SwapCompletion:
    """The finisher of a swap: stop the verified prior and unregister it."""

    def __init__(self, logger: logging.Logger, runtime: SelfRuntime) -> None:
        self._logger = logger
        self._runtime = runtime

    def complete_swap(
        self,
        prior_pid: int,
        prior_instance_id: str,
        prior_color: str,
    ) -> dict[str, Any]:
        """LocalSelfDeploymentServiceInterface impl — identity-verified SIGTERM + unregister.

        Held inside :func:`drain_sentinel.held` so the LaunchAgent's
        ``PathState`` predicate sees the sentinel for the entire SIGTERM +
        unregister window. The ``try/finally`` inside the context manager
        guarantees the sentinel is removed even if either step raises —
        without that guarantee a crash mid-drain would leave a stale
        sentinel that suppressed all future LaunchAgent respawns.

        Codex round-2 B2·3: the normal (action-driven) finisher and the
        heartbeat backstop now share ONE source of truth — the durable
        pending-finisher record — and the SAME PID-reuse guard. The prior is
        SIGTERM'd ONLY when its live start-time token still matches the token
        the swap captured (``process_identity``): a recycled pid is unmasked
        and unregistered-without-signalling, never killed. An ABSENT record
        means the backstop already converged (SIGTERM+unregister+clear) or no
        record was ever written — an idempotent no-op (no bare-pid kill). The
        action params are cross-checked against the record but the record is
        authoritative.
        """
        steps_completed: list[str] = []
        record_kept = False
        recovery: dict[str, str] = {}
        finisher_path = pending_finisher_path(runtime_paths.runtime_dir(), self._runtime.solet_name)
        with drain_sentinel.held(self._runtime.solet_name):
            record = read_pending_finisher(finisher_path)
            if record is None:
                steps_completed.append("pending_finisher_absent_noop")
            else:
                if record.prior_pid != prior_pid or record.prior_instance_id != prior_instance_id:
                    self._logger.warning(
                        "complete_swap action (pid=%d instance=%s) differs from the durable record (pid=%d instance=%s); trusting the record.",
                        prior_pid,
                        prior_instance_id,
                        record.prior_pid,
                        record.prior_instance_id,
                    )
                signal_status = self._signal_verified_prior(record)
                steps_completed.append(signal_status)
                steps_completed.append(self.safe_unregister(record.prior_instance_id))
                # Keep the durable identity for the backstop when exit is unconfirmed.
                record_kept = signal_status in _PRIOR_RECORD_KEPT_STATUSES
                if record_kept:
                    steps_completed.append(_PRIOR_RECORD_KEPT_STEP[signal_status])
                    recovery["recovery"] = (
                        (
                            f"Prior PID {record.prior_pid} may be alive. The pending-finisher record was kept. "
                            "The heartbeat backstop can independently observe exit and clear the record. "
                            "Automatic signalling is unavailable while the stored start token is missing. "
                            "Operator identity verification or intervention may be needed."
                        )
                        if record.prior_start_token is None
                        else (f"Prior PID {record.prior_pid} may be alive. The pending-finisher record was kept so the heartbeat backstop can re-verify the process and signal it again. To intervene, confirm the PID still belongs to the prior process before terminating it by hand.")
                    )
                else:
                    clear_pending_finisher(finisher_path)
                    steps_completed.append("pending_finisher_cleared")
                    stand_by.start_job(self._runtime.solet_name, self._logger)
        return {
            "status": STATUS_INCOMPLETE_PRIOR_MAY_BE_ALIVE if record_kept else STATUS_COMPLETED,
            "prior_exit_observed": record is not None and not record_kept,
            "prior_instance_id": record.prior_instance_id if record else prior_instance_id,
            "prior_color": record.prior_color if record else prior_color,
            "steps_completed": steps_completed,
            **recovery,
        }

    def _signal_verified_prior(self, record: PendingFinisher) -> str:
        """SIGTERM the prior ONLY if its live identity token still matches (B2·3).

        Mirrors the heartbeat backstop's identity gate so both finisher paths
        skip termination signals when the token is missing or mismatched. A
        missing token can be a failed probe, so check for exit separately.
        """
        live_token = process_identity.start_token(record.prior_pid)
        if live_token is None or record.prior_start_token is None:
            if record.prior_pid > 0 and process_identity.process_exited(record.prior_pid):
                return "prior_already_gone"
            return _PRIOR_IDENTITY_UNAVAILABLE
        if live_token != record.prior_start_token:
            return "prior_pid_reused_skip_sigterm"
        return self.signal_and_wait(record.prior_pid, escalation=record.escalation)

    def signal_and_wait(self, pid: int, *, escalation: str) -> str:
        """SIGTERM ``pid``; poll up to grace seconds; then act per ``escalation``.

        ``escalation`` is the durable record's policy
        (:attr:`PendingFinisher.escalation`): ``sigkill_after_grace`` keeps the
        ordinary service-driven ladder (SIGKILL on overrun);
        ``needs_intervention`` — the reconciliation / ``cutover_release``
        channel — returns ``prior_sigterm_timeout_needs_intervention`` on
        overrun and sends NOTHING further (iss_8d1ec833). Returns a step-status
        string for the result envelope.
        """
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return "prior_already_gone"
        except PermissionError as exc:
            self._logger.error("SIGTERM denied on pid=%d: %s", pid, exc)
            return _PRIOR_SIGTERM_DENIED
        if _wait_for_prior_exit(pid):
            return "prior_terminated_cleanly"
        if escalation == FINISHER_ESCALATION_NEEDS_INTERVENTION:
            self._logger.critical(
                "prior pid=%d is STILL ALIVE %.1fs after SIGTERM and this swap's record forbids SIGKILL (escalation=%s); record kept, manual intervention required",
                pid,
                DEFAULT_PRIOR_TERM_GRACE_SECONDS,
                escalation,
            )
            return _PRIOR_SIGTERM_TIMEOUT_NEEDS_INTERVENTION
        # Grace exhausted on the ordinary ladder — escalate to SIGKILL.
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return "prior_terminated_at_grace_boundary"
        return "prior_sigkilled" if _wait_for_prior_exit(pid) else _PRIOR_SIGKILL_EXIT_UNCONFIRMED

    def safe_unregister(self, instance_id: str) -> str:
        if self._runtime.router_client is None:
            return "unregister_skipped_no_client"
        try:
            result = self._runtime.router_client.unregister_color(instance_id)
        except RouterClientError as exc:
            self._logger.warning("unregister_color failed: %s", exc)
            return "unregister_failed"
        if result.get("unregistered"):
            return "unregister_succeeded"
        return "unregister_noop"
