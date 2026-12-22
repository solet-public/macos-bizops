#!/usr/bin/env python3
"""iss_1a94bb2e regressions: a retained role pickup rings only mail its holder's read returns.

The pickup sweep and the act-time batch claim settle a role pickup whose exact
message the current holder's ordinary ``solet-bridge inbox`` read cannot
return, instead of typing a doorbell. T1 cases are the measured stale shapes
and were red on the frozen base driver; T2 cases are legitimate mail that must
keep its doorbell. Fixtures, panes and the production-grammar state come from
``codex_eventual_pickup_smoke``; no live pane, solet or register is touched.
"""

from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ananta.llm.agent_messaging.models import PeerInboxRequest  # noqa: E402
from ananta.llm.agent_messaging.schema import NAMESPACE as ROLE_NAMESPACE  # noqa: E402
from ananta.llm.agent_messaging.service import AgentMessagingService  # noqa: E402
from codex_eventual_pickup_smoke import BUSY, IDLE, NAMESPACE, _PickupFixture  # noqa: E402

import agent_messaging_plugin.delivery_drive as drives  # noqa: E402

MEASURED_COVERED_RECEIPT = "arm-395fc2cc9441a710f34cddf57d240293"  # a main seat role, System (Job Completion), 2026-11-27
MEASURED_COVERED_MARK = "arm-35fe4a0173369f027efc6e37da5d6a7f"  # the role's covered mark, 2026-11-29T18:25:16.022157
MEASURED_ABSENT_ROW = "arm-d6987af14a29bd0f1c3b8153632b1710"  # a main seat role pickup, dpk_8e0678c9..., with no message row
MEASURED_LIVE_RECEIPT = "arm-9f189f7f47c2bc607314cc957b65e423"  # consumed 3 s after creation, returned 81 s later
STALE_DOORBELL_REASON = "doorbell=turn_observed; inbox return not established by pane evidence"


