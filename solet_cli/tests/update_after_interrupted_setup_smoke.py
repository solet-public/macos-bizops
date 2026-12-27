"""iss_bc6b6825: a solet whose first setup was interrupted can be finished and then updated.

The journal is made by a real ``solet create`` on the seed lock of r1, killed inside ``run_genesis``'s apply: the
operation is left ``applying`` and its latest attempt is ``pre_probe``/``blocked``/``retry_safe``.  Genesis has then
run by hand (the real-style clone carries its tracked edits), and the Manager has been upgraded to serve r2.  Only
the host is faked: every adapter probe and apply answers from ``_Host``.

(a) without ``--finish-recorded-create`` the upgraded Manager refuses the leftover journal and target, the dry run
    included (iss_50db7d43), and names the command with the flag;
(b) ``solet-manager update --dry-run`` refuses, names the step and that same command;
(c) the limits still refuse and write nothing: a target at another commit, a missing target, another contract
    digest, two disagreements, a phase other than ``pre_probe``, ``retry_safe`` false, an operation that is not
    ``probe_then_apply``, and the flag when the seeds do not differ;
(d) the named command, run as printed, finishes the create on r1, enrolls it, and the update dry run then
    reaches ``preview_ready``;
(e) a create that is over (verified, or blocked only at completion) keeps the answer it had under the upgraded
    Manager and is never offered the flag.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(_ROOT / "solet_cli" / "src"), str(_ROOT / "solet_setup_contracts" / "src"), str(Path(__file__).resolve().parent)]

from _step5_support import descriptor, git  # noqa: E402
from _step7_support import NAME, RealStyleFixture, cli  # noqa: E402
from create_origin_update_path_smoke import _fixture, _home, _manager_state  # noqa: E402
from operation_probe_adapter_support import _result  # noqa: E402
from solet_manager import cli as solet_cli  # noqa: E402
from solet_manager import (  # noqa: E402
    completion_verifier,
    create_execution,
    decision_discovery,
    import_enrollment,
    operation_executor,
    preview_engine,
    stage_boundaries,
)
from solet_manager.adapters import OperationRequest, OperationResult  # noqa: E402
from solet_manager.config import CreateConfig  # noqa: E402
from solet_manager.errors import ManagerError  # noqa: E402
from solet_manager.models import CheckpointStatus, CommandResult  # noqa: E402
from solet_manager.registry import InstanceRegistry  # noqa: E402

_FLAG = "--finish-recorded-create"
_NAMED = re.compile(r"`(solet create [^`]+) --dry-run`")
_DECISIONS = ("inference_implementation=apple_foundation_models", "coding_agents=codex", "session_sources=")
_checks = 0


def _check(condition: object, label: str) -> None:
    global _checks
    _checks += 1
    if not condition:
        raise AssertionError(label)


class _InterruptedError(RuntimeError):
    """The create process dying inside Genesis."""


class _Host:
    """Every probe and apply the Manager sends to the host; Genesis is unfinished until ``interrupt`` is cleared."""

    def __init__(self) -> None:
        self.interrupt = True

    def __call__(self, registry: object, *, runner: str, request: OperationRequest) -> OperationResult:
        genesis = self.interrupt and request.operation_id in ("run_genesis", "genesis_artifacts_valid")
        if genesis and request.phase == "apply":
            raise _InterruptedError(request.operation_id)
        if genesis and request.probe_purpose == "pre_apply":
            return _result(request, CheckpointStatus.BLOCKED, error_kind="genesis_artifacts_failed")
        return _result(request, CheckpointStatus.VERIFIED)


@contextmanager
def _manager(fixture: RealStyleFixture, host: _Host, prefix: Path) -> Generator[None]:
    """The installed Manager whose seed lock is ``prefix``'s, over the fixture's roots, channel and HOME."""

    def loader(channel: str, tracker: object) -> object:
        del channel, tracker
        return cast(Any, fixture.import_descriptor).metadata

    modules = (completion_verifier, decision_discovery, operation_executor, preview_engine, stage_boundaries)
    patches: list[Any] = [patch.object(module, "invoke_adapter", host) for module in modules]
    patches.append(patch.object(sys, "prefix", str(prefix)))
    patches.append(patch.object(solet_cli.ManagerPaths, "resolve", classmethod(lambda cls, **_kwargs: fixture.paths)))
    patches.append(patch.object(import_enrollment, "load_installed_inspection_metadata", loader))
    for item in patches:
        item.start()
    try:
        with _home(fixture):
            yield
    finally:
        for item in reversed(patches):
            item.stop()


def _installed_prefix(root: Path, seed_lock: bytes) -> Path:
    share = root / "share" / "solet"
    share.mkdir(parents=True)
    (share / "seed.lock.json").write_bytes(seed_lock)
    return root


def _create(argv: list[str]) -> CommandResult:
    """One ``solet create`` command line; a dry run, then its approval, until the create asks for nothing more."""
    preview = solet_cli.run([*argv, "--dry-run"])
    if preview.status != "preview_ready":
        return preview
    return solet_cli.run([*argv, "--yes", "--approval-fingerprint", cast(str, preview.data["approval_fingerprint"])])


def _finish(argv: list[str]) -> CommandResult:
    result = _create(argv)
    for _round in range(12):
        if result.status == "verified" or result.status not in ("awaiting_user", "source_materialized", "stage_verified"):
            break
        result = _create(argv)
    return result


def _refusal(call: Callable[[], object], label: str) -> ManagerError:
    try:
        result = call()
    except ManagerError as exc:
        return exc
    raise AssertionError(f"{label}: expected a refusal, got {result!r}")


def _journal(fixture: RealStyleFixture) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(fixture.paths.transaction_path(NAME).read_text(encoding="utf-8")))


def _latest(journal: dict[str, Any], operation_id: str) -> dict[str, Any]:
    return [row for row in journal["operation_attempts"] if row["operation_id"] == operation_id][-1]


def _interrupted_create(fixture: RealStyleFixture, host: _Host, recorded: Path) -> list[str]:
    """The old Manager's create: provisional journal on r1, stages applied until Genesis dies."""
    argv = ["create", NAME, "--target", str(fixture.target)]
    decided = [*argv, *(token for value in _DECISIONS for token in ("--decision", value))]
    with _manager(fixture, host, recorded):
        _seed_journal(fixture, recorded)
        try:
            result = _finish(decided)
        except _InterruptedError:
            pass
        else:
            raise AssertionError(f"the create was not interrupted: {result.status} {result.error_kind} {result.message} {result.data.get('decision_errors')} {result.data.get('unresolved_decisions')}")
    journal = _journal(fixture)
    latest = _latest(journal, "run_genesis")
    _check(journal["operation_statuses"]["run_genesis"] == "applying", f"run_genesis is left applying: {journal['operation_statuses']['run_genesis']}")
    _check((latest["phase"], latest["checkpoint_status"], latest["retry_safe"]) == ("pre_probe", "blocked", True), f"latest attempt: {latest}")
    _check(journal["stages"]["completion"] == "pending", f"later stages are pending: {journal['stages']}")
    _check(bool(git(fixture.target, "status", "--porcelain=v1", "--untracked-files=no")), "Genesis left tracked edits, as on a real solet")
    return argv


