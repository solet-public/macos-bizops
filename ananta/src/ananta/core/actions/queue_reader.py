"""Read the dispatch queue and filter eligible actions."""

import logging
from collections.abc import Callable
from typing import cast

from ananta.constants import (
    NOTES_MAX_LENGTH,
)
from ananta.core.actions import _measured_action_lane as measured_lane
from ananta.core.actions import action_queue_types as queue_types
from ananta.core.actions.action_failure import ActionFailure
from ananta.core.actions.action_records import ActionRecords
from ananta.core.actions.detached_deploys import DetachedDeploys
from ananta.core.actions.instance_pin import (
    exclusion_entries,
    pinned_instance,
    process_instance_id,
    solet_version,
)
from ananta.core.actions.payload_bounds import (
    OversizedActionPayloadError,
    check_claimed_parameters_size,
)
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.interfaces.state_service_protocol import StateServiceProtocol

logger = logging.getLogger(__name__)


# Over-read window for the dispatch fetch. Set to the ``query_ordered`` hard cap
# (``_MAX_ORDERED_LIMIT`` in ``ananta.services.state_service.ordered_query`` = 100):
# the read pulls the oldest-by-sequence queued rows, then ``excluded_versions``
# filtering happens in Python before the ``max_actions_per_poll`` take. It MUST
# equal that cap so ``len(rows) == _DISPATCH_READ_CAP`` faithfully means "the read
# was bounded, more queued rows exist" — the condition the dispatch tripwire keys on.
# The tripwire also assumes ``max_actions_per_poll <= _DISPATCH_READ_CAP`` (true:
# the poll size is 10, hardcoded in ``action_coordinator``); were that to invert,
# a full read could never fill a batch and the tripwire would false-fire each poll.
_DISPATCH_READ_CAP = 100


