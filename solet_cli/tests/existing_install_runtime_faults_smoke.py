"""Step-6 runtime fault fixtures F-RT-1..8 (design section 6.2).

- F-RT-1/3: the router run promotes through ``runtime_attestation``; the single-colour run promotes through
  ``runtime_process_identity`` with the attestation seam poisoned (any attestation call raises) and the
  preview saying there is no zero-downtime rollback;
- F-RT-2 (in ``existing_install_router_failure_sweep_{1..10}_smoke.py`` and ``existing_install_router_failure_sweep_applies_{1,2}_smoke.py``, sliced for the gate's per-smoke
  budget): the router candidate failure under BOTH sweep modes -- every crash point resumes to the reference
  terminal ``failed runtime_candidate_failed`` with at most one ``rec_`` apply and one recover, the runtime axis
  at the baseline, ``needs_attention``, and text naming the router previous as code-only;
- F-RT-4: startup quiescence -- readiness verifies on the fourth poll with no mutation between polls; a
  never-healthy service is ``failed readiness_timeout``;
- F-RT-5/7: a stale client subprocess and an armed watcher are advisory doctor failures with the exact repair
  codes; promotion is unaffected and nothing is killed;
- F-RT-6: a stale plugin cache is refreshed once; a crash after that apply never refreshes twice;
- F-RT-8: a deletion-only knowledge re-install runs the negative search; a search that keeps citing the removed
  article is ``failed knowledge_removal_not_applied``.
"""

from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _runtime_receipt_fixture import CACHE_REF, TargetAdapter, source_advanced_adapter  # noqa: E402
from _step5_support import HOOKS, FakeHost, Fixture, advance_to_source_advanced, build_fixture, data, db_spy, expect, runtime_fingerprint  # noqa: E402
from _step6_support import REMOVED_ARTICLE, SimulatedCrash, build_knowledge_removal_fixture, last_update_journal, run_to_promoted  # noqa: E402
from existing_install_router_cutover_smoke import BASELINE, CANDIDATE, _attestation, _router_fixture  # noqa: E402
from solet_manager import existing_install_doctor, manager_cli  # noqa: E402
from solet_manager.adapter_protocol import OperationRequest, OperationResult  # noqa: E402
from solet_manager.errors import UpdateFailedError  # noqa: E402
from solet_manager.existing_install_adapters import ExistingInstallAdapterRegistry  # noqa: E402
from solet_manager.existing_install_doctor import run_doctor  # noqa: E402
from solet_manager.models import CheckpointStatus, CommandResult, ManagementState  # noqa: E402
from solet_manager.paths import ManagerPaths  # noqa: E402
from solet_manager.update_execution import apply_update, preview_update_instance  # noqa: E402
from solet_manager.update_journal import operation_row  # noqa: E402

_checks_run = 0


def _check(condition: object, label: str) -> None:
    global _checks_run
    _checks_run += 1
    if not condition:
        raise AssertionError(label)


def _checks(result: CommandResult) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for section in cast(list[Any], result.data["sections"]):
        for check in cast(list[Any], data(section, "checks")):
            found[cast(str, data(check, "check_id"))] = cast(dict[str, Any], check)
    return found


def _assert_router_success(root: Path) -> None:
    fixture, controller = _router_fixture(root, attestations=[_attestation(BASELINE), _attestation(BASELINE), _attestation(BASELINE), _attestation(CANDIDATE)])
    result_status = run_to_promoted(fixture)
    _check(result_status == "promoted" and len([e for e in controller.envelopes if e["phase"] == "apply"]) == 1, "F-RT-1: router run promotes with exactly one apply")
    doctor = run_doctor(fixture.request)
    checks = _checks(doctor)
    _check(doctor.exit_code == 0 and checks["runtime_attestation"]["status"] == "verified" and checks["runtime_process_identity"]["status"] == "not_applicable", "the router's verified contract proves attestation, not process identity")


