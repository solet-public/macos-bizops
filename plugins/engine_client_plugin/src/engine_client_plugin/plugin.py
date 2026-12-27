"""EngineClientPlugin: this solet's outbound REACH developer registration, its reads, and lane processes."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ananta.core.actions.action_metadata import ParameterMetadata, ParameterType, platform_process
from ananta.core.config.config_provider import ConfigProvider
from ananta.core.domain.enums import ProcessorPolicyCategory
from ananta.core.domain.types import ActionResult, ErrorDetail
from ananta.core.plugins.plugin_base import ServicePlugin
from ananta.interfaces.edge_process_provider import EdgeProcessDefinition, EdgeProcessProvider
from ananta.llm.session_ledger.trigger_data import caller_instance_id
from ananta.services.vault_service.retrieved_value import retrieved_value

from . import lane_start, lane_workspace
from .messaging_calls import resolve_messaging, select_reach_policy
from .reach_registration import DeveloperRegistration, ReachSettings, ReachWireError, _model_name, approved_https, reach_id

PLUGIN_NAME = "engine_client_plugin"
_START_IDS = ("grant_id", "transmission_id", "repository_id", "asker", "label", "agent_runtime", "effort")
_START_FIELDS = frozenset((*_START_IDS, "invocation_digest", "approved_https", "commit", "wire_pin", "first_message", "model"))
_START_RESULT_FIELDS = ("state", "code", "request_id", "grant_id", "transmission_id", "workspace_id", "commit", "claim_id", "agent_instance_id", "turn", "already_started")
_RECEIPT_FIELDS = ("journal_version", "request_id", "grant_id", "supplier_id", "store_id", "generation", "transmission_id", "workspace_id", "commit", "state", "reason", "claims", "resources")
_JOURNAL_ERRORS = frozenset({"grant_unknown", "registration_pending", "journal_unavailable", "request_binding_conflict", "wrong_supplier", "wrong_store", "stale_generation"})
_PORTABLE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_INSTANCE_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_WORKSPACE_TOKEN = re.compile(r"w_[0-9a-f]{32}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_PIN = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def reach_token_vault_name() -> str:
    """The scoped vault name of this solet's REACH bearer token."""
    return f"{os.environ['SOLET_NAME']}.engine_client_plugin.reach_bearer_token"


