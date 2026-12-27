"""LM Studio that is already there can be used, and setup never installs it.

Stand-ins for ``lms`` and the server only: no real LM Studio and no download.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "plugins/github_midwife_plugin/src"), str(ROOT / "solet_cli/src"), str(ROOT / "plugins/github_midwife_plugin/tests")]

from github_midwife_plugin import lm_studio_models, lm_studio_provisioning, setup_operations  # noqa: E402
from github_midwife_plugin.lm_studio_models import cli_path  # noqa: E402
from github_midwife_plugin.lm_studio_provisioning import operation_handlers, probe_handlers  # noqa: E402
from github_midwife_plugin.setup_adapter import dispatch_request  # noqa: E402
from github_midwife_plugin.setup_adapter_contract import AdapterRequest, JsonObject, JsonValue, result  # noqa: E402
from lm_studio_index_smoke import INDEX_REF, LOAD_REF, IndexRuntime  # noqa: E402
from lm_studio_provisioning_smoke import FixtureRuntime, request, write_artifact  # noqa: E402
from lm_studio_provisioning_smoke import request as _stand_in_request  # noqa: E402
from solet_manager import operation_executor  # noqa: E402
from solet_manager.adapter_protocol import OperationRequest, OperationResult  # noqa: E402
from solet_manager.adapters import AdapterRegistry  # noqa: E402
from solet_manager.contracts import ContractBundle  # noqa: E402
from solet_manager.plan_builder import PlannedOperation, ordered_operations, selected_operation_ids  # noqa: E402
from solet_manager.preview_rendering import approval_fingerprint  # noqa: E402
from solet_manager.release_lock import SeedLock  # noqa: E402
from solet_manager.transaction import Transaction  # noqa: E402

PULL_REFS = {"setup::lm_studio.pull_embedding": "embeddings", "setup::lm_studio.pull_inference": "inference"}
EMBEDDINGS_REF = "setup::models.configure_lm_studio_embeddings"


class _Stopped(FixtureRuntime):
    """A server that is not running refuses the connection."""

    def http_json(self, url: str, *, timeout_seconds: int, payload: JsonObject | None = None) -> tuple[int, JsonValue]:
        if not self.server:
            raise ConnectionRefusedError
        return super().http_json(url, timeout_seconds=timeout_seconds, payload=payload)


def _make_cli(home: Path) -> None:
    binary = cli_path(home)
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("fixture executable\n")
    binary.chmod(0o700)


def _dispatch(runtime: FixtureRuntime, value: AdapterRequest) -> JsonObject:
    with patch.object(lm_studio_provisioning, "reviewed_models", return_value=runtime.models):
        return dispatch_request(value, runtime)


def _preview(runtime: FixtureRuntime) -> dict[str, JsonObject]:
    references = sorted({*operation_handlers(), *probe_handlers()})
    return {reference: _dispatch(runtime, request(reference)) for reference in references}


def _fingerprint(answers: dict[str, JsonObject]) -> str:
    bundle = SimpleNamespace(flow_id="macos.repository_setup", source_revision="a" * 40)
    observations = {reference: {"checkpoint_status": answer["checkpoint_status"], "evidence": [{k: v for k, v in item.items() if k != "captured_at"} for item in cast("list[JsonObject]", answer["evidence"])]} for reference, answer in answers.items()}
    return approval_fingerprint(
        bundle=cast(Any, bundle),
        seed=cast(Any, SimpleNamespace(identity_dict=dict)),
        name="fixture",
        target=ROOT,
        plan=cast(Any, SimpleNamespace(answers={}, operations=())),
        probe_observations=cast("dict[str, Any]", {"operation_results": observations}),
        consent_states={},
        planned_actions=[],
        permission_preflight={"items": []},
    )


class _Reads:
    """Count the model bytes that reach the digest."""

    def __init__(self) -> None:
        self.calls: list[int] = []
        self._real: Callable[..., tuple[str, int]] = lm_studio_models._hash_model_stream  # pyright: ignore[reportPrivateUsage]

    def __call__(self, stream: BinaryIO, deadline: object) -> tuple[str, int]:
        digest, count = self._real(stream, deadline)
        self.calls.append(count)
        return digest, count


def check_bare_preview(home: Path) -> None:
    runtime = _Stopped(home)
    _make_cli(home)
    answers = _preview(runtime)
    for reference, answer in answers.items():
        assert answer["checkpoint_status"] in {"pending", "verified"}, (reference, answer["checkpoint_status"], answer["error_kind"])
    for reference in operation_handlers():
        answer = answers[reference]
        assert answer["checkpoint_status"] != "pending" or answer["planned_actions"], reference
    for reference, role in PULL_REFS.items():
        model = runtime.models[role]
        actions = cast("list[JsonObject]", answers[reference]["planned_actions"])
        target = str(actions[0]["target"])
        assert model.api_identifier in target and str(model.size_bytes) in target and model.filename in target, target
    assert runtime.commands == [] or all(command[:2] == ("/bin/launchctl", "print") for command in runtime.commands), runtime.commands


def check_stable_fingerprint(home: Path) -> None:
    runtime = FixtureRuntime(home)
    _make_cli(home)
    runtime.server = True
    for model in runtime.models.values():
        write_artifact(home, model)
        runtime.loaded.add(model.api_identifier)
    first = _fingerprint(_preview(runtime))
    time.sleep(0.02)
    assert _fingerprint(_preview(runtime)) == first


def check_digest_only_in_apply(home: Path) -> None:
    runtime = IndexRuntime(home)
    write_artifact(home, runtime.models["embeddings"])
    reads = _Reads()
    with patch.object(lm_studio_models, "_hash_model_stream", reads):
        _preview(runtime)
        assert sum(reads.calls) == 0, reads.calls
        size = runtime.models["inference"].size_bytes
        assert _dispatch(runtime, request(INDEX_REF, phase="apply"))["checkpoint_status"] == "applied"
        # Before the hard link and again after it: linking changes the file's identity.
        assert reads.calls == [size, size], reads.calls
        after = replace(request("setup::lm_studio.inference_model_served"), probe_purpose="post_apply")
        for value, expected in ((request(LOAD_REF, phase="apply"), "applied"), (after, "verified")):
            # Each is its own adapter process in setup, and hashes the file once.
            lm_studio_models._DIGESTS.clear()  # pyright: ignore[reportPrivateUsage]
            reads.calls.clear()
            assert _dispatch(runtime, value)["checkpoint_status"] == expected
            assert reads.calls == [size], reads.calls


def check_wrong_bytes(home: Path) -> None:
    runtime = IndexRuntime(home)
    write_artifact(home, runtime.models["embeddings"])
    for model in runtime.models.values():
        path = model.path(home)
        path.write_bytes(path.read_bytes()[:-1] + b"X")
    for reference in (INDEX_REF, "setup::lm_studio.load_embedding", LOAD_REF):
        answer = _dispatch(runtime, request(reference, phase="apply"))
        assert answer["checkpoint_status"] == "blocked", (reference, answer)
    assert runtime.load_count == 0 and runtime.import_count == 0


def check_address_book_before_first_start(root: Path) -> None:
    target = root / "target"
    profile = target / "profile"
    (profile / "config/plugins").mkdir(parents=True)
    (profile / "plugins").mkdir(parents=True)
    (profile / "plugins/manifest.yaml").write_text("plugins:\n- openai_embeddings_plugin\n")
    # Genesis puts the shipped baseline, selection already filled in, into a new solet.
    baseline = ROOT / "plugins/github_midwife_plugin/knowledge_base/profile_baseline/openai_embeddings_plugin.json"
    shutil.copyfile(baseline, profile / "config/plugins/openai_embeddings_plugin.json")
    assert setup_operations.autostart_deferral(target, "lm_studio") is not None
    inputs: dict[str, JsonValue] = {"lm_studio_base_url": "http://127.0.0.1:1234/v1", "model": "nomic-fixture"}
    apply = replace(request(EMBEDDINGS_REF, phase="apply"), target=target, public_inputs=inputs)
    preview = replace(request(EMBEDDINGS_REF), target=target, public_inputs=inputs)
    runtime = FixtureRuntime(root / "home")
    assert dispatch_request(preview, runtime)["checkpoint_status"] == "pending"
    assert dispatch_request(apply, runtime)["checkpoint_status"] == "applied"
    seed = json.loads((profile / "config/plugins/default_address_book_plugin/entries.json").read_text(encoding="utf-8"))
    (entry,) = [row for row in seed["entries"] if row["name"] == "openai_embeddings"]
    values = {field["field_type"]: field["value"] for field in entry["entries"]}
    assert values == {"base_url": inputs["lm_studio_base_url"], "model": "nomic-fixture"}, values
    assert dispatch_request(preview, runtime)["checkpoint_status"] == "verified"
    assert setup_operations.autostart_deferral(target, "lm_studio") is None


def check_existing_solet_is_left_alone(root: Path) -> None:
    target = root / "target"
    plugins = target / "profile/config/plugins"
    (plugins / "default_address_book_plugin").mkdir(parents=True)
    inputs: dict[str, JsonValue] = {"lm_studio_base_url": "http://127.0.0.1:1234/v1", "model": "nomic-fixture"}
    written = {"base_url": inputs["lm_studio_base_url"], "model": inputs["model"]}
    (plugins / "openai_embeddings_plugin.json").write_text(json.dumps(written))
    owners = {"name": "openai_embeddings", "address_type": "api", "description": "mine", "tags": ["kept"], "entries": [{"field_type": key, "description": "mine", "value": value} for key, value in written.items()]}
    seed = plugins / "default_address_book_plugin/entries.json"
    seed.write_text(json.dumps({"entries": [owners]}))
    preview = replace(request(EMBEDDINGS_REF), target=target, public_inputs=inputs)
    apply = replace(request(EMBEDDINGS_REF, phase="apply"), target=target, public_inputs=inputs)
    runtime = FixtureRuntime(root / "home")
    assert dispatch_request(preview, runtime)["checkpoint_status"] == "verified"
    assert dispatch_request(apply, runtime)["checkpoint_status"] == "applied"
    assert json.loads(seed.read_text())["entries"] == [owners]


def _executor_case(target: Path, operation_id: str) -> tuple[ContractBundle, PlannedOperation, Transaction]:
    """One flow operation, approved and pending, as the Manager's executor takes it."""

    bundle = ContractBundle.load(source_revision="a" * 40, directory=ROOT / "plugins/github_midwife_plugin/knowledge_base")
    decisions: dict[str, JsonValue] = {
        "setup_profile": "macos-bizops",
        "autostart": "enabled",
        "embeddings_implementation": "lm_studio",
        "inference_implementation": "lm_studio",
        "embedding_model": "nomic-fixture",
        "inference_model": "qwen3-14b",
    }
    (operation,) = (item for item in ordered_operations(bundle, selected_operation_ids(bundle, decisions), {}, decisions) if item.operation_id == operation_id)
    base = replace(
        Transaction.create(
            name="lm-present",
            target=target,
            input_fingerprint="sha256:" + "d" * 64,
            answers={},
            seed=SeedLock("https://example.invalid/seed.git", "fixture", "a" * 40, "b" * 40, "c" * 64, "fixture"),
            flow_id=bundle.flow_id,
            flow_source_revision=bundle.source_revision,
            flow_contract_digest=bundle.contract_digest,
            stage_ids=tuple(bundle.stages),
            completion_probe_ids=("completion",),
        ),
        answers={"decisions": decisions, "public_inputs": {"lm_studio_base_url": "http://127.0.0.1:1234/v1"}, "consents": {}},
        approval_fingerprint="sha256:" + "c" * 64,
    )
    return bundle, operation, base.bind_operations({operation.operation_id: operation.stage_id})