def _assert_single_colour_poisoned_attestation(root: Path) -> None:
    fixture = build_fixture(root, host=FakeHost(attestations=[]))
    advance_to_source_advanced(fixture)
    preview = preview_update_instance(fixture.request)
    _check(data(preview.data["lifecycle"], "zero_downtime_rollback") is False and data(preview.data["lifecycle"], "strategy") == "single_color_restart", "F-RT-3: the preview says there is no zero-downtime rollback")
    result = apply_update(fixture.request, cast(str, preview.data["runtime_approval_fingerprint"]))
    _check(result.status == "promoted", f"F-RT-3: promoted through runtime_process_identity with attestation poisoned: {result.status} {result.error_kind}")
    _check(not any(key.endswith("attest_runtime_code") for key, _ in fixture.host.bridge_calls), "the doctor never asked for an attestation on a legacy_direct install")
    doctor = run_doctor(fixture.request)
    checks = _checks(doctor)
    _check(checks["runtime_attestation"]["status"] == "not_applicable" and "launch_topology=legacy_direct" in cast(str, checks["runtime_attestation"]["expected"]) and checks["runtime_process_identity"]["status"] == "verified", "runtime_attestation is not_applicable under the closed topology condition")


def _assert_readiness(root: Path) -> None:
    # The first preview asks whether the solet runs. Step 7 section 7.3: the single-colour plan also observes the service
    # BEFORE fixing the strategy, once at the runtime preview and once under the lock, so the health queue leads with
    # three ``healthy`` answers; the unhealthy answers are then what the restarted instance reports until the fourth
    # readiness poll.
    fixture = build_fixture(root / "quiescence", host=FakeHost(health=[{"status": "healthy"}, {"status": "healthy"}, {"status": "healthy"}, {"status": "unhealthy"}, {"status": "unhealthy"}, {"status": "unhealthy"}, {"status": "healthy"}]))
    advance_to_source_advanced(fixture)
    fingerprint = runtime_fingerprint(fixture)
    result = apply_update(fixture.request, fingerprint)
    _check(result.status == "promoted", f"F-RT-4: readiness verifies on the fourth poll: {result.status} {result.error_kind}")
    journal = last_update_journal(fixture)
    rows = {cast(str, data(row, "operation_id")): row for row in cast(list[Any], journal["runtime_operations"])}
    readiness = [cast(dict[str, Any], a) for a in cast(list[Any], data(rows["runtime_readiness"], "attempts"))]
    _check([a["phase"] for a in readiness] == ["probe"] and readiness[0]["evidence"]["signal"] == "bridge_health_healthy", "one readiness probe attempt journaled; no mutation between polls")
    _check(sum(1 for call in fixture.host.launchctl_calls if call[0] == "bootstrap") == 1, "no second bootstrap during quiescence")
    never = build_fixture(root / "never", host=FakeHost(health=[{"status": "healthy"}, {"status": "healthy"}, {"status": "healthy"}, {"status": "unhealthy"}]))
    advance_to_source_advanced(never)
    fingerprint = runtime_fingerprint(never)
    exc = expect(UpdateFailedError, lambda: apply_update(never.request, fingerprint), "never-healthy accepted")
    _check(cast(UpdateFailedError, exc).error_kind == "readiness_timeout" and last_update_journal(never)["status"] == "failed" and never.record().management_state is ManagementState.NEEDS_ATTENTION, "never healthy: failed readiness_timeout with needs_attention")


def _assert_stale_processes(root: Path) -> None:
    fixture = build_fixture(root)
    advance_to_source_advanced(fixture)
    fingerprint = runtime_fingerprint(fixture)
    fixture.host.processes = [
        {"pid": "launchd", "lstart": "Fri Sep 18 12:00:00 2026", "command": "{TARGET}/.venv/bin/python3 -m ananta.cli --app-home {TARGET}/profile"},
        {"pid": 9001, "lstart": "Mon Jan  1 00:00:00 2024", "command": "{TARGET}/.venv/bin/solet-bridge call x"},
        {"pid": 9002, "lstart": "Mon Jan  1 00:00:00 2024", "command": "{TARGET}/.venv/bin/solet-bridge watch"},
    ]
    result = apply_update(fixture.request, fingerprint)
    _check(result.status == "promoted", f"F-RT-5/7: promotion is unaffected by stale processes (advisory): {result.status}")
    doctor = run_doctor(fixture.request)
    stale = _checks(doctor)["stale_target_processes"]
    _check(stale["status"] == "failed" and stale["repair_code"] == "relaunch_client_session" and doctor.exit_code == 0, "stale client subprocess and watcher reported as an advisory failure with relaunch_client_session")
    kinds = sorted(item["kind"] for item in cast(list[Any], stale["observed"]))
    _check(kinds == ["client_subprocess", "watcher"], f"both a client subprocess and a watcher are classified: {kinds}")
    fixture.host.processes = [fixture.host.processes[0], fixture.host.processes[2]]
    doctor = run_doctor(fixture.request)
    _check(_checks(doctor)["stale_target_processes"]["repair_code"] == "rearm_watcher", "a lone armed watcher gets rearm_watcher; nothing is killed")
    _check(not any(call[0] in {"bootout", "kickstart"} for call in fixture.host.launchctl_calls[-2:]), "the doctor never bootouts or kickstarts")


