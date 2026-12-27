"""Store file lists compressed and compress the old ones; recovery_compress_smoke.py.

Self-contained stdlib smoke with disposable repositories and stores. A save is
readable before, during and after its list is compressed, wherever it is cut.
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import json
import os
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from recovery_test_support import Json, RecoveryBase, git, recovery  # pyright: ignore[reportMissingImports] - retained sibling fixtures

custody = recovery.store
HookDeadline = sys.modules["recovery_deadline"].HookDeadline
PLAIN, PACKED, WAITING = "manifest.json", "manifest.json.gz", ".staging-manifest.gz"


class CompressTests(RecoveryBase):
    def packet(self, save_id: str) -> Path:
        return next(self.fixture.store.glob(f"packets/*/{save_id}"))

    def names(self, save_id: str) -> set[str]:
        return {path.name for path in self.packet(save_id).iterdir()} - {"payload"}

    def compress(self, save_id: str, **options: Any) -> bool:
        return custody.compress_manifest(self.fixture.store, self.packet(save_id).relative_to(self.fixture.store).parts, **options)

    def older(self, save_id: str, days: float = 2.0) -> bytes:
        """The save as an older version left it: a plain list, ``days`` old."""
        packet = self.packet(save_id)
        raw = gzip.decompress((packet / PACKED).read_bytes())
        (packet / PLAIN).write_bytes(raw)
        (packet / PLAIN).chmod(0o400)
        (packet / PACKED).unlink()
        events = self.fixture.store / "events.jsonl"
        rows = [json.loads(line) for line in events.read_text().splitlines()]
        for row in rows:
            row["at"] -= days * 86400 if row["save_id"] == save_id else 0
        events.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return raw

    def saved(self, text: bytes = b"changed\n") -> str:
        self.fixture.write("f", text)
        self.fixture.write("new", b"new " + text)
        return self.fixture.manual()

    def readable(self, save_id: str, raw: bytes) -> None:
        shown: Json = self.fixture.cli("show", save_id)
        self.assertEqual(custody.canonical_bytes(shown["manifest"]), raw)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), save_id)

    def test_new_save_is_compressed_and_comes_back(self) -> None:
        saved = self.saved()
        self.assertEqual(self.fixture.manual(), saved)
        self.assertEqual(self.names(saved), {PACKED})
        self.readable(saved, gzip.decompress((self.packet(saved) / PACKED).read_bytes()))
        git(self.fixture.repo, "checkout", "--", "f")
        (self.fixture.repo / "new").unlink()
        self.fixture.cli("restore", saved)
        self.assertEqual(((self.fixture.repo / "f").read_bytes(), (self.fixture.repo / "new").read_bytes()), (b"changed\n", b"new changed\n"))

    def test_clean_up_compresses_a_list_after_a_day(self) -> None:
        old, young = self.saved(b"old\n"), self.saved(b"young\n")
        raw = {old: self.older(old), young: self.older(young, days=0.5)}
        dry = self.fixture.cli("prune", "--dry-run")
        self.assertEqual((dry["compressed"], self.names(old)), (0, {PLAIN}))
        applied = self.fixture.cli("prune", "--apply")
        self.assertEqual((applied["compressed"], applied["pruned"], applied["complete"]), (1, [], True))
        self.assertEqual((self.names(old), self.names(young)), ({PACKED}, {PLAIN}))
        for save_id, manifest in raw.items():
            self.readable(save_id, manifest)
        self.assertEqual(self.fixture.cli("prune", "--apply")["compressed"], 0)

    def test_compressed_save_goes_to_the_trash_and_back(self) -> None:
        saved = self.saved()
        raw = self.older(saved)
        self.assertTrue(self.compress(saved))
        self.fixture.cli("forget", saved, "--expected-state", "present")
        self.readable(saved, raw)
        self.fixture.cli("unforget", saved, "--expected-state", "trashed")
        self.readable(saved, raw)

    def test_cut_anywhere_leaves_a_readable_save(self) -> None:
        def cut(*_arguments: Any, **_options: Any) -> int:
            raise HookDeadline("cut")

        real = os.unlink

        def cut_last(name: Any, **options: Any) -> None:
            if name == PLAIN:
                raise HookDeadline("cut")
            real(name, **options)

        for step in ("write", "rename", "first fsync", "second fsync", "unlink"):
            with self.subTest(step=step):
                saved = self.saved(step.encode())
                raw = self.older(saved)
                calls = iter([cut] if step == "first fsync" else [os.fsync, cut])
                steps: Json = {step: cut} if step in {"write", "rename"} else {"fsync": lambda descriptor, calls=calls: next(calls)(descriptor)} if "fsync" in step else {}
                with patch.object(custody.os, "unlink", cut_last if step == "unlink" else real), self.assertRaises(HookDeadline):
                    self.compress(saved, writer=custody.PacketWriter(**steps))
                self.assertIn(PLAIN, self.names(saved))
                self.assertLessEqual(self.names(saved), {PLAIN, PACKED})
                self.readable(saved, raw)
                self.assertTrue(self.compress(saved))
                self.assertEqual(self.names(saved), {PACKED})
                self.assertFalse((self.fixture.store / WAITING).exists())
                self.readable(saved, raw)

    def test_plain_list_stays_when_the_copy_does_not_read_back(self) -> None:
        saved = self.saved()
        raw = self.older(saved)
        with patch.object(custody.zlib, "compress", return_value=gzip.compress(b"something else")), self.assertRaises(custody.CustodyStoreError):
            self.compress(saved)
        self.readable(saved, raw)
        self.assertTrue(self.compress(saved))
        self.readable(saved, raw)

    def test_list_compressed_under_a_reader_is_still_read(self) -> None:
        saved = self.saved()
        raw = self.older(saved)
        parts = self.packet(saved).relative_to(self.fixture.store).parts
        real = custody.read_payload

        def compressed_first(*arguments: Any) -> bytes:
            custody.read_payload = real  # the compression reads the plain list itself
            self.assertTrue(self.compress(saved))
            return real(*arguments)

        with patch.object(custody, "read_payload", compressed_first):
            self.assertEqual(custody.read_verified(self.fixture.store, parts, packet_id=saved, object_format="sha1"), raw)

    def test_full_disk_stops_neither_the_pass_nor_a_save(self) -> None:
        saved = self.saved()
        raw = self.older(saved)
        with patch.object(custody, "_write_file", side_effect=OSError(errno.ENOSPC, "full")):
            result = self.fixture.cli("prune", "--apply")
        self.assertEqual((result["complete"], result["compressed"], result["unreadable"]), (True, 0, 0))
        self.assertEqual(self.names(saved), {PLAIN})
        self.readable(saved, raw)

    def test_damaged_compressed_list_is_named_and_kept(self) -> None:
        saved = self.saved()
        path = self.packet(saved) / PACKED
        path.chmod(0o600)
        path.write_bytes(path.read_bytes()[:-9])
        self.assertIn("damaged", self.fixture.cli("show", saved, code=1))
        self.assertEqual(self.fixture.cli("prune", "--apply")["unreadable"], 1)
        self.assertTrue(path.exists())

    def test_spent_budget_leaves_the_list_for_the_next_slice(self) -> None:
        saves = [self.saved(str(number).encode()) for number in range(3)]
        for save_id in saves:
            self.older(save_id)
        real, retention = custody.compress_manifest, sys.modules["recovery_retention"]

        def slow(*arguments: Any) -> bool:
            time.sleep(0.6)
            return real(*arguments)

        with patch.object(custody, "compress_manifest", slow):
            counts = []
            while not counts or not counts[-1][1]:
                result = retention.prune(recovery.Recovery(self.fixture.store), apply=True, deadline=time.monotonic() + 1.0)
                counts.append((result["compressed"], result["complete"]))
        self.assertEqual(sum(count for count, _complete in counts), 3)
        self.assertGreater(len(counts), 1)


def main() -> int:
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(CompressTests))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