def _run_step(root: Path, runtime: IndexRuntime, operation_id: str, approved: JsonObject) -> list[str]:
    """Drive one step through the executor against the stand-ins and name its phases."""

    bundle, operation, transaction = _executor_case(root / "target", operation_id)
    phases: list[str] = []

    def invoke(_registry: object, *, runner: str, request: OperationRequest) -> OperationResult:
        value = AdapterRequest.from_dict(cast("dict[str, object]", request.to_dict()))
        inputs = _stand_in_request(value.operation_ref, phase=value.phase, timeout=value.timeout_seconds).public_inputs
        value = replace(value, public_inputs=inputs)
        phases.append(value.phase)
        return OperationResult.from_dict(_dispatch(runtime, value), request)

    def drift() -> None:
        raise AssertionError(f"{operation_id} stopped on drift")

    with patch.object(operation_executor, "invoke_adapter", invoke):
        outcome = operation_executor._run_pending_operation(  # pyright: ignore[reportPrivateUsage]
            bundle=bundle,
            operation=operation,
            transaction=transaction,
            approved_actions={operation_id: [{"operation_id": operation_id, **approved}]},
            registry=AdapterRegistry(target=root, base_python=None),
            paths=cast(Any, SimpleNamespace(transaction_path=lambda _name: root / "transaction.json")),
            refresh_preview=cast(Any, drift),
        )
    assert outcome.terminal_result is None, outcome.terminal_result
    assert outcome.transaction.operation_statuses[operation_id].value in {"applied", "verified"}, outcome.transaction.operation_statuses
    return phases


