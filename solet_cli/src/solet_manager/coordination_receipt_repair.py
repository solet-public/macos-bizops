"""Repair a verified loaded coordination-hook cache without replaying an update."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import cast

from solet_setup_contracts import canonical_sha256

from ._existing_install_inspection_metadata import descriptor_from_copy
from .adapter_protocol import OperationResult
from .contract_copies import read_transition_contract
from .errors import AdapterProtocolError, ApprovalFingerprintRequiredError, UpdateBlockedError
from .existing_install_adapters import ExistingInstallAdapterRegistry
from .existing_install_bundle import RuntimeOperation, parse_transition_bundle
from .existing_install_doctor import DoctorSelection, _load_record, _require_identity, select_contract
from .existing_install_doctor_probe import DoctorProbe, executed_code_verifiable
from .existing_install_inspection import InstalledInspectionMetadata
from .host_software import base_python_or_none
from .models import CheckpointStatus, CommandResult, DoctorContractKind, ExitCode, JsonValue
from .seed_lock_parser import parse_seed_lock_bytes
from .state_io import instance_lock
from .target_git import GitLayout
from .update_candidate import UpdateCandidate
from .update_execution import UpdateRequest, inspect_with_metadata, target_head
from .update_journal import TERMINAL_UPDATE_STATUSES
from .update_runtime_plan import CACHE_REFRESH_REF, PlanContext, RuntimeSeams, operation_request, rehosted_receipt_selection

RESULT_KIND = "existing_install_coordination_receipt_repair"


@dataclass(frozen=True, slots=True)
class _Binding:
    selection: DoctorSelection
    context: PlanContext
    operation: RuntimeOperation

    def invoke(self, inputs: dict[str, JsonValue], approval: str | None = None) -> OperationResult:
        envelope = operation_request(
            self.context,
            self.operation,
            phase="probe" if approval is None else "apply",
            probe_purpose="preview" if approval is None else None,
            approval_fingerprint=approval,
            attempt=1,
            public_inputs={"receipt_only": True, **inputs},
        )
        return self.context.seams.invoke_adapter(self.context.registry, envelope)

    def fingerprint(self, facts: dict[str, JsonValue], action: dict[str, JsonValue]) -> str:
        selection = self.selection
        record = selection.record
        target = record.target
        return canonical_sha256(
            {
                "purpose": RESULT_KIND,
                "instance": record.instance_id,
                "name": record.name,
                "target": target.canonical_path,
                "identity": target.filesystem_identity.to_dict(),
                "parent_identity": target.parent_filesystem_identity.to_dict(),
                "source_commit": selection.expected_source.commit,
                "source_tree": selection.expected_source.tree,
                "descriptor": self.context.candidate.descriptor_digest,
                "contract": selection.bundle_digest,
                "update": selection.update_operation_id,
                "update_status": selection.journal["status"] if selection.journal is not None else None,
                "selection": facts,
                "action": action,
            }
        )


def repair_coordination_receipt(request: UpdateRequest, *, apply: bool, approved: str | None) -> CommandResult:
    """Preview or perform the sole receipt publication under the enrolled instance lock."""
    if apply and approved is None:
        raise ApprovalFingerprintRequiredError("--yes requires the receipt approval fingerprint")
    paths = request.manager_paths
    _load_record(paths, request.name)
    with instance_lock(paths.lock_path(request.name), create=True):
        record = _load_record(paths, request.name)
        _require_identity(record)
        selection = select_contract(paths, record, target_head(record))
        return _repair(_bind(request, selection), apply=apply, approved=approved)


def _descriptor_digest(selection: DoctorSelection) -> str:
    if selection.contract is DoctorContractKind.VERIFIED and selection.record.active_operation is None:
        return selection.record.channel.descriptor_digest
    journal = selection.journal
    if selection.contract is DoctorContractKind.CANDIDATE and journal is not None and str(journal["status"]) not in TERMINAL_UPDATE_STATUSES:
        return cast(str, cast(dict[str, JsonValue], journal["candidate"])["descriptor_digest"])
    raise _unavailable(selection.record.name, "There is no idle verified release or active nonterminal candidate to repair.")


def _bind(request: UpdateRequest, selection: DoctorSelection) -> _Binding:
    record = selection.record
    expected = selection.expected_source
    digest = _descriptor_digest(selection)
    contract = selection.bundle_digest
    if contract is None or selection.head != expected.commit:
        raise _unavailable(record.name, "The enrolled target does not match the bound source and transition contract.")
    descriptor = descriptor_from_copy(request.manager_paths, digest)
    fields = parse_seed_lock_bytes(descriptor.descriptor_bytes)
    if (fields.commit, fields.tree_hash) != (expected.commit, expected.tree) or (fields.existing_install_contract or {}).get("bundle_digest") != contract:
        raise _unavailable(record.name, "The copied descriptor does not bind the enrolled release and transition contract.")
    files = read_transition_contract(request.manager_paths, contract)
    candidate = UpdateCandidate(digest, fields, canonical_sha256({}), parse_transition_bundle(files["existing_install_flow.json"]), files)
    operation = next((item for item in candidate.bundle.runtime_operations if item.operation_ref == CACHE_REFRESH_REF), None)
    if operation is None:
        raise _unavailable(record.name, "The bound contract does not provide the cache-refresh operation.")
    context = _inspection_context(request, selection, candidate, descriptor.metadata)
    return _Binding(selection, context, operation)


def _inspection_context(
    request: UpdateRequest,
    selection: DoctorSelection,
    candidate: UpdateCandidate,
    metadata: InstalledInspectionMetadata,
) -> PlanContext:
    record = selection.record
    target = Path(record.target.canonical_path)
    seams = request.runtime_seams or RuntimeSeams()
    registry = ExistingInstallAdapterRegistry(record.name, target, Path(record.service_identity.bridge_cli_path), base_python_or_none(seams))
    inspection = inspect_with_metadata(request, record, metadata)
    expected = selection.expected_source
    context = PlanContext(record, candidate, selection.update_operation_id or "opr_" + "0" * 32, canonical_sha256({}), expected.commit, expected.tree, registry, target, seams, cache_layout=GitLayout.WORKTREE)
    probe = DoctorProbe(selection.contract, record, expected, selection.expected_runtime, inspection, seams, registry, target, selection.journal, candidate, context, None, None)
    if inspection.facts.head_commit != expected.commit or not executed_code_verifiable(probe):
        raise _unavailable(record.name, "The exact bound source and executed code could not be verified.")
    return context


def _selected_facts(binding: _Binding, result: OperationResult) -> dict[str, JsonValue]:
    name = binding.selection.record.name
    try:
        facts = rehosted_receipt_selection(result, name, binding.context.registry.target)
    except AdapterProtocolError as exc:
        raise _unavailable(name, f"The target adapter returned invalid cache selection evidence. {exc}.") from exc
    if facts is None:
        raise _unavailable(name, "The target adapter did not prove a receipt-capable loaded cache.")
    return dict(facts)


def _repair(binding: _Binding, *, apply: bool, approved: str | None) -> CommandResult:
    name = binding.selection.record.name
    preview = binding.invoke({})
    facts = _selected_facts(binding, preview)
    if preview.checkpoint_status is CheckpointStatus.VERIFIED:
        return _current_result(binding, facts, "already_current")
    action = preview.planned_actions[0].to_dict()
    fingerprint = binding.fingerprint(facts, action)
    if not apply:
        return CommandResult(
            RESULT_KIND,
            "preview_ready",
            "Previewed one coordination-hooks receipt write.",
            ExitCode.OK,
            repair=f"Apply with `solet-manager repair-coordination-receipt {name} --yes --approval-fingerprint {fingerprint}`.",
            data={"approval_fingerprint": fingerprint, "selection": facts, "planned_actions": [action]},
        )
    if approved != fingerprint:
        raise _unavailable(name, "The approval does not match the current receipt-only preview.")
    return _apply(binding, facts, fingerprint)


def _apply(binding: _Binding, facts: dict[str, JsonValue], approval: str) -> CommandResult:
    name = binding.selection.record.name
    applied = binding.invoke(facts, approval)
    if applied.checkpoint_status is not CheckpointStatus.APPLIED:
        raise _unavailable(name, f"The receipt-only apply returned {applied.error_kind or applied.checkpoint_status.value}.")
    readback = binding.invoke({})
    if readback.checkpoint_status is not CheckpointStatus.VERIFIED or _selected_facts(binding, readback) != facts:
        raise _unavailable(name, "The selected receipt could not be read back after apply.")
    return _current_result(binding, facts, "applied")


def _current_result(binding: _Binding, facts: dict[str, JsonValue], status: str) -> CommandResult:
    selection = binding.selection
    resume = None
    if selection.journal is not None and selection.journal["status"] == "doctor_incomplete":
        resume = f"Resume the active update with its recorded runtime approval using `solet-manager update {selection.record.name} --yes --approval-fingerprint <runtime fingerprint>`."
    return CommandResult(RESULT_KIND, status, "The loaded re-hosted cache has a verified coordination receipt.", ExitCode.OK, repair=resume, data={"selection": facts})


def _unavailable(name: str, message: str) -> UpdateBlockedError:
    return UpdateBlockedError("coordination_receipt_unavailable", message, repair=f"Inspect `solet-manager doctor {name}` and retry the receipt preview when its prerequisites hold.")
