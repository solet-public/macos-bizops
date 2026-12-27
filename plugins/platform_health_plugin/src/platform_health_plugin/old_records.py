"""Delete finished records and read messages older than 30 days once a week, and the cron that does it.

Covered: ``core__action_events``, ``core__action_results`` and ``core__flow_tokens``,
then ``core__job`` with its ``core__job_payload``, ``core__flows`` and ``core__sessions``.
An action row goes by its own age, whatever its flow's state, so flows that never close
and flows with a failed action are covered too. A job, a flow or a session goes only when
it is finished (a session: idle and expired) and no other record names it. Last come the
messages proved read, with their delivery records (``old_messages``).

Kept: an action that is queued or processing; a token that is not finished while its
flow has such an old action, or while it waits for a job. A solet that keeps an
archive of its action history (``archive_closed_action_history``) is left alone
altogether: there the archive's own prune removes rows, and only archived ones.
The same holds, before that archive folder exists, once the owner has set
``duties.action-history-archive.first_month`` for ``fleet_maintenance_plugin``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from ananta.core.state.flow_runtime_graph import TERMINAL_STATES, TokenState
from ananta.core.state.job_completion_route import BRIDGE_WAIT_HISTORY_KEY
from ananta.services.flow_service.action_history_archive_run import archive_root

from platform_health_plugin.guard_support import _unwrap_response
from platform_health_plugin.old_messages import OldMessages
from platform_health_plugin.old_messages import UncheckedError as _UncheckedError

if TYPE_CHECKING:
    from ananta.interfaces.state_management_interface import StateTransaction
    from ananta.services.state_service import StateService

ENSURE_SCHEDULE_PROCESS_NAME: Final[str] = "ensure_old_records_schedule"
SCHEDULE_CRON: Final[str] = "45 */6 * * *"
SCHEDULE_TAG: Final[str] = "old_records"
KEEP_DAYS: Final[int] = 30
EVERY_DAYS: Final[int] = 7
BUDGET_SECONDS: Final[float] = 60.0
_STEP: Final[timedelta] = timedelta(hours=1)
_PAGE: Final[int] = 100

# Table -> (id prefix, what a finished row looks like). Events go last: the oldest one says how far a run came.
_FINISHED: Final[dict[str, tuple[str, dict[str, object]]]] = {
    "action_results": ("ar", {}),
    "flow_tokens": ("ft", {"state": sorted(state.value for state in TERMINAL_STATES)}),
    "action_events": ("ae", {"status": ["completed", "failed"]}),
}
_OPEN_TOKEN_STATES: Final = [TokenState.PENDING.value, TokenState.DISPATCHED.value]
_UNFINISHED_EVENTS: Final = ["processing", "queued"]
_ACTIVE_JOBS: Final = ["queued", "processing"]
_LIVE_TOKENS: Final = [*_OPEN_TOKEN_STATES, TokenState.WAITING_JOB.value]
_REGISTERED_GROUP: Final[str] = "registered:"

Reference = tuple[str, str, str]  # namespace, table and the column that names the parent row

# Schedules come first: a schedule that is gone was cleared after its submission was stored,
# so the actions and tokens read after it already hold what it started.
_FLOW_REFERENCES: Final[tuple[Reference, ...]] = (
    ("default_scheduling_plugin", "schedules", "flow_id"),
    ("core", "action_events", "core__flows_id"),
    ("core", "action_events", "flow_id_trace"),
    ("core", "flow_tokens", "core__flows_id"),
    ("core", "job", "flow_id_trace"),
    ("core", "inference_deferred_vertex", "flow_id"),
    ("core", "result_processing_violations", "core__flows_id"),
    ("core", "agent_thread", "active_flow_id"),
    ("default_thinking_plugin", "thinking_joseki_run", "flow_id"),
    ("voice_embeddings_plugin", "voice_sample", "flow_id"),
    ("voice_embeddings_plugin", "voice_usage_log", "flow_id"),
)
_SESSION_REFERENCES: Final[tuple[Reference, ...]] = (
    ("default_scheduling_plugin", "schedules", "session_id"),
    ("core", "flows", "core__sessions_id"),
    ("core", "action_events", "core__sessions_id"),
    ("core", "result_processing_violations", "core__sessions_id"),
    ("core", "job", "conversation_id"),
    ("core", "agent_thread", "originator_session_id"),
    ("core", "memory_events", "session_id"),
    ("signal_plugin", "conversation_binding", "session_id"),
    ("discord_plugin", "conversation_binding", "session_id"),
    ("default_thinking_plugin", "thinking_joseki_run", "session_id"),
    ("voice_embeddings_plugin", "voice_sample", "session_id"),
    ("voice_embeddings_plugin", "voice_usage_log", "session_id"),
    ("actr_memory_plugin", "memory", "session_id"),
    ("actr_memory_plugin", "focus_buffer", "session_id"),
    ("default_inference_plugin", "inference_sessions", "session_id"),
    ("default_inference_plugin", "usage_metrics", "session_id"),
)
_JOB_REFERENCES: Final[tuple[Reference, ...]] = (
    ("agent_messaging_plugin", "session_launch_reservation", "job_id"),
    ("agent_messaging_plugin", "session_supply_claim", "launch_job_id"),
)
# Children first. The share is the part of the budget by which a family has to be through, so
# that a long backlog of one does not take the time of those after it.
_PARENTS: Final[tuple[tuple[str, float], ...]] = (("job", 0.6), ("flows", 0.8), ("sessions", 0.9))  # Messages have the rest.
_ACTION_SHARE: Final[float] = 0.4


class _OldRows:
    """The rows of the core tables made before ``cutoff`` (naive UTC, as they are stored)."""

    def __init__(self, state: StateService, cutoff: datetime) -> None:
        self._state = state
        self._cutoff = cutoff

    def _filters(self, table: str, extra: dict[str, object], until: datetime | None = None) -> dict[str, object]:
        """Ids carry their time, which is the index; ``created_at`` decides."""
        end = self._state.fields.id_start(_FINISHED[table][0], (until or self._cutoff).replace(tzinfo=UTC).timestamp())
        return {**extra, "id": {"op": "lt", "value": end}, "created_at": {"op": "lt", "value": self._cutoff}}

    def _value(self, response: object, key: str, what: str) -> Any:
        inner = _unwrap_response(response, action=what).get("result")
        if not isinstance(inner, dict) or key not in inner:
            raise RuntimeError(f"{what}: the state service gave no {key}: {inner!r}")
        return inner[key]

    def count_finished(self, table: str) -> int:
        query: dict[str, object] = {"table": table, "filters": self._filters(table, _FINISHED[table][1])}
        return int(self._value(self._state.count("core", query), "value", f"count {table}"))

    def oldest_finished_event(self) -> datetime | None:
        """When the oldest finished action was made; None when none is older than the cutoff."""
        table = "action_events"
        filters = self._filters(table, _FINISHED[table][1])
        oldest = self._value(self._state.min_value("core", {"table": table, "column": "id", "filters": filters}), "value", "oldest action")
        if oldest is None:
            return None
        made = self._value(self._state.min_value("core", {"table": table, "column": "created_at", "filters": {"id": oldest}}), "value", "age of the oldest action")
        return made if isinstance(made, datetime) else datetime.fromisoformat(str(made))

    def delete_finished(self, table: str, until: datetime) -> int:
        return self._delete(table, self._filters(table, _FINISHED[table][1], until))

    def _delete(self, table: str, filters: dict[str, object]) -> int:
        response = self._state.delete_records("core", {"table": table, "filters": filters, "soft_delete": False})
        return int(self._value(response, "deleted", f"delete {table}"))

    def _pages(self, table: str, extra: dict[str, object]) -> Any:
        after: list[object] | None = None
        while True:
            query: dict[str, object] = {"table": table, "filters": self._filters(table, extra), "order_by": [["id", "asc"], ["created_at", "asc"]], "limit": _PAGE, "include_deleted": True}
            if after is not None:
                query["after"] = after
            rows = _unwrap_response(self._state.query_ordered("core", query), action=f"read {table}")["records"]
            yield rows
            if len(rows) < _PAGE:
                return
            after = [rows[-1]["id"], rows[-1]["created_at"]]

    def delete_abandoned_tokens(self, deadline: float, clock: Callable[[], float]) -> tuple[int, bool]:
        """Tokens nobody will finish: their flow has no old action left that could."""
        waiting = {row["core__flows_id"] for rows in self._pages("action_events", {"status": _UNFINISHED_EVENTS}) for row in rows}
        deleted = 0
        if clock() >= deadline:
            return deleted, False
        for rows in self._pages("flow_tokens", {"state": _OPEN_TOKEN_STATES}):
            if clock() >= deadline:
                return deleted, False
            flows = {row["core__flows_id"] for row in rows} - waiting
            if flows:
                filters = self._filters("flow_tokens", {"state": _OPEN_TOKEN_STATES, "core__flows_id": sorted(flows)})
                deleted += self._delete("flow_tokens", filters)
        return deleted, True


@dataclass(frozen=True)
class Keep:
    """The session and flow the running solet holds in memory only."""

    sessions: frozenset[str] = frozenset()
    flows: frozenset[str] = frozenset()


_NOTHING_HELD: Final = Keep()


@dataclass
class _JobNames:
    """What the jobs name inside their metadata, which no filter can reach."""

    flows: set[str]
    sessions: set[str]
    active_roots: set[str]


def _metadata(text: object) -> dict[str, object] | None:
    try:
        value = json.loads(str(text or "{}"))
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _released_before(job: dict[str, Any], cutoff: datetime) -> bool:
    """False while a release of this job may still be delivering it; an unreadable stamp keeps it."""
    metadata = _metadata(job.get("metadata"))
    if metadata is None or job.get("metadata") is None:
        return False
    history = metadata.get(BRIDGE_WAIT_HISTORY_KEY, [])
    if not isinstance(history, list):
        return False
    try:
        stamps = [datetime.fromisoformat(entry["at"]) for entry in history if entry.get("action") == "released"]
        return all(stamp.astimezone(UTC).replace(tzinfo=None) < cutoff for stamp in stamps)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


class _Parents:
    """Jobs, flows and sessions: each page is checked and deleted inside one transaction."""

    def __init__(self, state: StateService, cutoff: datetime, keep: Keep) -> None:
        self._state = state
        self._cutoff = cutoff
        self._keep = keep
        self._tables: dict[str, set[str]] = {}
        self._job_names: _JobNames | None = None

    def installed(self, namespace: str, table: str) -> bool:
        if namespace not in self._tables:
            tables = _unwrap_response(self._state.describe_schema(namespace), action=f"describe {namespace}").get("tables")
            if not isinstance(tables, dict):
                raise _UncheckedError(f"the tables of {namespace} cannot be listed")
            self._tables[namespace] = set(tables)
        return f"{namespace}__{table}" in self._tables[namespace]

    def _filters(self, table: str, before: datetime) -> dict[str, object]:
        older = {"op": "lt", "value": before}
        if table == "job":
            return {"status": ["completed", "error", "cancelled"], "completed_at": older}
        if table == "flows":
            return {"status": ["completed", "failed", "cancelled"], "work_count": 0, "completed_at": older}
        return {"last_activity": older, "expires_at": older}

    def count(self, table: str) -> int:
        response = self._state.count("core", {"table": table, "filters": self._filters(table, self._cutoff)})
        inner = _unwrap_response(response, action=f"count {table}")["result"]
        return int(inner["value"])

    def _pages(self, table: str, filters: dict[str, object]) -> Iterator[list[dict[str, Any]]]:
        after: list[object] | None = None
        while True:
            query: dict[str, object] = {"table": table, "filters": filters, "order_by": [["id", "asc"], ["created_at", "asc"]], "limit": _PAGE, "include_deleted": True}
            if after is not None:
                query["after"] = after
            rows = _unwrap_response(self._state.query_ordered("core", query), action=f"read {table}")["records"]
            if rows:
                yield rows
            if len(rows) < _PAGE:
                return
            after = [rows[-1]["id"], rows[-1]["created_at"]]

    def _named(self, transaction: StateTransaction, references: tuple[Reference, ...], ids: set[str], extra: dict[str, object] | None = None) -> set[str]:
        """Which of ``ids`` any reference names, one query for each table and each id found."""
        found: set[str] = set()
        for namespace, table, column in references:
            try:
                if not self.installed(namespace, table):
                    continue
                rest = ids - found
                while rest:
                    value = transaction.min_value(namespace, {"table": table, "column": column, "filters": {**(extra or {}), column: sorted(rest)}})
                    if value is None:
                        break
                    found.add(str(value))
                    rest.remove(str(value))
            except Exception as error:
                raise _UncheckedError(f"{namespace}.{table}.{column}: {error}") from error
        return found

    def job_names(self) -> _JobNames:
        """Read once a run, after the old jobs went."""
        if self._job_names is None:
            names = _JobNames(set(), set(), set())
            try:
                if self.installed("core", "job"):
                    for rows in self._pages("job", {}):
                        for row in rows:
                            self._note_job(names, row)
            except Exception as error:
                raise _UncheckedError(f"core.job.metadata: {error}") from error
            self._job_names = names
        return self._job_names

    def _note_job(self, names: _JobNames, job: dict[str, Any]) -> None:
        metadata = _metadata(job.get("metadata")) or {}
        names.flows.add(str(metadata.get("flow_id")))
        names.sessions.add(str(metadata.get("session_id")))
        if job.get("status") in _ACTIVE_JOBS:
            names.active_roots.add(str(metadata.get("registered_root_job_id")))

    def _busy_owner(self, transaction: StateTransaction, job: dict[str, Any]) -> bool:
        """A registered group settles its token from all its jobs, so it stays while one runs."""
        group = job.get("group_id")
        if not isinstance(group, str) or not group.startswith(_REGISTERED_GROUP):
            return False
        return transaction.count("core", {"table": "job", "filters": {"group_id": group, "status": _ACTIVE_JOBS}}) > 0

    def _free_jobs(self, transaction: StateTransaction, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        roots = self.job_names().active_roots
        old = [row for row in rows if _released_before(row, self._cutoff) and row["id"] not in roots]
        unheld = self._unheld_jobs(transaction, old)
        return [row for row in unheld if not self._busy_owner(transaction, row)]

    def _unheld_jobs(self, transaction: StateTransaction, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Those no launch names and whose token no longer waits."""
        launched = self._named(transaction, _JOB_REFERENCES, {row["id"] for row in jobs})
        tokens = {str(row["flow_token_id"]) for row in jobs if row.get("flow_token_id")}
        live = self._named(transaction, (("core", "flow_tokens", "id"),), tokens, {"state": _LIVE_TOKENS})
        return [row for row in jobs if row["id"] not in launched and row.get("flow_token_id") not in live]

    def _free(self, transaction: StateTransaction, table: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if table == "job":
            return self._free_jobs(transaction, rows)
        flows = table == "flows"
        names = self.job_names()
        kept = (self._keep.flows | names.flows) if flows else (self._keep.sessions | names.sessions)
        ids = {str(row["id"]) for row in rows} - kept
        ids -= self._named(transaction, _FLOW_REFERENCES if flows else _SESSION_REFERENCES, ids)
        return [row for row in rows if row["id"] in ids]

    def due(self, table: str, deadline: float, clock: Callable[[], float]) -> bool | None:
        """Whether a row that nothing names is a week past the cutoff; None when the time ran out."""
        for rows in self._pages(table, self._filters(table, self._cutoff - timedelta(days=EVERY_DAYS))):
            with self._state.transactional() as transaction:
                if self._free(transaction, table, rows):
                    return True
            if clock() >= deadline:
                return None
        return False

    def _delete_jobs(self, transaction: StateTransaction, jobs: list[dict[str, Any]]) -> dict[str, int]:
        """Each job with all its payloads, and only as long as it is what was read."""
        counts = {"job": 0, "job_payload": 0}
        payloads = self.installed("core", "job_payload")
        for job in jobs:
            filters = {**self._filters("job", self._cutoff), "id": job["id"], "status": job["status"], "metadata": job["metadata"]}
            if not transaction.delete_records("core", {"table": "job", "filters": filters, "soft_delete": False}):
                continue
            counts["job"] += 1
            if payloads:
                counts["job_payload"] += transaction.delete_records("core", {"table": "job_payload", "filters": {"job_id": job["id"]}, "soft_delete": False})
        return counts

    def delete(self, table: str, deleted: dict[str, int], deadline: float, clock: Callable[[], float]) -> bool:
        """Delete page after page, past the rows that stay; False when the time ran out."""
        for rows in self._pages(table, self._filters(table, self._cutoff)):
            if clock() >= deadline:
                return False
            with self._state.transactional() as transaction:
                free = self._free(transaction, table, rows)
                if table == "job":
                    counts = self._delete_jobs(transaction, free)
                elif free:
                    filters = {**self._filters(table, self._cutoff), "id": sorted(row["id"] for row in free)}
                    counts = {table: transaction.delete_records("core", {"table": table, "filters": filters, "soft_delete": False})}
                else:
                    counts = {}
            for name, number in counts.items():  # Counted only once the page is committed.
                deleted[name] = deleted.get(name, 0) + number
        return True


def _count_old_parents(parents: _Parents) -> dict[str, int]:
    return {table: parents.count(table) for table, _share in _PARENTS if parents.installed("core", table)}


def _delete_parents(parents: _Parents, start: float, clock: Callable[[], float]) -> tuple[dict[str, Any], bool, bool]:
    """Each family that is due on its own. Returns the counts, whether any ran and whether all came through."""
    report: dict[str, Any] = {}
    deleted: dict[str, int] = {}
    unchecked: list[str] = []
    ran, complete = False, True
    for table, share in _PARENTS:
        deadline = start + BUDGET_SECONDS * share
        try:
            if not parents.installed("core", table):
                continue
            due = parents.due(table, deadline, clock)
            if due:
                ran = True
                complete = parents.delete(table, deleted, deadline, clock) and complete
                report.setdefault("kept", {})[table] = parents.count(table)
            complete = complete and due is not None
        except _UncheckedError as error:
            unchecked.append(f"{table}: {error}")
    report.update(deleted)
    if unchecked:
        report["unchecked"] = unchecked
    return report, ran, complete


def _delete_named(parents: _Parents, messages: OldMessages, cutoff: datetime, start: float, clock: Callable[[], float]) -> tuple[dict[str, Any], bool, bool]:
    """The parent families, then the messages: the counts, whether any ran and whether all came through."""
    found, ran, complete = _delete_parents(parents, start, clock)
    report, messages_ran, messages_complete = messages.delete_due(cutoff - timedelta(days=EVERY_DAYS), start + BUDGET_SECONDS, clock)
    unchecked = [*found.pop("unchecked", []), *report.pop("unchecked", [])]
    found.update(report)
    if unchecked:
        found["unchecked"] = unchecked
    return found, ran or messages_ran, complete and messages_complete


def _delete_from_the_oldest(rows: _OldRows, oldest: datetime, cutoff: datetime, deadline: float, clock: Callable[[], float]) -> dict[str, Any]:
    """Delete one hour of history after the other until the cutoff or the deadline."""
    deleted = dict.fromkeys(_FINISHED, 0)
    left: datetime | None = oldest
    until = oldest
    while left is not None and clock() < deadline:
        until = min(max(left, until) + _STEP, cutoff)  # Goes on also past an id that does not carry its row's age.
        for table in _FINISHED:
            deleted[table] += rows.delete_finished(table, until)
        left = rows.oldest_finished_event()
    if left is not None:
        return {"status": "goes_on", **deleted}
    for table in _FINISHED:
        deleted[table] += rows.delete_finished(table, cutoff)
    abandoned, complete = rows.delete_abandoned_tokens(deadline, clock)
    deleted["flow_tokens"] += abandoned
    return {"status": "done" if complete else "goes_on", **deleted}


def _is_kept_by_archive(archive: Path, fleet_config: Mapping[str, object]) -> bool:
    """Whether there is an archive, or the owner has set the first month of the archive duty."""
    duties = fleet_config.get("duties")
    duty = duties.get("action-history-archive") if isinstance(duties, Mapping) else None
    is_set = isinstance(duty, Mapping) and bool(duty.get("first_month"))
    return is_set or (archive.is_dir() and any(archive.iterdir()))


def delete_old_records(state: StateService, app_home: str, *, fleet_config: Mapping[str, object], days: int = KEEP_DAYS, confirm: bool = False, keep: Keep = _NOTHING_HELD, now: datetime | None = None, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Count the finished rows older than ``days``, or delete them for good.

    A confirmed run takes up each family of rows whose oldest removable one is a week past
    ``days`` and stops at the budget; the next run goes on from what is left.
    """
    archive = archive_root(app_home)
    if _is_kept_by_archive(archive, fleet_config):
        return {"status": "kept_by_archive", "archive": str(archive)}
    if isinstance(days, bool) or days < KEEP_DAYS:
        raise ValueError(f"days must be {KEEP_DAYS} or more, not {days!r}")
    cutoff = (now or datetime.now(UTC).replace(tzinfo=None)) - timedelta(days=days)
    rows = _OldRows(state, cutoff)
    parents = _Parents(state, cutoff, keep)
    report: dict[str, Any] = {"cutoff": cutoff.isoformat()}
    if not confirm:
        counted = {table: rows.count_finished(table) for table in _FINISHED}
        return {"status": "preview", **report, **counted, **_count_old_parents(parents), **OldMessages(state, cutoff, parents.installed).count()}
    return _confirmed_run(rows, parents, OldMessages(state, cutoff, parents.installed), cutoff, report, clock)


def _confirmed_run(rows: _OldRows, parents: _Parents, messages: OldMessages, cutoff: datetime, report: dict[str, Any], clock: Callable[[], float]) -> dict[str, Any]:
    """Actions first, then what they named, then messages; each only when it is due."""
    start = clock()
    oldest = rows.oldest_finished_event()
    actions: dict[str, Any] = {}
    if oldest is not None and oldest <= cutoff - timedelta(days=EVERY_DAYS):
        actions = _delete_from_the_oldest(rows, oldest, cutoff, start + BUDGET_SECONDS * _ACTION_SHARE, clock)
    found, ran, complete = _delete_named(parents, messages, cutoff, start, clock)
    if not actions and not ran and complete and "unchecked" not in found:
        return {"status": "not_due", **report}
    complete = complete and actions.get("status") != "goes_on" and "unchecked" not in found
    return {**report, **actions, **found, "status": "done" if complete else "goes_on"}


def ensure_old_records_schedule(scheduling_service: object) -> dict[str, Any]:
    """Create the cron unless a schedule already carries its tag."""
    state = {"flow_id": "flow-old-records", "session_id": "sess-old-records"}
    existing = _unwrap_response(scheduling_service.get_schedules_by_tag(tag=SCHEDULE_TAG, state=state), action="get_schedules_by_tag")  # type: ignore[attr-defined]
    if existing.get("schedules"):
        return {"status": "already_present", "tag": SCHEDULE_TAG}
    # A literal actions list: gate C5.1 reads it to grant the EDGE_SINK exemption.
    response = scheduling_service.create_cron_schedule(cron_expression=SCHEDULE_CRON, actions=[{"process_key": "plugin::platform_health_plugin::delete_old_records", "arguments": {"confirm": True}}], label="Old records", tags=[SCHEDULE_TAG], state=state)  # type: ignore[attr-defined]
    created = _unwrap_response(response, action="create_cron_schedule")
    return {"status": "created", "tag": SCHEDULE_TAG, "cron_expression": SCHEDULE_CRON, "schedule_id": created.get("schedule_id")}