def _assert_plugin_cache_refresh(root: Path) -> None:
    fixture = build_fixture(root)
    cache = fixture.home / ".claude" / "plugins" / "cache" / "fixture" / "coordination-hooks" / "1.0.0" / "hooks" / "wake_waiter.py"
    cache.write_text(cache.read_text() + "\n# stale\n")
    advance_to_source_advanced(fixture)
    fingerprint = runtime_fingerprint(fixture)
    seams = cast(Any, fixture.request.runtime_seams)
    real = seams.invoke_adapter
    applies: list[str] = []

    def crash_after_refresh(registry: Any, request: Any) -> Any:
        result = real(registry, request)
        if request.phase == "apply" and request.operation_ref == "existing::runtime.plugin_cache_refresh":
            applies.append(request.request_id)
            if len(applies) == 1:
                raise SimulatedCrash("after the plugin cache refresh apply")
        return result

    fixture.request = replace(fixture.request, runtime_seams=replace(seams, invoke_adapter=crash_after_refresh))
    expect(SimulatedCrash, lambda: apply_update(fixture.request, fingerprint), "crash did not fire")
    _check(len(applies) == 1 and "# stale" not in cache.read_text(), "F-RT-6: the stale cache was refreshed once before the crash")
    resumed = apply_update(fixture.request, fingerprint)
    _check(resumed.status == "promoted" and len(applies) == 1, "resume verifies the refreshed cache by probe; no second refresh")
    doctor = run_doctor(fixture.request)
    _check(_checks(doctor)["plugin_cache_current"]["status"] == "verified", "doctor section 11 reports the cache current")


def _assert_knowledge_removal(root: Path) -> None:
    host = FakeHost()
    fixture = build_knowledge_removal_fixture(root / "applied", host=host)
    state = {"installed": False}

    def search(arguments: dict[str, Any]) -> dict[str, Any]:
        if state["installed"]:
            return {"results": []}
        return {"results": [{"path": REMOVED_ARTICLE, "title": "Retired Procedure"}]}

    real_bridge = host.invoke_bridge

    def bridge(registry: Any, key: str, arguments: Any, kind: str, timeout: int) -> Any:
        if kind == "knowledge":
            state["installed"] = True
        return real_bridge(registry, key, arguments, kind, timeout)

    host.search = search
    fixture.request = replace(fixture.request, runtime_seams=replace(cast(Any, fixture.request.runtime_seams), invoke_bridge=bridge))
    advance_to_source_advanced(fixture)
    preview = preview_update_instance(fixture.request)
    removed = cast(list[Any], preview.data["knowledge_removed_articles"])
    _check(len(removed) == 1 and data(removed[0], "path") == REMOVED_ARTICLE and data(removed[0], "title") == "Retired Procedure", f"the plan derives the removed article and its baseline title: {removed}")
    result = apply_update(fixture.request, cast(str, preview.data["runtime_approval_fingerprint"]))
    _check(result.status == "promoted", f"F-RT-8: re-install then negative search verified: {result.status} {result.error_kind}")
    journal = last_update_journal(fixture)
    rows = {cast(str, data(row, "operation_id")): row for row in cast(list[Any], journal["runtime_operations"])}
    attempts = [cast(dict[str, Any], a) for a in cast(list[Any], data(rows["knowledge_reinstall_0_kbx"], "attempts"))]
    _check(any(a["phase"] == "probe" and a["evidence"].get("hit") is False for a in attempts) and data(rows["knowledge_reinstall_0_kbx"], "status") == "verified" and data(rows["knowledge_reinstall_0_kbx"], "operation_type") == "knowledge_reinstall", "the negative search is journaled on the T8 row")
    stubborn_host = FakeHost()
    stubborn = build_knowledge_removal_fixture(root / "stubborn", host=stubborn_host)
    stubborn_host.search = lambda arguments: {"results": [{"path": REMOVED_ARTICLE}]}
    advance_to_source_advanced(stubborn)
    fingerprint = runtime_fingerprint(stubborn)
    exc = expect(UpdateFailedError, lambda: apply_update(stubborn.request, fingerprint), "stubborn search accepted")
    _check(cast(UpdateFailedError, exc).error_kind == "knowledge_removal_not_applied" and last_update_journal(stubborn)["status"] == "failed", "a search that keeps citing the removed path is failed knowledge_removal_not_applied")
    _check(json.dumps(last_update_journal(stubborn)["result"]).count("knowledge_removal_not_applied") == 1, "the terminal result names the reason")


