"""Exercise managed Claude completion without a model call."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "ananta/src"), str(ROOT / "plugins/agent_messaging_plugin/src")]

from ananta.llm.agent_messaging.models import PeerInboxRequest, TextPart  # noqa: E402
from ananta.llm.agent_messaging.repository import AgentMessagingRepository  # noqa: E402
from ananta.llm.agent_messaging.service import AgentMessagingConfig  # noqa: E402
from click.testing import CliRunner  # noqa: E402
from codex_eventual_pickup_smoke import _State  # noqa: E402
from drive_on_delivery_smoke import _binding, _FakeBridgeManager, _FakePeerRegistry  # noqa: E402

from agent_messaging_plugin import session_lifecycle_control as control  # noqa: E402
from agent_messaging_plugin import session_lifecycle_verbs as lifecycle  # noqa: E402
from agent_messaging_plugin.asker_change_signal import asker_change_signal  # noqa: E402
from agent_messaging_plugin.delivery_drive import TABLE_DELIVERY_PICKUP, CodexPickupStore, PickupTrackingMessagingService  # noqa: E402
from agent_messaging_plugin.headless_adapter import HeadlessHostDriver  # noqa: E402
from agent_messaging_plugin.local_cli import job_done  # noqa: E402
from agent_messaging_plugin.local_cli.cli import cli  # noqa: E402
from agent_messaging_plugin.models import BridgeBinding  # noqa: E402
from agent_messaging_plugin.peer_dispatch import dispatch_peer_send  # noqa: E402
from agent_messaging_plugin.peer_registry import PeerUnreachableError  # noqa: E402
from agent_messaging_plugin.plugin import AgentMessagingPlugin  # noqa: E402
from agent_messaging_plugin.schema import get_session_lifecycle_schema_definition  # noqa: E402
from agent_messaging_plugin.session_end import on_host_session_closed  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import (  # noqa: E402
    ManagedSessionSpec,
    insert_managed_session,
    set_host_ref,
    transition_lifecycle_state,
)
from agent_messaging_plugin.tmux_adapter import TmuxHostDriver  # noqa: E402

if TYPE_CHECKING:
    from typing import BinaryIO

    from ananta.interfaces.state_management_interface import StateManagementInterface

INSTANCE = "agi-job-done"
SESSION = "ases-agi-job-done"
NAMESPACE = "agent_messaging_plugin"
ASKER = "job-done-smoke"
QUIET = {"background_tasks": [], "session_crons": []}
OLD_TURN = {
    "type": "assistant",
    "message": {"stop_reason": "end_turn"},
    "timestamp": "2026-01-01T00:00:00.000Z",
}


class HookSmoke(unittest.TestCase):
    def test_running_scheduled_and_unknown_work_stay(self) -> None:
        cases = (
            {"background_tasks": [{"id": "task"}], "session_crons": []},
            {"background_tasks": [], "session_crons": [{"id": "cron"}]},
            {"background_tasks": []},
            {"session_crons": []},
            {"background_tasks": None, "session_crons": []},
        )
        with patch("agent_messaging_plugin.local_cli.cli.BridgeClient") as client:
            for payload in cases:
                result = CliRunner().invoke(cli, ["job-done"], input=json.dumps(payload))
                self.assertEqual((result.exit_code, result.output), (0, ""))
            client.assert_not_called()

    def test_quiet_hook_submits_once_and_logs_transport_failure(self) -> None:
        with (
            TemporaryDirectory() as directory,
            patch("agent_messaging_plugin.local_cli.job_done.sleep"),
            patch("agent_messaging_plugin.local_cli.cli.resolve_base_url", return_value="http://fixture"),
            patch("agent_messaging_plugin.local_cli.cli.BridgeClient") as client,
        ):
            submit = client.return_value.__enter__.return_value.call_and_wait
            submit.return_value = {"result": {"action_status": "completed"}}
            env = {"AGENT_SESSION_ID": SESSION}
            transcript = Path(directory) / "transcript.jsonl"
            transcript.write_text(json.dumps(OLD_TURN) + "\n")
            payload = json.dumps({**QUIET, "transcript_path": str(transcript)})
            result = CliRunner().invoke(cli, ["job-done"], input=payload, env=env)
            self.assertEqual((result.exit_code, result.output), (0, ""))
            client.assert_called_once_with("http://fixture", caller_agent_session_id=SESSION)
            submit.assert_called_once_with("plugin::agent_messaging_plugin::session_job_done", {})
            submit.side_effect = OSError("no route\nsecond line")
            result = CliRunner().invoke(cli, ["job-done"], input=payload, env=env)
            self.assertEqual((result.exit_code, result.output), (0, "job-done: no route second line\n"))

    def test_transcript_activity_keeps_the_session(self) -> None:
        for row_type in ("user", "queue-operation"):
            with self.subTest(row_type=row_type):
                self._check_transcript_activity(appended=({"type": row_type},))

    def test_transcript_closing_rows_allow_completion(self) -> None:
        self._check_transcript_activity(
            appended=(
                {"type": "turn_duration"},
                {"type": "custom-title", "padding": " " * 70000},
                {"type": "user", "isSidechain": True},
            ),
            submitted=True,
        )

    def test_user_row_from_before_hook_keeps_the_session(self) -> None:
        self._check_transcript_activity(before=(OLD_TURN, {"type": "user", "content": "next job"}))

    def test_old_tool_use_keeps_the_session(self) -> None:
        self._check_transcript_activity(before=(OLD_TURN, {**OLD_TURN, "message": {"stop_reason": "tool_use"}}))

    def test_next_completed_turn_inside_wait_keeps_the_session(self) -> None:
        self._check_transcript_activity(
            appended=({**OLD_TURN, "timestamp": datetime.now(UTC).isoformat()},),
        )

    def test_invalid_transcript_warns_and_ordinary_unfinished_turn_stays_silent(self) -> None:
        for latest, warning in (
            ('{"type":"assistant","message":{"stop_reason":"end_turn"}}', True),
            ('{"type":"assistant","message":{"stop_reason":"end_turn"},"timestamp":"unknown"}', True),
            ({**OLD_TURN, "message": None}, True),
            ('{"content":"missing type"}', True),
            ('{"type":null}', True),
            ('{"type":"turn_duration","padding":"' + "x" * 70000, True),
            ('{"type":"queue-operation"}', False),
        ):
            with self.subTest(latest=str(latest)[:100]):
                self._check_transcript_activity(before=(OLD_TURN, latest), warning=warning)
        self._check_transcript_activity(before=({"type": "turn_duration"},))

    def test_transcript_replaced_or_shorter_keeps_the_session(self) -> None:
        for rewrite in ("replace", "shorten"):
            with self.subTest(rewrite=rewrite):
                self._check_transcript_activity(
                    before=({"type": "turn_duration", "detail": "x" * 100}, OLD_TURN),
                    rewrite=rewrite,
                    warning=True,
                )

    def test_transcript_growth_during_tail_check_stays_silent(self) -> None:
        self._check_transcript_activity(rewrite="grow_during_tail")

    def _check_transcript_activity(
        self,
        *,
        before: tuple[dict[str, Any] | str, ...] = (OLD_TURN,),
        appended: tuple[dict[str, Any], ...] = (),
        rewrite: str = "",
        submitted: bool = False,
        warning: bool = False,
    ) -> None:
        with TemporaryDirectory() as directory, patch("agent_messaging_plugin.local_cli.cli.BridgeClient") as client:
            transcript = Path(directory) / "transcript.jsonl"
            transcript.write_text("".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in before))

            def append_rows(_seconds: int) -> None:
                if rewrite == "replace":
                    replacement = transcript.with_suffix(".new")
                    replacement.write_bytes(transcript.read_bytes())
                    replacement.replace(transcript)
                elif rewrite == "shorten":
                    transcript.write_text(json.dumps(OLD_TURN) + "\n")
                with transcript.open("a") as output:
                    for row in appended:
                        output.write(json.dumps(row) + "\n")

            client.return_value.__enter__.return_value.call_and_wait.return_value = {"result": {"action_status": "completed"}}
            payload = json.dumps({**QUIET, "transcript_path": str(transcript)})
            read_tail = job_done._last_turn_ended_before  # noqa: SLF001

            def observe_then_grow(source: BinaryIO, size: int, cutoff: datetime) -> bool:
                quiet = read_tail(source, size, cutoff)
                if rewrite == "grow_during_tail":
                    with transcript.open("a") as output:
                        output.write('{"type":"user"}\n')
                return quiet

            with (
                patch("agent_messaging_plugin.local_cli.cli.resolve_base_url", return_value="http://fixture"),
                patch("agent_messaging_plugin.local_cli.job_done.sleep", side_effect=append_rows) as sleep,
                patch.object(job_done, "_last_turn_ended_before", side_effect=observe_then_grow),
            ):
                result = CliRunner().invoke(cli, ["job-done"], input=payload, env={"AGENT_SESSION_ID": SESSION})
            self.assertEqual(result.exit_code, 0)
            if warning:
                self._assert_job_done_warning(result.output)
            else:
                self.assertEqual(result.output, "")
            sleep.assert_called_once_with(30)
            self.assertEqual(client.call_count, int(submitted))

    def test_missing_transcript_keeps_the_session(self) -> None:
        with TemporaryDirectory() as directory, patch("agent_messaging_plugin.local_cli.cli.BridgeClient") as client:
            for path in ({}, {"transcript_path": ""}, {"transcript_path": str(Path(directory) / "missing.jsonl")}, {"transcript_path": directory}):
                with self.subTest(path=path):
                    result = CliRunner().invoke(cli, ["job-done"], input=json.dumps({**QUIET, **path}))
                    self.assertEqual(result.exit_code, 0)
                    self._assert_job_done_warning(result.output)
            client.assert_not_called()

    def _assert_job_done_warning(self, output: str) -> None:
        self.assertEqual(len(output.splitlines()), 1)
        self.assertTrue(output.startswith("job-done: "))


class CompletionSmoke(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = _State()
        self.state = cast("StateManagementInterface", self.fake)
        self.store = CodexPickupStore(self.state)
        self.messaging = PickupTrackingMessagingService(
            repository=AgentMessagingRepository(self.state),
            state_service=self.state,
            config=AgentMessagingConfig(),
        )
        self.binding = replace(_binding(agent_instance_id=INSTANCE, agent_session_id=SESSION), watcher_declared=True)
        self.registry = Mock()
        self.registry.resolve_by_agent_instance_id.side_effect = lambda _instance: self.binding
        self.registry.wake_adapter_for.return_value = object()
        self.manager = Mock(binding_liveness_window_s=60)
        self.manager.get.return_value = SimpleNamespace(closed=False, last_seen_at=datetime.now(UTC).isoformat())
        self.plugin = SimpleNamespace(_get_state_service=lambda: self.state, _peer_registry=self.registry, _bridge_manager=self.manager)

    def _start(self, *, enabled: bool = True, workspace: str = "", host_ref: str = "123") -> None:
        insert_managed_session(
            self.state,
            ManagedSessionSpec(
                agent_instance_id=INSTANCE,
                host="headless",
                agent_runtime="claude_code",
                ends_when_done=enabled,
                workspace=workspace,
                asker=ASKER,
            ),
        )
        set_host_ref(self.state, agent_instance_id=INSTANCE, host_ref=host_ref)
        transition_lifecycle_state(
            self.state,
            agent_instance_id=INSTANCE,
            from_state="spawning",
            to_state="live",
            directed_by="smoke",
        )

    def _stop(self) -> dict[str, Any]:
        plugin = cast("AgentMessagingPlugin", self.plugin)
        return AgentMessagingPlugin.session_job_done(plugin, {}, {"caller_attribution_instance_id": INSTANCE})["data"]

    def _send(self, binding: BridgeBinding, manager: _FakeBridgeManager) -> dict[str, Any]:
        return dispatch_peer_send(
            bridge_manager=cast("Any", manager),
            peer_registry=cast("Any", _FakePeerRegistry(binding)),
            agent_messaging_service=self.messaging,
            state_service=self.state,
            sender_bridge_id="agc-sender",
            sender_agent_id="claude_code",
            sender_agent_instance_id="agi-sender",
            sender_session_label="Asker",
            sender_parent_pid=None,
            peer_id="claude_code",
            peer_agent_instance_id=INSTANCE,
            content=[TextPart(type="text", text="do this job")],
        ).to_payload()

    def _read(self) -> set[str]:
        page = self.messaging.peer_inbox(PeerInboxRequest("claude_code", INSTANCE, SESSION))
        return {str(entry.message.id) for entry in page.entries}

    def _read_job(self) -> None:
        message_id = self._send(self.binding, _FakeBridgeManager())["message_id"]
        self.assertIn(message_id, self._read())
        pickup = self.store.read(message_id)
        assert pickup is not None
        self.assertEqual(pickup["phase"], "inbox_returned")

    def test_no_read_or_pending_mail_stays_until_delivered(self) -> None:
        self._start()
        self.assertFalse(self._stop()["ended"])
        self._read_job()
        sent = self._send(self.binding, _FakeBridgeManager())
        self.assertFalse(self._stop()["ended"])
        self.assertIn(sent["message_id"], self._read())
        self.assertEqual(lifecycle.session_status(self.state, INSTANCE)["lifecycle_state"], "live")

    def test_live_channel_and_unavailable_pickups_stay(self) -> None:
        self._start()
        self._read_job()
        self.binding = replace(self.binding, watcher_declared=False)
        with self.assertLogs("agent_messaging_plugin.plugin", "INFO") as captured:
            self.assertFalse(self._stop()["ended"])
        self.assertIn("live delivery channel", captured.output[0])
        self.manager.get.return_value.last_seen_at = "unknown"
        with self.assertLogs("agent_messaging_plugin.session_end", "WARNING") as captured:
            self.assertFalse(self._stop()["ended"])
        self.assertEqual(len(captured.output), 1)
        self.binding = replace(self.binding, watcher_declared=True)
        query = self.fake.query_state

        def fail_pickups(namespace: str, data: dict[str, Any]) -> dict[str, Any]:
            if data["table"] == TABLE_DELIVERY_PICKUP:
                raise OSError("pickup read unavailable")
            return query(namespace, data)

        with patch.object(self.fake, "query_state", side_effect=fail_pickups), self.assertLogs("agent_messaging_plugin.session_end", "WARNING") as captured:
            self.assertFalse(self._stop()["ended"])
        self.assertEqual(len(captured.output), 1)
        self.assertEqual(lifecycle.session_status(self.state, INSTANCE)["lifecycle_state"], "live")

    def test_role_and_default_opt_out_stay(self) -> None:
        self._start(enabled=False)
        self._read_job()
        self.assertFalse(self._stop()["ended"])
        self.assertIs(lifecycle.session_status(self.state, INSTANCE)["ends_when_done"], False)
        self.fake.update_state(NAMESPACE, {"table": "managed_session", "filters": {"agent_instance_id": INSTANCE}}, {"ends_when_done": True})
        self.fake.write_state(NAMESPACE, {"table": "role_binding", "record": {"role": "test-role", "agent_instance_id": INSTANCE}})
        self.assertFalse(self._stop()["ended"])
        self.assertEqual(lifecycle.session_status(self.state, INSTANCE)["lifecycle_state"], "live")

    def test_managed_end_preserves_an_uncommitted_worktree_and_notifies_asker(self) -> None:
        with TemporaryDirectory() as directory:
            repo, worktree = Path(directory) / "repo", Path(directory) / "worktree"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            git = ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null"]
            subprocess.run([*git, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base", "--allow-empty"], check=True)
            subprocess.run([*git, "worktree", "add", "-q", "-b", "lane", str(worktree)], check=True)
            uncommitted = worktree / "uncommitted.txt"
            uncommitted.write_text("still here\n")
            with subprocess.Popen(["/bin/sleep", "20"], cwd=worktree) as child, ThreadPoolExecutor(1) as workers:
                reaper = workers.submit(child.wait)
                try:
                    host = HeadlessHostDriver(claude_bin="/bin/false")
                    self._start(host_ref=str(child.pid), workspace=str(worktree))
                    self._read_job()
                    token = asker_change_signal.read_token(ASKER)
                    with patch.object(control, "resolve_host_driver", return_value=(host, "headless")):
                        result = self._stop()
                    self.assertTrue(result["ended"])
                    self.assertEqual(reaper.result(timeout=2), -15)
                finally:
                    if child.poll() is None:
                        child.kill()
            self.assertTrue((worktree / ".git").is_file())
            self.assertEqual(uncommitted.read_text(), "still here\n")
            self.assertEqual(subprocess.check_output([*git, "branch", "--list", "lane"], text=True).strip(), "+ lane")
        status = lifecycle.session_status(self.state, INSTANCE)
        self.assertEqual(status["end_reason"], "finished")
        self.assertEqual(json.loads(status["prior_host_reason"])["human_reason"], "ended: its turn ended and nothing it had started was running")
        self.assertEqual(asker_change_signal.read_token(ASKER)["counter"], token["counter"] + 1)

    def test_two_signals_and_host_notice_make_one_end(self) -> None:
        self._start()
        self._read_job()
        stopping, release = Event(), Event()
        host = Mock(alive=Mock(return_value=False))

        def terminate(_ref: str, _grace: int) -> None:
            stopping.set()
            assert release.wait(5)
            notice = on_host_session_closed(self.state, host="headless", host_ref="123", directed_by="notice", exit_status=-15)
            self.assertEqual(notice["ended"], [])

        host.terminate.side_effect = terminate
        with (
            patch.object(control, "resolve_host_driver", return_value=(host, "headless")),
            patch("agent_messaging_plugin.session_end.resolve_host_driver", return_value=(host, "headless")),
            ThreadPoolExecutor(1) as workers,
        ):
            first = workers.submit(self._stop)
            try:
                self.assertTrue(stopping.wait(5))
                self.assertFalse(self._stop()["ended"])
            finally:
                release.set()
            self.assertTrue(first.result(timeout=5)["ended"])
        host.terminate.assert_called_once()
        self.assertEqual(lifecycle.session_status(self.state, INSTANCE)["end_reason"], "finished")

    def test_failed_end_write_recovers_the_skipped_host_notice(self) -> None:
        self._start()
        self._read_job()
        host = Mock(alive=Mock(return_value=False))

        def terminate(_ref: str, _grace: int) -> None:
            notice = on_host_session_closed(self.state, host="headless", host_ref="123", directed_by="notice", exit_status=-15)
            self.assertEqual(notice["changed_meanwhile"], [INSTANCE])
            self.assertEqual(notice["ended"], [])

        host.terminate.side_effect = terminate
        token = asker_change_signal.read_token(ASKER)
        with (
            patch.object(control, "resolve_host_driver", return_value=(host, "headless")),
            patch("agent_messaging_plugin.session_end.resolve_host_driver", return_value=(host, "headless")),
            patch.object(control, "transition_lifecycle_state", side_effect=OSError("transient end write failure")),
            self.assertLogs("agent_messaging_plugin.session_end", "WARNING") as captured,
        ):
            result = self._stop()
        self.assertTrue(result["ended"])
        self.assertIn("transient end write failure", captured.output[0])
        self.assertEqual(lifecycle.session_status(self.state, INSTANCE)["lifecycle_state"], "terminated")
        self.assertEqual(asker_change_signal.read_token(ASKER)["counter"], token["counter"] + 1)
        host.terminate.assert_called_once()
        self.assertEqual(host.alive.call_count, 3)  # close notice, normal end, recovery

    def test_send_in_flight_at_end_stays_durable_and_informs_sender(self) -> None:
        for watcher_connected in (False, True):
            with self.subTest(watcher_connected=watcher_connected):
                self.setUp()
                self._assert_send_at_end(watcher_connected=watcher_connected)

    def _assert_send_at_end(self, *, watcher_connected: bool) -> None:
        self._start()
        self._read_job()
        persisted, resume_send = Event(), Event()
        peer_send = self.messaging.peer_send
        host = Mock(alive=Mock(return_value=False))
        manager = _FakeBridgeManager()

        def delayed_send(request: Any) -> Any:  # noqa: ANN401 — wrap the messaging service's real return type
            outcome = peer_send(request)
            persisted.set()
            assert resume_send.wait(5)
            return outcome

        with (
            patch.object(self.messaging, "peer_send", side_effect=delayed_send),
            patch.object(control, "resolve_host_driver", return_value=(host, "headless")),
            ThreadPoolExecutor(1) as workers,
        ):
            send = workers.submit(self._send, self.binding, manager)
            try:
                self.assertTrue(persisted.wait(5))
                self.assertTrue(self._stop()["ended"])
                if not watcher_connected:
                    manager.get = Mock(return_value=None)
            finally:
                resume_send.set()
            if watcher_connected:
                outcome = send.result(timeout=5)
                self.assertEqual(outcome["send_status"], "stored_no_wake")
                self.assertIn("no turn was scheduled", outcome["sender_notice"])
            else:
                with self.assertRaisesRegex(PeerUnreachableError, "message IS persisted .*it was not delivered to a live session"):
                    send.result(timeout=5)
        self.assertEqual(len(self._read()), 2)

    def test_settings_and_schema_preserve_the_default(self) -> None:
        hooks = {
            key: Path("/tmp/smoke") / key
            for key in (
                "headless_tool_allowlist_gate.py",
                "capture_session_mapping.py",
                "rotation_due_watch.py",
                "wake_waiter.py",
                "session_start_context.py",
                "step_zero_reminder.py",
            )
        }

        def settings(driver: TmuxHostDriver | HeadlessHostDriver, spec: dict[str, object]) -> str:
            args = driver._spawn_command(spec, transport="watch", label="smoke", resolved_hooks=hooks)  # noqa: SLF001
            return args[args.index("--settings") + 1]

        for driver in (TmuxHostDriver(claude_bin="/bin/false"), HeadlessHostDriver(claude_bin="/bin/false")):
            with self.subTest(driver=type(driver).__name__):
                default = settings(driver, {})
                self.assertEqual(default, settings(driver, {"ends_when_done": False}))
                opted_in = json.loads(settings(driver, {"ends_when_done": True}))
                added = opted_in["hooks"]["Stop"].pop()
                self.assertEqual(added, {"hooks": [{"type": "command", "command": '"$AGENT_WAKE_CLI" job-done', "async": True, "timeout": 120}]})
                self.assertEqual(len(opted_in["hooks"]["Stop"]), 1)
                self.assertEqual(json.dumps(opted_in), default)
        column = get_session_lifecycle_schema_definition().tables["managed_session"].columns["ends_when_done"]
        self.assertEqual(column.default, 0)
        self.assertTrue(column.not_null)

    def test_codex_spawn_advisory(self) -> None:
        req = lifecycle.SpawnSessionRequest(agent_runtime="codex", ends_when_done=True)
        driver = Mock()
        admission = lifecycle.StartAdmission(driver, "tmux", [], {}, INSTANCE, "job")
        with patch.object(lifecycle, "_launch_spawned_host", return_value=("pane", True, "")) as launch:
            result = lifecycle.launch_admitted(self.state, req, admission, {"lifecycle_state": "spawning"})
        launch.assert_called_once()
        self.assertTrue(result["first_turn_delivered"])
        self.assertIn("ends_when_done has no effect for Codex", result["advisories"][0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
