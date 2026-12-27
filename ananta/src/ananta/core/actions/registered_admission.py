"""Admission of the finite operations that run through a registered owner."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal, overload

from ananta.core.actions.registered_operations import REGISTERED_JOB_OPERATIONS, REGISTERED_OWNER_ALIASES, REGISTERED_WORKER_LANES
from ananta.core.domain.enums import ActionStatus
from ananta.core.services.call_context import VaultAccessDeniedError
from ananta.core.state.async_job_manager import AsyncJobManager, OwnedOperation, registered_action_context
from ananta.core.state.execution_token_context import action_execution_context
from ananta.error_handling import FrameworkError
from ananta.services.job_service.service import JobService

if TYPE_CHECKING:
    from ananta.core.actions.action_call_context import ActionCallContext
    from ananta.core.actions.action_processor import QueuedActionProtocol
    from ananta.core.actions.action_results import ActionResults
    from ananta.core.actions.action_services import ActionServices
    from ananta.core.actions.argument_preparation import ArgumentPreparation
    from ananta.core.actions.service_calls import ServiceCalls


class RegisteredAdmission:
    """Hands a selected operation to its registered owner."""

    def __init__(self, services: ActionServices, arguments: ArgumentPreparation, results: ActionResults, call_context: ActionCallContext, service_calls: ServiceCalls) -> None:
        self._services = services
        self._arguments = arguments
        self._results = results
        self._call_context = call_context
        self._service_calls = service_calls

    def admit_thinking_action(self, method_name: str, action: QueuedActionProtocol) -> dict[str, object]:
        """Only a bounded descriptor is durable: a lost process cannot replay the body."""
        self._service_calls.validate_process_registration(action.process_key)
        manager = self._registered_job_manager()

        def run(_descriptor: dict[str, object]) -> dict[str, object]:
            arguments = self._arguments.prepare_arguments(action)
            if arguments is None:
                raise FrameworkError("Could not decode the owned Thinking action", error_code="thinking_service.invalid_owned_arguments")
            arguments = self._results.resolve_placeholders(arguments, action)
            result = self._service_calls.execute_service_interface_action("thinking_service", method_name, arguments, action)
            self._results.store_result_in_context(action, result)
            return result

        with action_execution_context(action.flow_token_id), registered_action_context(action.id, action.flow_id, action.session_id):
            receipt = manager.submit_registered_operation("thinking_service", method_name, {"input_custody": "volatile_action", "action_id": action.id}, run)
        # The worker stores the final value; storing the receipt could overwrite it.
        return {"success": not bool(receipt.get("error")), **receipt}

    def admit_deferred_scheduler(self, provider_type: str, provider: str, method_name: str, action: QueuedActionProtocol) -> dict[str, object]:
        self._service_calls.validate_process_registration(action.process_key)

        def prepare() -> dict[str, object]:
            arguments = self._arguments.prepare_arguments(action)
            if arguments is None:
                raise FrameworkError("Failed to parse owned action parameters", error_code="action_processor.invalid_owned_arguments")
            return self._results.resolve_placeholders(arguments, action)

        owner = self._registered_alias_owner(provider) if provider_type == "service_interface" else self._services.plugin_manager.get_plugin(provider)
        operation = self._prepare_registered_service(provider, method_name, {}, action, argument_preparer=prepare) if provider_type == "service_interface" else None
        with action_execution_context(action.flow_token_id), registered_action_context(action.id, action.flow_id, action.session_id):
            return self.admit_registered_owner(owner, method_name, {}, action, argument_preparer=prepare, operation=operation)

    def admit_registered_dev_surface(self, provider: str, method_name: str, action: QueuedActionProtocol) -> dict[str, object]:
        """Parsing, templates and the provider call run in the owner's job,
        whose durable descriptor cannot replay them.
        """
        definition = self._service_calls.validate_process_registration(action.process_key)
        service = self._service_calls.resolve_service(provider)
        function_name = definition.get("function_name")
        target = getattr(service, function_name, None) if isinstance(function_name, str) else None
        if not callable(target):
            raise FrameworkError(f"Registered target for {action.process_key} is not callable")
        call_context = self._call_context.build_call_context(action)

        def operation(_descriptor: dict[str, object]) -> dict[str, object]:
            arguments = self._arguments.prepare_arguments(action)
            if arguments is None:
                raise FrameworkError(f"Failed to parse {provider} operation parameters")
            arguments = self._results.resolve_placeholders(arguments, action)
            schema = definition.get("parameters")
            prepared = self._call_context.filter_and_inject_arguments(arguments, schema if isinstance(schema, dict) else {}, action, process_def=definition)
            prepared["call_context"] = call_context
            return self._service_calls.invoke_standard_service_target(target, provider, method_name, prepared, action)

        descriptor: dict[str, object] = {"body_storage": "owner_memory", "on_owner_loss": "reconcile_without_replay"}
        with action_execution_context(action.flow_token_id), registered_action_context(action.id, action.flow_id, action.session_id):
            return self._registered_job_manager().submit_registered_operation(provider, method_name, descriptor, operation)

    def admit_registered_schema(self, method_name: str, action: QueuedActionProtocol) -> dict[str, object]:
        """The job descriptor holds no declaration, so a lost job cannot replay its DDL."""

        def prepare() -> dict[str, object]:
            arguments = self._arguments.prepare_arguments(action)
            if arguments is None:
                raise FrameworkError("Failed to parse schema lifecycle parameters")
            return self._results.resolve_placeholders(arguments, action)

        body = self._prepare_registered_service("plugin_schema_service", method_name, {}, action, argument_preparer=prepare)

        def operation(descriptor: dict[str, object]) -> dict[str, object]:
            return {"success": True, "action_status": ActionStatus.COMPLETED.value, **body(descriptor)}

        descriptor: dict[str, object] = {"arguments": "volatile_action_owned", "recovery": "reconcile_without_replay"}
        with action_execution_context(action.flow_token_id), registered_action_context(action.id, action.flow_id, action.session_id):
            return self._registered_job_manager().submit_registered_operation("plugin_schema_service", method_name, descriptor, operation)

    def _admit_registered_service(self, provider: str, method_name: str, arguments: dict[str, object], action: QueuedActionProtocol) -> dict[str, object]:
        self._service_calls.validate_process_registration(action.process_key)
        if provider in {"blob_storage_service", "embedding_service", "vector_service"}:
            return self._admit_registered_service_body(provider, method_name, action)
        if provider == "state_service" and method_name == "execute_sql":
            assert self._services.state_service is not None
            return self.admit_registered_owner(self._services.state_service._validate_state_plugin(), method_name, arguments, action)
        manager = self._registered_job_manager()
        operation = self._prepare_registered_service(provider, method_name, arguments, action)
        if provider == "thinking_service":
            return manager.submit_registered_operation(provider, method_name, {"input_custody": "volatile_arguments", "action_id": action.id}, lambda _descriptor: operation(arguments))
        if provider in {"knowledge_service", "vault_service"}:

            def vault_operation(_descriptor: dict[str, object]) -> dict[str, object]:
                from ananta.services.vault_service.enforcement import public_vault_outcome

                return public_vault_outcome(lambda: operation(arguments))

            bodies: dict[str, OwnedOperation] = {"knowledge_service": lambda _descriptor: operation(arguments), "vault_service": vault_operation}
            return manager.submit_registered_operation(provider, method_name, {"volatile_arguments": True}, bodies[provider], worker_lane=REGISTERED_WORKER_LANES.get((provider, method_name)))
        if provider == "job_service" and method_name == "get_latest_job":
            reader = self._service_calls.resolve_service(provider)
            if not isinstance(reader, JobService):
                raise FrameworkError("Registered latest-job lookup requires JobService")
            with reader.registered_read_frontier():
                return manager.submit_registered_operation(provider, method_name, arguments, operation)
        return manager.submit_registered_operation(provider, method_name, arguments, operation)

    def _admit_registered_memory(self, method_name: str, arguments: dict[str, object], action: QueuedActionProtocol) -> dict[str, object]:
        operation = self._prepare_registered_service("memory_service", method_name, arguments, action)
        service = self._service_calls.resolve_service("memory_service")
        bound_owner = getattr(service, "_get_backend", None)
        if not callable(bound_owner):
            raise FrameworkError("MemoryService has no bound-provider admission seam")
        return self.admit_registered_owner(bound_owner(), method_name, arguments, action, operation=operation)

    def _admit_registered_service_body(self, provider: str, method_name: str, action: QueuedActionProtocol) -> dict[str, object]:
        """The job's durable descriptor holds no input, so a lost operation cannot be replayed."""
        definition = self._service_calls.validate_process_registration(action.process_key)
        service = self._service_calls.resolve_service(provider)
        function_name = definition.get("function_name")
        target = getattr(service, function_name, None) if isinstance(function_name, str) else None
        if not callable(target):
            raise FrameworkError(f"Registered target for {action.process_key} is not callable")

        def operation(_descriptor: dict[str, object]) -> dict[str, object]:
            arguments = self._arguments.prepare_arguments(action)
            if arguments is None:
                raise FrameworkError("Failed to parse action parameters")
            arguments = self._results.resolve_placeholders(arguments, action)
            schema = definition.get("parameters")
            prepared = self._call_context.filter_and_inject_arguments(arguments, schema if isinstance(schema, dict) else {}, action, process_def=definition)
            return self._service_calls.invoke_standard_service_target(target, provider, method_name, prepared, action)

        descriptor: dict[str, object] = {"arguments": "volatile_action_owned", "recovery": "reconcile_without_replay"}
        return self._registered_job_manager().submit_registered_operation(provider, method_name, descriptor, operation)

    def admit_knowledge_action(self, method_name: str, action: QueuedActionProtocol) -> dict[str, object]:
        """The durable descriptor holds no input: documents and queries can be large."""
        definition = self._service_calls.validate_process_registration(action.process_key)
        service = self._service_calls.resolve_service("knowledge_service")
        function_name = definition.get("function_name")
        target = getattr(service, function_name, None) if isinstance(function_name, str) else None
        if not callable(target):
            raise FrameworkError(f"Registered target for {action.process_key} is not callable")
        raw_parameters = action.parameters
        schema = definition.get("parameters")

        def operation(_descriptor: dict[str, object]) -> dict[str, object]:
            arguments = json.loads(raw_parameters) if raw_parameters else {}
            if not isinstance(arguments, dict):
                raise FrameworkError("Knowledge action parameters must be an object")
            prepared = self._arguments.apply_templates_if_needed(arguments, action)
            prepared = self._results.resolve_placeholders(prepared, action)
            injected = self._call_context.filter_and_inject_arguments(prepared, schema if isinstance(schema, dict) else {}, action, process_def=definition)
            return self._service_calls.invoke_standard_service_target(target, "knowledge_service", method_name, injected, action)

        descriptor: dict[str, object] = {"volatile_arguments": True, "process_key": action.process_key}
        with action_execution_context(action.flow_token_id), registered_action_context(action.id, action.flow_id, action.session_id):
            return self._registered_job_manager().submit_registered_operation("knowledge_service", method_name, descriptor, operation, worker_lane=REGISTERED_WORKER_LANES.get(("knowledge_service", method_name)))

    def admit_vault_action(self, method_name: str, action: QueuedActionProtocol) -> dict[str, object]:
        """No vault input becomes job payload: it may hold secrets."""
        from ananta.services.vault_service.enforcement import public_vault_outcome

        definition = self._service_calls.validate_process_registration(action.process_key)
        service = self._service_calls.resolve_service("vault_service")
        function_name = definition.get("function_name")
        target = getattr(service, function_name, None) if isinstance(function_name, str) else None
        if not callable(target):
            raise FrameworkError(f"Registered target for {action.process_key} is not callable")
        raw_parameters = action.parameters
        context = self._call_context.build_call_context(action)
        schema = definition.get("parameters")

        def invoke() -> dict[str, object]:
            arguments = json.loads(raw_parameters) if raw_parameters else {}
            if not isinstance(arguments, dict):
                raise FrameworkError("Vault action parameters must be an object")
            prepared = self._arguments.apply_templates_if_needed(arguments, action)
            prepared = self._results.resolve_placeholders(prepared, action)
            injected = self._call_context.filter_and_inject_arguments(prepared, schema if isinstance(schema, dict) else {}, action, process_def=definition)
            if injected.get("call_context") != context:
                raise VaultAccessDeniedError("Vault caller authority changed after admission")
            return self._service_calls.invoke_standard_service_target(target, "vault_service", method_name, injected, action)

        descriptor: dict[str, object] = {"volatile_arguments": True, "process_key": action.process_key}
        with action_execution_context(action.flow_token_id), registered_action_context(action.id, action.flow_id, action.session_id):
            return self._registered_job_manager().submit_registered_operation("vault_service", method_name, descriptor, lambda _descriptor: public_vault_outcome(invoke))

    @overload
    def admit_registered_owner(self, owner: object, method_name: str, arguments: dict[str, object], action: QueuedActionProtocol, *, allow_unselected: Literal[False] = False, argument_preparer: Callable[[], dict[str, object]] | None = None, operation: OwnedOperation | None = None) -> dict[str, object]: ...

    @overload
    def admit_registered_owner(self, owner: object, method_name: str, arguments: dict[str, object], action: QueuedActionProtocol, *, allow_unselected: Literal[True], argument_preparer: Callable[[], dict[str, object]] | None = None, operation: OwnedOperation | None = None) -> dict[str, object] | None: ...

    def admit_registered_owner(self, owner: object, method_name: str, arguments: dict[str, object], action: QueuedActionProtocol, *, allow_unselected: bool = False, argument_preparer: Callable[[], dict[str, object]] | None = None, operation: OwnedOperation | None = None) -> dict[str, object] | None:
        hook = getattr(owner, "admit_registered_operation", None)
        if not callable(hook):
            if allow_unselected:
                return None
            raise FrameworkError(f"Registered owner for {action.process_key} has no admission hook")
        state: dict[str, object] = {"session_id": action.session_id, "flow_id": action.flow_id, "call_context": self._call_context.build_call_context(action)}
        if action.context_id:
            state["context_id"] = action.context_id
        self._call_context.lift_inference_vertex_identity(state, action)
        if argument_preparer is not None:
            state["_registered_arguments"] = argument_preparer
        if operation is not None:
            state["_registered_operation"] = operation
        hook_keywords = {"operation": operation} if action.process_key.startswith("service_interface::memory_service::") else {}
        result = hook(method_name, arguments, state, **hook_keywords)
        if result is None and allow_unselected:
            return None
        if not isinstance(result, dict):
            raise FrameworkError(f"Registered owner did not admit selected operation {action.process_key}")
        return result

    def _prepare_registered_service(self, provider: str, method_name: str, arguments: dict[str, object], action: QueuedActionProtocol, *, argument_preparer: Callable[[], dict[str, object]] | None = None) -> OwnedOperation:
        definition = self._service_calls.validate_process_registration(action.process_key)
        service = self._service_calls.resolve_service(provider)
        function_name = definition.get("function_name")
        target = getattr(service, function_name, None) if isinstance(function_name, str) else None
        if not callable(target):
            raise FrameworkError(f"Registered target for {action.process_key} is not callable")
        if provider == "inference_service" and method_name in {"process_results", "process_error"}:
            return lambda parameters: self._service_calls.execute_vertex_inference(service, method_name, parameters, action, bound_method=target)
        schema = definition.get("parameters")
        if argument_preparer is not None:

            def deferred(_descriptor: dict[str, object]) -> dict[str, object]:
                prepared = self._call_context.filter_and_inject_arguments(argument_preparer(), schema if isinstance(schema, dict) else {}, action, process_def=definition)
                state = prepared.get("state")
                if isinstance(state, dict):
                    state["call_context"] = self._call_context.build_call_context(action)
                return self._service_calls.invoke_standard_service_target(target, provider, method_name, prepared, action)

            return deferred
        prepared = self._call_context.filter_and_inject_arguments(arguments, schema if isinstance(schema, dict) else {}, action, process_def=definition)
        injections = {key: value for key, value in prepared.items() if key not in arguments or key in {"state", "call_context"}}

        return lambda parameters: self._service_calls.invoke_standard_service_target(target, provider, method_name, {**parameters, **injections}, action)

    def _registered_alias_owner(self, provider: str) -> object:
        owner = self._service_calls.resolve_service(provider)
        if provider != "scheduling_service":
            return owner
        ready_owner = getattr(owner, "_ensure_ready", None)
        if not callable(ready_owner):
            raise FrameworkError("SchedulingService has no bound-provider readiness seam")
        return ready_owner()

    def _registered_job_manager(self) -> AsyncJobManager:
        manager = getattr(self._services.orchestrator, "async_job_manager", None)
        if not isinstance(manager, AsyncJobManager):
            raise FrameworkError("Registered operation requires the initialized AsyncJobManager")
        return manager

    @staticmethod
    def defers_owned_service_arguments(process_key: str) -> bool:
        return process_key in {f"service_interface::{provider}::{name}" for provider in ("blob_storage_service", "embedding_service", "vector_service") for name in REGISTERED_JOB_OPERATIONS[provider]}

    def execute_selected_service(self, provider: str, method_name: str, arguments: dict[str, object], action: QueuedActionProtocol) -> dict[str, object] | None:
        if method_name in REGISTERED_OWNER_ALIASES.get(provider, frozenset()):
            self._service_calls.validate_process_registration(action.process_key)
            return self.admit_registered_owner(self._registered_alias_owner(provider), method_name, arguments, action)
        if method_name in REGISTERED_JOB_OPERATIONS.get(provider, frozenset()):
            if provider in {"quality_service", "repo_service"}:
                return self.admit_registered_dev_surface(provider, method_name, action)
            if provider == "memory_service":
                return self._admit_registered_memory(method_name, arguments, action)
            return self._admit_registered_service(provider, method_name, arguments, action)
        return None