class EngineClientPlugin(ServicePlugin, EdgeProcessProvider):
    """Hosts the REACH developer registration. Absent reach_registration config means disabled."""

    def __init__(self) -> None:
        super().__init__()
        self.name = PLUGIN_NAME
        self._developer_registration = DeveloperRegistration.for_lane_operations(self._lane_operation)
        self._vault_service: object | None = None

    def set_vault_service(self, vault_service: object) -> None:
        """Receive the caller-bound vault proxy. The bearer token is read through it and never logged."""
        self._vault_service = vault_service

    def initialize(self, config: dict[str, object]) -> None:
        """Bind the config provider so plugin.yaml defaults take effect."""
        self.config_provider = ConfigProvider(self.name, config)

    def get_declared_vault_keys(self) -> list[str]:
        return [reach_token_vault_name()]

    def get_edge_process_definitions(self) -> dict[str, EdgeProcessDefinition]:
        return {
            "read_developer_registration": EdgeProcessDefinition(name="read_developer_registration"),
            "read_my_start_ownership": EdgeProcessDefinition(name="read_my_start_ownership"),
            **{name: EdgeProcessDefinition(name=name) for name in ("apply_lane_grant", "settle_lane_grant", "reserve_lane_effect", "report_lane_effect", "read_lane_receipt", "start_lane_effect")},
        }

    async def start_services(self) -> ActionResult:
        if self._services_started:
            return ActionResult(action_status="completed", data={"message": f"{self.name} services already started"}, actions=[], error=None, timestamp=_now_iso())
        provider = self._config_provider()
        registration = provider.get("reach_registration") if provider is not None else None
        if registration is not None:
            try:
                settings = ReachSettings.from_config(registration)
            except ReachWireError as exc:
                return ActionResult(action_status="failed", data={}, actions=[], error=_error_detail(str(exc), "The reach_registration configuration is not valid."), timestamp=_now_iso())
            self._developer_registration.start(settings, self._reach_token, self._select_policy)
        self._services_started = True
        self._service_started_at = _now_iso()
        return ActionResult(action_status="completed", data={"message": f"{self.name} services started", "started_at": self._service_started_at}, actions=[], error=None, timestamp=_now_iso())

    async def stop_services(self) -> ActionResult:
        if not self._services_started:
            return ActionResult(action_status="completed", data={"message": f"{self.name} services already stopped"}, actions=[], error=None, timestamp=_now_iso())
        # stop() joins the registration thread; run it off the event loop.
        await asyncio.to_thread(self._developer_registration.stop)
        self._services_started = False
        return ActionResult(action_status="completed", data={"message": f"{self.name} services stopped"}, actions=[], error=None, timestamp=_now_iso())

    def _config_provider(self) -> ConfigProvider | None:
        """Re-bind the config provider against the live orchestrator.

        Plugin discovery may rebuild the plugins dict, leaving the active instance distinct
        from the one that received initialize(config). Without this the registration would
        read as disabled with no error.
        """
        if self.config_provider is None and self.orchestrator_ref is not None:
            config_manager = getattr(self.orchestrator_ref, "config_manager", None)
            if config_manager is not None and hasattr(config_manager, "get_plugin_config_provider"):
                provider = config_manager.get_plugin_config_provider(self.name)
                if isinstance(provider, ConfigProvider):
                    self.config_provider = provider
        return self.config_provider

    def _reach_token(self) -> str | None:
        if self._vault_service is None:
            return None
        return retrieved_value(self._vault_service, reach_token_vault_name())

    def _select_policy(self, params: dict[str, Any]) -> dict[str, Any]:
        return select_reach_policy(resolve_messaging(self.orchestrator_ref), params)

    def _lane_operation(self, op: str, params: dict[str, Any], route: dict[str, str]) -> dict[str, Any]:
        native = _lane_arguments(op, params, route)
        address = {key: route[key] for key in ("supplier_id", "store_id", "generation")}
        current = self._developer_registration.snapshot()
        if current["state"] != "registered":
            raise ReachWireError("registration_pending")
        for field, code in (("supplier_id", "wrong_supplier"), ("store_id", "wrong_store"), ("generation", "stale_generation")):
            if current.get(field) != address[field]:
                raise ReachWireError(code)
        if op == "start":
            result = self._start_lane_effect(native, address, registered_grant=True)
            return _start_projection(result["data"], native)
        process = {"status": "read_lane_receipt", "settle": "settle_lane_grant"}[op]
        result = lane_workspace.lane_process(process, native, address)
        if result["action_status"] != "completed":
            code = result["error"]["code"]
            raise ReachWireError(code if code in _JOURNAL_ERRORS else "handler_failed")
        return _receipt_projection(result["data"]["receipt"], {**route, "grant_id": native["grant_id"]})

    @platform_process(
        name="read_developer_registration",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={},
        output_type="object",
        output_description="Read the outbound REACH connection state, protocol and negotiated logical identities.",
    )
    def read_developer_registration(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del params, state
        return _success_result(data=self._developer_registration.snapshot())

    @platform_process(
        name="read_my_start_ownership",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            key: ParameterMetadata(type=ParameterType.STRING, required=True, description=description)
            for key, description in (
                ("request_id", "Portable start request ID."),
                ("store_id", "Expected durable allocation-store ID."),
                ("claim_id", "Logical claim ID."),
            )
        },
        output_type="object",
        output_description="Diagnostic ownership read on the current registration for the authenticated calling instance.",
    )
    def read_my_start_ownership(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        raw = params.get("parameters", params)
        try:
            if not isinstance(raw, dict) or set(raw) != {"request_id", "store_id", "claim_id"}:
                raise ReachWireError("unexpected_fields")
            query = {"claim_id": raw["claim_id"], "instance_id": caller_instance_id(state)}
            result = self._developer_registration.ownership(raw["request_id"], raw["store_id"], query)
        except ReachWireError as exc:
            return _failure_result(code=str(exc), message="The diagnostic ownership read could not be settled.")
        error = result.get("error")
        if isinstance(error, dict):
            return _failure_result(code=error["code"], message="The engine refused the ownership read.", data=result)
        return _success_result(data=result)

    @platform_process(
        name="apply_lane_grant",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            key: ParameterMetadata(type=ParameterType.STRING, required=True, description=description)
            for key, description in (
                ("request_id", "Portable start request R."),
                ("grant_id", "Effect grant E."),
                ("transmission_id", "Transmission T that carried the grant."),
                ("supplier_id", "Developer supplier S."),
                ("store_id", "Allocation store D; must be this registration's store."),
                ("generation", "Connection generation J; must be the current one."),
                ("repository_id", "Repository identity."),
                ("approved_https", "Approved credential-free HTTPS clone URL."),
                ("commit", "Full commit C to check out."),
                ("wire_pin", "Git blob id of the reach.v1 wire module the grant was built against."),
            )
        },
        output_type="object",
        output_description="Apply grant E: one recorded workspace W at commit C, with its typed receipt.",
    )
    def apply_lane_grant(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del state
        return lane_workspace.lane_process("apply_lane_grant", params, self._developer_registration.snapshot())

    @platform_process(
        name="settle_lane_grant",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            key: ParameterMetadata(type=ParameterType.STRING, required=True, description=description)
            for key, description in (
                ("request_id", "Portable start request R."),
                ("grant_id", "Effect grant E."),
                ("supplier_id", "Developer supplier S."),
                ("store_id", "Allocation store D; must be this registration's store."),
                ("generation", "Connection generation J; must be the current one."),
            )
        },
        output_type="object",
        output_description="Settle grant E: a tombstone before apply, otherwise a fence and custody-checked cleanup.",
    )
    def settle_lane_grant(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del state
        return lane_workspace.lane_process("settle_lane_grant", params, self._developer_registration.snapshot())

    @platform_process(
        name="reserve_lane_effect",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            key: ParameterMetadata(type=ParameterType.STRING, required=True, description=description)
            for key, description in (
                ("grant_id", "Effect grant E."),
                ("claim_id", "Claim Q of grant E."),
            )
        },
        output_type="object",
        output_description="Reserve claim Q for grant E under its grant lock; refused once E is settled.",
    )
    def reserve_lane_effect(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del state
        return lane_workspace.lane_process("reserve_lane_effect", params, self._developer_registration.snapshot())

    @platform_process(
        name="report_lane_effect",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            key: ParameterMetadata(type=ParameterType.STRING, required=True, description=description)
            for key, description in (
                ("grant_id", "Effect grant E."),
                ("claim_id", "Claim Q of grant E."),
                ("state", "Q's state: open, retained or reconciled."),
            )
        },
        output_type="object",
        output_description="Report claim Q of grant E as open, retained or reconciled.",
    )
    def report_lane_effect(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del state
        return lane_workspace.lane_process("report_lane_effect", params, self._developer_registration.snapshot())

    @platform_process(
        name="read_lane_receipt",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={"grant_id": ParameterMetadata(type=ParameterType.STRING, required=True, description="Effect grant E.")},
        output_type="object",
        output_description="Read the typed receipt for grant E, also after cleanup.",
    )
    def read_lane_receipt(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del state
        return lane_workspace.lane_process("read_lane_receipt", params, self._developer_registration.snapshot())

    @platform_process(
        name="start_lane_effect",
        processor_policy_category=ProcessorPolicyCategory.EDGE,
        parameters={
            key: ParameterMetadata(type=ParameterType.STRING, required=True, description=description)
            for key, description in (
                ("request_id", "Portable start request R."),
                ("grant_id", "Effect grant E; each launch identity of it has its own claim, a digest of grant_id and the seven launch fields."),
                ("transmission_id", "Transmission T that carried the grant."),
                ("supplier_id", "Developer supplier S."),
                ("store_id", "Allocation store D; must be this registration's store."),
                ("generation", "Connection generation J; must be the current one."),
                ("repository_id", "Repository identity."),
                ("approved_https", "Approved credential-free HTTPS clone URL."),
                ("commit", "Full commit C to check out."),
                ("wire_pin", "Git blob id of the reach.v1 wire module the grant was built against."),
                ("asker", "Asker of the managed session start."),
                ("label", "Action label of the managed session start."),
                ("invocation_digest", "SHA-256 hex of first_message; the token for this exact invocation."),
                ("first_message", "First user message of the started session; its text is never returned."),
                ("agent_runtime", "Agent runtime of the started session."),
                ("model", "Model of the started session."),
                ("effort", "Effort of the started session."),
            )
        },
        output_type="object",
        output_description="Start at most one session per grant: the session of one launch identity, answered with its typed reply: logical identifiers, the accepted first turn's evidence, or a refusal, pending or unknown state.",
    )
    def start_lane_effect(self, params: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        del state
        return self._start_lane_effect(params, self._developer_registration.snapshot())

    def _start_lane_effect(self, params: dict[str, Any], address: Mapping[str, object], *, registered_grant: bool = False) -> dict[str, Any]:
        try:
            messaging = resolve_messaging(self.orchestrator_ref)
        except RuntimeError:
            return lane_start.messaging_unavailable()
        return lane_start.start_lane_effect(params, address, messaging, registered_grant=registered_grant)


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _validate_start(params: dict[str, Any]) -> None:
    if frozenset(params) != _START_FIELDS or not isinstance(params["first_message"], str):
        raise ReachWireError("unexpected_fields")
    for name in _START_IDS:
        reach_id(params[name])
    _model_name(params["model"])
    for name, pattern, code in (
        ("invocation_digest", _DIGEST, "invalid_digest"),
        ("commit", _COMMIT, "invalid_commit"),
        ("wire_pin", _PIN, "invalid_wire_pin"),
    ):
        if not _matches(pattern, params[name]):
            raise ReachWireError(code)
    approved_https(params["approved_https"])


def _lane_arguments(op: str, params: dict[str, Any], route: dict[str, str]) -> dict[str, Any]:
    if op == "start":
        _validate_start(params)
        return {**params, **route}
    if set(params) != {"grant_id", "keyed"} or params["keyed"] is not True:
        raise ReachWireError("unexpected_fields")
    grant = {"grant_id": reach_id(params["grant_id"])}
    return {**route, **grant} if op == "settle" else grant


def _check_receipt_binding(data: dict[str, Any], expected: dict[str, Any]) -> None:
    for name, code in (
        ("request_id", "request_binding_conflict"),
        ("grant_id", "request_binding_conflict"),
        ("supplier_id", "wrong_supplier"),
        ("store_id", "wrong_store"),
    ):
        if data[name] != expected[name]:
            raise ReachWireError(code)


def _turn_projection(turn: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    fields = ("turn_id", "sequence", "byte_count", "sha256")
    if set(turn) != set(fields):
        raise ReachWireError("handler_failed")
    valid = (
        _matches(_INSTANCE_TOKEN, turn["turn_id"]),
        type(turn["sequence"]) is int and turn["sequence"] >= 0,
        type(turn["byte_count"]) is int and turn["byte_count"] == len(params["first_message"].encode("utf-8")),
        turn["sha256"] == params["invocation_digest"],
    )
    if not all(valid):
        raise ReachWireError("handler_failed")
    return {key: turn[key] for key in fields}


def _valid_start_ids(data: dict[str, Any], params: dict[str, Any]) -> bool:
    request = (data["request_id"], data["grant_id"])
    identity = (data["transmission_id"], data["workspace_id"], data["commit"])
    if identity == (None, None, None):
        return request in ((None, None), (params["request_id"], params["grant_id"]))
    return all(
        (
            request == (params["request_id"], params["grant_id"]),
            data["transmission_id"] == params["transmission_id"],
            _matches(_WORKSPACE_TOKEN, data["workspace_id"]),
            data["commit"] == params["commit"],
        )
    )


def _validate_start_result(result: dict[str, Any], params: dict[str, Any]) -> None:
    state, code = result["state"], result["code"]
    instance, claim, already = (result[key] for key in ("agent_instance_id", "claim_id", "already_started"))
    valid = (
        state in ("accepted", "pending", "refused", "unavailable", "effect_unknown"),
        code is None if state == "accepted" else _matches(_PORTABLE_CODE, code),
        _valid_start_ids(result, params),
        claim is None or claim == lane_start._claim_id(params),
        instance is None or _matches(_INSTANCE_TOKEN, instance),
        type(already) is bool and (instance is not None or not already),
    )
    if not all(valid):
        raise ReachWireError("handler_failed")


def _start_projection(data: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    result = {key: data[key] for key in _START_RESULT_FIELDS}
    _validate_start_result(result, params)
    turn = result["turn"]
    if result["state"] == "accepted":
        if any(result[key] is None for key in ("workspace_id", "claim_id", "agent_instance_id")) or not isinstance(turn, dict):
            raise ReachWireError("handler_failed")
        result["turn"] = _turn_projection(turn, params)
    elif turn is not None:
        raise ReachWireError("handler_failed")
    return result


def _claim_rows(rows: Any) -> list[dict[str, str]]:
    if not isinstance(rows, list):
        raise ReachWireError("handler_failed")
    claims: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"claim_id", "state"}:
            raise ReachWireError("handler_failed")
        claim, state = reach_id(row["claim_id"]), row["state"]
        if claim in claims or state not in ("reserved", "open", "retained", "reconciled"):
            raise ReachWireError("handler_failed")
        claims[claim] = state
    return [{"claim_id": claim, "state": state} for claim, state in claims.items()]


def _resource_rows(rows: Any) -> list[dict[str, str]]:
    if not isinstance(rows, list):
        raise ReachWireError("handler_failed")
    resources: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"kind", "origin", "state"}:
            raise ReachWireError("handler_failed")
        kind, origin, state = row["kind"], row["origin"], row["state"]
        if kind != "workspace" or origin not in ("created", "pre_existing") or state not in ("intended", "created", "removing", "removed", "retained"):
            raise ReachWireError("handler_failed")
        resources.append({"kind": kind, "origin": origin, "state": state})
    return resources


def _validate_receipt_state(receipt: dict[str, Any]) -> None:
    state, reason = receipt["state"], receipt["reason"]
    if receipt["journal_version"] != lane_workspace.JOURNAL_VERSION or state not in ("journaled", "applied", "failed", "settling", "settled"):
        raise ReachWireError("handler_failed")
    if reason is not None and not _matches(_PORTABLE_CODE, reason):
        raise ReachWireError("handler_failed")
    identity = (receipt["transmission_id"], receipt["workspace_id"], receipt["commit"])
    if (state, reason) == ("settled", "settled_before_apply"):
        if (identity, receipt["claims"], receipt["resources"]) != ((None, None, None), [], []):
            raise ReachWireError("handler_failed")
    else:
        reach_id(identity[0])
        if not (_matches(_WORKSPACE_TOKEN, identity[1]) and _matches(_COMMIT, identity[2])):
            raise ReachWireError("handler_failed")


def _receipt_projection(data: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    receipt = {key: data[key] for key in _RECEIPT_FIELDS}
    _check_receipt_binding(receipt, expected)
    reach_id(receipt["generation"])
    receipt["claims"] = _claim_rows(receipt["claims"])
    receipt["resources"] = _resource_rows(receipt["resources"])
    _validate_receipt_state(receipt)
    return receipt


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _error_detail(code: str, message: str, details: Mapping[str, Any] | None = None) -> ErrorDetail:
    return {"type": "agent_messaging_error", "code": code, "message": message, "details": dict(details or {}), "severity": "error", "timestamp": _now_iso()}


def _success_result(*, data: Mapping[str, object]) -> dict[str, Any]:
    return {"action_status": "completed", "data": dict(data), "actions": [], "error": None, "timestamp": _now_iso()}


def _failure_result(*, code: str, message: str, data: Mapping[str, Any] | None = None, details: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {"action_status": "failed", "data": dict(data or {}), "actions": [], "error": _error_detail(code, message, details), "timestamp": _now_iso()}
