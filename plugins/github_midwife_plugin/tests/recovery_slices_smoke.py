"""Read one save by name and clean the store in slices; recovery_slices_smoke.py.

Self-contained stdlib smoke with disposable repositories and stores. Cases
marked "fails on master" fail on the code that verified every packet first.
"""

from __future__ import annotations

import fcntl
import json
import os
import resource
import subprocess
import sys
import time
import tracemalloc
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

from recovery_test_support import Json, RecoveryBase, git, recovery  # pyright: ignore[reportMissingImports] - retained sibling fixtures

custody = recovery.store
retention = sys.modules["recovery_retention"]
metadata = sys.modules["recovery_metadata"]
packets = sys.modules["recovery_packets"]
HookDeadline = sys.modules["recovery_deadline"].HookDeadline


class Disposable(RecoveryBase):
    def engine(self) -> Any:
        return recovery.Recovery(self.fixture.store)

    def slice(self, seconds: float = 60.0, **options: Any) -> Json:
        return retention.prune(self.engine(), apply=True, deadline=time.monotonic() + seconds, **options)

    def place(self) -> tuple[Any, ...]:
        """Where the cycle stands, as stored; empty on code with no state."""
        state = metadata.read_json(self.fixture.store, "prune_state.json")
        return state.get("folder"), state.get("after"), state.get("eligible")

    def rows(self, action: str) -> list[Json]:
        return [row for row in self.engine().history() if row["action"] == action]

    def state(self, save_id: str) -> str:
        return self.fixture.cli("show", save_id)["state"]

    def packet(self, save_id: str) -> Path:
        return next((self.fixture.store / "packets").glob(f"*/{save_id}"))

    def commit(self, message: str = "deliver") -> None:
        git(self.fixture.repo, "add", "-A")
        git(self.fixture.repo, "commit", "-m", message)

    def delivered_saves(self, count: int, size: int = 16) -> list[str]:
        """Saves of one new file each, committed right after its save."""
        saves: list[str] = []
        for index in range(count):
            self.fixture.write(f"p{index}", os.urandom(size))
            saves.append(self.fixture.manual())
            self.commit()
        return saves

    def cut_after(self, calls: int) -> Callable[..., bool]:
        """Delivery answers, then the hook alarm fires."""
        original, seen = retention.delivered, [0]

        def answer(*arguments: Any) -> bool:
            seen[0] += 1
            if seen[0] > calls:
                raise HookDeadline("cut")
            return original(*arguments)

        return answer

    def counted(self, owner: Any, name: str, action: Callable[[], Any]) -> int:
        with patch.object(owner, name, wraps=getattr(owner, name)) as spy:
            action()
        return spy.call_count