def _seed_journal(fixture: RealStyleFixture, recorded: Path) -> None:
    """What the first approval writes before the source exists: the journal and the v1 row (the fixture's clone stands for the acquisition)."""
    config = CreateConfig(name=NAME, target=fixture.target, autostart=True)
    create_execution._load_or_create_transaction(  # noqa: SLF001 - the one writer of a create's first journal
        paths=fixture.paths,
        contract_directory=fixture.target / "plugins/github_midwife_plugin/knowledge_base",
        seed_lock_path=recorded / "share" / "solet" / "seed.lock.json",
        registry=InstanceRegistry(fixture.paths.registry_path),
        config=config,
        approved_fingerprint="sha256:" + "f" * 64,
        selections={},
        decision_source="flag",
        sources={},
    )


def _update_refusal(fixture: RealStyleFixture) -> dict[str, Any]:
    _code, out = cli(fixture, ["update", NAME, "--dry-run"])
    return out


def _without_flag(fixture: RealStyleFixture, host: _Host, installed: Path, argv: list[str]) -> str:
    """(a) and (b): the upgraded Manager's two refusals; returns the command the update names."""
    before = _manager_state(fixture.paths)
    with _manager(fixture, host, installed):
        refused = _refusal(lambda: solet_cli.run([*argv, "--dry-run"]), "(a) leftover journal without the flag")
        out = _update_refusal(fixture)
    _check("does not match the installed seed lock" in str(refused), f"(a) the seed refusal stands: {refused}")
    _check(_FLAG in (refused.repair or ""), f"(a) it names the command with the flag: {refused.repair}")
    repair = str(out.get("repair"))
    named = _NAMED.search(repair)
    _check("run_genesis" in str(out.get("message")), f"(b) the update names the step: {out.get('error_kind')} {out.get('message')}")
    _check(named is not None and _FLAG in named.group(1), f"(b) the update names the command with the flag: {repair}")
    _check(_manager_state(fixture.paths) == before, "(a)(b) a refusal writes no Manager state")
    assert named is not None
    return named.group(1)


