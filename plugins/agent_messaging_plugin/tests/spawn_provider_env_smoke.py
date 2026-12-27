#!/usr/bin/env python3
"""Per-spawn provider overlay: request parsing, host applicability, host spec, and one end-to-end spawn.

Offline. The native lifecycle uses in-memory state and injected host or process boundaries.
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [
    str(REPO_ROOT),
    str(REPO_ROOT / "ananta" / "src"),
    str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"),
    str(Path(__file__).parent),
]

import headless_adapter_smoke as headless  # noqa: E402
import session_lifecycle_verbs_smoke as base  # noqa: E402

from agent_messaging_plugin import headless_adapter, session_hosts  # noqa: E402
from agent_messaging_plugin.bridge_runtime_config import _SessionLifecyclePolicyConfig  # noqa: E402
from agent_messaging_plugin.session_spawn_params import _spawn_session_request_from_params  # noqa: E402
from agent_messaging_plugin.spawn_provider_env import (  # noqa: E402
    provider_env_host_spec,
    refuse_unapplied_provider_env,
)
from agent_messaging_plugin.verb_errors import VerbError  # noqa: E402

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


_BASE_RAW: dict[str, object] = {
    "agent_runtime": "claude_code",
    "model": "fixture-model",
    "effort": "high",
    "workspace": "/",
    "first_message": "fixture first message",
}
_POLICY = _SessionLifecyclePolicyConfig()
_BEDROCK = {"CLAUDE_CODE_USE_BEDROCK": "1"}
_PROXY_VALUE = "https://provider.example.invalid"
_PROXY = {"ANTHROPIC_BASE_URL": _PROXY_VALUE}


def test_parse_is_request_local() -> None:
    first = _spawn_session_request_from_params({**_BASE_RAW, "provider_env": _BEDROCK}, {"call_context": None}, _POLICY)
    second = _spawn_session_request_from_params({**_BASE_RAW, "provider_env": _PROXY}, {"call_context": None}, _POLICY)
    unset = _spawn_session_request_from_params(dict(_BASE_RAW), {"call_context": None}, _POLICY)
    _check(first.provider_env == _BEDROCK and second.provider_env == _PROXY, "two requests each carry their own overlay")
    _check(unset.provider_env == {} and unset.provider_env is not first.provider_env, "an omitted overlay parses to a fresh empty mapping")
    first.provider_env["INJECTED"] = "x"
    _check("INJECTED" not in second.provider_env and "INJECTED" not in unset.provider_env, "mutating one request's overlay leaves the others untouched")
    try:
        _spawn_session_request_from_params({**_BASE_RAW, "provider_env": {"ANTHROPIC_BASE_URL": 1}}, {"call_context": None}, _POLICY)
    except VerbError as exc:
        _check(exc.code == "provider_env_invalid", "a non-string overlay value is refused as provider_env_invalid")
    else:
        _check(False, "a non-string overlay value is refused as provider_env_invalid")


def test_host_applicability_matrix() -> None:
    claude = _spawn_session_request_from_params({**_BASE_RAW, "provider_env": _PROXY}, {"call_context": None}, _POLICY)
    codex = replace(claude, agent_runtime="codex")
    unset = _spawn_session_request_from_params(dict(_BASE_RAW), {"call_context": None}, _POLICY)
    refused: dict[str, str] = {}
    for label, request, host in (
        ("tmux", claude, "tmux"),
        ("headless", claude, "headless"),
        ("operator", claude, "operator"),
        ("codex-tmux", codex, "tmux"),
    ):
        try:
            refuse_unapplied_provider_env(request, host)
        except VerbError as exc:
            refused[label] = exc.code
            _check(_PROXY_VALUE not in exc.message, f"{label} refusal names keys, never values")
    _check("tmux" not in refused, "a Claude overlay on the tmux host (which applies it) is accepted")
    _check("headless" not in refused, "a Claude overlay on headless is accepted")
    _check(
        refused.get("operator") == "provider_selection_not_applied_by_host",
        "operator refuses a Claude overlay",
    )
    _check(
        refused.get("codex-tmux") == "provider_unsupported_for_runtime",
        "a codex runtime refuses the Claude overlay with the runtime code, even on tmux",
    )
    refuse_unapplied_provider_env(unset, "headless")
    _check(True, "an empty overlay passes the applicability check on any host")


def test_host_spec_entry() -> None:
    claude = _spawn_session_request_from_params({**_BASE_RAW, "provider_env": _PROXY}, {"call_context": None}, _POLICY)
    unset = _spawn_session_request_from_params(dict(_BASE_RAW), {"call_context": None}, _POLICY)
    entry = provider_env_host_spec(claude)
    _check(dict(entry) == {"provider_env": _PROXY}, "a non-empty overlay is the only key of the host spec entry")
    _check(dict(provider_env_host_spec(unset)) == {}, "an ordinary spawn adds no host spec key")
    _check(entry["provider_env"] is not claude.provider_env, "the host spec entry is a copy, not the request's own mapping")


class _CapturingChannel:
    def insert(self, text: str) -> None:
        del text

    def submit(self) -> None:
        return None

    def send(self, text: str) -> None:
        del text


class _SpecCapturingDriver:
    """Records every host spawn spec; the channel satisfies DriverChannel."""

    def __init__(self) -> None:
        self.specs: list[dict[str, object]] = []
        self.channel = _CapturingChannel()

    def spawn(self, spec: object) -> str:
        self.specs.append(dict(cast(dict[str, object], spec)))
        return "fake-host-ref"

    def alive(self, host_ref: str) -> bool:
        del host_ref
        return True

    def terminate(self, host_ref: str, grace_seconds: int) -> None:
        del host_ref, grace_seconds

    def driver_channel(self, host_ref: str) -> _CapturingChannel:
        del host_ref
        return self.channel

    def capability_report(self) -> dict[str, object]:
        return {"applies_provider_env": True}  # it stands in for the tmux driver

    def verify_config(self) -> list[str]:
        return []


def test_end_to_end_host_spec_carries_overlay_and_result_does_not_echo_it() -> None:
    state = base._state()
    key = (session_hosts.AGENT_RUNTIME_CLAUDE_CODE, "tmux")
    original_driver = session_hosts._REGISTRY[key]  # noqa: SLF001 -- test seam
    capturing = _SpecCapturingDriver()
    session_hosts._REGISTRY[key] = capturing  # noqa: SLF001 -- test seam
    overlay_value = "host-spec-fixture-value-5510"
    try:
        result = base.spawn_session(
            state,
            base._spawn_req(
                host="tmux",
                visibility="tmux",
                label="label-provider-env-host-spec",
                provider_env={"PROVIDER_FIXTURE_KEY": overlay_value},
            ),
        )
        _check(
            len(capturing.specs) == 1 and capturing.specs[0].get("provider_env") == {"PROVIDER_FIXTURE_KEY": overlay_value},
            "the tmux host spawn spec carries the provider overlay",
        )
        _check(overlay_value not in repr(result), "the spawn result never echoes the overlay value")
        base.terminate_session(state, agent_instance_id=str(result["agent_instance_id"]), directed_by="operator:none")
    finally:
        session_hosts._REGISTRY[key] = original_driver  # noqa: SLF001 -- test seam


class _ChildCapture:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.pipes: list[io.StringIO] = []

    def popen(self, argv: list[str], *, env: dict[str, str], **kwargs: Any) -> headless._FakeProc:
        self.calls.append((argv, dict(env)))
        proc = headless._FakeProc(pid=4200 + len(self.calls))
        stdin, stdout, stderr = (
            io.StringIO(),
            io.StringIO('{"type":"system","subtype":"init"}\n'),
            io.StringIO(),
        )
        self.pipes.extend((stdin, stdout, stderr))
        proc.stdin, proc.stdout, proc.stderr = cast(Any, (stdin, stdout, stderr))
        return proc


_BEDROCK_SELECTION = _BEDROCK | {"AWS_REGION": "bedrock-fixture-region-5510"}
_PROVIDER_BASELINE = {
    "CLAUDE_CODE_USE_BEDROCK": "0",
    "AWS_REGION": "baseline-fixture-region",
    "ANTHROPIC_BASE_URL": "https://baseline.example.invalid",
}


@contextmanager
def _headless_fixture() -> Generator[tuple[headless_adapter.HeadlessHostDriver, _ChildCapture]]:
    capture = _ChildCapture()
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.dict(os.environ, _PROVIDER_BASELINE),
        patch.object(headless_adapter, "_MANAGED_SETTINGS_PATHS", ()),
    ):
        os.environ.pop("FLEET_HEADLESS_TOOL_ALLOWLIST", None)
        driver = headless._configured_driver(Path(tmp), popen_fn=capture.popen)
        try:
            yield driver, capture
        finally:
            for pipe in capture.pipes:
                pipe.close()


def _check_worker_pair(
    capture: _ChildCapture,
    index: int,
    result: dict[str, Any],
    overlay: dict[str, str],
) -> None:
    worker_argv, worker = capture.calls[index * 2]
    watcher_argv, watcher = capture.calls[index * 2 + 1]
    expected = _PROVIDER_BASELINE | overlay
    _check(
        all(worker[key] == value for key, value in expected.items()),
        "worker receives its request selection over the baseline",
    )
    _check(worker == watcher | overlay, "only the worker receives the overlay delta")
    _check(
        all(watcher[key] == value == os.environ[key] for key, value in _PROVIDER_BASELINE.items()),
        "watcher and parent retain provider baseline",
    )
    _check(
        all(value not in repr((worker_argv, watcher_argv, result)) for value in (_PROXY_VALUE, _BEDROCK_SELECTION["AWS_REGION"])),
        "selected provider values stay out of argv and result",
    )
    instance = result["agent_instance_id"]
    _check(
        worker["AGENT_INSTANCE_ID"] == instance and worker["AGENT_SESSION_ID"] == f"ases-{instance}",
        "worker identity matches native launch",
    )
    _check(
        worker["FLEET_TRANSPORT"] == "watch" and result["host_ref"] == str(4201 + 2 * index),
        "watch transport returns the worker host ref",
    )


def test_headless_provider_env_worker_isolation() -> None:
    state = base._state()
    key = (session_hosts.AGENT_RUNTIME_CLAUDE_CODE, "headless")
    with (
        _headless_fixture() as (driver, capture),
        patch.dict(session_hosts._REGISTRY, {key: driver}),
    ):  # noqa: SLF001
        for index, overlay in enumerate((_BEDROCK_SELECTION, _PROXY, {})):
            result = base.spawn_session(
                state,
                base._spawn_req(
                    host="headless",
                    visibility="headless",
                    transport="watch",
                    label=f"provider-headless-{index}",
                    **({"provider_env": overlay} if overlay else {}),
                ),
            )
            _check_worker_pair(capture, index, result, overlay)


def test_headless_provider_env_child_boundary() -> None:
    with _headless_fixture() as (driver, capture):
        spec = {"agent_instance_id": "agi-provider-fixture", "transport": "watch"}
        driver.spawn({**spec, "provider_env": _PROXY})
        _check(
            capture.calls[0][1]["ANTHROPIC_BASE_URL"] == _PROXY_VALUE,
            "direct headless child receives the overlay",
        )
        driver.spawn({**spec, "provider_env": {}})
        _check(
            capture.calls[2][1]["ANTHROPIC_BASE_URL"] == _PROVIDER_BASELINE["ANTHROPIC_BASE_URL"],
            "empty overlay preserves the baseline",
        )
        _check_invalid_headless_overlays(driver, capture, spec)


def _check_invalid_headless_overlays(
    driver: headless_adapter.HeadlessHostDriver,
    capture: _ChildCapture,
    spec: dict[str, str],
) -> None:
    managed = "FLEET_HEADLESS_TOOL_ALLOWLIST"
    for overlay, collision in (
        ({managed: _PROXY_VALUE}, True),
        ([_PROXY_VALUE], False),
        ({"": _PROXY_VALUE}, False),
        ({"BAD=NAME": _PROXY_VALUE}, False),
        ({"BAD\0NAME": _PROXY_VALUE}, False),
        ({"GOOD": _PROXY_VALUE + "\0"}, False),
        ({"GOOD": 1}, False),
        ({"GOOD": _PROXY_VALUE + "\ud800"}, False),
    ):
        before = len(capture.calls)
        try:
            driver.spawn({**spec, "provider_env": overlay})
        except session_hosts.HostCannotSpawnError as exc:
            _check(_PROXY_VALUE not in str(exc), "headless refusal excludes the selected value")
            if collision:
                _check(managed in str(exc), "unarmed managed key collision identifies the key")
        else:
            _check(False, "invalid headless overlay is refused")
        _check(len(capture.calls) == before, "headless validation precedes Popen")


def main() -> int:
    test_headless_provider_env_worker_isolation()
    test_headless_provider_env_child_boundary()
    test_parse_is_request_local()
    test_host_applicability_matrix()
    test_host_spec_entry()
    test_end_to_end_host_spec_carries_overlay_and_result_does_not_echo_it()
    print()
    print(f"PASSED: {_passed}")
    print(f"FAILED: {len(_failed)}")
    for label in _failed:
        print(f"  - {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
