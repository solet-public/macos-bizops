"""A start diagnosis can add a repair only for a selected, blocked prerequisite."""

from contextlib import ExitStack, nullcontext
from unittest.mock import Mock, patch

from solet_manager import lifecycle_start as start
from solet_manager.adapters import AdapterRegistry, OperationRequest, OperationResult
from solet_manager.contracts import ContractBundle
from solet_manager.models import CheckpointStatus
from solet_manager.transaction import Transaction


def main() -> None:
    fixture = Mock(spec=Transaction, answers={"decisions": {}}, target="/tmp/orchid", answers_fingerprint="x")
    fixture.name = "orchid"
    transaction: Transaction = fixture
    registry: AdapterRegistry = Mock(spec=AdapterRegistry)
    bundle: ContractBundle = Mock(
        spec=ContractBundle,
        flow_id="orchid",
        source_revision="fixture",
        probes={
            "postgres_ready": {
                "runner": "bootstrap",
                "probe_ref": "bootstrap::postgres.probe_ready",
            }
        },
    )

    repair = "Data in postgresql@17. Stop postgresql@18 and run brew services start postgresql@17."
    calls: list[OperationRequest] = []

    def invoke(registry: object, *, runner: str, request: OperationRequest) -> OperationResult:
        assert runner == "bootstrap" and request.dry_run and request.phase == "probe"
        assert request.operation_ref == "bootstrap::postgres.probe_ready"
        assert request.operation_id == "postgres_ready", request.operation_id
        calls.append(request)
        if outcome == CheckpointStatus.FAILED:
            raise RuntimeError("unavailable")
        return Mock(spec=OperationResult, checkpoint_status=outcome, repair=repair)

    with patch.object(start, "active_probe_ids", return_value=("postgres_ready",)) as active:
        for outcome in (
            CheckpointStatus.BLOCKED,
            CheckpointStatus.VERIFIED,
            CheckpointStatus.FAILED,
        ):
            hint = start._postgres_repair(transaction, bundle, registry, invoke, 10)
            assert hint == (repair if outcome == CheckpointStatus.BLOCKED else None)
        assert len(calls) == 3
        outcome = CheckpointStatus.BLOCKED
        bundle.start_command = {
            "operation_ref": "manager::start",
            "runner": "manager",
            "timeout_seconds": 10,
        }
        record = Mock(target="/tmp/orchid")
        record.to_dict.return_value = {}
        failure = Mock(
            spec=OperationResult,
            checkpoint_status=CheckpointStatus.FAILED,
            repair="Retry start.",
            error_kind="failed",
        )
        failure.to_dict.return_value = {}

        def dispatch(registry: object, *, runner: str, request: OperationRequest) -> OperationResult:
            if request.phase == "apply":
                return failure
            return invoke(registry, runner=runner, request=request)

        with ExitStack() as stack:
            for function, value in (
                ("instance_lock", nullcontext()),
                ("recover_contract_reconciliation", None),
                ("_start_context", (transaction, bundle)),
                ("_approval_fingerprint", "approved"),
                ("resolve_long_lived_python", "/fake/python"),
                ("AdapterRegistry", registry),
            ):
                stack.enter_context(patch.object(start, function, return_value=value))
            result = start.start_instance(
                paths=Mock(),
                registry=Mock(require=Mock(return_value=record)),
                name="orchid",
                invoke=dispatch,
            )
            assert result.repair == f"{repair} Retry start.", result
        active.return_value = ()
        assert start._postgres_repair(transaction, bundle, registry, invoke, 10) is None
        assert len(calls) == 4


if __name__ == "__main__":
    main()
