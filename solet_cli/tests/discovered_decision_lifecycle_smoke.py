"""Registered aggregate smoke for discovered decisions and resumable lifecycle."""

from __future__ import annotations

import sys

import discovered_decision_support as support
from discovered_decision_scenarios import run_scenarios
from solet_manager import host_option_binding
from solet_manager.host_platform import HostPlatform, ModelAvailability


def _declared_host() -> HostPlatform:
    return HostPlatform("27.0", "arm64", ModelAvailability(True, "AVAILABLE"), lm_studio=True)


host_option_binding.read_host_platform = _declared_host


def main() -> int:
    run_scenarios()
    print(f"discovered_decision_lifecycle_smoke OK: {support._checks} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
