"""Existing-install runtime probe requests and their decoded plan evidence."""

from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, cast

from solet_setup_contracts import canonical_sha256

from .adapter_protocol import EXISTING_INSTALL_FLOW_ID, OperationRequest, OperationResult
from .errors import AdapterProtocolError, UpdateBlockedError
from .existing_install_bundle import ManagedArtifact, RuntimeOperation
from .models import CheckpointStatus, DeclaredClosurePiece, JsonValue, ManagedArtifactState, RuntimeOperationPlan
from .update_adopt_diff import adopt_diffs

if TYPE_CHECKING:
    from .update_runtime_plan import PlanContext

_PROBE_TIMEOUT_SECONDS = 300
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
CACHE_REFRESH_REF = "existing::runtime.plugin_cache_refresh"
PLUGIN_TRANSITION_REF = "existing::migration.plugin_transition"
RELEASE_REMOVED_PLUGINS = "release_removed_plugins"
RELEASE_REMOVAL_ACTION = "release_plugin_removal."
_REHOSTED_RECEIPT = "cache.coordination_receipt.rehosted"
_CACHE_SELECTION = "cache.coordination_receipt.selection"
_COORDINATION_SELECTOR = re.compile(r"coordination-hooks@[A-Za-z0-9][A-Za-z0-9_.-]*")
_COORDINATION_RECEIPT = Path("profile/data/coordination-hooks/claude/installation.v1.json")


def encode_facts(facts: dict[str, str | int | bool | None]) -> list[str]:
    """Encode public facts as a sorted unique ``key=value`` string array (the evidence grammar)."""
    return [f"{key}={_fact_text(value)}" for key, value in sorted(facts.items())]


def decode_facts(observed: JsonValue) -> dict[str, str]:
    if not isinstance(observed, list) or not all(isinstance(item, str) and "=" in item for item in observed):
        raise AdapterProtocolError("adapter evidence facts must be a key=value string array")
    facts: dict[str, str] = {}
    for item in cast(list[str], observed):
        key, _, value = item.partition("=")
        if key in facts:
            raise AdapterProtocolError(f"adapter evidence repeats fact {key!r}")
        facts[key] = value
    return facts


def rehosted_receipt_selection(result: OperationResult, name: str, target: Path) -> dict[str, str] | None:
    """Decode the closed cache proof and the action it can authorize."""
    findings = [row for row in result.evidence if row.get("id") == _REHOSTED_RECEIPT]
    selections = [row for row in result.evidence if row.get("id") == _CACHE_SELECTION]
    if not findings and not selections:
        return None
    if len(findings) != 1 or len(selections) != 1:
        raise AdapterProtocolError("the loaded coordination cache requires one finding and one selection proof")

    finding, selection = findings[0], selections[0]
    configured = f"coordination-hooks@{name.replace('_', '-')}"
    _validate_receipt_evidence(result.checkpoint_status, finding, selection, configured)
    facts = _receipt_selection_facts(selection, finding, configured)
    _validate_receipt_actions(result, target)
    return facts


def _validate_receipt_evidence(status: CheckpointStatus, finding: dict[str, JsonValue], selection: dict[str, JsonValue], configured: str) -> None:
    severity = {CheckpointStatus.PENDING: "blocked", CheckpointStatus.VERIFIED: "warning"}.get(status)
    if severity is None or (finding.get("kind"), finding.get("source"), finding.get("expected"), finding.get("status")) != ("readiness", CACHE_REFRESH_REF, configured, severity):
        raise AdapterProtocolError("the loaded coordination cache finding does not match the enrolled instance and probe status")
    if (selection.get("kind"), selection.get("status"), selection.get("source"), selection.get("expected")) != ("existing_install", "verified", _CACHE_SELECTION, "verified"):
        raise AdapterProtocolError("the loaded coordination cache selection is not verified")


