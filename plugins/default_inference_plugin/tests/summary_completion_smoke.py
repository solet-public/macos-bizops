#!/usr/bin/env python3
"""Smoke for the compaction summary of the default inference plugin.

Run::

    .venv/bin/python3 plugins/default_inference_plugin/tests/summary_completion_smoke.py

A provider double keeps what it is given and answers with a fixed text. The
expected messages are the ones the plugin sent before its summary moved into
``summary_completion``. No live LM Studio or network is used.
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "default_inference_plugin" / "src"))

from ananta.error_handling import PluginError  # noqa: E402
from ananta.interfaces import InferenceRequest  # noqa: E402
from ananta.services.context_management.compaction_types import CompactionRequest  # noqa: E402

import default_inference_plugin.plugin as plugin_module  # noqa: E402
from default_inference_plugin.plugin import Plugin  # noqa: E402

_SYSTEM_TEXT = "  You are the assistant.\u2019 Keep it short.\n\n## Built-in Processes\nold catalog\n\n## Core Processes\nold core\n\n## Kept Section\nstays here\n\n## IO Processes\nold io\n\n## Plan Execution\nold plan\n\n## Plugin Process Availability\nold list\n"
_SYSTEM_SENT = "You are the assistant.\u2019 Keep it short.\n## Kept Section\nstays here"
_PROMPT_HEAD = "Generate a concise summary of the following conversation.\n"
_PROMPT_TAIL = "\nConversation:\n[user]: Hi \u201cthere\u201d\n[unknown]: no role\n\nThe summary should:\n- Capture key points and decisions\n- Be 400 characters or less\n- Focus on information needed for future context\n\nSummary:"
_EARLIER = "\nExisting summary to incorporate:\nEarlier: we chose blue.\n"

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


class _Config:
    _values: dict[str, object] = {
        "base_url": "http://localhost:1234/v1",
        "model": "test-model",
        "timeout_seconds": 30,
        "temperature": 0.0,
        "max_tokens": 32,
    }

    def get(self, key: str) -> object | None:
        return self._values.get(key)

    def get_int(self, key: str) -> int:
        return int(str(self._values[key]))

    def get_float(self, key: str) -> float:
        return float(str(self._values[key]))


class _ConfigManager:
    def get_plugin_config_provider(self, _name: str) -> _Config:
        return _Config()


class _Provider:
    """Keeps every request and answers with ``answer``."""

    def __init__(self, *_args: object) -> None:
        self.requests: list[InferenceRequest] = []
        self.answer: dict[str, object] = {"action_status": "completed", "data": {"result": {"completion": "FIXED"}}}

    def generate_completion(self, request: InferenceRequest) -> dict[str, object]:
        self.requests.append(request)
        return self.answer


def _request(existing_summary: str | None) -> CompactionRequest:
    return CompactionRequest(
        context_id="ctx",
        messages_to_summarize=[{"role": "user", "content": "Hi \u201cthere\u201d"}, {"content": "no role"}],
        existing_summary=existing_summary,
        summary_budget_chars=400,
        max_tokens=64,
        temperature=0.2,
        reason="smoke",
    )


def _ready_plugin(app_home: str) -> Plugin:
    class _Orchestrator:
        APP_HOME = app_home
        config_manager = _ConfigManager()

    plugin = Plugin()
    plugin.orchestrator_ref = _Orchestrator()  # type: ignore[assignment]
    plugin.prepare_for_readiness()
    return plugin


def _check_summaries(plugin: Plugin, provider: _Provider) -> None:
    for existing, middle in ((None, ""), ("Earlier: we chose blue.", _EARLIER)):
        label = "with" if existing else "without"
        out = plugin.generate_compaction_summary(_request(existing))
        sent = provider.requests[-1]
        expected: list[dict[str, str]] = [
            {"role": "system", "content": _SYSTEM_SENT},
            {"role": "user", "content": _PROMPT_HEAD + middle + _PROMPT_TAIL},
        ]
        _check(sent.messages == expected, f"{label} an earlier summary: the messages are those of the base")
        _check(out == "FIXED", f"{label} an earlier summary: the provider's text is returned")
        _check(
            (sent.max_tokens, sent.temperature, sent.use_structured_output, sent.hide_from_context) == (64, 0.2, False, True),
            f"{label} an earlier summary: the request keeps its limits and stays hidden",
        )


def _check_error(plugin: Plugin, provider: _Provider) -> None:
    provider.answer = {"action_status": "error", "error": {"message": "boom"}}
    raised: PluginError | None = None
    try:
        plugin.generate_compaction_summary(_request(None))
    except PluginError as exc:
        raised = exc
    _check(raised is not None and str(raised) == "Completion failed: boom", "an error answer raises the same error and text")


def main() -> int:
    print("=== summary_completion_smoke ===")
    original_provider = plugin_module.LMStudioProvider
    original_logging = plugin_module.configure_plugin_logging
    setattr(plugin_module, "LMStudioProvider", _Provider)  # noqa: B010
    plugin_module.configure_plugin_logging = lambda *_args: logging.getLogger("summary_completion_smoke")
    try:
        with tempfile.TemporaryDirectory(prefix="summary-completion-smoke-") as home:
            prompts = Path(home) / "config" / "prompts"
            prompts.mkdir(parents=True)
            (prompts / "system.json").write_text(json.dumps({"prompt": {"system": _SYSTEM_TEXT}}), encoding="utf-8")
            plugin = _ready_plugin(home)
            provider: Any = plugin.provider
            _check_summaries(plugin, provider)
            _check_error(plugin, provider)
    finally:
        plugin_module.LMStudioProvider = original_provider
        plugin_module.configure_plugin_logging = original_logging
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