_RECEIPT_PATH = Path("profile/data/coordination-hooks/claude/installation.v1.json")
_ALTERNATE = "coordination-hooks@allowed-market"
_REPAIR_COMMAND = "repair-coordination-receipt"
_BLOCKER = "coordination_receipt_missing_loaded_copy"
_ADVISORY = "coordination_receipt_rehosted_copy"


def _manager_cli(fixture: Fixture, *args: str, as_json: bool = True) -> tuple[int, Any]:
    output = io.StringIO()
    with (
        patch.object(ManagerPaths, "resolve", return_value=fixture.paths),
        patch.object(manager_cli, "UpdateRequest", return_value=fixture.request),
        redirect_stdout(output),
    ):
        vector = [args[0], "fixture", *args[1:]]
        status = manager_cli.main([*vector, "--json"] if as_json else vector)
    return status, json.loads(output.getvalue()) if as_json else output.getvalue()


def _doctor_check(fixture: Fixture, finding: str, expected_exit: int) -> None:
    status, response = _manager_cli(fixture, "doctor")
    checks = {check["check_id"]: check for section in response["data"]["sections"] for check in section["checks"]}
    present = set(checks) & {_BLOCKER, _ADVISORY}
    _check(status == expected_exit and present == {finding}, f"T4 doctor reports only {finding}, exit {status}")
    _check(checks[finding]["observed"] == _ALTERNATE, "T4 doctor names the re-hosted origin")
    _, terminal = _manager_cli(fixture, "doctor", as_json=False)
    _check(_ALTERNATE in terminal, "T4 terminal names the re-hosted origin")
    bucket = "required" if finding == _BLOCKER else "advisory"
    _check(response["data"]["counts"][bucket]["missing"] >= 1, "T4 reports the intended severity")
    if finding == _BLOCKER:
        _check(f"solet-manager {_REPAIR_COMMAND} fixture --dry-run" in terminal and "solet-manager update fixture --yes" not in checks[finding]["summary"], "T4 presents receipt repair, not an unusable update apply")
    else:
        _check("current ownership receipt" in terminal, "T4 advisory reports current receipt ownership")


def _receipt_approval(fixture: Fixture) -> str:
    status, result = _manager_cli(fixture, _REPAIR_COMMAND, "--dry-run")
    _check(status == 0 and result["status"] == "preview_ready", f"T4 receipt-only preview: {result}")
    detail = result["data"]
    _check([item["id"] for item in detail["planned_actions"]] == ["claude.publish_coordination_receipt"], "T4 the only planned action is receipt publication")
    return cast(str, detail["approval_fingerprint"])


def _repair_fixture(fixture: Fixture, fingerprint: str) -> dict[str, Any]:
    status, result = _manager_cli(fixture, _REPAIR_COMMAND, "--yes", "--approval-fingerprint", fingerprint)
    _check(status == 0 and result["status"] == "applied", f"T4 receipt repair apply and readback: {result}")
    return cast(dict[str, Any], result)


def _lose_receipt_before_doctor(fixture: Fixture, runtime_approval: str) -> None:
    run = existing_install_doctor.run_selected
    receipt = fixture.target / _RECEIPT_PATH

    def remove_receipt(*args: Any) -> Any:
        receipt.unlink()
        return run(*args)

    with patch.object(existing_install_doctor, "run_selected", side_effect=remove_receipt):
        applied = apply_update(fixture.request, runtime_approval)
    _check(applied.status == "doctor_incomplete" and fixture.record().active_operation is not None, f"T4 exact candidate pauses at final doctor: {applied.status}")