class StaleRolePickupTests(_PickupFixture):
    """iss_1a94bb2e: a retained role pickup rings only mail the current holder's ordinary read returns.

    T1 rows are the measured stale shapes: a pickup still pending at
    ``driver_turn_observed`` after one wake, routed to a holder that has since
    ended, for a message the current holder's ``solet-bridge inbox`` cannot
    return. T2 rows are legitimate and must keep their wake. The holder's own
    ordinary read (real role store, real read receipts) is the oracle; the
    ``consumed`` flag never is.
    """

    def _retained(self, message: str, *, attempts: int = 1) -> dict[str, Any]:
        row = self.store.remember(message, "agi-ended", "ases-ended", "R")
        changed = self.store.change(row, phase="driver_turn_observed", reason=STALE_DOORBELL_REASON, attempts=attempts, lease_until=None)
        assert changed is not None
        return self._read(message)

    def _persist_dated(self, message: str, created_at: str) -> None:
        """A stored role envelope with the measured creation time, for mark ordering."""
        self._persist_role(message)
        self.fake.update_state(ROLE_NAMESPACE, {"table": "agent_role_message", "filters": {"message_id": message}}, {"created_at": created_at})

    def _cover(self, message: str) -> None:
        self._service([]).mark_role_covered(recipient_key="R", message_id=message, attested_by_agent_instance_id="agi-a", attested_by_agent_session_id="ases-a", attested_by_session_label="R")

    def _consume(self, message: str) -> None:
        self.fake.update_state(ROLE_NAMESPACE, {"table": "agent_role_message", "filters": {"message_id": message}}, {"consumed": True, "consumed_at": datetime.now(UTC).isoformat()})

    def _ordinary_read(self, instance: str, session: str) -> list[str]:
        """The holder's ``solet-bridge inbox``: a non-observer read, then its page acknowledgement."""
        service = self._service([])
        page = service.peer_inbox(PeerInboxRequest(recipient_agent_id="codex", recipient_agent_instance_id=instance, recipient_agent_session_id=session))
        if page.role_read_page_token:
            service.acknowledge_role_read_page(agent_session_id=session, agent_instance_id=instance, token=page.role_read_page_token)
        return [entry.message.id for entry in page.role_entries]

    def _tick(self, ticks: int = 1) -> None:
        for _tick in range(ticks):
            drives.sweep_codex_pickups(self.state)
            self.executor.flush()

    def _keys(self) -> list[list[str]]:
        return self.panes["pane-a"].keys() + self.panes["pane-b"].keys()

    def _phases(self, message: str) -> list[str]:
        return [str(cast("dict[str, object]", event["evidence"])["phase"]) for event in self.store.history(message)]

    def test_t1_covered_receipt_rings_no_wake(self) -> None:
        """Red on the frozen base: the sweep typed a doorbell for a row the holder's read hides."""
        self._persist_dated(MEASURED_COVERED_RECEIPT, "2026-11-27T05:52:48.822000+00:00")
        self._persist_dated(MEASURED_COVERED_MARK, "2026-11-29T18:25:16.022157+00:00")
        self._cover(MEASURED_COVERED_MARK)
        self._consume(MEASURED_COVERED_RECEIPT)
        self._retained(MEASURED_COVERED_RECEIPT)
        self.assertEqual(self._ordinary_read("agi-a", "ases-a"), [], "oracle: the holder's ordinary read cannot return the row")
        self._tick(3)
        self.assertEqual(self._keys(), [], "T1: a covered row rings no doorbell")
        row = self._read(MEASURED_COVERED_RECEIPT)
        self.assertEqual((row["pending"], row["phase"], row["attempts"]), (False, "below_covered_mark", 1))
        self.assertIn(MEASURED_COVERED_RECEIPT, str(row["reason"]))
        self.assertIn("2026-11-29T18:25:16.022157", str(row["reason"]), "the reason names the mark")
        self.assertEqual(self._phases(MEASURED_COVERED_RECEIPT), ["queued", "driver_turn_observed", "below_covered_mark"], "one settlement event; later ticks add none")

    def test_t1_absent_row_rings_no_wake(self) -> None:
        self._retained(MEASURED_ABSENT_ROW)
        with self.assertLogs(drives.logger, level="INFO") as captured:
            self._tick(3)
        self.assertEqual(self._keys(), [], "T1: a pickup with no message row rings no doorbell")
        row = self._read(MEASURED_ABSENT_ROW)
        self.assertEqual((row["pending"], row["phase"], row["attempts"]), (False, "message_absent", 1))
        self.assertEqual(self._phases(MEASURED_ABSENT_ROW)[-1], "message_absent")
        loud = [record.getMessage() for record in captured.records if record.levelname == "WARNING"]
        self.assertTrue(any(MEASURED_ABSENT_ROW in line and "message_absent" in line for line in loud), "a missing durable row is loud")

    def test_t1_receipted_row_rings_no_wake(self) -> None:
        self._persist_role("arm-already-read")
        self.assertEqual(self._ordinary_read("agi-a", "ases-a"), ["arm-already-read"], "the holder read and acknowledged it before the pickup existed")
        self._retained("arm-already-read")
        self._tick(3)
        self.assertEqual(self._keys(), [], "T1: a receipted row rings no doorbell")
        row = self._read("arm-already-read")
        self.assertEqual((row["pending"], row["phase"], row["attempts"]), (False, "already_receipted", 1))
        self.assertIn("agi-a", str(row["reason"]), "the reason names the holder whose receipt hides it")

    def test_t1_replacement_holder_between_schedule_and_execution(self) -> None:
        """Visible to the holder at scheduling; the holder at execution already read it."""
        self._persist_role("arm-handoff")
        self.assertEqual(self._ordinary_read("agi-a", "ases-a"), ["arm-handoff"])
        self._role("R", "agi-b", "ases-b")
        self._retained("arm-handoff")
        drives.sweep_codex_pickups(self.state)
        self.assertEqual(len(self.executor.tasks), 1, "agi-b has no receipt, so the row is scheduled")
        self._role("R", "agi-a", "ases-a")
        self.executor.flush()
        self.assertEqual(self._keys(), [], "the act-time holder already read it: no pane is touched")
        row = self._read("arm-handoff")
        self.assertEqual((row["pending"], row["phase"], row["attempts"]), (False, "already_receipted", 1))

    def test_t1_settlement_cas_and_idempotence(self) -> None:
        self._retained("arm-raced")
        original = AgentMessagingService.role_message_visibility

        def concurrent_writer(service: AgentMessagingService, **kwargs: str) -> Any:
            verdict = original(service, **kwargs)
            if kwargs["message_id"] == "arm-raced" and self._read("arm-raced")["version"] == 2:
                self.assertIsNotNone(self.store.change(self._read("arm-raced"), reason="concurrent writer"))
            return verdict

        with patch.object(AgentMessagingService, "role_message_visibility", autospec=True, side_effect=concurrent_writer):
            self._tick()
        row = self._read("arm-raced")
        self.assertEqual((row["pending"], row["reason"], row["version"]), (True, "concurrent writer", 3), "a lost CAS writes nothing")
        self.assertEqual(self._keys(), [], "a raced settlement never rings")
        self._tick()
        settled = self._read("arm-raced")
        self.assertEqual((settled["pending"], settled["phase"], settled["version"]), (False, "message_absent", 4))
        self._tick(3)
        self.assertEqual(self._read("arm-raced"), settled, "settled rows leave the pending set: no further writes")
        self.assertFalse(self.store.reopen("arm-raced", int(str(settled["version"]))), "a settled pickup is terminal")
        self.assertIsNone(self.store.change(row, phase="late driver result"), "the pre-settlement version is stale")
        self.assertEqual(drives._drive_pickup_batch(self.state, dict(row), from_sweep=True)[0], "driver_unavailable")  # noqa: SLF001
        self.assertEqual(self._keys(), [])

    def test_t1_lookup_failure_and_vacant_binding_stay_pending(self) -> None:
        self._retained("arm-lookup")
        with patch.object(AgentMessagingService, "role_message_visibility", side_effect=RuntimeError("visibility read failed")), self.assertLogs(drives.logger, level="ERROR"):
            self._tick()
        row = self._read("arm-lookup")
        self.assertEqual((row["pending"], row["phase"], row["attempts"]), (True, "pending_resolution", 1), "unknown visibility is actionable pending, never terminal")
        self.assertIn("visibility", str(row["reason"]))
        self.assertEqual(self._keys(), [], "unknown visibility rings no doorbell")
        self.fake.update_state(NAMESPACE, {"table": "role_binding", "filters": {}}, {"is_deleted": 1})
        self._tick()
        self.assertTrue(self._read("arm-lookup")["pending"], "a vacant role is actionable pending, never terminal")
        self.fake.update_state(NAMESPACE, {"table": "role_binding", "filters": {}}, {"is_deleted": 0})
        self._tick()
        self.assertEqual(self._read("arm-lookup")["phase"], "message_absent", "the pass path settles once the read succeeds")

    def test_t1_mixed_batch_charges_and_rings_only_visible_mail(self) -> None:
        """Stale siblings are settled at act time, never claimed or charged; the legitimate lead rings once."""
        self._persist_dated("arm-covered", "2026-11-27T05:52:48.822000+00:00")
        self._persist_dated("arm-mark", "2026-11-29T18:25:16.022157+00:00")
        self._cover("arm-mark")
        self._persist_role("arm-seen")
        self.assertEqual(self._ordinary_read("agi-a", "ases-a"), ["arm-seen"])
        for message in ("arm-gone", "arm-covered", "arm-seen"):
            self._retained(message)
        self.assertEqual(self._send("arm-live", "R"), "driver_scheduled")
        self.assertEqual(len(self.executor.tasks), 1)
        self.executor.flush()
        self.assertEqual(self.panes["pane-a"].enters, 1, "one doorbell for the one visible message")
        self.assertEqual(sum("-l" in keys for keys in self.panes["pane-a"].keys()), 1)
        expected = {"arm-gone": "message_absent", "arm-covered": "below_covered_mark", "arm-seen": "already_receipted"}
        for message, phase in expected.items():
            row = self._read(message)
            self.assertEqual((row["pending"], row["phase"], row["attempts"]), (False, phase, 1), f"{message}: settled, never charged")
            self.assertNotIn("driver_scheduled", self._phases(message)[2:], f"{message}: never claimed")
        live = self._read("arm-live")
        self.assertEqual((live["pending"], live["phase"], live["attempts"]), (True, "driver_turn_observed", 1))
        self.assertEqual(self._ordinary_read("agi-a", "ases-a"), ["arm-live"])
        self.assertEqual(self._read("arm-live")["phase"], "inbox_returned")

    def test_t1_invisible_lead_does_not_suppress_visible_sibling(self) -> None:
        self._persist_dated("arm-lead", "2026-12-01T00:00:00.000000+00:00")
        self._persist_dated("arm-between", "2026-12-02T00:00:00.000000+00:00")
        self._persist_dated("arm-sibling", "2026-12-03T00:00:00.000000+00:00")
        self.assertEqual(self._send("arm-lead", "R"), "driver_scheduled")
        self._retained("arm-sibling")
        self._cover("arm-between")
        self.executor.flush()
        self.assertEqual(self.panes["pane-a"].enters, 1, "the visible sibling still rings")
        lead = self._read("arm-lead")
        self.assertEqual((lead["pending"], lead["phase"], lead["attempts"]), (False, "below_covered_mark", 0), "the covered lead is settled uncharged")
        sibling = self._read("arm-sibling")
        self.assertEqual((sibling["pending"], sibling["phase"], sibling["attempts"]), (True, "driver_turn_observed", 2))

    def test_t1_stale_page_settles_in_one_tick(self) -> None:
        """The measured backlog drains at the sweep's page rate, not one row per recipient per tick."""
        for index in range(drives.PICKUP_PAGE_LIMIT - 1):
            self._retained(f"arm-gone-{index:02d}")
        self._send("arm-current", "R")
        self.executor.flush()
        self.panes["pane-a"].calls.clear()
        self.store.change(self._read("arm-current"), pending=False, phase="inbox_returned", lease_until=None)
        self._tick()
        self.assertEqual(self.store.pending(), [], "every stale row of the page settled in one tick")
        self.assertEqual(self._keys(), [])

    def test_t2_consumed_unreceipted_row_wakes_until_returned(self) -> None:
        """The legitimate control: consumed is delivery bookkeeping, not a read."""
        pane = self.panes["pane-a"]
        pane.visible = BUSY
        self.assertEqual(self._send(MEASURED_LIVE_RECEIPT, "R"), "driver_scheduled")
        self.executor.flush()
        self.assertEqual((pane.keys(), self._read(MEASURED_LIVE_RECEIPT)["phase"]), ([], "driver_pending"))
        self._consume(MEASURED_LIVE_RECEIPT)
        pane.visible = IDLE
        self._tick()
        self.assertEqual(pane.enters, 1, "T2: a consumed, unreceipted row still wakes its holder")
        self.assertTrue(self._read(MEASURED_LIVE_RECEIPT)["pending"], "a wake is not a return")
        self.assertEqual(self._ordinary_read("agi-a", "ases-a"), [MEASURED_LIVE_RECEIPT])
        self.assertEqual(self._read(MEASURED_LIVE_RECEIPT)["phase"], "inbox_returned")
        self._tick()
        self.assertEqual(pane.enters, 1, "returned mail rings no more")

    def test_t2_previous_holder_receipt_does_not_suppress_new_holder(self) -> None:
        self._persist_role("arm-new-holder")
        self.assertEqual(self._ordinary_read("agi-a", "ases-a"), ["arm-new-holder"])
        self._role("R", "agi-b", "ases-b")
        self._retained("arm-new-holder")
        self._tick()
        self.assertEqual(self.panes["pane-a"].keys(), [], "the previous holder is never rung")
        self.assertEqual(self.panes["pane-b"].enters, 1, "T2: the new holder has not read it and is woken")
        self.assertEqual(self._ordinary_read("agi-b", "ases-b"), ["arm-new-holder"])
        self.assertEqual(self._read("arm-new-holder")["phase"], "inbox_returned")


def run_checks() -> bool:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(StaleRolePickupTests)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == "__main__":
    sys.exit(0 if run_checks() else 1)
