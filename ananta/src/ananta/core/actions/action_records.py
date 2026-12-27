"""Read action records and job ownership."""

import json
import logging
from typing import Final

from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)


INFERENCE_PROCESS_ERROR_KEY: Final[str] = "service_interface::inference_service::process_error"

# The three spellings a completed read envelope arrives in (enum, str(enum),
# enum value) — the state interface is not consistent about which it returns.
# Shared by ``_query_records`` and the double-execution detector so the two
# cannot drift: a detector that mis-reads the envelope status would go blind
# exactly when the read seam changed.
COMPLETED_READ_STATUSES: Final[tuple[object, ...]] = (
    ActionStatus.COMPLETED,
    str(ActionStatus.COMPLETED),
    ActionStatus.COMPLETED.value,
)


class ActionRecords:
    def __init__(
        self,
        state_service: StateServiceProtocol,
    ) -> None:
        self.state_service = state_service

    def _fetch_action_blueprint(self, process_key: str) -> object:
        """Fetch the action_blueprint column for a process_key.

        ``process_key`` is the registry's unique identifier, so the first
        matching record is the single row the legacy ``LIMIT 1`` selected.
        """
        result = self.state_service.query_state(
            "core",
            {"table": "process_registry", "filters": {"process_key": process_key}},
        )
        record = self.first_record(result)
        return record.get("action_blueprint") if record else None

    def retrieve_action_details(
        self,
        action_id: str,
        *,
        parse_parameters: bool = True,
    ) -> (
        tuple[
            str,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
            dict[str, object] | None,
            str | None,
            str | None,
            str | None,
        ]
        | None
    ):
        """Retrieve action details for result processing.

        Returns:
            (process_key, notes, result_processor, result_processor_target,
             session_id, flow_id, context_id, parameters,
             result_processor_kind, error_processor, error_processor_kind)
            or None. process_key is guaranteed to be a non-empty string if tuple is returned.
            result_processor_kind and error_processor_kind are the
            persisted step-level kinds (one of the enum values) or None
            for actions that did not originate from a plan-derived
            execution.

        Raises:
            ValueError: If action has invalid process_key
        """
        action_result = self.state_service.query_state(
            "core",
            {"table": "action_events", "filters": {"id": action_id}},
        )

        record = self.first_record(action_result)
        if not record:
            return None

        process_key = self._validate_process_key(action_id, record.get("process_key"))
        parameters = self._parse_action_parameters(record.get("parameters")) if parse_parameters else None
        return (
            process_key,
            self.opt_str(record, "notes"),
            self.opt_str(record, "result_processor"),
            self.opt_str(record, "result_processor_target"),
            self.opt_str(record, "core__sessions_id"),
            self.opt_str(record, "core__flows_id"),
            self.opt_str(record, "context_id"),
            parameters,
            self.opt_str(record, "result_processor_kind"),
            self.opt_str(record, "error_processor"),
            self.opt_str(record, "error_processor_kind"),
        )

    def _parse_action_parameters(self, raw: object) -> dict[str, object] | None:
        """Parse action parameters from DB record value.

        Parameters are stored as JSON string in the database.
        Returns parsed dict or None if missing/invalid.
        """
        if raw is None:
            return None
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else None
            except (json.JSONDecodeError, ValueError):
                return None
        return None

    def fetch_process_error_template(self) -> dict[str, object] | None:
        """Fetch process_error template from registry."""
        import json

        result = self.state_service.query_state(
            "core",
            {
                "table": "process_registry",
                "filters": {"process_key": INFERENCE_PROCESS_ERROR_KEY},
            },
        )

        record = self.first_record(result)
        if record is None:
            logger.error("ERROR-ROUTING: No process_error template found")
            return None

        template_json = record.get("action_definition_template")

        if not template_json:
            logger.error("ERROR-ROUTING: action_definition_template is empty")
            return None

        template = json.loads(template_json) if isinstance(template_json, str) else template_json
        return template if isinstance(template, dict) else None

    def get_flow_error_count(self, flow_id: str) -> int:
        """Count failed actions in this flow — a scalar aggregate, no rows.

        THE READ IS GONE, not bounded (2026-08-15 PDT / 2026-08-16 UTC). This
        used to fetch every failed action row and return ``len(records)``, and
        the number it feeds is a CIRCUIT BREAKER: the caller terminates the flow
        once the count reaches ``_max_flow_errors`` (3).

        That made the old shape worse than the sibling defect in
        ``FlowRuntimeGraph.get_pending_token_count``, which at least failed
        loudly. Here ``_query_records`` graceful-degrades a refused read to
        ``[]`` — deliberately, so the poll loop keeps draining — so once the
        default row bound dropped to 100 this returned **0 errors for a flow with
        thousands**, ``0 >= 3`` was False, and **the breaker silently stopped
        firing.** Measured on the live trace: ``flow-ledger-periodic-poll`` had
        **2,902** failed actions, 29x the cap, against a threshold of 3.

        It is also the third site in one night whose bound fails exactly when it
        is needed: this one is only ever consulted on the failure path, so the
        read that was too big to complete was one taken *because the flow was
        already going wrong*.

        ``count`` runs the aggregate inside the owner plugin and ships a scalar,
        so it is outside the row cap entirely and cannot regress at any table
        size. Filters are unchanged, and ``count`` applies no automatic
        ``is_deleted`` exclusion — neither did the ``query_state`` it replaces.
        """
        result = self.state_service.count(
            "core",
            {
                "table": "action_events",
                "filters": {"flow_id_trace": flow_id, "status": ActionStatus.FAILED.value},
            },
        )
        value = self._query_scalar(result)
        if value is None:
            # FAIL OPEN, LOUDLY. Returning 0 here means "do not terminate", which
            # is the safe direction for a TRANSIENT read miss — a blip must not
            # kill a healthy flow, and the poll loop must keep draining. But the
            # silence is what let this defect run: an unreadable breaker input is
            # now an ERROR in the log naming the flow, so "the breaker is not
            # firing" can be distinguished from "there is nothing to fire on".
            logger.error(
                "ERROR-ROUTING: could not read the failed-action count for flow %s — the max-flow-errors breaker CANNOT FIRE this pass and the flow continues. Envelope: %r",
                flow_id,
                result,
            )
            return 0
        return value

    def _query_scalar(self, count_result: ActionResult) -> int | None:
        """Return the integer from a ``count`` envelope, or ``None`` if unusable.

        The scalar is NESTED at ``data.result.value``; reading ``data.value``
        would yield ``None`` on a perfectly healthy response. ``None`` is
        returned rather than 0 so the caller must decide what an unknown count
        means — 0 and "unknown" are the same value here and opposite facts.
        """
        if count_result.get("action_status") not in COMPLETED_READ_STATUSES:
            return None
        data = count_result.get("data")
        inner = data.get("result") if isinstance(data, dict) else None
        value = inner.get("value") if isinstance(inner, dict) else None
        if not isinstance(value, int) or isinstance(value, bool):
            return None
        return value

    def owned_job_receipt_token(self, flow_token_id: str | None, *, owned_job_completion: bool) -> str | None:
        """Identify a receipt route without inspecting the original action body."""
        if owned_job_completion or not flow_token_id:
            return None
        return flow_token_id if self.token_has_linked_jobs(flow_token_id) else None

    def retrieve_failed_action_details(
        self, action_id: str
    ) -> (
        tuple[
            str,
            object,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
        ]
        | None
    ):
        """Retrieve action details for error processing. Returns None on failure.

        Tuple shape:
            (process_key, parameters_raw, notes, error_processor,
             session_id, flow_id, context_id, error_processor_kind)
        """
        action_result = self.state_service.query_state(
            "core",
            {"table": "action_events", "filters": {"id": action_id}},
        )

        record = self.first_record(action_result)
        if not record:
            return None

        process_key = self._validate_process_key(action_id, record.get("process_key"))
        return (
            process_key,
            record.get("parameters"),  # parameters_raw (object)
            self.opt_str(record, "notes"),
            self.opt_str(record, "error_processor"),
            self.opt_str(record, "core__sessions_id"),
            self.opt_str(record, "core__flows_id"),
            self.opt_str(record, "context_id"),
            self.opt_str(record, "error_processor_kind"),
        )

    def query_records(self, query_result: ActionResult) -> list[dict[str, object]]:
        """Return the dict records from a ``query_state`` result, or ``[]``.

        Graceful-degrade by design: a non-completed or malformed read envelope
        yields no rows rather than raising. The poll loop must keep draining —
        a transient read miss is not fatal — which matches the fire-and-forget
        semantics of the legacy ``execute_sql`` helpers this replaced. The state
        interface returns records as a list of dicts (``SELECT *``).
        """
        if query_result.get("action_status") not in COMPLETED_READ_STATUSES:
            return []

        data = query_result.get("data", {})
        records = data.get("records", [])
        if not isinstance(records, list):
            return []
        return [record for record in records if isinstance(record, dict)]

    def first_record(self, query_result: ActionResult) -> dict[str, object] | None:
        """First dict record from a ``query_state`` result, or ``None``."""
        records = self.query_records(query_result)
        return records[0] if records else None

    def _validate_process_key(self, action_id: str, value: object) -> str:
        """Validate and return process_key. Raises if invalid."""
        if not isinstance(value, str) or not value:
            raise ValueError(f"Action {action_id} has invalid process_key: {value!r}")
        return value

    @staticmethod
    def opt_str(record: dict[str, object], key: str) -> str | None:
        """Optional string column from a dict record (``None`` if absent/non-str)."""
        value = record.get(key)
        return value if isinstance(value, str) else None

    def parse_failed_arguments(self, parameters_raw: object) -> dict[str, object] | None:
        """Parse parameters from failed action."""
        if not parameters_raw:
            return None
        try:
            if isinstance(parameters_raw, str):
                parsed = json.loads(parameters_raw)
                return parsed if isinstance(parsed, dict) else None
            if isinstance(parameters_raw, dict):
                return parameters_raw
        except Exception:
            pass
        return None

    def token_has_linked_jobs(self, token_id: str) -> bool:
        """Leave resolution to the job worker, including the terminal-commit race."""
        return self.linked_job_for_token(token_id) is not None

    def linked_job_for_token(self, token_id: str) -> dict[str, object] | None:
        """An indexed ownership read cannot turn a store failure into no owner."""
        result = self.state_service.query_state(
            "core",
            {
                "table": "job",
                "filters": {"flow_token_id": token_id},
                "limit": 1,
            },
        )
        if result.get("action_status") not in COMPLETED_READ_STATUSES:
            raise RuntimeError(f"Could not read job ownership for token {token_id}: {result.get('error')!r}")
        data = result.get("data")
        records = data.get("records") if isinstance(data, dict) else None
        if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
            raise RuntimeError(f"Malformed job ownership read for token {token_id}")
        return records[0] if records else None