def _assert_active_rehosted_repair(fixture: Fixture, approval: str) -> None:
    _doctor_check(fixture, _BLOCKER, 3)
    before = fixture.journal()
    pointer = fixture.record().active_operation
    fixed = _repair_fixture(fixture, _receipt_approval(fixture))
    _check("recorded runtime approval" in fixed["repair"], "T4 active repair names the post-repair resume")
    _check(fixture.journal() == before and fixture.record().active_operation == pointer, "T4 repair preserves the active journal and pointer")
    _doctor_check(fixture, _ADVISORY, 0)
    before_calls = len(fixture.host.adapter_calls)
    outcome = apply_update(fixture.request, approval)
    _check(outcome.status == "promoted", f"T4 original runtime approval promotes the repaired candidate: {outcome}")
    _check(all(phase != "apply" for _, phase, _ in fixture.host.adapter_calls[before_calls:]), "T4 resume did not replay runtime writes")


def _assert_unloaded_copy_is_named(fixture: Fixture, target_adapter: TargetAdapter) -> None:
    target_adapter.refuse_all()
    status, refused = _manager_cli(fixture, "doctor", as_json=False)
    _check(status == 0 and "Claude did not load" in refused and "is not in the allowed marketplace list" in refused, "T4 doctor names the load error when no copy can own the receipt")


def _assert_idle_rehosted_repairs(fixture: Fixture, target_adapter: TargetAdapter) -> None:
    receipt = fixture.target / _RECEIPT_PATH
    receipt.unlink()
    _doctor_check(fixture, _BLOCKER, 3)
    _check(fixture.record().management_state is ManagementState.NEEDS_ATTENTION, "T4 idle doctor writes W2")
    _repair_fixture(fixture, _receipt_approval(fixture))
    _doctor_check(fixture, _ADVISORY, 0)
    # Establish a real same-release terminal journal before testing the second loss.
    _check(run_to_promoted(fixture) == "promoted" and fixture.journal()["source_mode"] == "verify", "T4 actual zero-delta update promoted")
    prior = fixture.journal()
    receipt.unlink()
    _doctor_check(fixture, _BLOCKER, 3)
    stale = _receipt_approval(fixture)
    target_adapter.select(configured=False, marketplace="changed-market")
    for approval in (stale, "sha256:" + "0" * 64):
        status, _ = _manager_cli(fixture, _REPAIR_COMMAND, "--yes", "--approval-fingerprint", approval)
        _check(status != 0 and not receipt.exists(), "T4 changed selection or unrelated approval cannot publish")
    target_adapter.select(configured=False)
    latest = _receipt_approval(fixture)
    _repair_fixture(fixture, latest)
    before = receipt.read_bytes()
    status, repeated = _manager_cli(fixture, _REPAIR_COMMAND, "--yes", "--approval-fingerprint", latest)
    _check(status == 0 and repeated["status"] == "already_current" and receipt.read_bytes() == before, "T4 repeating approval makes no write")
    _check(fixture.record().active_operation is None and fixture.journal() == prior, "T4 repeated idle repair leaves the promoted update journal intact")
    _doctor_check(fixture, _ADVISORY, 0)
    _assert_unloaded_copy_is_named(fixture, target_adapter)
    target_adapter.select(configured=True)
    _, cleared = _manager_cli(fixture, "doctor", as_json=False)
    _check(_BLOCKER not in cleared and _ADVISORY not in cleared and "plugin_cache_current" in cleared, "T4 configured copy clears specific findings")


def _assert_legacy_receipt_preview(root: Path) -> None:
    adapter = source_advanced_adapter(root, _check, legacy=True)
    fixture = adapter.fixture
    _check(run_to_promoted(fixture) == "promoted", "T4 legacy target is genuinely enrolled and verified")
    adapter.select(configured=False)
    _, normal = _manager_cli(fixture, "doctor", as_json=False)
    _check(_BLOCKER not in normal and _ADVISORY not in normal and "plugin_cache_current" in normal, "T4 legacy target diagnoses the generic cache row")
    receipt = fixture.target / _RECEIPT_PATH
    before = (receipt.read_bytes(), fixture.record(), fixture.journal())
    phase_count = len(adapter.phases)
    status, preview = _manager_cli(fixture, _REPAIR_COMMAND, "--dry-run")
    _check(status != 0 and preview["data"].get("approval_fingerprint") is None, "T4 legacy sealed adapter cannot offer receipt approval")
    _check(adapter.phases[phase_count:] == ["probe"] and before == (receipt.read_bytes(), fixture.record(), fixture.journal()), "T4 legacy repair preview leaves receipt and enrolled state intact")