def _receipt_selection_facts(selection: dict[str, JsonValue], finding: dict[str, JsonValue], configured: str) -> dict[str, str]:
    facts = decode_facts(selection.get("observed"))
    if set(facts) != {"selected_selector", "selected_root", "hook_proof"}:
        raise AdapterProtocolError("the loaded coordination cache selection is incomplete")
    selector = facts["selected_selector"]
    root = Path(facts["selected_root"])
    if selector != finding.get("observed") or selector == configured or _COORDINATION_SELECTOR.fullmatch(selector) is None:
        raise AdapterProtocolError("the loaded coordination cache selector is inconsistent")
    if not root.is_absolute() or str(root) != facts["selected_root"] or ".." in root.parts or _DIGEST.fullmatch(facts["hook_proof"]) is None:
        raise AdapterProtocolError("the loaded coordination cache root or hook proof is invalid")
    return facts


def _validate_receipt_actions(result: OperationResult, target: Path) -> None:
    actions = tuple((row.id, row.mutation_kind, row.target, row.requires_confirmation) for row in result.planned_actions)
    expects_write_action = result.checkpoint_status is CheckpointStatus.PENDING and result.probe_purpose in {"preview", "pre_apply"}
    expected_actions = (("claude.publish_coordination_receipt", "coordination_receipt_write", str(target / _COORDINATION_RECEIPT), True),) if expects_write_action else ()
    if actions != expected_actions:
        raise AdapterProtocolError("the loaded coordination cache probe did not plan the expected receipt action")


def require_cache_approval(result: OperationResult, inputs: dict[str, JsonValue], name: str, target: Path) -> None:
    """Verify that the live cache has the selection and write authority the plan approved."""
    repair = "Inspect the loaded Claude cache and run --dry-run again before approving a write."
    try:
        selection = rehosted_receipt_selection(result, name, target)
    except AdapterProtocolError as exc:
        raise UpdateBlockedError("coordination_receipt_selection_invalid", str(exc), repair=repair) from exc
    if selection is None and not inputs:
        return
    if selection is None or any(inputs.get(key) != value for key, value in selection.items()):
        raise UpdateBlockedError("coordination_receipt_selection_changed", "The loaded coordination cache differs from the approved selection.", repair=repair)
    if result.checkpoint_status is CheckpointStatus.PENDING and inputs.get("receipt_write_approved") is not True:
        raise UpdateBlockedError("coordination_receipt_write_not_approved", "The approved loaded cache required no receipt write.", repair=repair)


def _fact_text(value: str | int | bool | None) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def idempotency_key(candidate_commit: str, operation_id: str, instance_id: str) -> str:
    """The one permitted idempotency template, realised: recorded, never trusted."""
    return "sha256:" + hashlib.sha256(f"{candidate_commit}\0{operation_id}\0{instance_id}".encode()).hexdigest()


def operation_request(
    context: PlanContext,
    operation: RuntimeOperation,
    *,
    phase: str,
    probe_purpose: str | None,
    approval_fingerprint: str | None,
    attempt: int,
    public_inputs: dict[str, JsonValue],
) -> OperationRequest:
    """Bind one ``existing::`` request to the existing-install flow (design section 3.3)."""
    return OperationRequest(
        request_id=str(uuid.uuid4()),
        operation_id=operation.operation_id,
        operation_ref=operation.operation_ref,
        phase=phase,
        probe_purpose=probe_purpose,
        attempt=attempt,
        name=context.record.name,
        target=context.record.target.canonical_path,
        flow_id=EXISTING_INSTALL_FLOW_ID,
        flow_source_revision=context.candidate.fields.commit,
        answers_fingerprint=canonical_sha256({}),
        approval_fingerprint=approval_fingerprint,
        dry_run=phase == "probe",
        timeout_seconds=_PROBE_TIMEOUT_SECONDS,
        public_inputs=public_inputs,
    )


def public_inputs_for(
    context: PlanContext,
    operation: RuntimeOperation,
    closure: tuple[DeclaredClosurePiece, ...],
    artifacts: tuple[tuple[ManagedArtifact, str], ...],
) -> dict[str, JsonValue]:
    """Build exactly the public inputs the bundle allows for one operation."""
    inputs: dict[str, JsonValue] = {}
    allowed = set(operation.public_inputs)
    if "declared_closure" in allowed:
        inputs["declared_closure"] = [f"{piece.distribution}={piece.relative_path}" for piece in closure]
    if "artifact_ids" in allowed:
        inputs.update(_artifact_inputs(operation, artifacts))
    if operation.operation_ref == PLUGIN_TRANSITION_REF and RELEASE_REMOVED_PLUGINS in allowed:
        inputs.update(_plugin_transition_inputs(context))
    return inputs


