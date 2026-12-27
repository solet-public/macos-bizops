"""Focused LM Studio bootstrap-route assertions for the adapter smoke."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

_LM_STUDIO_ROUTES = (
    ("install_lm_studio", "setup::lm_studio.install"),
    ("start_lm_studio_server", "setup::lm_studio.start_server"),
    ("pull_lm_studio_embedding_model", "setup::lm_studio.pull_embedding"),
    ("load_lm_studio_embedding_model", "setup::lm_studio.load_embedding"),
    ("pull_lm_studio_inference_model", "setup::lm_studio.pull_inference"),
    ("load_lm_studio_inference_model", "setup::lm_studio.load_inference"),
    ("install_lm_studio_login_agent", "setup::lm_studio.install_login_agent"),
    ("lm_studio_cli_available", "setup::lm_studio.cli_available"),
    ("lm_studio_server_ready", "setup::lm_studio.server_ready"),
    ("lm_studio_embedding_artifact_present", "setup::lm_studio.embedding_artifact_present"),
    ("lm_studio_embedding_model_served", "setup::lm_studio.embedding_model_served"),
    ("lm_studio_inference_artifact_present", "setup::lm_studio.inference_artifact_present"),
    ("lm_studio_inference_model_served", "setup::lm_studio.inference_model_served"),
    ("lm_studio_login_agent_valid", "setup::lm_studio.login_agent_valid"),
    ("lm_studio_jit_disabled", "setup::lm_studio.jit_disabled"),
)
_VALID_INPUTS = {
    "embeddings_implementation": "lm_studio",
    "inference_implementation": "lm_studio",
    "lm_studio_base_url": "http://127.0.0.1:1234/v1",
}
_INVALID_INPUTS = {**_VALID_INPUTS, "lm_studio_base_url": "http://not-the-reviewed-loopback/v1"}


def _no_host_command(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
    raise AssertionError("invalid LM Studio inputs must not invoke a host command")


def _failing_pull_runner(calls: list[list[str]]) -> Any:
    """Record the vendor command the bridge runs, and fail it so nothing is watched."""

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, "", "fixture refusal")

    return run


def check_lm_studio_routes(
    *,
    module: ModuleType,
    root: Path,
    repository_root: Path,
    request_factory: Any,
    execute: Any,
    check: Any,
) -> None:
    """Every declared LM Studio route must resolve under base Python."""
    for operation_id, operation_ref in _LM_STUDIO_ROUTES:
        response = execute(
            module,
            request_factory(
                root,
                operation_id=operation_id,
                operation_ref=operation_ref,
                public_inputs=_INVALID_INPUTS,
            ),
            _no_host_command,
            lambda _name: None,
        )
        check(
            response["checkpoint_status"] == "blocked" and response["error_kind"] == "lm_studio_inputs_invalid",
            f"{operation_id} resolves through the base-Python LM Studio adapter",
        )
    target = root / "lm-studio-target"
    registry = target / "plugins/github_midwife_plugin/knowledge_base/profile_templates/lm_studio_models.yaml"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        (repository_root / "plugins/github_midwife_plugin/knowledge_base/profile_templates/lm_studio_models.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    home = root / "lm-studio-home"
    with patch.dict(os.environ, {"HOME": str(home)}):
        preview = execute(
            module,
            request_factory(
                target,
                operation_id="pull_lm_studio_embedding_model",
                operation_ref="setup::lm_studio.pull_embedding",
                public_inputs=_VALID_INPUTS,
            ),
            _no_host_command,
            lambda _name: None,
        )
        install = execute(
            module,
            request_factory(
                target,
                operation_id="install_lm_studio",
                operation_ref="setup::lm_studio.install",
                phase="apply",
                purpose=None,
                approval="sha256:" + "b" * 64,
                public_inputs=_VALID_INPUTS,
            ),
            _no_host_command,
            lambda _name: None,
        )
    check(
        preview["checkpoint_status"] == "pending" and preview["planned_actions"][0]["id"] == "lm_studio.pull_embedding",
        "base-Python LM Studio pull preview validates the pinned registry without host commands",
    )
    check(
        install["checkpoint_status"] == "blocked" and install["error_kind"] == "lm_studio_not_installed",
        "setup does not install LM Studio: a missing CLI is reported and nothing runs",
    )
    cli = home / ".lmstudio/bin/lms"
    cli.parent.mkdir(parents=True)
    cli.write_text("fixture executable\n", encoding="utf-8")
    cli.chmod(0o700)
    calls: list[list[str]] = []
    with patch.dict(os.environ, {"HOME": str(home)}):
        pulled = execute(
            module,
            request_factory(
                target,
                operation_id="pull_lm_studio_embedding_model",
                operation_ref="setup::lm_studio.pull_embedding",
                phase="apply",
                purpose=None,
                approval="sha256:" + "b" * 64,
                public_inputs=_VALID_INPUTS,
            ),
            _failing_pull_runner(calls),
            lambda _name: None,
        )
    check(
        pulled["checkpoint_status"] == "failed" and [command[:2] for command in calls] == [[str(cli), "get"]],
        "apply runs the reviewed vendor vector through the base-Python bridge",
    )