def _assert_receipt_readback(root: Path, *, aliased: bool) -> None:
    adapter = source_advanced_adapter(root, _check, legacy=False)
    fixture = adapter.fixture
    _check(run_to_promoted(fixture) == "promoted", "T4 readback target is enrolled and verified")
    selected = adapter.select(configured=False)
    hooks = selected / "hooks"
    receipt = fixture.target / _RECEIPT_PATH
    if aliased:
        hooks.rename(selected / "hooks-real")
        hooks.symlink_to("hooks-real", target_is_directory=True)
        receipt.unlink()
    else:
        receipt.write_bytes(b"\xff")

    _doctor_check(fixture, _BLOCKER, 3)
    prior = fixture.journal()
    _repair_fixture(fixture, _receipt_approval(fixture))
    published = json.loads(receipt.read_text(encoding="utf-8"))
    _check(published["default_hook_root"] == str(hooks.resolve(strict=True)), "T4 receipt readback owns the canonical hook root")
    _doctor_check(fixture, _ADVISORY, 0)
    _check(fixture.record().active_operation is None and fixture.journal() == prior, "T4 receipt repair leaves update history intact")
    _check(set(adapter.commands.read_text(encoding="utf-8").splitlines()) == {"plugin list --json"}, "T4 receipt readback needs no Claude mutation")


type CacheWriteSurfaces = dict[Path, tuple[bytes, int, int]]


def _cache_write_surfaces(fixture: Fixture) -> CacheWriteSurfaces:
    target = fixture.target
    roots = (fixture.home / ".claude/plugins", (target / _RECEIPT_PATH).parent, target / ".claude-plugin", target / HOOKS)
    return {path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for root in roots for path in root.rglob("*") if path.is_file()}


def _prepare_no_write_approval(adapter: TargetAdapter, receipt: Path) -> None:
    fixture = adapter.fixture
    _check(run_to_promoted(fixture) == "promoted", "T4 stable approved runtime receipt action promotes")
    _check(adapter.phases.count("apply") == 1, "T4 stable approval applies the sealed cache operation once")
    current = receipt.read_bytes()
    receipt.unlink()
    _doctor_check(fixture, _BLOCKER, 3)
    receipt.write_bytes(current)
    source = preview_update_instance(fixture.request)
    _check(source.status == "verify_preview_ready", "T4 same-release preview opens a real no-delta update")
    applied = apply_update(fixture.request, cast(str, source.data["approval_fingerprint"]))
    _check(applied.status == "source_advanced", "T4 same-release source approval is recorded")


def _assert_interrupted_receipt_apply(fixture: Fixture, approval: str, boundary: list[tuple[OperationRequest, CacheWriteSurfaces]]) -> None:
    pointer = fixture.record().active_operation
    expect(SimulatedCrash, lambda: apply_update(fixture.request, approval), "T4 failed to pause the real journal before cache apply")
    journal = fixture.journal()
    _check(pointer is not None and fixture.record().active_operation == pointer and journal["status"] == "runtime_reconciling", "T4 resume starts from the existing runtime-reconciling journal")
    request = boundary[0][0]
    cache_row = operation_row(journal, request.operation_id)
    _check(cache_row is not None and cache_row["operation_ref"] == CACHE_REF and cache_row["status"] == "applying", "T4 journal retained the exact applying cache row")
    recorded = cast(dict[str, Any], journal["runtime_approval"])
    _check(recorded["fingerprint"] == approval, "T4 interrupted journal retained the exact runtime approval")


