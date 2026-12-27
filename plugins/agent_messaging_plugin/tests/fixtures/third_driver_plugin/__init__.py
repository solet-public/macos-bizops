"""A third worker harness that registers from its own package (chg_cc341da9, Plan A).

The plugin supplies one host driver for ``("fixture_runtime", "fixture_host")`` and one
runtime adapter. It uses only the messaging plugin's published provider protocols
(``host_drivers`` and ``runtime_adapters``), so adding it needs no edit under
``agent_messaging_plugin/src``. The driver records every spawn spec and starts nothing,
and the adapter's harness list names one model and counts each read.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ananta.core.plugins.plugin_base import PluginBase

from agent_messaging_plugin.model_capability_harness import STATUS_OK, HarnessList, HarnessModel, RuntimeAdapter

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from agent_messaging_plugin.model_capability_harness import HarnessContext

FIXTURE_RUNTIME = "fixture_runtime"
FIXTURE_HOST = "fixture_host"
FIXTURE_PROVIDER = "fixture-labs"
FIXTURE_CREATOR = "fixture labs"
FIXTURE_MODEL = "fixture-model-1"
FIXTURE_EFFORT = "high"


class FixtureHostDriver:
    """A host driver that records each spawn spec and runs no process."""

    def __init__(self) -> None:
        self.specs: list[dict[str, object]] = []
        self.terminated: list[str] = []

    def spawn(self, spec: Mapping[str, object]) -> str:
        self.specs.append(dict(spec))
        return f"fixture-ref-{len(self.specs)}"

    def alive(self, host_ref: str) -> bool:
        return host_ref not in self.terminated

    def terminate(self, host_ref: str, grace_seconds: int) -> None:
        del grace_seconds
        self.terminated.append(host_ref)

    def driver_channel(self, host_ref: str) -> None:
        del host_ref

    def capability_report(self) -> dict[str, object]:
        # The CLI this host would start takes the first message as its launch prompt.
        return {"host": FIXTURE_HOST, "topology": "fixture", "inspectable_via": [], "first_turn_on_launch": True}

    def verify_config(self) -> list[str]:
        return []


class ThirdDriverPlugin(PluginBase):
    """A loaded plugin that provides a host driver and a runtime adapter for its own runtime."""

    def __init__(self, name: str = "third_driver_plugin") -> None:
        super().__init__()
        self.name = name
        self.driver = FixtureHostDriver()
        self.harness_reads = 0

    def host_drivers(self) -> Mapping[tuple[str, str], FixtureHostDriver]:
        return {(FIXTURE_RUNTIME, FIXTURE_HOST): self.driver}

    def runtime_adapters(self) -> Sequence[RuntimeAdapter]:
        return (
            RuntimeAdapter(
                FIXTURE_RUNTIME,
                FIXTURE_PROVIDER,
                frozenset({FIXTURE_CREATOR}),
                self._read_harness,
                re.compile(r"^fixture(?:-[a-z0-9]+)+$"),
                _derive_id,
            ),
        )

    def _read_harness(self, context: HarnessContext) -> HarnessList:
        del context
        self.harness_reads += 1
        return HarnessList(FIXTURE_RUNTIME, STATUS_OK, (HarnessModel(FIXTURE_MODEL, (FIXTURE_EFFORT,), True, "main"),), "fixture", "one fixture model", "", "")


def _derive_id(base_name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", base_name.lower()).strip("-")


__all__ = [
    "FIXTURE_CREATOR",
    "FIXTURE_EFFORT",
    "FIXTURE_HOST",
    "FIXTURE_MODEL",
    "FIXTURE_PROVIDER",
    "FIXTURE_RUNTIME",
    "FixtureHostDriver",
    "ThirdDriverPlugin",
]