def check_waiting_preview_reaches_apply(root: Path) -> None:
    """What a bare preview approved for index and load still holds after the earlier steps."""

    for state in ("not_indexed", "indexed", "loaded"):
        case = root / state
        (case / "target").mkdir(parents=True)
        case.chmod(0o700)
        runtime = IndexRuntime(case / "home")
        approved = _approve_while_waiting(runtime, state)
        _do_earlier_steps(runtime, state)
        _run_approved_steps(case, runtime, state, approved)
        assert (runtime.import_count, runtime.load_count) == (1, 1), (state, runtime.import_count, runtime.load_count)


_STEPS = (("ensure_index_lm_studio_inference", INDEX_REF), ("load_lm_studio_inference_model", LOAD_REF))


def _approve_while_waiting(runtime: IndexRuntime, state: str) -> dict[str, JsonObject]:
    """Approve with the server off, then expect the same actions once it answers."""

    runtime.server = False
    approved = {reference: cast("list[JsonObject]", _dispatch(runtime, request(reference))["planned_actions"])[0] for _, reference in _STEPS}
    runtime.server = True
    for _, reference in _STEPS:
        waiting = _dispatch(runtime, request(reference))
        assert waiting["planned_actions"] == [approved[reference]], (state, reference, waiting)
    return approved