def _assert_runtime_receipt_refusal(adapter: TargetAdapter, *, resume: bool = False, no_write: bool = False) -> None:
    fixture = adapter.fixture
    approved_root = adapter.select(configured=False)
    receipt = fixture.target / _RECEIPT_PATH
    if no_write:
        _prepare_no_write_approval(adapter, receipt)
    approval = runtime_fingerprint(fixture)
    seams = fixture.request.runtime_seams
    assert seams is not None
    boundary: list[tuple[OperationRequest, CacheWriteSurfaces]] = []
    observed: list[tuple[OperationRequest, OperationResult]] = []

    def invoke(registry: ExistingInstallAdapterRegistry, request: OperationRequest) -> OperationResult:
        trigger = request.operation_ref == CACHE_REF and (request.probe_purpose == "post_apply" if no_write else request.phase == "apply")
        if trigger and not boundary:
            recorded = cast(dict[str, Any], fixture.journal()["runtime_approval"])
            _check(recorded["fingerprint"] == approval, "T4 the real journal records the exact approval before the refusal boundary")
            inputs = request.public_inputs
            _check(inputs.get("receipt_only") is True and inputs.get("receipt_write_approved") is (not no_write), "T4 the approved receipt mode reaches the sealed adapter")
            _check(inputs.get("selected_selector") == _ALTERNATE and inputs.get("selected_root") == str(approved_root) and isinstance(inputs.get("hook_proof"), str), "T4 approval carries the selected root, selector and hook proof")
            if no_write:
                receipt.unlink()
            else:
                adapter.select(configured=False, marketplace="changed-market")
            boundary.append((request, _cache_write_surfaces(fixture)))
            if resume:
                raise SimulatedCrash("after recording the approved receipt apply attempt")
        response = seams.invoke_adapter(registry, request)
        if boundary and request.operation_ref == CACHE_REF:
            observed.append((request, response))
        return response

    fixture.request = replace(fixture.request, runtime_seams=replace(seams, invoke_adapter=invoke))
    if resume:
        _assert_interrupted_receipt_apply(fixture, approval, boundary)

    _assert_sealed_receipt_refusal(adapter, approval, boundary, observed, resume=resume, no_write=no_write)


def _assert_sealed_receipt_refusal(
    adapter: TargetAdapter,
    approval: str,
    boundary: list[tuple[OperationRequest, CacheWriteSurfaces]],
    observed: list[tuple[OperationRequest, OperationResult]],
    *,
    resume: bool,
    no_write: bool,
) -> None:
    status, result = _manager_cli(adapter.fixture, "update", "--yes", "--approval-fingerprint", approval)
    expected = "coordination_receipt_write_not_approved" if no_write else "coordination_receipt_selection_changed"
    _check(status == 3 and result["status"] == "blocked" and result["data"]["error_kind"] == expected, f"T4 runtime cache approval refused with {expected}: {result}")
    _check(len(boundary) == len(observed) == 1, "T4 observed one exact sealed refusal")
    request, refusal = observed[0]
    _check(request.public_inputs == boundary[0][0].public_inputs and request.phase == ("probe" if resume or no_write else "apply"), "T4 refusal used the exact approved inputs at the intended boundary")
    _check(refusal.checkpoint_status is CheckpointStatus.BLOCKED and refusal.error_kind == expected, "T4 the sealed adapter returned the typed refusal")
    _check(boundary[0][1] == _cache_write_surfaces(adapter.fixture), "T4 refused approval changed no receipt, marketplace files, plugin cache or pin")
    _check(not adapter.write_attempts.exists(), "T4 refused approval attempted zero Claude mutations")
    mode = "verified/no-write" if no_write else "resumed" if resume else "fresh"
    print(f"T4 runtime receipt refusal {mode}: {expected}; marketplace attempts=0; receipt, cache and pin unchanged", flush=True)


def _assert_rehosted_coordination_receipt_doctor(root: Path) -> None:
    adapter = source_advanced_adapter(root / "capable", _check, legacy=False)
    fixture = adapter.fixture
    adapter.select(configured=False)
    approval = runtime_fingerprint(fixture)
    _lose_receipt_before_doctor(fixture, approval)
    _assert_active_rehosted_repair(fixture, approval)
    _assert_idle_rehosted_repairs(fixture, adapter)
    _check(set(adapter.commands.read_text(encoding="utf-8").splitlines()) == {"plugin list --json"}, "T4 never registers, installs or uninstalls a plugin")
    _assert_legacy_receipt_preview(root / "legacy")
    _assert_receipt_readback(root / "invalid-utf8", aliased=False)
    _assert_receipt_readback(root / "aliased-hooks", aliased=True)
    _assert_runtime_receipt_refusal(source_advanced_adapter(root / "approval-fresh", _check, legacy=False))
    _assert_runtime_receipt_refusal(source_advanced_adapter(root / "approval-resumed", _check, legacy=False), resume=True)
    _assert_runtime_receipt_refusal(source_advanced_adapter(root / "approval-no-write", _check, legacy=False), no_write=True)