class ReadTests(Disposable):
    def test_tmpdir_in_a_repository_never_reaches_the_default_store(self) -> None:
        """The guard of recovery_test_support, with a stand-in for the real home."""
        base = self.fixture.root
        checkout, home = base / "checkout", base / "stand-in-home"
        checkout.mkdir()
        git(checkout, "init")
        code = """import pathlib, sys, tempfile
sys.path.insert(0, sys.argv[1])
import recovery_test_support as support
fixture = support.Fixture(pathlib.Path(tempfile.mkdtemp()))
fixture.cli("save", "--folder", str(fixture.repo)) if sys.argv[2] == "cli" else fixture.handle(fixture.event("Stop"))
print("opened")
"""
        environment = {name: value for name, value in os.environ.items() if name != "SOLET_RECOVERY_ROOT"}
        environment.update(TMPDIR=str(checkout), HOME=str(home), XDG_DATA_HOME=str(home / "data"), PYTHONDONTWRITEBYTECODE="1")
        for way in ("cli", "hook"):
            child = subprocess.run([sys.executable, "-c", code, str(Path(__file__).parent), way], env=environment, capture_output=True, text=True, check=False)
            self.assertEqual((child.returncode, child.stdout), (70, ""), child.stderr)
            self.assertIn(f"outside its temporary folder: {home}", child.stderr)
        self.assertFalse(home.exists(), "the stand-in default store was created")

    def test_find_reads_only_the_asked_packet(self) -> None:
        """Fails on master."""
        f = self.fixture
        saves: list[str] = []
        for index in range(40):
            f.write("f", f"version {index}\n".encode())
            saves.append(f.manual())
        self.assertEqual(self.counted(custody, "verify_payload_set", lambda: f.cli("show", saves[7])), 1)
        self.assertIn("save_missing", f.cli("show", "0" * 64, code=1))

    def test_thousands_of_folders_open_one_at_a_time(self) -> None:
        """A hook process may open 256 files; a store holds a folder per checkout."""
        saved = self.delivered_saves(1)[0]
        for number in range(200):
            (self.fixture.store / "packets" / f"{number:064x}").mkdir(mode=0o700)
        limits = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (100, limits[1]))
        try:
            self.assertEqual(self.state(saved), "present")
            self.assertTrue(self.slice()["complete"])
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, limits)

    def test_restore_works_beside_a_damaged_other_packet(self) -> None:
        """Fails on master."""
        f = self.fixture
        f.write("f", b"wanted\n")
        wanted = f.manual()
        f.write("f", b"other\n")
        other = f.manual()
        payload = next((self.packet(other) / "payload").iterdir())
        payload.chmod(0o600)
        payload.write_bytes(b"damaged\n")
        f.write("f", b"base\n")
        f.cli("restore", wanted)
        self.assertEqual((f.repo / "f").read_bytes(), b"wanted\n")
        self.assertIn("custody_packet_corrupt", f.cli("show", other, code=1))

    def test_unchanged_stop_reads_one_manifest(self) -> None:
        """Fails on master."""
        f = self.fixture
        for index in range(5):
            f.write("f", f"version {index}\n".encode())
            f.manual()
        first = f.handle(f.event("Stop"))
        second: list[Any] = []
        reads = self.counted(custody, "read_verified", lambda: second.append(f.handle(f.event("Stop", turn_id="turn-2"))))
        self.assertEqual(second[0].saves, first.saves)
        self.assertEqual(reads, 1)

    def test_damaged_manifest_does_not_stop_a_pass_or_list(self) -> None:
        """Fails on master."""
        f = self.fixture
        good = self.delivered_saves(1)[0]
        f.write("f", b"damaged later\n")
        bad = f.manual()
        manifest = self.packet(bad) / "manifest.json.gz"
        manifest.chmod(0o600)
        manifest.write_bytes(b"not json")
        f.configure(store_bytes=0, grace_seconds=0, trash_seconds=100)
        first = f.cli("prune", "--apply")
        self.assertEqual((first["pruned"], first["unreadable"]), ([good], 1))
        f.cli("prune", "--apply")
        self.assertEqual([row["save_id"] for row in self.rows("unreadable")], [bad])
        listed = {row["save_id"]: row for row in f.cli("list")}
        self.assertIn("error", listed[bad])
        self.assertEqual(listed[good]["state"], "trashed")

    def test_notice_names_undelivered_work_after_a_full_cycle(self) -> None:
        f = self.fixture
        f.write("f", b"undelivered\n")
        f.manual()
        f.configure(store_bytes=0)
        self.assertTrue(f.cli("prune", "--apply")["complete"])
        context = f.handle(f.event("SessionStart")).context
        for part in ("a full clean-up ended", "not proven delivered or is protected", "store_bytes", "list --undelivered"):
            self.assertIn(part, context)
        self.assertEqual(f.handle(f.event("SessionStart")).context, "")

    def test_session_start_does_not_walk_links(self) -> None:
        """Fails on master."""
        f = self.fixture
        f.write("f", b"held\n")
        f.manual()
        f.configure(store_bytes=0)
        original, listed = os.scandir, []

        def scandir(path: Any = ".") -> Any:
            listed.append(str(path))
            return original(path)

        with patch.object(os, "scandir", scandir):
            self.assertTrue(f.handle(f.event("SessionStart")).context)
        self.assertEqual([path for path in listed if path.endswith("/payload")], [])