def _artifact_inputs(operation: RuntimeOperation, artifacts: tuple[tuple[ManagedArtifact, str], ...]) -> dict[str, JsonValue]:
    kinds = {"launchd_plist"} if operation.operation_ref == "existing::autostart.reconcile" else {"managed_block", "rendered_whole"}
    selected = [(artifact, destination) for artifact, destination in artifacts if artifact.kind in kinds]
    inputs: dict[str, JsonValue] = {"artifact_ids": [artifact.artifact_id for artifact, _ in selected]}
    if "planned_destinations" in operation.public_inputs:
        inputs["planned_destinations"] = [f"{artifact.artifact_id}={destination}" for artifact, destination in selected]
    return inputs


def _plugin_transition_inputs(context: PlanContext) -> dict[str, JsonValue]:
    from .update_runtime_plan import release_removed_plugins  # noqa: PLC0415 - the planner imports this module

    removed = cast(list[JsonValue], sorted(release_removed_plugins(context)))
    return {RELEASE_REMOVED_PLUGINS: removed} if removed else {}


def zero_delta(context: PlanContext) -> bool:
    """Step 6 section 4.8: the source delta is empty (a successor or an already-current import); every
    declared operation is probed and its postcondition decides, since no predecessor row can bind it."""
    return context.baseline_commit == context.candidate.fields.commit


def probe_operations(
    context: PlanContext,
    closure: tuple[DeclaredClosurePiece, ...],
    artifacts: tuple[tuple[ManagedArtifact, str], ...],
    blocked: list[tuple[str, str]],
) -> tuple[tuple[RuntimeOperationPlan, ...], tuple[ManagedArtifactState, ...], int]:
    """Probe every applicable declared operation in bundle order (section 8.2 step 3)."""
    operations: list[RuntimeOperationPlan] = []
    artifact_states: list[ManagedArtifactState] = []
    executions = 0
    probe_all = zero_delta(context)
    for operation in context.candidate.bundle.runtime_operations:
        if not probe_all and not operation.applies_to(context.baseline_commit):
            operations.append(_not_applicable(context, operation))
            continue
        if operation.runner == "instance_bridge":
            # A platform migration is probed by its own bridge dry-run at apply time
            # (Step 6, T6/T7), never through a target adapter; the plan rows it pending.
            operations.append(_bridge_row(context, operation))
            continue
        inputs = public_inputs_for(context, operation, closure, artifacts)
        result = context.seams.invoke_adapter(context.registry, operation_request(context, operation, phase="probe", probe_purpose=context.probe_purpose, approval_fingerprint=None, attempt=1, public_inputs=inputs))
        executions += 1
        plan_row, states = _operation_from_probe(context, operation, inputs, result, artifacts)
        operations.append(plan_row)
        artifact_states.extend(states)
        if plan_row.postcondition_now in {"blocked", "failed"}:
            blocked.append((plan_row.operation_id, result.error_kind or plan_row.postcondition_now))
    return tuple(operations), tuple(artifact_states), executions


def _not_applicable(context: PlanContext, operation: RuntimeOperation) -> RuntimeOperationPlan:
    return RuntimeOperationPlan(
        operation.operation_id,
        operation.operation_ref,
        operation.runner,
        operation.stage,
        operation.mutation_class,
        operation.rollback_class,
        operation.retry_policy,
        idempotency_key(context.candidate.fields.commit, operation.operation_id, context.record.instance_id),
        False,
        "not_applicable",
        (),
        (),
        {},
        operation.requires_confirmation,
    )