def _assert_ordinary_receipt_refusal(root: Path, *, settle: bool) -> None:
    adapter = source_advanced_adapter(root, _check, legacy=False)
    fixture = adapter.fixture
    receipt = fixture.target / _RECEIPT_PATH
    approval = runtime_fingerprint(fixture)
    seams = fixture.request.runtime_seams
    assert seams is not None
    planned: list[OperationResult] = []
    refusals: list[OperationResult] = []

    def invoke(registry: ExistingInstallAdapterRegistry, request: OperationRequest) -> OperationResult:
        if request.operation_ref != CACHE_REF:
            return seams.invoke_adapter(registry, request)
        if request.phase == "probe":
            response = seams.invoke_adapter(registry, request)
            if request.probe_purpose == "pre_apply":
                planned.append(response)
            return response

        _check(not refusals and not receipt.exists(), "ordinary cache apply reached the first publication attempt with no existing receipt")
        recorded = cast(dict[str, Any], fixture.journal()["runtime_approval"])
        _check(recorded["fingerprint"] == approval == request.approval_fingerprint and request.public_inputs == {}, "cache apply retains the exact ordinary approval without receipt selection authority")
        _check(planned and [action.id for action in planned[-1].planned_actions] == ["claude.publish_coordination_receipt"], "ordinary pre-apply observed the configured cache and planned only its receipt")
        _check(all(row["id"] != "cache.coordination_receipt.selection" for row in planned[-1].evidence), "ordinary pre-apply did not select an alternate cache")

        configured = adapter.list_path.read_bytes()
        alternate = adapter.select(configured=False)
        if settle:
            # The settle branch sees its configured cache first, then the alternate at publication.
            adapter.first_list_path.write_bytes(configured)
        before = _cache_write_surfaces(fixture)
        commands = adapter.commands.read_text(encoding="utf-8").splitlines()
        response = seams.invoke_adapter(registry, request)
        reads = adapter.commands.read_text(encoding="utf-8").splitlines()[len(commands) :]
        _check(reads == ["plugin list --json"] * (2 if settle else 1) and not adapter.first_list_path.exists(), "the sealed apply took the expected cache selection route")
        _check(not receipt.exists() and before == _cache_write_surfaces(fixture), "ordinary approval changed no receipt, plugin cache, pin or marketplace files")
        _check(not adapter.write_attempts.exists(), "the fail-closed spy saw zero marketplace or plugin mutations")
        _check(response.checkpoint_status is CheckpointStatus.BLOCKED and response.error_kind == "coordination_receipt_write_not_approved", "the sealed adapter refused the unapproved alternate receipt")
        route = "configured settle" if settle else "ordinary cache apply"
        print(f"v21 {route}: alternate={alternate}; plugin-list reads={len(reads)}; typed refusal; marketplace/plugin attempts=0; receipt writes=0", file=sys.stderr, flush=True)
        refusals.append(response)
        return response

    fixture.request = replace(fixture.request, runtime_seams=replace(seams, invoke_adapter=invoke))
    status, outcome = _manager_cli(fixture, "update", "--yes", "--approval-fingerprint", approval)
    _check(len(refusals) == 1 and status == 3 and outcome["data"]["error_kind"] == "coordination_receipt_write_not_approved", f"the normal Manager path reported the exact sealed refusal: {outcome}")


def main() -> int:
    with db_spy(), TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        _assert_router_success(root / "rt1")
        _assert_single_colour_poisoned_attestation(root / "rt3")
        _assert_readiness(root / "rt4")
        _assert_stale_processes(root / "rt5")
        _assert_plugin_cache_refresh(root / "rt6")
        _assert_knowledge_removal(root / "rt8")
        _assert_rehosted_coordination_receipt_doctor(root / "receipt-doctor")
        _assert_ordinary_receipt_refusal(root / "ordinary-cache-apply", settle=False)
        _assert_ordinary_receipt_refusal(root / "configured-settle", settle=True)
    print(f"existing_install_runtime_faults_smoke OK: {_checks_run} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