def _do_earlier_steps(runtime: IndexRuntime, state: str) -> None:
    if state != "not_indexed":
        assert _dispatch(runtime, request(INDEX_REF, phase="apply"))["checkpoint_status"] == "applied"
    if state == "loaded":
        assert _dispatch(runtime, request(LOAD_REF, phase="apply"))["checkpoint_status"] == "applied"


def _run_approved_steps(case: Path, runtime: IndexRuntime, state: str, approved: dict[str, JsonObject]) -> None:
    for operation_id, reference in _STEPS:
        done = state == "loaded" or (state == "indexed" and reference == INDEX_REF)
        phases = _run_step(case, runtime, operation_id, approved[reference])
        assert ("apply" in phases) is not done, (state, operation_id, phases)


def check_qualified_model_still_gets_its_entry(root: Path) -> None:
    """The flow's precondition probe qualifies the model, not the entry; the executor still applies."""

    target = root / "target"
    (target / "profile/config/plugins").mkdir(parents=True)
    bundle, operation, transaction = _executor_case(target, "configure_lm_studio_embeddings")
    runtime = FixtureRuntime(root / "home")
    phases: list[tuple[str, str]] = []

    def invoke(_registry: object, *, runner: str, request: OperationRequest) -> OperationResult:
        value = AdapterRequest.from_dict(cast("dict[str, object]", request.to_dict()))
        value = replace(value, public_inputs={"lm_studio_base_url": "http://127.0.0.1:1234/v1", "model": "nomic-fixture"})
        phases.append((value.operation_ref, value.phase))
        if value.operation_ref == "setup::models.qualify_embedding":
            return OperationResult.from_dict(result(value, status="verified"), request)
        return OperationResult.from_dict(dispatch_request(value, runtime), request)

    action = cast("list[JsonObject]", dispatch_request(replace(request(EMBEDDINGS_REF), target=target, public_inputs={"lm_studio_base_url": "http://127.0.0.1:1234/v1", "model": "nomic-fixture"}), runtime)["planned_actions"])[0]
    with patch.object(operation_executor, "invoke_adapter", invoke):
        operation_executor._run_pending_operation(  # pyright: ignore[reportPrivateUsage]
            bundle=bundle,
            operation=operation,
            transaction=transaction,
            approved_actions={operation.operation_id: [{"operation_id": operation.operation_id, **action}]},
            registry=AdapterRegistry(target=root, base_python=None),
            paths=cast(Any, SimpleNamespace(transaction_path=lambda _name: root / "transaction.json")),
            refresh_preview=cast(Any, lambda: None),
        )
    assert (EMBEDDINGS_REF, "apply") in phases, phases
    assert setup_operations.autostart_deferral(target, "lm_studio") is None


def check_never_installs(home: Path) -> None:
    runtime = FixtureRuntime(home)
    for phase in ("probe", "apply"):
        answer = _dispatch(runtime, request("setup::lm_studio.install", phase=phase))
        repair = str(answer["repair"])
        assert answer["checkpoint_status"] == "blocked" and answer["error_kind"] == "lm_studio_not_installed", answer
        assert "install it yourself" in repair.lower() and "another" in repair.lower(), repair
    assert runtime.commands == [] and not cli_path(home).exists()


def main() -> int:
    checks = (
        check_bare_preview,
        check_stable_fingerprint,
        check_digest_only_in_apply,
        check_wrong_bytes,
        check_address_book_before_first_start,
        check_existing_solet_is_left_alone,
        check_qualified_model_still_gets_its_entry,
        check_waiting_preview_reaches_apply,
        check_never_installs,
    )
    failed = 0
    for check in checks:
        with tempfile.TemporaryDirectory(prefix="lm-present-") as temporary:
            try:
                check(Path(temporary).resolve())
            except Exception as exc:  # report every case, then fail
                failed += 1
                print(f"FAIL {check.__name__}: {type(exc).__name__}: {str(exc)[:300]}")
            else:
                print(f"ok {check.__name__}")
    print(f"{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