class QueueReader:
    #: Own-rows-only gate (see ``set_own_rows_only_getter``); ``None`` means
    #: unrestricted. Class-level default for the same reason as above.
    _own_rows_only_getter: Callable[[], bool] | None = None

    #: This poller's claim identity for pinned rows (see ``instance_pin``);
    #: ``None`` means the process identity. Smokes set distinct values to run
    #: two instances' pollers in one process.
    _claim_instance_id: str | None = None

    def __init__(
        self,
        state_service: StateServiceProtocol,
        max_actions_per_poll: int,
        records: ActionRecords,
        deploys: DetachedDeploys,
        failure: ActionFailure,
    ) -> None:
        self.state_service = state_service
        self.max_actions_per_poll = max_actions_per_poll
        self.records = records
        self.deploys = deploys
        self.failure = failure
        # Per-container deploy lineage marker used by the self-deployment
        # plugin's complete_deploy targeting (addendum §K). Defaults to
        # 'local' for non-cloud births; cloud task definitions set
        # SOLET_VERSION=v<N> per the per-birth + blue-green deploys.
        self._solet_version = solet_version()
        self._claim_instance_id = process_instance_id()
        # Own-rows-only gate (iss_faf5802c): while it returns True this poller
        # claims only rows pinned to its own instance. Bound by the orchestrator
        # to ``claims_own_rows_only``, which a router-backed instance holds
        # until the router names it active.
        self._own_rows_only_getter: Callable[[], bool] | None = None
        # Rows seen ``queued`` on the most recent fetch — corroborating
        # context published alongside the D5 stall verdict, which is driven
        # by poll age alone (GAU-10). See
        # ananta.core.actions.action_path_liveness.
        self.last_observed_queue_depth = 0

    def set_own_rows_only_getter(self, getter: Callable[[], bool]) -> None:
        """Wire the orchestrator's own-rows-only flag into the claim filter.

        While the getter returns True this poller claims only rows pinned to
        its own instance (``instance_pin``): a booting instance that the router
        has not yet named active must not take the live instance's work.
        """
        self._own_rows_only_getter = getter

    def _claims_own_rows_only(self) -> bool:
        getter = self._own_rows_only_getter
        return getter is not None and getter()

    def own_instance_id(self) -> str:
        return self._claim_instance_id or process_instance_id()

    async def get_queued_actions(self) -> list[queue_types.QueuedAction]:
        """Fetch queued actions via the state interface (bounded over-read).

        The legacy dispatch SQL LEFT-JOINed ``core__sessions`` for the template
        namespace and applied a JSONB ``excluded_versions`` containment filter,
        neither expressible in the state grammar. Restructured into a
        single-namespace ``query_ordered`` read (``status='queued'`` ordered by
        ``sequence`` then ``id``, capped at ``_DISPATCH_READ_CAP``), Python
        eligibility filtering, deploy holdback, a take of ``max_actions_per_poll``, and one
        batch namespace-enrichment read. Exact in practice: the rows that carry
        ``excluded_versions`` are the self-deployment ``complete_deploy`` row and
        each instance's pinned starting actions (``instance_pin``). Another
        instance's pinned rows are claimed by it within seconds, or failed by
        ``reap_abandoned_pinned_rows`` once abandoned, so the oldest-N window is
        never materially thinned; ``_warn_if_dispatch_starved`` reports the
        measured causes if a full page still leaves slots empty. An instance restricted to its own
        rows reads only rows that carry ``excluded_versions``. ``include_deleted=True``
        matches the legacy query, which carried no ``is_deleted`` predicate. The
        ``id`` tie-break is new (the raw query ordered by ``sequence`` alone) and
        makes equal-``sequence`` ordering deterministic.
        """
        filters: dict[str, object] = {"status": ActionStatus.QUEUED.value}
        if self._claims_own_rows_only():
            # Pinned rows only, in SQL: the instance's own rows are the newest
            # in the queue, and a live backlog must not push them out of the
            # bounded read window.
            filters["excluded_versions"] = {"op": "is_not_null"}
        try:
            result = await measured_lane.query_ordered(
                self.deploys,
                self.state_service,
                "core",
                {
                    "table": "action_events",
                    "filters": filters,
                    "order_by": [["sequence", "asc"], ["id", "asc"]],
                    "limit": _DISPATCH_READ_CAP,
                    "include_deleted": True,
                },
            )
            rows = self.records.query_records(result)
            # Queue depth for the D5 liveness signal. Free — the poller has to
            # read these rows to do its own work, so publishing the count costs
            # nothing and needs no extra query on the health path.
            self.last_observed_queue_depth = len(rows)
            eligibility_rejected = 0
            deploy_held_back = 0
            claimable: list[dict[str, object]] = []
            for row in rows:
                if not self._claimable(row):
                    eligibility_rejected += 1
                    continue
                if self.deploys.held_back_behind_deploy(row):
                    deploy_held_back += 1
                    continue
                claimable.append(row)
            taken = claimable[: self.max_actions_per_poll]
            self._warn_if_dispatch_starved(len(rows), len(taken), eligibility_rejected, deploy_held_back, len(claimable))

            namespaces = await measured_lane.run_blocking(self._fetch_session_namespaces, taken)
            actions: list[queue_types.QueuedAction] = []
            for row in taken:
                session_id = row.get("core__sessions_id")
                namespace = namespaces.get(session_id) if isinstance(session_id, str) else None
                try:
                    actions.append(self._build_queued_action(row, namespace))
                except OversizedActionPayloadError as exc:
                    # Fail ONLY the oversized row and keep the rest of the
                    # batch. D12 in INCIDENT.md: the poller claims in batches,
                    # and when one oversized action wedged its batch the five
                    # innocent small actions beside it were stranded in
                    # ``processing`` with no retry path. Letting this propagate
                    # would reproduce that — worse, the caller's except-all
                    # below would return an EMPTY batch and stall dispatch
                    # entirely for as long as the row sits at the queue head.
                    logger.error(
                        "OVERSIZED_ACTION_PAYLOAD: failing action %s (%s) — %s",
                        exc.action_id,
                        row.get("process_key"),
                        exc,
                    )
                    await measured_lane.run_blocking(
                        self.failure.mark_action_failed,
                        exc.action_id,
                        str(exc),
                        expected_status=ActionStatus.QUEUED,
                    )
            return actions

        except Exception as e:
            logger.error(f"Error querying queued actions: {e}", exc_info=True)
            return []

    def _claimable(self, row: dict[str, object]) -> bool:
        """Whether this poller may claim a queued row (iss_faf5802c).

        A row pinned to an instance is claimable by that instance alone; its
        version entry only shields pollers that predate pins, so it is not
        consulted here. An instance restricted to its own rows claims nothing
        else. Every other row follows the version exclusion as before.
        """
        raw = row.get("excluded_versions")
        pin = pinned_instance(exclusion_entries(raw))
        if pin is not None:
            return pin == self.own_instance_id()
        if self._claims_own_rows_only():
            return False
        return not self._version_excluded(raw)

    def _version_excluded(self, raw: object) -> bool:
        """True if THIS poller's ``SOLET_VERSION`` is in the action's
        ``excluded_versions`` list — the self-deployment ``complete_deploy``
        targeting filter. The JSONB column reads back as a Python list (or,
        defensively, a JSON string); ``NULL`` / empty / malformed means not
        excluded, i.e. claim the row.
        """
        return self._solet_version in exclusion_entries(raw)

    def _warn_if_dispatch_starved(
        self,
        rows_read: int,
        dispatched: int,
        eligibility_rejected: int,
        deploy_held_back: int,
        eligible_available: int,
    ) -> None:
        """Explain why a full bounded page did not fill all dispatch slots."""
        if rows_read == _DISPATCH_READ_CAP and dispatched < self.max_actions_per_poll:
            logger.warning(
                "DISPATCH-TRIPWIRE: read hit the %d-row cap; %d of %d slots filled; eligibility_rejected=%d (version or pin eligibility), deploy_held_back=%d, eligible_available=%d; queued backlog may stall.",
                _DISPATCH_READ_CAP,
                dispatched,
                self.max_actions_per_poll,
                eligibility_rejected,
                deploy_held_back,
                eligible_available,
            )

    def _fetch_session_namespaces(self, rows: list[dict[str, object]]) -> dict[str, str | None]:
        """Batch-resolve ``core__sessions_id`` → ``namespace`` for the dispatch
        rows (replaces the legacy ``LEFT JOIN core__sessions``). One ``=ANY``
        read; a row whose session has no match (the LEFT-JOIN-NULL case) gets no
        map entry, so its ``template_namespace`` resolves to ``None``.

        A FAILED sessions read (non-completed envelope) RAISES — the caller's
        try/except then drops the whole batch to ``[]`` and retries next poll.
        The legacy single-query LEFT JOIN was all-or-nothing on a DB error;
        splitting the read into two must preserve that, otherwise a transient
        sessions-read blip would silently dispatch the batch with EVERY namespace
        nulled (distinct from the legitimate per-row LEFT-JOIN-NULL above).
        """
        session_ids: list[str] = []
        for row in rows:
            session_id = row.get("core__sessions_id")
            if isinstance(session_id, str):
                session_ids.append(session_id)
        if not session_ids:
            return {}
        result = self.state_service.query_state(
            "core",
            {"table": "sessions", "filters": {"id": session_ids}},
        )
        if result.get("action_status") not in (
            ActionStatus.COMPLETED,
            str(ActionStatus.COMPLETED),
            ActionStatus.COMPLETED.value,
        ):
            raise RuntimeError(f"dispatch namespace enrichment: sessions read returned {result.get('action_status')!r}")
        namespaces: dict[str, str | None] = {}
        for record in self.records.query_records(result):
            session_id = record.get("id")
            if isinstance(session_id, str):
                namespace = record.get("namespace")
                namespaces[session_id] = namespace if isinstance(namespace, str) else None
        return namespaces

    @staticmethod
    def _truncate_notes(raw_note: object) -> str:
        """Convert and truncate notes field."""
        notes_text = str(raw_note) if raw_note is not None else ""
        return notes_text[:NOTES_MAX_LENGTH] if notes_text else ""

    @staticmethod
    def _opt_field(row: dict[str, object], key: str) -> str | None:
        """Optional dispatch field: the value if truthy, else ``None`` — the
        legacy ``_get_optional_field`` falsy→None semantics (distinct from
        ``_opt_str``, which keeps an empty string)."""
        value = row.get(key)
        return cast("str | None", value) if value else None

    def _build_queued_action(self, row: dict[str, object], template_namespace: str | None) -> queue_types.QueuedAction:
        """Marshal one dispatch row + its enriched namespace into a QueuedAction.

        Fields are read by column name (the rows are ``SELECT *`` dicts).
        ``created_at`` is populated from ``sequence`` — preserving the legacy
        positional mapping (record index 4 was ``a.sequence``) — and
        ``template_namespace`` is the batch-resolved session namespace (the
        former ``LEFT JOIN`` column), supplied by the caller.
        """
        parameters = row.get("parameters")
        raw_parameters = cast("str", parameters) if parameters else "{}"
        # Bound the payload BEFORE anything parses it. ``parameters`` is a
        # ColumnType.TEXT column, so psycopg hands back a plain ``str`` with no
        # driver-side parse — ``len()`` here is O(1) and is the last point on
        # the dispatch path that is still upstream of every ``json.loads`` of
        # this string (_resolve_attachments, _prepare_action_parameters, and
        # the executor all parse it downstream of this call). A guard placed at
        # any of those sites would run after the two-hour GIL-held parse that
        # caused the 2026-08-15 outage.
        check_claimed_parameters_size(
            raw_parameters,
            action_id=cast("str", row.get("id")),
            process_key=cast("str", row.get("process_key")),
        )
        return queue_types.QueuedAction(
            id=cast("str", row.get("id")),
            process_key=cast("str", row.get("process_key")),
            parameters=raw_parameters,
            notes=self._truncate_notes(row.get("notes")),
            created_at=str(row.get("sequence")),
            session_id=cast("str | None", row.get("core__sessions_id")),
            flow_id=cast("str | None", row.get("core__flows_id")),
            context_id=cast("str | None", row.get("context_id")),
            result_processor=cast("str | None", row.get("result_processor")),
            result_processor_target=self._opt_field(row, "result_processor_target"),
            template_namespace=template_namespace,
            compiled_version=self._opt_field(row, "compiled_version"),
            validation_timestamp=self._opt_field(row, "validation_timestamp"),
            flow_token_id=self._opt_field(row, "flow_token_id"),
            job_result_ref=self._opt_field(row, "job_result_ref"),
        )