class KeepTests(Disposable):
    def test_undelivered_and_newest_turn_stay_over_many_slices(self) -> None:
        f = self.fixture
        older = self.delivered_saves(3)
        f.write("turn", b"newest turn\n")
        turn = f.handle(f.event("Stop")).saves[0]
        self.commit()
        f.write("kept", b"never committed\n")
        undelivered = f.manual()
        (f.repo / "kept").unlink()
        f.configure(store_bytes=0, grace_seconds=0, trash_seconds=100)
        with patch.object(retention, "_SAVE_EVERY", 0.0):
            for calls in (1, 2, 3):
                with patch.object(retention, "delivered", self.cut_after(calls)), self.assertRaises(HookDeadline):
                    self.slice()
            self.assertTrue(self.slice()["complete"])
            self.assertTrue(self.slice()["complete"])
        self.assertEqual({self.state(save) for save in older}, {"trashed"})
        self.assertEqual((self.state(turn), self.state(undelivered)), ("present", "present"))

    def test_same_path_committed_by_another_session_keeps_the_packet(self) -> None:
        """Fails on master."""
        f = self.fixture
        f.configure(store_bytes=0, grace_seconds=0, trash_seconds=100)
        f.write("f", b"mine\n")
        mine = f.manual()
        f.write("f", b"theirs\n")
        theirs = f.manual()
        self.commit()
        f.cli("prune", "--apply")
        self.assertEqual(self.state(mine), "present")
        self.assertEqual(self.state(theirs), "trashed")

    def test_saved_edit_stays_when_the_file_was_deleted_later(self) -> None:
        """Fails on master."""
        f = self.fixture
        f.configure(store_bytes=0, grace_seconds=0, trash_seconds=100)
        f.write("f", b"edit\n")
        edit = f.manual()
        git(f.repo, "rm", "-f", "f")
        deletion = f.manual()
        git(f.repo, "commit", "-m", "delete")
        f.cli("prune", "--apply")
        self.assertEqual(self.state(edit), "present")
        self.assertEqual(self.state(deletion), "trashed")

    def test_cut_between_row_and_trash_keeps_the_grace(self) -> None:
        f = self.fixture
        saved = self.delivered_saves(1)[0]
        f.configure(store_bytes=0, grace_seconds=0, trash_seconds=100)
        with patch.object(custody, "trash", side_effect=HookDeadline("cut")), self.assertRaises(HookDeadline):
            self.slice()
        self.assertEqual((self.state(saved), len(self.rows("prune"))), ("present", 1))
        # Age the row of the cut pass past the grace.
        events = f.store / "events.jsonl"
        rows = [json.loads(line) for line in events.read_bytes().splitlines()]
        events.write_text("".join(json.dumps({**row, "at": row["at"] - 1000} if row["action"] == "prune" else row) + "\n" for row in rows))
        self.slice()
        self.assertEqual(len(self.rows("prune")), 2)
        self.assertIn("trash_grace_active", f.cli("purge", saved, code=1))

    def test_trashed_packet_with_no_row_gets_the_full_grace(self) -> None:
        """Fails on master."""
        f = self.fixture
        f.write("f", b"held\n")
        saved = f.manual()
        parts = ("packets", self.packet(saved).parent.name, saved)
        custody.trash(f.store, parts, expected=custody.observe_packet(f.store, parts))
        self.slice()
        self.assertEqual((self.state(saved), len(self.rows("prune"))), ("trashed", 1))
        self.assertIn("trash_grace_active", f.cli("purge", saved, code=1))

    def test_forget_writes_its_row_before_the_move(self) -> None:
        """Fails on master."""
        f = self.fixture
        f.write("f", b"held\n")
        saved = f.manual()
        original, rows_at_move = custody.trash, []

        def trash(*arguments: Any, **options: Any) -> Any:
            rows_at_move.append(len(self.rows("forget")))
            return original(*arguments, **options)

        with patch.object(custody, "trash", trash):
            f.cli("forget", saved, "--expected-state", "present")
        self.assertEqual(rows_at_move, [1])

    def test_new_newer_turn_between_slices(self) -> None:
        f = self.fixture
        f.write("one", b"first turn\n")
        older = f.handle(f.event("Stop")).saves[0]
        self.commit()
        self.delivered_saves(1)
        f.configure(store_bytes=0, grace_seconds=0, trash_seconds=100)
        with patch.object(retention, "_SAVE_EVERY", 0.0), patch.object(retention, "delivered", self.cut_after(1)), self.assertRaises(HookDeadline):
            self.slice()
        f.write("two", b"second turn\n")
        newer = f.handle(f.event("Stop", turn_id="turn-2")).saves[0]
        self.commit()
        self.slice()
        self.slice()
        self.assertEqual((self.state(older), self.state(newer)), ("trashed", "present"))

    def test_recheck_keeps_a_packet_that_stopped_being_delivered(self) -> None:
        f = self.fixture
        saved = self.delivered_saves(1)[0]
        f.configure(store_bytes=0, grace_seconds=0, trash_seconds=100)
        with patch.object(retention, "_SAVE_EVERY", 0.0), patch.object(retention, "delivered", self.cut_after(1)), self.assertRaises(HookDeadline):
            self.slice()
        git(f.repo, "reset", "--hard", "HEAD~1")
        self.assertEqual(self.slice()["pruned"], [])
        self.assertEqual(self.state(saved), "present")

    def test_packet_without_save_row_is_kept(self) -> None:
        """Fails on master."""
        f = self.fixture
        saved = self.delivered_saves(1)[0]
        events = f.store / "events.jsonl"
        events.write_bytes(b"".join(line for line in events.read_bytes().splitlines(keepends=True) if saved.encode() not in line))
        f.configure(store_bytes=0, grace_seconds=0, trash_seconds=100)
        result = f.cli("prune", "--apply")
        self.assertEqual(self.state(saved), "present")
        self.assertEqual(result["no_save_row"], 1)