def _still_refused(fixture: RealStyleFixture, host: _Host, installed: Path, argv: list[str], label: str, text: str) -> None:
    before = _manager_state(fixture.paths)
    with _manager(fixture, host, installed):
        refused = _refusal(lambda: solet_cli.run([*argv, "--dry-run"]), label)
    _check(text in str(refused), f"{label}: {refused}")
    _check(_manager_state(fixture.paths) == before, f"{label}: the refusal writes no Manager state")


def _with_journal(fixture: RealStyleFixture, host: _Host, installed: Path, argv: list[str], label: str, text: str, change: Callable[[dict[str, Any]], None]) -> None:
    """One broken journal: ``create`` with the flag and ``update`` both still refuse, and neither names a repair that would run it."""
    path = fixture.paths.transaction_path(NAME)
    original = path.read_bytes()
    journal = _journal(fixture)
    change(journal)
    path.write_text(json.dumps(journal), encoding="utf-8")
    try:
        _still_refused(fixture, host, installed, [*argv, _FLAG], label, text)
        with _manager(fixture, host, installed):
            out = _update_refusal(fixture)
        _check(out.get("error_kind") == "corrupt_state" and _FLAG not in str(out.get("repair")), f"{label}: update still refuses it as corrupt: {out.get('error_kind')} {out.get('repair')}")
    finally:
        path.write_bytes(original)


def _two_disagreements(journal: dict[str, Any]) -> None:
    journal["operation_statuses"]["configure_postgresql"] = "applying"


def _other_phase(journal: dict[str, Any]) -> None:
    _latest(journal, "run_genesis")["phase"] = "post_probe"


def _unsafe_retry(journal: dict[str, Any]) -> None:
    _latest(journal, "run_genesis")["retry_safe"] = False


def _other_operation(journal: dict[str, Any]) -> None:
    """The same shape on an ``upsert`` operation, with Genesis consistent again."""
    journal["operation_statuses"]["run_genesis"] = "blocked"
    journal["stages"]["genesis"] = journal["status"] = "blocked"
    journal["stages"]["system_dependencies"] = "applying"
    latest = _latest(journal, "configure_postgresql")
    latest.update(phase="pre_probe", checkpoint_status="blocked", retry_safe=True)
    journal["operation_statuses"]["configure_postgresql"] = "applying"


def _other_contract(journal: dict[str, Any]) -> None:
    journal["flow_contract_digest"] = "sha256:" + "0" * 64


