#!/usr/bin/env python3
"""The router probe waits, bounded, for a solet in its first start (prb_8b9fb807).

Time is a virtual clock injected through ``monotonic=`` and ``sleep=``: nothing here really sleeps.

Run::

    .venv/bin/python3 plugins/github_midwife_plugin/tests/router_ready_wait_smoke.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "ananta" / "src"))
sys.path.insert(0, str(ROOT / "plugins" / "github_midwife_plugin" / "src"))

from github_midwife_plugin import installation_state_doctor as doctor  # noqa: E402
from github_midwife_plugin.setup_adapter_contract import AdapterRequest, JsonObject  # noqa: E402
from github_midwife_plugin.setup_adapter_runtime import CommandOutcome  # noqa: E402

ROUTER_PLUGIN = "macos_self_deployment_plugin"
UNREACHABLE = CommandOutcome(1, False, 1, "", "connection refused")
ACTIVE = "solet-blue-0123abcd"


def _valid() -> CommandOutcome:
    status = {
        "active_color": "blue",
        "active_instance_id": ACTIVE,
        "colors": [{"color": "blue", "instance_id": ACTIVE, "status": "active"}],
    }
    body = {"result": {"success": True, "error": None, "router_status": status}}
    return CommandOutcome(0, False, 1, json.dumps(body), "")


class _Runtime:
    """Serves the scripted ``swap_status`` answers in order, then repeats the last one."""

    def __init__(self, *answers: CommandOutcome) -> None:
        self.home = Path("/fixture/home")
        self.answers = list(answers)
        self.calls = 0

    def run(self, argv: tuple[str, ...], **_ignored: object) -> CommandOutcome:
        assert argv[1:3] == ("call", "service_interface::local_self_deployment_service::swap_status"), argv
        self.calls += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _router(runtime: _Runtime, timeout_seconds: int, purpose: str, plugin: str = ROUTER_PLUGIN) -> tuple[JsonObject, _Clock]:
    with tempfile.TemporaryDirectory() as raw:
        target = Path(raw)
        manifest = target / "profile" / "config" / "manifest.yaml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(f"profile_name: fixture\nplugins:\n- {plugin}\n", encoding="utf-8")
        request = AdapterRequest(
            request_id="8f2f3ed3-03fc-4f58-915e-eb400a172a67",
            operation_id="router_ready",
            operation_ref="service_interface::local_self_deployment_service.swap_status",
            phase="probe",
            probe_purpose=purpose,
            attempt=1,
            name="iris",
            target=target,
            flow_source_revision="a" * 40,
            answers_fingerprint="sha256:" + "b" * 64,
            approval_fingerprint=None,
            dry_run=True,
            timeout_seconds=timeout_seconds,
            public_inputs={},
        )
        clock = _Clock()
        return doctor.router(request, runtime, monotonic=clock.monotonic, sleep=clock.sleep), clock  # type: ignore[arg-type]


class RouterWaitsForAFirstStart(unittest.TestCase):
    def test_unreachable_twice_then_valid_is_verified(self) -> None:
        runtime = _Runtime(UNREACHABLE, UNREACHABLE, _valid())
        result, clock = _router(runtime, 210, "stage_exit")
        self.assertEqual(result["checkpoint_status"], "verified")
        self.assertEqual((runtime.calls, clock.sleeps), (3, [5.0, 5.0]))

    def test_a_dead_solet_blocks_with_the_same_error_after_the_budget(self) -> None:
        for purpose in ("stage_exit", "completion"):
            with self.subTest(purpose):
                result, clock = _router(_Runtime(UNREACHABLE), 210, purpose)
                self.assertEqual(result["checkpoint_status"], "blocked")
                self.assertEqual(result["error_kind"], "router_unreachable")
                self.assertEqual(sum(clock.sleeps), 120.0)

    def test_a_small_budget_or_another_purpose_observes_once(self) -> None:
        for timeout, purpose in ((30, "stage_exit"), (210, "post_apply")):
            with self.subTest(purpose=purpose, timeout=timeout):
                runtime = _Runtime(UNREACHABLE)
                result, clock = _router(runtime, timeout, purpose)
                self.assertEqual(result["error_kind"], "router_unreachable")
                self.assertEqual((runtime.calls, clock.sleeps), (1, []))

    def test_a_profile_without_the_router_is_not_applicable(self) -> None:
        runtime = _Runtime(UNREACHABLE)
        result, _ = _router(runtime, 210, "stage_exit", plugin="other_plugin")
        self.assertEqual(result["checkpoint_status"], "not_applicable")
        self.assertEqual(runtime.calls, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
