#!/usr/bin/env python3
"""Where a downloaded file goes: real folders, a stand-in orchestrator and address list.

Run:
    SOLET_NAME=<name> .venv/bin/python3 ananta/tests/file_locations/downloads_smoke.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from ananta.core.plugins.plugin_base import OrchestratorProtocol  # noqa: E402
from ananta.file_locations.containment import PathRefusedError, location_session  # noqa: E402
from ananta.file_locations.downloads import Download, save_download  # noqa: E402


def _address(name: str, directory: Path, tag: str) -> dict[str, Any]:
    return {"name": name, "entries": [{"field_type": "path", "value": str(directory)}], "tags": [tag], "updated_at": "2026-12-01T00:00:00+00:00"}


class _DownloadWorld(unittest.TestCase):
    """Real folders and one way to save into them."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(os.path.realpath(temporary.name))
        for name in ("repo/profile", "home", "kind", "project", "launch", "outside"):
            (self.root / name).mkdir(parents=True)
        environment = patch.dict(os.environ, {"HOME": str(self.root / "home"), "SOLET_NAME": "fixture"})
        environment.start()
        self.addCleanup(environment.stop)
        self.addresses = [_address("kind", self.root / "kind", "file_kind:report"), _address("project", self.root / "project", "project:alpha")]
        self.launch: str | None = None

    def save(self, params: dict[str, Any] | None = None, *, name: str = "a.pdf", content: bytes = b"bytes", kind: str = "report") -> dict[str, Any]:
        book = SimpleNamespace(list_path_addresses=lambda: {"action_status": "completed", "data": {"addresses": self.addresses}})
        surface = SimpleNamespace(launch_directory_for_session=lambda _session: {"path": self.launch})
        manager = SimpleNamespace(get_plugin=lambda _name: SimpleNamespace(_platform_surface=surface))
        orchestrator = SimpleNamespace(APP_HOME=str(self.root / "repo/profile"), get_service=lambda _name: book, plugin_manager=manager)
        with location_session("session-1"):
            return save_download(cast(OrchestratorProtocol, orchestrator), params or {}, Download(content, name, kind), lambda: {"file_blob_key": "blob-1"})

    def assert_saved(self, reply: dict[str, Any], path: Path, saved_by: str, content: bytes = b"bytes") -> None:
        self.assertEqual((reply["path"], reply["saved_by"]), (str(path), saved_by), reply)
        self.assertEqual(path.read_bytes(), content)