class SliceTests(Disposable):
    def test_store_larger_than_one_budget_reaches_its_limit_over_slices(self) -> None:
        """Fails on master."""
        f = self.fixture
        self.delivered_saves(12, size=100_000)
        f.configure(store_bytes=400_000, trash_seconds=0)
        original = packets.Recovery.read

        def slow_read(engine: Any, parts: tuple[str, ...]) -> Json:
            time.sleep(0.1)
            return original(engine, parts)

        original_manifest = getattr(packets.Recovery, "read_manifest", original)

        def slow_manifest(engine: Any, parts: tuple[str, ...]) -> Json:
            time.sleep(0.1)
            return original_manifest(engine, parts)

        slices: list[Json] = []
        moved: list[bool] = []
        with patch.object(packets.Recovery, "read", slow_read), patch.object(packets.Recovery, "read_manifest", slow_manifest, create=True):
            while len(slices) < 30 and not (slices and slices[-1].get("complete")):
                before = self.place()
                slices.append(self.slice(0.9))
                moved.append(bool(slices[-1].get("complete")) or self.place() != before)
        self.assertTrue(slices[-1].get("complete"), slices[-1])
        self.assertGreaterEqual(len(slices), 3)
        self.assertTrue(all(moved), slices)
        self.slice()
        size = retention.storage_bytes(self.engine())
        self.assertLessEqual(size, 400_000)

    def test_cut_off_slice_counts_for_the_hour_and_keeps_its_place(self) -> None:
        self.delivered_saves(6)
        with patch.object(retention, "_SAVE_EVERY", 0.0, create=True), patch.object(retention, "delivered", self.cut_after(3)), self.assertRaises(HookDeadline):
            self.slice(hourly=True)
        self.assertEqual(len(self.rows("prune_pass")), 1)
        self.assertIn("within the hour", self.slice(hourly=True)["advisory"])
        resumed = self.slice()
        self.assertEqual((resumed["judged"], resumed["complete"]), (3, True))

    def test_second_pass_at_once_ends_with_an_advisory(self) -> None:
        self.delivered_saves(1)
        descriptor = os.open(self.fixture.store / "prune.lock", os.O_WRONLY | os.O_CREAT, 0o600)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        result = self.slice()
        self.assertIn("another prune pass", result["advisory"])
        self.assertEqual((result["complete"], self.rows("prune_pass")), (False, []))

    def test_packet_that_never_fits_is_passed_by_and_tried_next_cycle(self) -> None:
        saved = self.delivered_saves(1)[0]
        self.fixture.configure(store_bytes=0, grace_seconds=0, trash_seconds=100)
        with patch.object(packets.Recovery, "read", side_effect=HookDeadline("cut")):
            for _attempt in range(3):
                with self.assertRaises(HookDeadline):
                    self.slice()
            passed = self.slice()
        self.assertEqual((passed["undecided"], passed["complete"], passed["pruned"]), (1, True, []))
        self.assertEqual(self.slice()["pruned"], [saved])

    def test_save_repeated_after_retirement_does_not_stop_passes(self) -> None:
        f = self.fixture
        f.write("f", b"held\n")
        saved = f.manual()
        f.cli("forget", saved, "--expected-state", "present")
        self.assertEqual(f.manual(), saved)
        f.configure(trash_seconds=0)
        self.assertTrue(self.slice()["complete"])
        self.assertTrue((self.packet(saved) / "manifest.json.gz").is_file())

    def test_too_long_a_list_is_never_asked(self) -> None:
        """Two branches times three files is above five: no question to git, and the save stays."""
        f = self.fixture
        git(f.repo, "branch", "second")
        for index in range(3):
            f.write(f"p{index}", b"x")
        saved = f.manual()
        self.commit()
        manifest = f.manifest(saved)
        for cap, expected in ((5, False), (6, True)):
            f.configure(cap_files=cap)
            with patch.object(retention.Git, "read", autospec=True, side_effect=retention.Git.read) as read:
                self.assertEqual(retention.delivered(self.engine(), manifest, time.monotonic() + 60), expected)
            self.assertEqual(any("cat-file" in call.args[1] for call in read.call_args_list), expected)

    def test_too_long_a_question_is_not_built(self) -> None:
        """2,000 files on 2,000 branches: four million pairs, compared and not built."""
        self.fixture.write("f", b"held\n")
        manifest = self.fixture.manifest(self.fixture.manual())
        manifest["entries"] *= 2000
        branches = "\n".join(f"{number:040x}" for number in range(2000))
        tracemalloc.start()
        try:
            with patch.object(retention.Git, "text", return_value=branches):
                self.assertFalse(retention.delivered(self.engine(), manifest, time.monotonic() + 60))
            self.assertLess(tracemalloc.get_traced_memory()[1], 20 << 20)
        finally:
            tracemalloc.stop()

    def test_spent_deadline_is_not_a_verdict(self) -> None:
        older, newer = self.delivered_saves(2)
        original, hung = retention.delivered, self.packet(older).name

        def delivered(engine: Any, manifest: Json, deadline: float) -> bool:
            if any(entry["path"] == "p0" for entry in manifest["entries"]):
                time.sleep(max(0.0, deadline - time.monotonic()) + 0.01)
                return False
            return original(engine, manifest, deadline)

        with patch.object(retention, "delivered", delivered):
            first = self.slice(1.0)
            second = self.slice(1.0)
        self.assertEqual((first["judged"], first["undecided"], first["complete"]), (1, 0, False))
        self.assertEqual(second["undecided"], 1)
        self.assertEqual((self.state(hung), self.state(newer)), ("present", "present"))


def main() -> int:
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite(loader.loadTestsFromTestCase(case) for case in (ReadTests, KeepTests, SliceTests))
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