def _bridge_row(context: PlanContext, operation: RuntimeOperation) -> RuntimeOperationPlan:
    key = context.operator_selections.get("process_key")
    checkpoint = context.operator_selections.get("backup_checkpoint_id")
    action = f"bridge.{key}" if isinstance(key, str) else "bridge.operator_selection_required"
    return RuntimeOperationPlan(
        operation.operation_id,
        operation.operation_ref,
        operation.runner,
        operation.stage,
        operation.mutation_class,
        operation.rollback_class,
        operation.retry_policy,
        idempotency_key(context.candidate.fields.commit, operation.operation_id, context.record.instance_id),
        True,
        "pending",
        (action,),
        ("instance_bridge",),
        {},
        operation.requires_confirmation,
        checkpoint if isinstance(checkpoint, str) and operation.forward_only else None,
    )


def _operation_from_probe(
    context: PlanContext,
    operation: RuntimeOperation,
    inputs: dict[str, JsonValue],
    result: OperationResult,
    artifacts: tuple[tuple[ManagedArtifact, str], ...],
) -> tuple[RuntimeOperationPlan, tuple[ManagedArtifactState, ...]]:
    status = result.checkpoint_status
    now = {
        CheckpointStatus.VERIFIED: "verified",
        CheckpointStatus.PENDING: "pending",
        CheckpointStatus.BLOCKED: "blocked",
        CheckpointStatus.AWAITING_USER: "blocked",
        CheckpointStatus.FAILED: "failed",
        CheckpointStatus.NOT_APPLICABLE: "not_applicable",
    }.get(status)
    if now is None:
        raise AdapterProtocolError(f"probe for {operation.operation_ref} reported a mutation status")
    repair = result.repair
    if operation.operation_ref == CACHE_REFRESH_REF:
        try:
            selection = rehosted_receipt_selection(result, context.record.name, context.registry.target)
        except AdapterProtocolError as exc:
            now = "blocked"
            repair = f"{exc}. Inspect Claude's loaded coordination cache and run the update preview again."
        else:
            if selection is not None:
                inputs = {"receipt_only": True, "receipt_write_approved": status is CheckpointStatus.PENDING, **selection}
    states = artifact_states(operation, result, artifacts) if operation.stage == "hydration" else ()
    row = RuntimeOperationPlan(
        operation.operation_id,
        operation.operation_ref,
        operation.runner,
        operation.stage,
        operation.mutation_class,
        operation.rollback_class,
        operation.retry_policy,
        idempotency_key(context.candidate.fields.commit, operation.operation_id, context.record.instance_id),
        True,
        now,
        tuple(action.id for action in result.planned_actions),
        tuple(action.target for action in result.planned_actions),
        inputs,
        operation.requires_confirmation,
        blocked_repair=repair if now in {"blocked", "failed"} else None,
    )
    return row, states


def artifact_states(operation: RuntimeOperation, result: OperationResult, artifacts: tuple[tuple[ManagedArtifact, str], ...]) -> tuple[ManagedArtifactState, ...]:
    """Decode the seed's per-artifact evidence into the closed three-way state rows."""
    by_id = {artifact.artifact_id: (artifact, destination) for artifact, destination in artifacts}
    diffs = adopt_diffs(result, tuple(by_id))
    states: list[ManagedArtifactState] = []
    for item in result.evidence:
        evidence_id = str(item["id"])
        if not evidence_id.startswith("artifact."):
            continue
        facts = decode_facts(item["observed"])
        artifact_id = facts.get("artifact_id", "")
        if artifact_id not in by_id:
            raise AdapterProtocolError(f"adapter reported an undeclared artifact {artifact_id!r}")
        artifact, destination = by_id[artifact_id]
        if facts.get("destination") != destination:
            raise AdapterProtocolError(f"adapter resolved {artifact_id} to a destination the plan did not name")
        conflict = facts.get("conflict", "none")
        stamped = facts.get("stamped_digest", "none")
        expected = facts.get("expected_sha256", "none")
        current = facts.get("current_sha256", "none")
        states.append(
            ManagedArtifactState(
                artifact_id,
                artifact.kind,
                destination,
                facts.get("state", "unknown"),
                facts.get("action", "none"),
                None if stamped == "none" else stamped,
                artifact.template_digest,
                None if expected == "none" else expected,
                None if current == "none" else current,
                None if conflict == "none" else conflict,
                operation.operation_id,
                diffs.get(artifact_id, ()),
            )
        )
    return tuple(states)
