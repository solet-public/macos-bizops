"""The message cases that ``old_records_smoke.py`` runs."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from ananta.config.core_schemas import CoreSchemaDefinitions
from ananta.llm.agent_messaging.schema import get_agent_direct_wake_schema, get_agent_messaging_schema, get_agent_role_message_schema, get_role_read_schema
from ananta.services.flow_service.action_history_archive_run import archive_root
from ananta.services.schema_manager import SchemaManager
from old_records_parents_fixture import NOW, Hooked, check, failed
from platform_health_plugin import old_records

from agent_messaging_plugin.delivery_drive import get_delivery_pickup_schema
from quality_gates.private_test_pg import ledger_fixture

_PLUGIN = "agent_messaging_plugin"
_TABLES = (
    ("core", "agent_message"),
    ("core", "agent_role_message"),
    ("core", "agent_direct_wake"),
    ("core", "role_read_receipt"),
    ("core", "role_read_page"),
    ("core", "role_read_page_item"),
    (_PLUGIN, "delivery_pickup"),
    (_PLUGIN, "delivery_pickup_event"),
)


class Mail:
    """Messages made ``days`` ago, with the records their delivery leaves."""

    def __init__(self, state: Any, app_home: Path) -> None:
        self.state = state
        self.app_home = str(app_home)
        self.made = 0

    def write(self, table: str, prefix: str, days: float, record: dict[str, object], namespace: str = "core") -> str:
        when = NOW - timedelta(days=days)
        self.made += 1
        key = f"{self.state.fields.id_start(prefix, when.replace(tzinfo=UTC).timestamp())}{self.made:05d}"
        row = {"id": key, "created_at": when.isoformat(), "external_id": key, **record}
        result = self.state.write_state(namespace, {"table": table, "record": row})
        assert result["action_status"] == "completed", result
        return key

    def pickup(self, message: str, days: float, phase: str = "inbox_returned", pending: bool = False, role: str = "") -> None:
        record: dict[str, object] = {"external_id": f"pickup:{message}", "message_id": message, "role_name": role, "recipient_instance": "agi-1", "recipient_session": "ases-1", "pending": pending, "phase": phase, "reason": "r", "attempts": 0, "version": 2, "checked_at": NOW.isoformat()}
        self.write("delivery_pickup", "dpk", days, record, _PLUGIN)
        for version in (1, 2):
            self.write("delivery_pickup_event", "dpe", days, {"external_id": f"pickup-event:{message}:{version}", "message_id": message, "version": version, "evidence": {}}, _PLUGIN)

    def thread(self, days: float) -> str:
        return self.write("agent_message", "agm", days, {"namespace": "core", "thread_id": "agt-1", "cursor": self.made, "role": "originator", "kind": "message", "content": []})

    def wake(self, message: str, days: float, consumed: bool = True) -> str:
        sender = {"recipient_agent_id": "a", "recipient_agent_instance_id": "agi-1", "sender_agent_id": "a", "sender_agent_instance_id": "agi-2", "sender_bridge_id": "agc-1"}
        return self.write("agent_direct_wake", "adw", days, {"external_id": message, "message_id": message, "thread_id": "agt-1", "content": [], "consumed": consumed, **sender})

    def role(self, days: float, consumed: bool = True, message: str = "", recipient: str = "Lead") -> tuple[str, str]:
        """A role row and its message id."""
        message = message or f"agm-role-{self.made}"
        record: dict[str, object] = {"external_id": f"role:{recipient}:{message}:{self.made}", "recipient_kind": "role", "recipient_key": recipient, "message_id": message, "sender_agent_id": "a", "sender_agent_instance_id": "agi-2", "thread_id": f"role:{recipient}", "content": [], "consumed": consumed}
        return self.write("agent_role_message", "arm", days, record), message

    def receipt(self, row: str, message: str, days: float, recipient: str = "Lead") -> str:
        record: dict[str, object] = {"recipient_key": recipient, "agent_instance_id": "agi-1", "role_row_id": row, "role_message_id": message, "role_created_at": "t", "acknowledged_at": NOW.isoformat()}
        return self.write("role_read_receipt", "arrc", days, record)

    def page(self, row: str, message: str, days: float) -> str:
        record: dict[str, object] = {"token_hash": "h", "agent_session_id": "ases-1", "agent_instance_id": "agi-1", "held_role_scope_hash": "s", "include_important": True, "expected_item_count": 1, "item_digest": "d", "status": "acked", "issued_at": NOW.isoformat()}
        page = self.write("role_read_page", "arrp", days, record)
        self.write("role_read_page_item", "arri", days, {"page_external_id": page, "recipient_key": "Lead", "role_row_id": row, "role_message_id": message, "role_created_at": "t"})
        return page

    def rows(self, namespace: str, table: str) -> list[dict[str, Any]]:
        query = {"table": table, "filters": {}, "order_by": [["id", "asc"], ["created_at", "asc"]], "limit": 1000, "unbounded": True, "include_deleted": True}
        return self.state.query_ordered(namespace, query)["data"]["records"]

    def everything(self) -> dict[str, set[str]]:
        return {table: {str(row["id"]) for row in self.rows(namespace, table)} for namespace, table in _TABLES}

    def run(self, state: Any = None, **arguments: Any) -> dict[str, Any]:
        arguments.setdefault("fleet_config", {})
        return old_records.delete_old_records(state or self.state, self.app_home, now=NOW, **arguments)


def _read_mail(mail: Mail) -> None:
    """Old and proved read: every one of these rows goes."""
    row, message = mail.role(40)
    mail.pickup(message, 40, role="Lead")
    mail.receipt(row, message, 40)
    mail.page(row, message, 40)
    mail.role(40)
    pending_row, pending = mail.role(40)
    mail.pickup(pending, 40, phase="queued", pending=True, role="Lead")
    mail.receipt(pending_row, pending, 40)
    mail.pickup(mail.thread(40), 40)
    woken = mail.thread(200)
    mail.wake(woken, 200)
    mail.pickup(woken, 200, phase="message_absent")
    mail.pickup("agm-gone", 40)


def _unread_mail(mail: Mail) -> None:
    """No proof of reading, or young: every one of these rows stays."""
    row, message = mail.role(40, consumed=False)
    mail.pickup(message, 40, role="Lead")
    mail.receipt(row, message, 40)
    mail.thread(40)
    mail.pickup(mail.thread(40), 40, phase="queued", pending=True)
    mail.pickup(mail.thread(40), 40, phase="inbox_returned", pending=True)
    mail.pickup(mail.thread(40), 40, phase="recipient_ended")
    mail.wake(mail.thread(40), 40, consumed=False)
    young_row, young = mail.role(29)
    mail.pickup(young, 29, role="Lead")
    mail.receipt(young_row, young, 29)
    mail.page(young_row, young, 29)
    mail.pickup(mail.thread(29), 29)


def _mail_with_what_stays(mail: Mail) -> dict[str, set[str]]:
    """Write read and unread mail; returns the rows that must be left."""
    _unread_mail(mail)
    stays = mail.everything()
    _shared_row, shared = mail.role(40)
    sibling, _ = mail.role(40, consumed=False, message=shared, recipient="Other")
    mail.pickup(shared, 40, role="Lead")
    mail.receipt(sibling, shared, 40, recipient="Other")
    for table, ids in mail.everything().items():
        stays[table] = ids - ({_shared_row} if table == "agent_role_message" else set())
    _read_mail(mail)
    return stays


def _case_what_goes_and_what_stays(mail: Mail) -> None:
    stays = _mail_with_what_stays(mail)
    before = mail.everything()
    preview = mail.run()
    check(preview["status"] == "preview" and mail.everything() == before, "a preview of messages deletes nothing")
    longer = mail.run(confirm=True, days=90)
    check("agent_role_message" not in longer and mail.everything()["agent_role_message"] == before["agent_role_message"], "days 90 keeps a 40 day old message")
    after_90 = mail.everything()
    report = mail.run(confirm=True)
    left = mail.everything()
    went = {table: len(after_90[table] - left[table]) for _namespace, table in _TABLES if after_90[table] - left[table]}
    check(report["status"] == "done" and {table: report[table] for table in went} == went, f"the report names what went: {report} {went}")
    check(left == stays, f"read mail goes with its records, the rest stays: { {t: (left[t] - stays[t], stays[t] - left[t]) for t in stays if left[t] != stays[t]} }")
    check(mail.run(confirm=True)["status"] == "not_due" and mail.everything() == left, "a second run deletes no message")


def _case_preview_is_what_goes(mail: Mail) -> None:
    _read_mail(mail)
    preview = mail.run()
    report = mail.run(confirm=True)
    names = [table for _namespace, table in _TABLES]
    check({t: preview.get(t) for t in names} == {t: report.get(t) for t in names}, f"the preview counts what a run deletes: {preview} {report}")


def _case_weekly(mail: Mail) -> None:
    mail.role(36.9)
    check(mail.run(confirm=True)["status"] == "not_due", "a message less than a week past 30 days waits")
    mail.role(37.1)
    check(mail.run(confirm=True)["agent_role_message"] == 2, "then every old read message goes")


def _case_pages_and_time(mail: Mail) -> None:
    for _ in range(105):
        mail.role(40)
        mail.pickup(mail.thread(40), 40)
    ticks = iter([0.0, 1.0])
    stopped = mail.run(confirm=True, clock=lambda: next(ticks, 100.0))
    check(stopped["status"] == "goes_on" and stopped["agent_role_message"] == 100 and len(mail.rows("core", "agent_message")) == 105, f"when its time is up it stops after a page: {stopped}")
    done = mail.run(confirm=True)
    check(done["status"] == "done" and done["agent_message"] == 105 and not mail.rows("core", "agent_role_message"), f"a later run goes on: {done}")


def _case_unreadable_and_archive(mail: Mail) -> None:
    message = mail.thread(40)
    mail.pickup(message, 40)

    def fail(_real: Callable[[], Any]) -> Any:
        raise RuntimeError("injected")

    before = mail.everything()
    report = mail.run(Hooked(mail.state, "query_state", "agent_message", fail), confirm=True)
    check(report["status"] == "goes_on" and "agent_message" not in report and mail.everything() == before and bool(report["unchecked"]), f"a table that cannot be read keeps its rows: {report}")
    (archive_root(mail.app_home) / "receipts").mkdir(parents=True)
    check(mail.run(confirm=True)["status"] == "kept_by_archive" and mail.everything() == before, "a solet with an archive keeps its messages")


def _schemas() -> list[Any]:
    core = [getattr(CoreSchemaDefinitions, f"get_{name}_schema")() for name in ("action_events", "action_results", "flow_tokens")]
    return [*core, get_agent_messaging_schema(), get_agent_role_message_schema(), get_agent_direct_wake_schema(), get_role_read_schema(), get_delivery_pickup_schema()]


def run_message_cases() -> list[str]:
    """Run every message case on its own database; returns the labels that failed."""
    before = len(failed)
    for case in (_case_what_goes_and_what_stays, _case_preview_is_what_goes, _case_weekly, _case_pages_and_time, _case_unreadable_and_archive):
        with ledger_fixture("ledger_ingest", schema="old_messages_" + uuid4().hex[:12]) as fixture:
            schemas = SchemaManager(fixture.state, fixture.plugin)  # type: ignore[arg-type]
            schemas.initialize_schemas(_schemas())
            fixture.state.fields.set_schema_manager(schemas)
            case(Mail(fixture.state, fixture.app_home))
    return failed[before:]