def _limits(fixture: RealStyleFixture, host: _Host, installed: Path, recorded: Path, argv: list[str]) -> None:
    flagged = [*argv, _FLAG]
    head = git(fixture.target, "rev-parse", "HEAD")
    git(fixture.target, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--quiet", "--allow-empty", "--only", "-m", "another commit")
    _still_refused(fixture, host, installed, flagged, "(c) a target at another commit", "is not at the recorded commit")
    git(fixture.target, "update-ref", "HEAD", head)
    moved = fixture.target.with_name("moved-aside")
    fixture.target.rename(moved)
    _still_refused(fixture, host, installed, flagged, "(c) a missing target", "no materialized target")
    moved.rename(fixture.target)
    _still_refused(fixture, host, recorded, flagged, "(c) the flag when the seeds are the same", "does not apply")
    _with_journal(fixture, host, installed, argv, "(c) two disagreements", "disagrees with latest attempt", _two_disagreements)
    _with_journal(fixture, host, installed, argv, "(c) a phase other than pre_probe", "disagrees with latest attempt", _other_phase)
    _with_journal(fixture, host, installed, argv, "(c) retry_safe false", "disagrees with latest attempt", _unsafe_retry)
    _with_journal(fixture, host, installed, argv, "(c) another operation", "disagrees with latest attempt", _other_operation)
    path = fixture.paths.transaction_path(NAME)
    original = path.read_bytes()
    journal = _journal(fixture)
    _other_contract(journal)
    path.write_text(json.dumps(journal), encoding="utf-8")
    _still_refused(fixture, host, installed, flagged, "(c) another contract digest", "contract")
    with _manager(fixture, host, installed):
        out = _update_refusal(fixture)
    _check(out.get("error_kind") == "corrupt_state", f"(c) another contract digest: update still refuses: {out.get('error_kind')}")
    path.write_bytes(original)


def _same_seed_update_names_no_flag(fixture: RealStyleFixture, host: _Host, recorded: Path) -> None:
    with _manager(fixture, host, recorded):
        repair = str(_update_refusal(fixture).get("repair"))
    named = _NAMED.search(repair)
    _check(named is not None and _FLAG not in named.group(1), f"same seeds: the command carries no flag: {repair}")


def _named_command_finishes(fixture: RealStyleFixture, host: _Host, installed: Path, command: str) -> None:
    """(d): the command exactly as the update printed it, then the update."""
    words = shlex.split(command)
    _check(words[0] == "solet", f"(d) the command is the shipped `solet`: {command}")
    argv = words[1:]
    head = git(fixture.target, "rev-parse", "HEAD")
    with _manager(fixture, host, installed):
        preview = solet_cli.run([*argv, "--dry-run"])
        _check(preview.status == "preview_ready", f"(d) the named dry run is ready: {preview.status} {preview.error_kind} {preview.message}")
        _check(fixture.baseline.tag in preview.message and fixture.candidate.tag in preview.message and "solet-manager update" in preview.message, f"(d) the preview says what it finishes: {preview.message}")
        _check(cast(dict[str, Any], preview.data["installed_seed"])["seed_commit"] == fixture.candidate.commit, "(d) data carries the installed seed")
        stale = preview_engine.preview_create(
            paths=fixture.paths,
            contract_directory=None,
            seed_lock_path=installed / "share" / "solet" / "seed.lock.json",
            registry=InstanceRegistry(fixture.paths.registry_path),
            config=CreateConfig(name=NAME, target=fixture.target, autostart=True),
        )
        _check(stale.data["approval_fingerprint"] != preview.data["approval_fingerprint"], "(d) the approval covers the flag")
        result = _finish(argv)
        _check(result.status == "verified" and result.error_kind is None, f"(d) the create finishes: {result.status} {result.error_kind} {result.message}")
        _check(git(fixture.target, "rev-parse", "HEAD") == head, "(d) finishing acquires no source")
        enrollment = cast(dict[str, Any], result.data["maintenance_enrollment"])
        _check(enrollment["status"] == "enrolled", f"(d) the finished create is enrolled for update: {enrollment}")
        out = _update_refusal(fixture)
    _check(_journal(fixture)["status"] == "verified", "(d) the journal is verified")
    _check(out.get("status") == "preview_ready", f"(d) the update dry run is ready: {out.get('status')} {out.get('error_kind')} {out.get('message')}")


def _finished_create_keeps_its_answer(fixture: RealStyleFixture, host: _Host, installed: Path, argv: list[str]) -> None:
    """(e): the seed guard is for unfinished creates; a finished one is answered as before and never offered the flag."""
    path = fixture.paths.transaction_path(NAME)
    original = path.read_bytes()
    before = _manager_state(fixture.paths)
    with _manager(fixture, host, installed):
        for extra in ((), (_FLAG,)):
            for approval in (("--dry-run",), ("--yes", "--approval-fingerprint", "sha256:" + "0" * 64)):
                result = solet_cli.run([*argv, *extra, *approval])
                _check(result.status == "verified" and result.error_kind is None, f"(e) verified {extra} {approval[0]}: {result.status} {result.error_kind}")
                _check(_FLAG not in f"{result.message} {result.repair}", f"(e) verified {extra} {approval[0]} offers no flag: {result.message} {result.repair}")
    _check(_manager_state(fixture.paths) == before, "(e) a verified create is left as it was")
    journal = _journal(fixture)
    journal["completion"]["knowledge_retrieval_succeeds"] = journal["status"] = "blocked"
    path.write_text(json.dumps(journal), encoding="utf-8")
    decided = [*argv, *(token for value in _DECISIONS for token in ("--decision", value))]
    try:
        with _manager(fixture, host, installed):
            preview = solet_cli.run([*decided, "--dry-run"])
            _check(preview.status == "preview_ready", f"(e) blocked at completion only keeps its preview: {preview.status} {preview.error_kind} {preview.message}")
            _check(_FLAG not in f"{preview.message} {preview.repair}", f"(e) its preview offers no flag: {preview.message}")
            refused = _refusal(lambda: solet_cli.run([*decided, "--yes", "--approval-fingerprint", cast(str, preview.data["approval_fingerprint"])]), "(e) approving it on another seed")
        repair = refused.repair or ""
        _check(f"solet-manager update {NAME} --dry-run" in repair and _FLAG not in repair, f"(e) it names the update, not the flag: {repair}")
    finally:
        path.write_bytes(original)


def main() -> None:
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw).resolve()
        fixture = _fixture(root / "solet")
        recorded = _installed_prefix(root / "r1-manager", descriptor(fixture.baseline, fixture.contract))
        installed = _installed_prefix(root / "r2-manager", descriptor(fixture.candidate, fixture.contract))
        host = _Host()
        argv = _interrupted_create(fixture, host, recorded)
        host.interrupt = False
        command = _without_flag(fixture, host, installed, argv)
        _limits(fixture, host, installed, recorded, argv)
        _same_seed_update_names_no_flag(fixture, host, recorded)
        _named_command_finishes(fixture, host, installed, command)
        _finished_create_keeps_its_answer(fixture, host, installed, argv)
    print(f"update_after_interrupted_setup_smoke: OK ({_checks} checks)")


if __name__ == "__main__":
    main()