class FolderRulesSmoke(_DownloadWorld):
    """Which folder a download goes to, and under which name."""

    def test_folder_saved_for_the_kind_wins_over_the_launch_folder(self) -> None:
        self.launch = str(self.root / "launch")
        reply = self.save()
        self.assert_saved(reply, self.root / "kind/a.pdf", "project")
        self.assertEqual((reply["address_name"], reply["file_kind"]), ("kind", "report"))

    def test_the_same_name_twice_keeps_both(self) -> None:
        self.save(content=b"first")
        self.assert_saved(self.save(content=b"second"), self.root / "kind/a (2).pdf", "project", b"second")
        self.assertEqual((self.root / "kind/a.pdf").read_bytes(), b"first")

    def test_a_name_with_folders_stays_one_file(self) -> None:
        self.assert_saved(self.save(name="../../etc/x"), self.root / "kind/_.._etc_x", "project")

    def test_a_name_of_dots_gets_a_plain_name(self) -> None:
        self.assert_saved(self.save(name=".."), self.root / "kind/download", "project")

    def test_a_long_name_is_cut_and_keeps_its_ending(self) -> None:
        reply = self.save(name="n" * 600 + ".pdf")
        self.assertEqual(Path(reply["path"]).parent, self.root / "kind")
        self.assertTrue(reply["path"].endswith(".pdf"))
        self.assertLessEqual(len(Path(reply["path"]).name.encode()), 200)

    def test_a_sender_cannot_name_an_agent_instruction_file(self) -> None:
        self.launch = str(self.root / "launch")
        for name in ("CLAUDE.md", "agents.md", "CLAUDE.local.md", "AGENTS.override.md"):
            self.assert_saved(self.save(name=name, kind="unsaved"), self.root / f"launch/downloaded-{name}", "launch_directory")

    def test_the_session_launch_folder_comes_next(self) -> None:
        self.launch = str(self.root / "launch")
        self.assert_saved(self.save(kind="unsaved"), self.root / "launch/a.pdf", "launch_directory")

    def test_the_solet_home_is_last(self) -> None:
        reply = self.save(kind="unsaved")
        self.assertEqual(reply["saved_by"], "solet_home", reply)
        path = Path(reply["path"])
        self.assertEqual(path.parent.name, "Exports.nosync")
        self.assertTrue(path.is_relative_to(self.root / "home"), path)

    def test_no_writable_folder_gives_a_blob_and_the_reason(self) -> None:
        home = Path(self.save(kind="unsaved")["path"]).parent
        (home / "a.pdf").unlink()
        home.rmdir()
        home.write_bytes(b"a file where the folder should be")
        reply = self.save(kind="unsaved")
        self.assertEqual((reply["saved_by"], reply["file_blob_key"]), ("blob", "blob-1"), reply)
        self.assertIn(f"Cannot write to {home}", reply["advisories"][-1])

    def test_a_project_and_a_named_kind_choose_their_folders(self) -> None:
        self.assert_saved(self.save({"project": "alpha"}), self.root / "project/a.pdf", "project")
        self.assert_saved(self.save({"file_kind": "report"}, kind="unsaved"), self.root / "kind/a.pdf", "project")


class CallerPathSmoke(_DownloadWorld):
    """A blob on request, and what the caller's own path may do."""

    def test_a_blob_on_request_writes_no_file(self) -> None:
        self.assertEqual(self.save({"as_blob": True}), {"file_blob_key": "blob-1", "saved_by": "blob"})
        self.assertEqual(list((self.root / "kind").iterdir()), [])

    def test_a_new_path_is_written(self) -> None:
        target = self.root / "launch/new.pdf"
        self.launch = str(self.root / "launch")
        self.assert_saved(self.save({"path": str(target)}), target, "explicit")

    def test_an_existing_path_is_not_replaced(self) -> None:
        target = self.root / "kind/old.pdf"
        target.write_bytes(b"old")
        with self.assertRaisesRegex(PathRefusedError, "already exists"):
            self.save({"path": str(target)})
        self.assertEqual(target.read_bytes(), b"old")

    def test_overwrite_replaces_the_named_file(self) -> None:
        target = self.root / "kind/old.pdf"
        target.write_bytes(b"old")
        self.assert_saved(self.save({"path": str(target), "overwrite": True}), target, "explicit")

    def test_a_folder_path_replaces_nothing_even_with_overwrite(self) -> None:
        (self.root / "kind/a.pdf").write_bytes(b"mine")
        reply = self.save({"path": str(self.root / "kind"), "overwrite": True})
        self.assert_saved(reply, self.root / "kind/a (2).pdf", "explicit")
        self.assertEqual((self.root / "kind/a.pdf").read_bytes(), b"mine")

    def test_a_path_outside_the_allowed_folders_is_refused(self) -> None:
        with self.assertRaisesRegex(PathRefusedError, "outside every allowed root"):
            self.save({"path": str(self.root / "outside/a.pdf")})
        self.assertEqual(list((self.root / "outside").iterdir()), [])

    def test_a_path_inside_the_solets_own_folder_is_refused(self) -> None:
        with self.assertRaisesRegex(PathRefusedError, "solet's own tree"):
            self.save({"path": str(self.root / "repo/profile/a.pdf")})
        self.assertEqual(list((self.root / "repo/profile").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
