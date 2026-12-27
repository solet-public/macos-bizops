"""Hermetic engine proof for interrupted apply resume without duplicate mutation."""

from __future__ import annotations

import sys

import discovered_decision_support as support
from discovered_decision_scenarios import run_journal_resume_round_trip_scenario
from solet_manager import host_option_binding
from solet_manager.host_platform import HostPlatform, ModelAvailability


def _declared_host() -> HostPlatform:
    return HostPlatform("27.0", "arm64", ModelAvailability(True, "AVAILABLE"), lm_studio=True)


host_option_binding.read_host_platform = _declared_host


def main() -> int:
    run_journal_resume_round_trip_scenario()
    print(f"journal_resume_round_trip_smoke OK: {support._checks} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
